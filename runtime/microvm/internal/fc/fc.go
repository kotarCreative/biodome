// Package fc is the Firecracker control plane: it owns one firecracker
// process per sandbox and talks to its REST API over a per-VM unix socket.
package fc

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

// GuestCID is the vsock guest context id passed to Firecracker.
const GuestCID = 3

// Kernel is the guest kernel filename inside the assets directory.
const Kernel = "vmlinux-6.1.102"

// VM is the host-side handle for a running Firecracker process.
type VM struct {
	Name  string
	Dir   string
	API   string
	Vsock string
	PID   int
}

// Start launches firecracker and waits for its API socket. onStart is called
// with the VM handle as soon as the process exists, so callers can publish
// ownership before a slow or interrupted boot.
func Start(firecracker, name, dir string, onStart func(*VM) error) (*VM, error) {
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	v := &VM{
		Name:  name,
		Dir:   dir,
		API:   filepath.Join(dir, "api.sock"),
		Vsock: filepath.Join(dir, "vsock.sock"),
	}
	_ = os.Remove(v.API)
	_ = os.Remove(v.Vsock)

	serial, err := os.Create(filepath.Join(dir, "serial.log"))
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(firecracker,
		"--api-sock", v.API,
		"--id", name,
		"--log-path", filepath.Join(dir, "firecracker.log"),
		"--level", "Warning",
	)
	cmd.Stdout = serial
	cmd.Stderr = serial
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		serial.Close()
		return nil, fmt.Errorf("start firecracker: %w", err)
	}
	v.PID = cmd.Process.Pid
	_ = serial.Close()
	go cmd.Wait()
	if onStart != nil {
		if err := onStart(v); err != nil {
			v.Kill()
			return nil, err
		}
	}

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if c, err := net.DialTimeout("unix", v.API, 50*time.Millisecond); err == nil {
			c.Close()
			return v, nil
		}
		time.Sleep(2 * time.Millisecond)
	}
	_ = syscall.Kill(v.PID, syscall.SIGKILL)
	return nil, fmt.Errorf("firecracker API socket never appeared (%s)", v.API)
}

// Boot configures a cold boot from the shared read-only rootfs and starts it.
func Boot(v *VM, kernel, rootfs string, memMiB, vcpus int) error {
	api := apiClient(v.API)
	if err := apiDo(api, "PUT", "/boot-source", map[string]any{
		"kernel_image_path": kernel,
		"boot_args":         "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro init=/sbx-init",
	}); err != nil {
		return err
	}
	if err := apiDo(api, "PUT", "/drives/rootfs", map[string]any{
		"drive_id":       "rootfs",
		"path_on_host":   rootfs,
		"is_root_device": true,
		"is_read_only":   true,
		"cache_type":     "Unsafe",
	}); err != nil {
		return err
	}
	if err := apiDo(api, "PUT", "/machine-config", map[string]any{
		"vcpu_count":        vcpus,
		"mem_size_mib":      memMiB,
		"smt":               false,
		"track_dirty_pages": true,
	}); err != nil {
		return err
	}
	if err := apiDo(api, "PUT", "/vsock", map[string]any{
		"guest_cid": GuestCID,
		"uds_path":  v.Vsock,
	}); err != nil {
		return err
	}
	return apiDo(api, "PUT", "/actions", map[string]any{"action_type": "InstanceStart"})
}

// Restore loads a warm snapshot and resumes it.
func Restore(v *VM, snapDir string) error {
	return apiDo(apiClient(v.API), "PUT", "/snapshot/load", map[string]any{
		"snapshot_path": filepath.Join(snapDir, "snapshot.vmstate"),
		"mem_backend": map[string]any{
			"backend_path": filepath.Join(snapDir, "snapshot.mem"),
			"backend_type": "File",
		},
		"vsock_override": map[string]any{"uds_path": v.Vsock},
		"resume_vm":      true,
	})
}

// Snapshot pauses the VM and writes a full snapshot.
func (v *VM) Snapshot(outDir string) (int64, error) {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return 0, err
	}
	api := apiClient(v.API)
	if err := apiDo(api, "PATCH", "/vm", map[string]any{"state": "Paused"}); err != nil {
		return 0, err
	}
	t0 := time.Now()
	if err := apiDo(api, "PUT", "/snapshot/create", map[string]any{
		"snapshot_type": "Full",
		"snapshot_path": filepath.Join(outDir, "snapshot.vmstate"),
		"mem_file_path": filepath.Join(outDir, "snapshot.mem"),
	}); err != nil {
		return 0, err
	}
	return time.Since(t0).Milliseconds(), nil
}

// Kill terminates the firecracker process and its process group.
func (v *VM) Kill() {
	_ = syscall.Kill(v.PID, syscall.SIGKILL)
	_ = syscall.Kill(-v.PID, syscall.SIGKILL)
}

// ---------------------------------------------------------------- control API

func apiClient(sock string) *http.Client {
	tr := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, "unix", sock)
		},
		MaxIdleConns: 2,
	}
	return &http.Client{Transport: tr, Timeout: 20 * time.Second}
}

func apiDo(c *http.Client, method, path string, body any) error {
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		rdr = strings.NewReader(string(b))
	}
	req, err := http.NewRequest(method, "http://localhost"+path, rdr)
	if err != nil {
		return err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	res, err := c.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode >= 300 {
		b, _ := io.ReadAll(io.LimitReader(res.Body, 4096))
		return fmt.Errorf("%s %s: %s: %s", method, path, res.Status, strings.TrimSpace(string(b)))
	}
	return nil
}
