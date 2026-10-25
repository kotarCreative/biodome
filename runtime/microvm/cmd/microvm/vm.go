package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"
	"syscall"
	"time"
)

type vm struct {
	Name  string
	Dir   string
	API   string
	Vsock string
	PID   int

	mu   sync.Mutex
	conn net.Conn
	rd   *bufio.Reader
	seq  int
}

type vmMeta struct {
	Name      string            `json:"name"`
	PID       int               `json:"pid"`
	Vsock     string            `json:"vsock"`
	API       string            `json:"api"`
	MemMiB    int               `json:"mem_mib"`
	VCPUs     int               `json:"vcpus"`
	Image     string            `json:"image,omitempty"`
	Rootfs    string            `json:"rootfs"`
	Snapshot  string            `json:"snapshot,omitempty"`
	Network   NetworkConfig     `json:"network,omitempty"`
	Ingress   []ResolvedIngress `json:"ingress,omitempty"`
	ReadyMs   int64             `json:"ready_ms"`
	CreatedAt string            `json:"created_at"`
}

func vmDir(name string) string { return filepath.Join(cfg.home, name) }

func loadMeta(name string) (*vmMeta, error) {
	b, err := os.ReadFile(filepath.Join(vmDir(name), "vm.json"))
	if err != nil {
		return nil, err
	}
	var m vmMeta
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func saveMeta(m *vmMeta) error {
	b, _ := json.MarshalIndent(m, "", "  ")
	return os.WriteFile(filepath.Join(vmDir(m.Name), "vm.json"), b, 0o644)
}

func attach(name string) (*vm, error) {
	m, err := loadMeta(name)
	if err != nil {
		return nil, fmt.Errorf("sandbox %q: %w", name, err)
	}
	v := &vm{Name: name, Dir: vmDir(name), API: m.API, Vsock: m.Vsock, PID: m.PID}
	if err := syscall.Kill(m.PID, 0); err != nil {
		return nil, fmt.Errorf("sandbox %q is not running (pid %d)", name, m.PID)
	}
	return v, nil
}

func startFC(name string) (*vm, error) {
	dir := vmDir(name)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	v := &vm{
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
	cmd := exec.Command(cfg.fc,
		"--api-sock", v.API,
		"--id", name,
		"--log-path", filepath.Join(dir, "firecracker.log"),
		"--level", "Warning",
	)
	cmd.Stdout = serial
	cmd.Stderr = serial
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start firecracker: %w", err)
	}
	v.PID = cmd.Process.Pid
	_ = serial.Close()
	go cmd.Wait()
	// Publish ownership before boot/restore waits. A caller interrupted during
	// startup must still be able to remove this detached Firecracker process.
	if err := saveMeta(&vmMeta{
		Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
		CreatedAt: nowRFC3339(),
	}); err != nil {
		v.kill()
		return nil, err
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

func configureBoot(v *vm, rootfs string, memMiB, vcpus int) error {
	api := fcAPI(v.API)
	if err := apiDo(api, "PUT", "/boot-source", map[string]any{
		"kernel_image_path": filepath.Join(cfg.assets, "vmlinux-6.1.102"),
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
	return apiDo(api, "PUT", "/vsock", map[string]any{
		"guest_cid": guestCID,
		"uds_path":  v.Vsock,
	})
}

// createFromRootfs cold-boots a VM, waits for the agent, and records its state.
func createFromRootfs(name, rootfs string, memMiB, vcpus int) error {
	t0 := time.Now()
	v, err := startFC(name)
	if err != nil {
		return err
	}
	if err := configureBoot(v, rootfs, memMiB, vcpus); err != nil {
		v.kill()
		return err
	}
	if err := apiDo(fcAPI(v.API), "PUT", "/actions", map[string]any{"action_type": "InstanceStart"}); err != nil {
		v.kill()
		return err
	}
	if err := v.ping(10 * time.Second); err != nil {
		v.kill()
		return err
	}
	if err := saveMeta(&vmMeta{
		Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
		MemMiB: memMiB, VCPUs: vcpus, Rootfs: rootfs,
		ReadyMs: time.Since(t0).Milliseconds(), CreatedAt: nowRFC3339(),
	}); err != nil {
		v.kill()
		return err
	}
	return nil
}

// forkFromSnapshot restores a warm snapshot and returns time-to-ready.
func forkFromSnapshot(name, snapDir string) (int64, error) {
	t0 := time.Now()
	v, err := startFC(name)
	if err != nil {
		return 0, err
	}
	load := map[string]any{
		"snapshot_path": filepath.Join(snapDir, "snapshot.vmstate"),
		"mem_backend": map[string]any{
			"backend_path": filepath.Join(snapDir, "snapshot.mem"),
			"backend_type": "File",
		},
		"vsock_override": map[string]any{"uds_path": v.Vsock},
		"resume_vm":      true,
	}
	if err := apiDo(fcAPI(v.API), "PUT", "/snapshot/load", load); err != nil {
		v.kill()
		return 0, err
	}
	if err := v.ping(10 * time.Second); err != nil {
		v.kill()
		return 0, err
	}
	ms := time.Since(t0).Milliseconds()
	if err := saveMeta(&vmMeta{
		Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
		Rootfs: "", Snapshot: snapDir, ReadyMs: ms, CreatedAt: nowRFC3339(),
	}); err != nil {
		v.kill()
		return 0, err
	}
	return ms, nil
}

func (v *vm) snapshotTo(outDir string) (int64, error) {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return 0, err
	}
	if v.conn != nil {
		v.conn.Close()
		v.conn = nil
	}
	api := fcAPI(v.API)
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

func (v *vm) kill() {
	_ = syscall.Kill(v.PID, syscall.SIGKILL)
	_ = syscall.Kill(-v.PID, syscall.SIGKILL)
	if v.conn != nil {
		v.conn.Close()
	}
}

func nowRFC3339() string { return time.Now().Format(time.RFC3339) }

func parseInt(s string) (int, error) { return strconv.Atoi(s) }
