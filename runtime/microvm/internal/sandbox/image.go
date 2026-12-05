package sandbox

import (
	"archive/tar"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/fc"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
)

type dockerConfig struct {
	Entrypoint []string `json:"Entrypoint"`
	Cmd        []string `json:"Cmd"`
	User       string   `json:"User"`
	Env        []string `json:"Env"`
	WorkingDir string   `json:"WorkingDir"`
}

func dockerImageConfig(ref string) (dockerConfig, string, error) {
	out, err := exec.Command("docker", "image", "inspect", "--format", "{{.Id}} {{json .Config}}", ref).Output()
	if err != nil {
		pull := exec.Command("docker", "pull", ref)
		pull.Stdout, pull.Stderr = os.Stdout, os.Stderr
		if perr := pull.Run(); perr != nil {
			return dockerConfig{}, "", fmt.Errorf("pull docker image %s: %w", ref, perr)
		}
		out, err = exec.Command("docker", "image", "inspect", "--format", "{{.Id}} {{json .Config}}", ref).Output()
		if err != nil {
			return dockerConfig{}, "", fmt.Errorf("inspect docker image %s: %w", ref, err)
		}
	}
	parts := strings.SplitN(strings.TrimSpace(string(out)), " ", 2)
	if len(parts) != 2 {
		return dockerConfig{}, "", fmt.Errorf("unexpected docker inspect output")
	}
	var c dockerConfig
	if err := json.Unmarshal([]byte(parts[1]), &c); err != nil {
		return dockerConfig{}, "", err
	}
	return c, parts[0], nil
}

// Preserve image-borne dependencies and user homes before mounting their private
// tmpfs views. Init seeds these once before baking the copy-on-write snapshot.
func prepareWritableState(staging string) error {
	seed := filepath.Join(staging, "etc/sbx/seed")
	if err := os.MkdirAll(seed, 0o755); err != nil {
		return err
	}
	for _, name := range []string{"workspace", "home", "root"} {
		source := filepath.Join(staging, name)
		if _, err := os.Lstat(source); os.IsNotExist(err) {
			continue
		} else if err != nil {
			return err
		}
		if err := os.Rename(source, filepath.Join(seed, name)); err != nil {
			return err
		}
		if err := os.Mkdir(source, 0o755); err != nil {
			return err
		}
	}
	return nil
}

func shellQuote(parts []string) string {
	quoted := make([]string, 0, len(parts))
	for _, p := range parts {
		quoted = append(quoted, "'"+strings.ReplaceAll(p, "'", `'\''`)+"'")
	}
	return strings.Join(quoted, " ")
}

// ImageImport turns a Docker image into a bootable ext4 rootfs plus a warm
// Firecracker snapshot, so every sandbox start is a ~10ms fork.
func (r *Runtime) ImageImport(ref, name string, memMiB, vcpus int) error {
	if name == "" {
		name = strings.NewReplacer("/", "-", ":", "-", "@", "-").Replace(ref)
	}
	if memMiB <= 0 {
		memMiB = 2048
	}
	if vcpus <= 0 {
		vcpus = 2
	}
	dir := r.cfg.ImageDir(name)
	if _, err := os.Stat(dir); err == nil {
		return fmt.Errorf("image %q already exists", name)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	succeeded := false
	defer func() {
		if !succeeded {
			_ = os.RemoveAll(dir)
		}
	}()
	agentBin := filepath.Join(r.cfg.Assets, "guest-agent")
	if _, err := os.Stat(agentBin); err != nil {
		return fmt.Errorf("guest agent missing: run bench/build-rootfs.sh first (%w)", err)
	}
	initScript := filepath.Join(host.RepoRoot(), "guest", "sbx-init.sh")

	imageConfig, digest, err := dockerImageConfig(ref)
	if err != nil {
		return err
	}
	argv := append(append([]string{}, imageConfig.Entrypoint...), imageConfig.Cmd...)

	fmt.Printf("importing %s -> image %q\n", ref, name)
	cidOut, err := exec.Command("docker", "create", ref).Output()
	if err != nil {
		return fmt.Errorf("docker create %s: %w", ref, err)
	}
	cid := strings.TrimSpace(string(cidOut))
	defer exec.Command("docker", "rm", "-f", cid).Run()

	exportPath := filepath.Join(dir, "rootfs.tar")
	out, err := os.Create(exportPath)
	if err != nil {
		return err
	}
	exp := exec.Command("docker", "export", cid)
	exp.Stdout = out
	if err := exp.Run(); err != nil {
		out.Close()
		return fmt.Errorf("docker export: %w", err)
	}
	out.Close()

	staging := filepath.Join(dir, "staging")
	if err := os.MkdirAll(staging, 0o755); err != nil {
		return err
	}
	if err := extractTarFile(exportPath, staging); err != nil {
		return fmt.Errorf("extract rootfs: %w", err)
	}

	if err := copyFile(agentBin, filepath.Join(staging, "usr/local/bin/guest-agent"), 0o755); err != nil {
		return err
	}
	if err := copyFile(initScript, filepath.Join(staging, "sbx-init"), 0o755); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Join(staging, "etc/sbx"), 0o755); err != nil {
		return err
	}
	if err := host.WriteJSON(filepath.Join(staging, "etc/sbx/environment.json"), imageConfig.Env); err != nil {
		return err
	}
	if err := prepareWritableState(staging); err != nil {
		return fmt.Errorf("prepare writable state: %w", err)
	}
	if len(argv) > 0 {
		cwd := imageConfig.WorkingDir
		if cwd == "" {
			cwd = "/"
		}
		script := "#!/bin/sh\ncd " + shellQuote([]string{cwd}) + " || exit 1\nexec " + shellQuote(argv) + " \"$@\"\n"
		if err := os.WriteFile(filepath.Join(staging, "etc/sbx/entrypoint.sh"), []byte(script), 0o755); err != nil {
			return err
		}
	}
	// The root filesystem is read-only at runtime, so every mountpoint the
	// init script needs has to exist in the image.
	for _, d := range []string{"workspace", "tmp", "run", "var/tmp", "var/log", "root", "home", "etc/sbx"} {
		_ = os.MkdirAll(filepath.Join(staging, d), 0o755)
	}

	runtimeUser := imageConfig.User
	if runtimeUser == "" {
		runtimeUser = "root"
	}
	if home := homeForUser(staging, runtimeUser); home != "" && home != "/" {
		_ = os.MkdirAll(filepath.Join(staging, strings.TrimPrefix(home, "/")), 0o755)
	}
	if err := os.WriteFile(filepath.Join(staging, "etc/sbx/runtime-user"), []byte(runtimeUser+"\n"), 0o644); err != nil {
		return err
	}
	// DNS goes through the guest shim, which forwards to the host resolver.
	_ = os.MkdirAll(filepath.Join(staging, "etc"), 0o755)
	if err := os.WriteFile(filepath.Join(staging, "etc/resolv.conf"), []byte("nameserver 127.0.0.1\n"), 0o644); err != nil {
		return err
	}
	// Docker's generated hosts file is a mount and is absent from docker export.
	// Offline guests still need libc/Node/Chromium to resolve localhost locally.
	if err := os.WriteFile(filepath.Join(staging, "etc/hosts"), []byte("127.0.0.1 localhost sandbox\n::1 ip6-localhost ip6-loopback\n"), 0o644); err != nil {
		return err
	}

	total, err := dirSize(staging)
	if err != nil {
		return err
	}
	sizeMB := int(total/(1<<20))*2 + 1024
	if sizeMB < 2048 {
		sizeMB = 2048
	}

	rootfs := filepath.Join(dir, "rootfs.ext4")
	fmt.Printf("building ext4 rootfs (%d MiB, %d MiB used)\n", sizeMB, total/(1<<20))
	mk := exec.Command("mkfs.ext4", "-q", "-F", "-L", "sbxroot",
		"-E", "lazy_itable_init=1,lazy_journal_init=1",
		"-d", staging, rootfs, fmt.Sprintf("%dM", sizeMB))
	mk.Stdout, mk.Stderr = os.Stdout, os.Stderr
	if err := mk.Run(); err != nil {
		return fmt.Errorf("mkfs.ext4: %w", err)
	}
	_ = os.Chmod(rootfs, 0o644)

	// Boot once so the image's entrypoint can settle, then checkpoint.
	// Profile/image names can exceed the Unix socket path limit during baking.
	identity := sha256.Sum256([]byte(name))
	vmName := fmt.Sprintf("image-%x", identity[:12])
	_ = r.Remove(vmName)
	fmt.Printf("booting image and baking snapshot (%d MiB, %d vcpu)\n", memMiB, vcpus)
	if err := r.createFromRootfs(vmName, rootfs, memMiB, vcpus); err != nil {
		return fmt.Errorf("boot imported image: %w", err)
	}
	if len(argv) > 0 {
		time.Sleep(750 * time.Millisecond)
	}
	snapDir := filepath.Join(dir, "snapshot")
	if _, err := r.snapshotAttached(vmName, snapDir); err != nil {
		return fmt.Errorf("snapshot imported image: %w", err)
	}
	_ = r.Remove(vmName)

	meta := &host.Image{
		Name: name, Docker: ref, Digest: digest, MemMiB: memMiB, VCPUs: vcpus,
		Entrypoint: argv, User: runtimeUser, Rootfs: rootfs, Snapshot: snapDir,
		CreatedAt: host.NowRFC3339(),
	}
	if err := r.cfg.SaveImage(meta); err != nil {
		return err
	}
	_ = os.Remove(exportPath)
	_ = os.RemoveAll(staging)
	fmt.Printf("image %q ready (%d MiB rootfs, snapshot %s)\n", name, sizeMB, snapDir)
	succeeded = true
	return nil
}

// Images lists imported images.
func (r *Runtime) Images() ([]host.Image, error) {
	entries, err := os.ReadDir(r.cfg.ImagesDir())
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var out []host.Image
	for _, e := range entries {
		m, err := r.cfg.LoadImage(e.Name())
		if err != nil {
			continue
		}
		out = append(out, *m)
	}
	return out, nil
}

// ImageRemove deletes an imported image and its snapshot.
func (r *Runtime) ImageRemove(name string) error {
	return os.RemoveAll(r.cfg.ImageDir(name))
}

func (r *Runtime) snapshotAttached(name, dir string) (int64, error) {
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return 0, err
	}
	v := &fc.VM{Name: m.Name, Dir: r.cfg.VMDir(name), API: m.API, Vsock: m.Vsock, PID: m.PID}
	return v.Snapshot(dir)
}

// homeForUser resolves a user (name or uid) against the image's /etc/passwd.
func homeForUser(staging, user string) string {
	data, err := os.ReadFile(filepath.Join(staging, "etc/passwd"))
	if err != nil {
		return ""
	}
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Split(line, ":")
		if len(fields) < 7 {
			continue
		}
		if fields[0] == user || fields[2] == user {
			return fields[5]
		}
	}
	return ""
}

func extractTarFile(path, dest string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	tr := tar.NewReader(f)
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		target, err := cleanJoin(dest, hdr.Name)
		if err != nil {
			return err
		}
		switch hdr.Typeflag {
		case tar.TypeDir:
			_ = os.MkdirAll(target, os.FileMode(hdr.Mode)&0o777)
		case tar.TypeReg:
			_ = os.MkdirAll(filepath.Dir(target), 0o755)
			fh, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, os.FileMode(hdr.Mode)&0o777)
			if err != nil {
				return err
			}
			if _, err := io.Copy(fh, tr); err != nil {
				fh.Close()
				return err
			}
			fh.Close()
		case tar.TypeSymlink:
			_ = os.MkdirAll(filepath.Dir(target), 0o755)
			_ = os.Remove(target)
			_ = os.Symlink(hdr.Linkname, target)
		case tar.TypeLink:
			src, err := cleanJoin(dest, hdr.Linkname)
			if err != nil {
				return err
			}
			_ = os.Remove(target)
			_ = os.Link(src, target)
		default:
			continue
		}
	}
}

func cleanJoin(base, name string) (string, error) {
	p := filepath.Clean("/" + name)
	if strings.HasPrefix(p, "/..") {
		return "", fmt.Errorf("path escapes root: %q", name)
	}
	return filepath.Join(base, p), nil
}

func dirSize(root string) (int64, error) {
	var total int64
	err := filepath.Walk(root, func(_ string, fi os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		if fi.Mode().IsRegular() {
			total += fi.Size()
		}
		return nil
	})
	return total, err
}

func copyFile(src, dst string, mode os.FileMode) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	defer out.Close()
	_, err = io.Copy(out, in)
	return err
}
