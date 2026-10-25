// guest-agent runs inside the microVM and executes commands received over
// virtio-vsock. Protocol: newline-delimited JSON, one request per line, one
// response per line. Binary payloads are base64 encoded.
package main

import (
	"archive/tar"
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

type request struct {
	ID        int               `json:"id"`
	Op        string            `json:"op,omitempty"` // exec (default), put, get
	Cmd       []string          `json:"cmd,omitempty"`
	Cwd       string            `json:"cwd,omitempty"`
	Env       map[string]string `json:"env,omitempty"`
	User      string            `json:"user,omitempty"`
	TimeoutMS int               `json:"timeout_ms,omitempty"`

	// put / get
	Dest  string   `json:"dest,omitempty"`
	Paths []string `json:"paths,omitempty"`
	Tar   string   `json:"tar,omitempty"`
	UID   int      `json:"uid,omitempty"`
	GID   int      `json:"gid,omitempty"`
	Chown string   `json:"chown,omitempty"`

	// configure
	Egress       bool  `json:"egress,omitempty"`
	IngressPorts []int `json:"ingress_ports,omitempty"`
	Port         int   `json:"port,omitempty"`
}

type response struct {
	ID     int    `json:"id"`
	Stdout string `json:"stdout,omitempty"`
	Stderr string `json:"stderr,omitempty"`
	Exit   int    `json:"exit"`
	Err    string `json:"err,omitempty"`
	DurMS  int64  `json:"dur_ms"`
	Tar    string `json:"tar,omitempty"`
}

func main() {
	if err := loadImageEnvironment("/etc/sbx/environment.json"); err != nil {
		log.Fatal(err)
	}
	bringUpLoopback()
	port := uint32(5000)
	if len(os.Args) > 1 {
		p, err := strconv.Atoi(os.Args[1])
		if err != nil {
			log.Fatalf("bad port: %v", err)
		}
		port = uint32(p)
	}

	fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		log.Fatalf("vsock socket: %v", err)
	}
	if err := unix.Bind(fd, &unix.SockaddrVM{CID: unix.VMADDR_CID_ANY, Port: port}); err != nil {
		log.Fatalf("vsock bind: %v", err)
	}
	if err := unix.Listen(fd, 32); err != nil {
		log.Fatalf("vsock listen: %v", err)
	}
	log.Printf("guest-agent listening on vsock port %d", port)

	for {
		nfd, _, err := unix.Accept(fd)
		if err != nil {
			if errors.Is(err, unix.EINTR) {
				continue
			}
			log.Printf("accept: %v", err)
			time.Sleep(10 * time.Millisecond)
			continue
		}
		go serve(os.NewFile(uintptr(nfd), "vsock"))
	}
}

func serve(f *os.File) {
	defer f.Close()
	var mu sync.Mutex
	rd := bufio.NewReaderSize(f, 1<<20)
	for {
		line, err := rd.ReadBytes('\n')
		if err != nil {
			return
		}
		var req request
		if err := json.Unmarshal(line, &req); err != nil {
			write(f, &mu, response{ID: req.ID, Err: "bad request: " + err.Error(), Exit: -1})
			continue
		}
		go func(r request) {
			write(f, &mu, handle(r))
		}(req)
	}
}

func write(f *os.File, mu *sync.Mutex, resp response) {
	b, err := json.Marshal(resp)
	if err != nil {
		return
	}
	b = append(b, '\n')
	mu.Lock()
	defer mu.Unlock()
	_, _ = f.Write(b)
}

func handle(req request) response {
	switch req.Op {
	case "", "exec":
		return runExec(req)
	case "put":
		return runPut(req)
	case "get":
		return runGet(req)
	case "configure":
		configureNetwork(req.Egress, req.IngressPorts)
		return response{ID: req.ID, Exit: 0}
	case "probe":
		if req.Port < 1 || req.Port > 65535 {
			return response{ID: req.ID, Exit: 1}
		}
		conn, err := net.DialTimeout("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(req.Port)), time.Second)
		if err != nil {
			return response{ID: req.ID, Exit: 1}
		}
		conn.Close()
		return response{ID: req.ID, Exit: 0}
	default:
		return response{ID: req.ID, Err: "unknown op: " + req.Op, Exit: -1}
	}
}

func loadImageEnvironment(path string) error {
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return nil
	} // bare Alpine fixture
	if err != nil {
		return err
	}
	var environment []string
	if err := json.Unmarshal(data, &environment); err != nil {
		return err
	}
	for _, pair := range environment {
		key, value, ok := strings.Cut(pair, "=")
		if !ok {
			return fmt.Errorf("invalid image environment entry")
		}
		if err := os.Setenv(key, value); err != nil {
			return err
		}
	}
	return nil
}

func runExec(req request) response {
	start := time.Now()
	if len(req.Cmd) == 0 {
		return response{ID: req.ID, Err: "empty cmd", Exit: -1}
	}

	timeout := 60 * time.Second
	if req.TimeoutMS > 0 {
		timeout = time.Duration(req.TimeoutMS) * time.Millisecond
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	cmd := exec.CommandContext(ctx, req.Cmd[0], req.Cmd[1:]...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	// Kill the whole action process group on timeout, not just its shell.
	// Otherwise descendants can retain stdout/stderr and block cmd.Wait.
	cmd.Cancel = func() error {
		err := syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		if errors.Is(err, syscall.ESRCH) {
			return os.ErrProcessDone
		}
		return err
	}
	cmd.WaitDelay = time.Second
	cmd.Dir = req.Cwd
	cmd.Env = append([]string{"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/root"}, os.Environ()...)
	for _, kv := range egressEnv() {
		cmd.Env = append(cmd.Env, kv)
	}
	if req.User != "" && req.User != "root" && req.User != "0" {
		uid, gid, home, err := resolveUser(req.User)
		if err != nil {
			return response{ID: req.ID, Err: err.Error(), Exit: -1, DurMS: time.Since(start).Milliseconds()}
		}
		cmd.SysProcAttr.Credential = &syscall.Credential{Uid: uint32(uid), Gid: uint32(gid), NoSetGroups: true}
		if home != "" {
			cmd.Env = append(cmd.Env, "HOME="+home)
		}
		if cmd.Dir == "" {
			cmd.Dir = home
		}
	}
	for k, v := range req.Env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}

	var out, errb bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &errb

	err := cmd.Run()
	resp := response{
		ID:     req.ID,
		Stdout: base64.StdEncoding.EncodeToString(out.Bytes()),
		Stderr: base64.StdEncoding.EncodeToString(errb.Bytes()),
		DurMS:  time.Since(start).Milliseconds(),
	}
	if err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			resp.Exit = ee.ExitCode()
		} else {
			resp.Exit = -1
			resp.Err = err.Error()
		}
	}
	if ctx.Err() == context.DeadlineExceeded {
		resp.Err = "timeout"
		resp.Exit = 124
	}
	return resp
}

func resolveUser(name string) (uid, gid int, home string, err error) {
	// Accept "user", "uid", or "uid:gid".
	if i := strings.IndexByte(name, ':'); i > 0 {
		u, e1 := strconv.Atoi(name[:i])
		g, e2 := strconv.Atoi(name[i+1:])
		if e1 == nil && e2 == nil {
			return u, g, "", nil
		}
	}
	if n, e := strconv.Atoi(name); e == nil {
		if u, e := user.LookupId(name); e == nil {
			g, _ := strconv.Atoi(u.Gid)
			return n, g, u.HomeDir, nil
		}
		return n, n, "", nil
	}
	u, e := user.Lookup(name)
	if e != nil {
		return 0, 0, "", fmt.Errorf("unknown user %q: %w", name, e)
	}
	uidN, _ := strconv.Atoi(u.Uid)
	gidN, _ := strconv.Atoi(u.Gid)
	return uidN, gidN, u.HomeDir, nil
}

// runPut extracts a tar archive into Dest and optionally chowns the result.
func runPut(req request) response {
	start := time.Now()
	raw, err := base64.StdEncoding.DecodeString(req.Tar)
	if err != nil {
		return response{ID: req.ID, Err: "decode tar: " + err.Error(), Exit: -1}
	}
	dest := req.Dest
	if dest == "" {
		dest = "/workspace"
	}
	if err := os.MkdirAll(dest, 0o755); err != nil {
		return response{ID: req.ID, Err: err.Error(), Exit: -1}
	}
	uid, gid := req.UID, req.GID
	if req.Chown != "" {
		u, g, _, err := resolveUser(req.Chown)
		if err != nil {
			return response{ID: req.ID, Err: err.Error(), Exit: -1}
		}
		uid, gid = u, g
	}
	if err := extractTar(raw, dest, uid, gid); err != nil {
		return response{ID: req.ID, Err: err.Error(), Exit: -1}
	}
	// The tar contains the directory's contents, not its root entry. Without
	// this the workload user cannot create new files directly in /workspace.
	if req.Chown != "" {
		// Include image-seeded dependencies, not just entries in the upload. A
		// rootless Docker export cannot preserve their host staging ownership.
		if err := filepath.Walk(dest, func(path string, info os.FileInfo, err error) error {
			if err != nil {
				return err
			}
			return os.Lchown(path, uid, gid)
		}); err != nil {
			return response{ID: req.ID, Err: err.Error(), Exit: -1}
		}
	}
	return response{ID: req.ID, Exit: 0, DurMS: time.Since(start).Milliseconds()}
}

// runGet packs the requested paths (relative to Cwd) into a tar archive.
func runGet(req request) response {
	start := time.Now()
	base := req.Cwd
	if base == "" {
		base = "/workspace"
	}
	var buf bytes.Buffer
	if err := createTar(base, req.Paths, &buf); err != nil {
		return response{ID: req.ID, Err: err.Error(), Exit: -1}
	}
	return response{
		ID:    req.ID,
		Exit:  0,
		Tar:   base64.StdEncoding.EncodeToString(buf.Bytes()),
		DurMS: time.Since(start).Milliseconds(),
	}
}

func cleanJoin(base, name string) (string, error) {
	p := filepath.Clean("/" + name)
	if strings.HasPrefix(p, "/..") {
		return "", fmt.Errorf("path escapes archive root: %q", name)
	}
	return filepath.Join(base, p), nil
}

func extractTar(data []byte, dest string, uid, gid int) error {
	tr := tar.NewReader(bytes.NewReader(data))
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
			if err := os.MkdirAll(target, os.FileMode(hdr.Mode)&0o777); err != nil {
				return err
			}
		case tar.TypeReg:
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			f, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, os.FileMode(hdr.Mode)&0o777)
			if err != nil {
				return err
			}
			if _, err := io.Copy(f, tr); err != nil {
				f.Close()
				return err
			}
			if err := f.Close(); err != nil {
				return err
			}
		case tar.TypeSymlink:
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			_ = os.Remove(target)
			if err := os.Symlink(hdr.Linkname, target); err != nil {
				return err
			}
		case tar.TypeLink:
			src, err := cleanJoin(dest, hdr.Linkname)
			if err != nil {
				return err
			}
			_ = os.Remove(target)
			if err := os.Link(src, target); err != nil {
				return err
			}
		default:
			// devices, fifos, sockets are not meaningful in a workspace
			continue
		}
		if uid != 0 || gid != 0 {
			_ = os.Lchown(target, uid, gid)
		}
	}
}

func createTar(base string, paths []string, w io.Writer) error {
	tw := tar.NewWriter(w)
	defer tw.Close()
	for _, rel := range paths {
		root, err := cleanJoin(base, rel)
		if err != nil {
			return err
		}
		info, err := os.Lstat(root)
		if err != nil {
			return err
		}
		name := filepath.Clean(rel)
		if name == "." {
			name = filepath.Base(base)
		}
		if !info.IsDir() {
			return addFile(tw, root, name, info)
		}
		return filepath.Walk(root, func(path string, fi os.FileInfo, err error) error {
			if err != nil {
				return err
			}
			sub, err := filepath.Rel(root, path)
			if err != nil {
				return err
			}
			entry := filepath.Join(name, sub)
			if sub == "." {
				entry = name
			}
			return addFile(tw, path, entry, fi)
		})
	}
	return nil
}

func addFile(tw *tar.Writer, path, name string, fi os.FileInfo) error {
	link := ""
	if fi.Mode()&os.ModeSymlink != 0 {
		l, err := os.Readlink(path)
		if err != nil {
			return err
		}
		link = l
	}
	hdr, err := tar.FileInfoHeader(fi, link)
	if err != nil {
		return err
	}
	hdr.Name = filepath.ToSlash(name)
	if err := tw.WriteHeader(hdr); err != nil {
		return err
	}
	if !fi.Mode().IsRegular() {
		return nil
	}
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = io.Copy(tw, f)
	return err
}
