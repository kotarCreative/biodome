// microvm runs Firecracker microVMs and executes commands inside them.
//
// Control plane: Firecracker's REST API over a per-VM unix socket.
// Data plane:    virtio-vsock over a per-VM unix socket, so every clone gets
//
//	its own channel and forked VMs never collide.
package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	guestCID  = 3
	guestPort = 5000
)

type config struct {
	home   string
	assets string
	fc     string
}

var cfg config

func init() {
	home := os.Getenv("HOME")
	if home == "" {
		home = "/tmp"
	}
	cfg.home = envOr("MICROVM_HOME", filepath.Join(home, ".local", "state", "microvm"))
	cfg.assets = envOr("MICROVM_ASSETS", filepath.Join(repoRoot(), "assets"))
	cfg.fc = envOr("MICROVM_FIRECRACKER", filepath.Join(repoRoot(), "bin", "firecracker"))
}

func repoRoot() string {
	if exe, err := os.Executable(); err == nil {
		return filepath.Dir(filepath.Dir(exe))
	}
	wd, _ := os.Getwd()
	return wd
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func die(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintf(os.Stderr, `microvm - Firecracker sandbox runtime

usage:
  microvm create <name> [--mem MiB] [--vcpu N] [--network policy.json]
  microvm create <name> --image <image>          fork from a baked image
  microvm exec <name> [--user U] [--cwd DIR] [--env K=V] [--env-from-host K=VAR] -- <cmd...>
  microvm probe <name> --port P                check guest TCP readiness
  microvm shell <name>
  microvm snapshot <name> [--out DIR]
  microvm fork <name> --snapshot DIR
  microvm push <name> <localDir> [--dest DIR] [--chown USER]
  microvm pull <name> <remotePath> <localDir>
  microvm image import --docker <ref> [--name N] [--mem MiB] [--vcpu N]
  microvm image ls
  microvm image rm <name>
  microvm ports <name> [--json]
  microvm policy <name>
  microvm agent-hash
  microvm ls [--json]
  microvm rm <name>
`)
}

// arg parsing helpers -------------------------------------------------------

func takeFlag(args []string, name string) (string, bool) {
	for i, a := range args {
		if a == name && i+1 < len(args) {
			return args[i+1], true
		}
	}
	return "", false
}

func allFlags(args []string, name string) []string {
	var out []string
	for i, a := range args {
		if a == name && i+1 < len(args) {
			out = append(out, args[i+1])
		}
	}
	return out
}

func positional(args []string) []string {
	var out []string
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--" {
			break
		}
		if strings.HasPrefix(a, "--") {
			i++ // skip value
			continue
		}
		out = append(out, a)
	}
	return out
}

var environmentName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

func envPairs(args []string) (map[string]string, error) {
	// Guest command flags after -- are never runtime options.
	for i, arg := range args {
		if arg == "--" {
			args = args[:i]
			break
		}
	}
	env := map[string]string{}
	for _, kv := range allFlags(args, "--env") {
		if i := strings.IndexByte(kv, '='); i > 0 {
			env[kv[:i]] = kv[i+1:]
		}
	}
	for _, ref := range allFlags(args, "--env-from-host") {
		key, source, ok := strings.Cut(ref, "=")
		if !ok {
			source = key
		}
		if !environmentName.MatchString(key) || !environmentName.MatchString(source) {
			return nil, fmt.Errorf("invalid environment reference name")
		}
		value, exists := os.LookupEnv(source)
		if !exists {
			return nil, fmt.Errorf("environment reference %q is not set", source)
		}
		env[key] = value
	}
	return env, nil
}

func commandAfterDash(args []string) []string {
	for i, a := range args {
		if a == "--" {
			return args[i+1:]
		}
	}
	return nil
}

func intFlag(args []string, name string, def int) int {
	if s, ok := takeFlag(args, name); ok {
		if n, err := strconv.Atoi(s); err == nil {
			return n
		}
	}
	return def
}

// commands ------------------------------------------------------------------

func cmdCreate(name string, memMiB, vcpus int, image, netPath string) (err error) {
	if _, err := os.Stat(vmDir(name)); err == nil {
		return fmt.Errorf("sandbox %q already exists", name)
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, cmdRm(name))
		}
	}()
	t0 := time.Now()
	if image != "" {
		img, err := loadImage(image)
		if err != nil {
			return fmt.Errorf("image %q: %w", image, err)
		}
		if memMiB == 0 {
			memMiB = img.MemMiB
		}
		if vcpus == 0 {
			vcpus = 2
		}
		ms, err := forkFromSnapshot(name, img.Snapshot)
		if err != nil {
			return err
		}
		m, _ := loadMeta(name)
		m.Image = image
		m.MemMiB, m.VCPUs = memMiB, vcpus
		_ = saveMeta(m)
		ingress, err := applyNetworkConfig(name, netPath)
		if err != nil {
			return err
		}
		fmt.Printf("{\"name\":%q,\"ready_ms\":%d,\"pid\":%d,\"image\":%q,\"ingress\":%s}\n", name, ms, m.PID, image, ingressJSON(ingress))
		return nil
	}
	if memMiB <= 0 {
		memMiB = 256
	}
	if vcpus <= 0 {
		vcpus = 2
	}
	if err := createFromRootfs(name, filepath.Join(cfg.assets, "rootfs-base.ext4"), memMiB, vcpus); err != nil {
		return err
	}
	m, err := loadMeta(name)
	if err != nil {
		return err
	}
	ingress, err := applyNetworkConfig(name, netPath)
	if err != nil {
		return err
	}
	fmt.Printf("{\"name\":%q,\"ready_ms\":%d,\"pid\":%d,\"ingress\":%s}\n", name, time.Since(t0).Milliseconds(), m.PID, ingressJSON(ingress))
	return nil
}

func applyNetworkConfig(name, netPath string) ([]ResolvedIngress, error) {
	cfg, err := loadNetworkFile(netPath)
	if err != nil {
		return nil, err
	}
	if cfg.empty() {
		return nil, nil
	}
	return applyNetwork(name, cfg)
}

func ingressJSON(ingress []ResolvedIngress) string {
	if len(ingress) == 0 {
		return "[]"
	}
	b, _ := json.Marshal(ingress)
	return string(b)
}

func cmdExec(name string, argv []string, user, cwd string, env map[string]string, timeout time.Duration) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	if timeout <= 0 {
		timeout = 30 * time.Minute
	}
	out, errb, code, err := v.Exec(argv, cwd, env, user, timeout)
	if err != nil {
		return err
	}
	fmt.Print(out)
	if errb != "" {
		fmt.Fprint(os.Stderr, errb)
	}
	if code != 0 {
		os.Exit(code)
	}
	return nil
}

func cmdShell(name string) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	fmt.Printf("connected to %s; Ctrl-D to exit\n", name)
	for {
		fmt.Print("$ ")
		var line string
		if _, err := fmt.Scanln(&line); err != nil {
			return nil
		}
		out, errb, _, err := v.Exec([]string{"sh", "-c", line}, "/workspace", nil, "", 5*time.Minute)
		if err != nil {
			fmt.Println(err)
			continue
		}
		fmt.Print(out)
		fmt.Print(errb)
	}
}

func cmdSnapshotCmd(name, out string) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	if out == "" {
		out = filepath.Join(v.Dir, "snapshot")
	}
	ms, err := v.snapshotTo(out)
	if err != nil {
		return err
	}
	v.kill()
	fmt.Printf("{\"name\":%q,\"snapshot\":%q,\"snapshot_ms\":%d}\n", name, out, ms)
	return nil
}

func cmdFork(name, snap string) error {
	if _, err := os.Stat(vmDir(name)); err == nil {
		return fmt.Errorf("sandbox %q already exists", name)
	}
	ms, err := forkFromSnapshot(name, snap)
	if err != nil {
		return err
	}
	m, _ := loadMeta(name)
	fmt.Printf("{\"name\":%q,\"ready_ms\":%d,\"pid\":%d}\n", name, ms, m.PID)
	return nil
}

func cmdPush(name, localDir, dest, chown string) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	if dest == "" {
		dest = "/workspace"
	}
	if err := v.Put(dest, localDir, chown); err != nil {
		return err
	}
	fmt.Printf("{\"pushed\":%q,\"dest\":%q}\n", localDir, dest)
	return nil
}

func cmdPull(name, remote, localDir string) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	if localDir == "" {
		localDir = "."
	}
	if err := v.Get("/workspace", []string{remote}, localDir); err != nil {
		return err
	}
	fmt.Printf("{\"pulled\":%q,\"local\":%q}\n", remote, localDir)
	return nil
}

func cmdLs(jsonOut bool) error {
	entries, err := os.ReadDir(cfg.home)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	first := true
	if jsonOut {
		fmt.Print("[")
	}
	for _, e := range entries {
		if e.Name() == "images" {
			continue
		}
		m, err := loadMeta(e.Name())
		if err != nil {
			continue
		}
		status := "stopped"
		if processAlive(m.PID) {
			status = "running"
		}
		if jsonOut {
			if !first {
				fmt.Print(",")
			}
			first = false
			fmt.Printf("{\"name\":%q,\"status\":%q,\"pid\":%d,\"mem_mib\":%d,\"vcpus\":%d,\"ready_ms\":%d,\"image\":%q,\"created_at\":%q,\"ingress\":%s}",
				m.Name, status, m.PID, m.MemMiB, m.VCPUs, m.ReadyMs, m.Image, m.CreatedAt, ingressJSON(m.Ingress))
			continue
		}
		fmt.Printf("%-28s %-8s %4d MiB  %2d vcpu  ready=%dms  %s\n", m.Name, status, m.MemMiB, m.VCPUs, m.ReadyMs, m.Image)
	}
	if jsonOut {
		fmt.Println("]")
	}
	return nil
}

func cmdPorts(name string, jsonOut bool) error {
	m, err := loadMeta(name)
	if err != nil {
		return err
	}
	if jsonOut {
		fmt.Println(ingressJSON(m.Ingress))
		return nil
	}
	for _, r := range m.Ingress {
		fmt.Printf("%s:%d -> guest:%d\n", r.Bind, r.HostPort, r.GuestPort)
	}
	return nil
}

func cmdPolicy(name string) error {
	m, err := loadMeta(name)
	if err != nil {
		return err
	}
	b, _ := json.MarshalIndent(m.Network, "", "  ")
	fmt.Println(string(b))
	return nil
}

func cmdRm(name string) error {
	// netd has its own session and must be stopped explicitly before deleting
	// its PID record. Keep records on failure so cleanup can be retried.
	netErr := stopNetd(name)
	m, err := loadMeta(name)
	if err != nil {
		if !os.IsNotExist(err) {
			return errors.Join(netErr, err)
		}
		if netErr != nil {
			return netErr
		}
		return os.RemoveAll(vmDir(name))
	}
	if err := errors.Join(netErr, killProcess(m.PID)); err != nil {
		return err
	}
	return os.RemoveAll(vmDir(name))
}

func cmdImageLs() error {
	entries, err := os.ReadDir(imagesDir())
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	for _, e := range entries {
		m, err := loadImage(e.Name())
		if err != nil {
			continue
		}
		fmt.Printf("%-28s %6d MiB  %s\n", m.Name, m.MemMiB, m.Docker)
	}
	return nil
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	cmd, args := os.Args[1], os.Args[2:]

	switch cmd {
	case "create":
		p := positional(args)
		if len(p) < 1 {
			usage()
			os.Exit(2)
		}
		image, _ := takeFlag(args, "--image")
		network, _ := takeFlag(args, "--network")
		die(cmdCreate(p[0], intFlag(args, "--mem", 0), intFlag(args, "--vcpu", 0), image, network))
	case "exec":
		p := positional(args)
		if len(p) < 1 || commandAfterDash(args) == nil {
			usage()
			os.Exit(2)
		}
		user, _ := takeFlag(args, "--user")
		cwd, _ := takeFlag(args, "--cwd")
		ms, _ := takeFlag(args, "--timeout-ms")
		timeout := 30 * time.Minute
		if ms != "" {
			if n, err := parseInt(ms); err == nil {
				timeout = time.Duration(n) * time.Millisecond
			}
		}
		env, err := envPairs(args)
		die(err)
		die(cmdExec(p[0], commandAfterDash(args), user, cwd, env, timeout))
	case "probe":
		p := positional(args)
		if len(p) < 1 {
			die(fmt.Errorf("probe requires a sandbox"))
		}
		v, err := attach(p[0])
		die(err)
		die(v.Probe(intFlag(args, "--port", 0)))
	case "shell":
		p := positional(args)
		die(cmdShell(p[0]))
	case "snapshot":
		p := positional(args)
		out, _ := takeFlag(args, "--out")
		die(cmdSnapshotCmd(p[0], out))
	case "fork":
		p := positional(args)
		snap, ok := takeFlag(args, "--snapshot")
		if !ok {
			die(fmt.Errorf("fork requires --snapshot DIR"))
		}
		die(cmdFork(p[0], snap))
	case "push":
		p := positional(args)
		if len(p) < 2 {
			usage()
			os.Exit(2)
		}
		dest, _ := takeFlag(args, "--dest")
		chown, _ := takeFlag(args, "--chown")
		die(cmdPush(p[0], p[1], dest, chown))
	case "pull":
		p := positional(args)
		if len(p) < 3 {
			usage()
			os.Exit(2)
		}
		die(cmdPull(p[0], p[1], p[2]))
	case "image":
		if len(args) < 1 {
			usage()
			os.Exit(2)
		}
		rest := args[1:]
		switch args[0] {
		case "import":
			ref, ok := takeFlag(rest, "--docker")
			if !ok {
				die(fmt.Errorf("image import requires --docker <ref>"))
			}
			name, _ := takeFlag(rest, "--name")
			die(cmdImageImport(ref, name, intFlag(rest, "--mem", 0), intFlag(rest, "--vcpu", 2)))
		case "ls":
			die(cmdImageLs())
		case "rm":
			if len(rest) < 1 {
				die(fmt.Errorf("image rm requires a name"))
			}
			die(os.RemoveAll(imageDir(rest[0])))
		default:
			usage()
			os.Exit(2)
		}
	case "ports":
		p := positional(args)
		die(cmdPorts(p[0], hasFlag(args, "--json")))
	case "policy":
		p := positional(args)
		die(cmdPolicy(p[0]))
	case "netd":
		sandbox, _ := takeFlag(args, "--sandbox")
		die(cmdNetd(sandbox))
	case "ls":
		die(cmdLs(hasFlag(args, "--json")))
	case "rm":
		p := positional(args)
		die(cmdRm(p[0]))
	case "version":
		fmt.Println("microvm 0.1.0")
	case "agent-hash":
		die(cmdAgentHash())
	case "stat":
		die(cmdStat())
	case "bench-exec":
		p := positional(args)
		die(cmdBenchExec(p[0], intFlag(args, "--n", 200)))
	default:
		usage()
		os.Exit(2)
	}
}

func hasFlag(args []string, name string) bool {
	for _, a := range args {
		if a == name {
			return true
		}
	}
	return false
}

func cmdAgentHash() error {
	f, err := os.Open(filepath.Join(cfg.assets, "guest-agent"))
	if err != nil {
		return err
	}
	defer f.Close()
	h := sha256.New()
	// Version the imported-image layout (seeded paths, environment and hosts).
	h.Write([]byte("biodome-image-v3\x00"))
	if _, err := io.Copy(h, f); err != nil {
		return err
	}
	// Guest initialization is part of the image contract too. A home/workspace
	// mount fix must not silently reuse an older baked snapshot.
	init, err := os.ReadFile(filepath.Join(repoRoot(), "guest", "sbx-init.sh"))
	if err != nil {
		return err
	}
	h.Write([]byte("\x00sbx-init\x00"))
	h.Write(init)
	fmt.Println(hex.EncodeToString(h.Sum(nil)))
	return nil
}
