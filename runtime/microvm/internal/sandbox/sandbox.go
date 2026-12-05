// Package sandbox is the high-level runtime: it creates, forks, drives, and
// removes sandboxes and bakes images. The CLI and other callers use this
// package; Firecracker, the guest agent, and netd stay behind it.
package sandbox

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/fc"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/guest"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/network"
)

// Runtime binds the runtime to one host configuration.
type Runtime struct {
	cfg host.Config
}

func New(cfg host.Config) *Runtime { return &Runtime{cfg: cfg} }

// ---------------------------------------------------------------- results

type CreateResult struct {
	Name    string                 `json:"name"`
	ReadyMs int64                  `json:"ready_ms"`
	PID     int                    `json:"pid"`
	Image   string                 `json:"image,omitempty"`
	Ingress []host.ResolvedIngress `json:"ingress"`
}

type ForkResult struct {
	Name    string `json:"name"`
	ReadyMs int64  `json:"ready_ms"`
	PID     int    `json:"pid"`
}

type SnapshotResult struct {
	Name       string `json:"name"`
	Snapshot   string `json:"snapshot"`
	SnapshotMs int64  `json:"snapshot_ms"`
}

type SandboxInfo struct {
	Name      string                 `json:"name"`
	Status    string                 `json:"status"`
	PID       int                    `json:"pid"`
	MemMiB    int                    `json:"mem_mib"`
	VCPUs     int                    `json:"vcpus"`
	ReadyMs   int64                  `json:"ready_ms"`
	Image     string                 `json:"image"`
	CreatedAt string                 `json:"created_at"`
	Ingress   []host.ResolvedIngress `json:"ingress"`
}

type VMStat struct {
	Name  string `json:"name"`
	RSSKB int64  `json:"rss_kb"`
	PSSKB int64  `json:"pss_kb"`
}

type Stat struct {
	Running    int      `json:"running"`
	TotalRSSKB int64    `json:"total_rss_kb"`
	TotalPSSKB int64    `json:"total_pss_kb"`
	VMs        []VMStat `json:"vms"`
}

type Latency struct {
	Min int64 `json:"min"`
	P50 int64 `json:"p50"`
	P95 int64 `json:"p95"`
	Max int64 `json:"max"`
}

type BenchResult struct {
	N     int     `json:"n"`
	Noop  Latency `json:"noop_us"`
	Write Latency `json:"write_us"`
}

// ---------------------------------------------------------------- lifecycle

func (r *Runtime) attach(name string) (*host.Meta, *guest.Client, error) {
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return nil, nil, fmt.Errorf("sandbox %q: %w", name, err)
	}
	if !host.ProcessAlive(m.PID) {
		return nil, nil, fmt.Errorf("sandbox %q is not running (pid %d)", name, m.PID)
	}
	return m, guest.New(m.Vsock), nil
}

// Create starts a sandbox from a baked image or, without one, from the bare
// rootfs. Any failure rolls the sandbox back before returning.
func (r *Runtime) Create(name string, memMiB, vcpus int, image, netPath string) (res *CreateResult, err error) {
	if _, statErr := os.Stat(r.cfg.VMDir(name)); statErr == nil {
		return nil, fmt.Errorf("sandbox %q already exists", name)
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, r.Remove(name))
		}
	}()
	t0 := time.Now()
	if image != "" {
		img, err := r.cfg.LoadImage(image)
		if err != nil {
			return nil, fmt.Errorf("image %q: %w", image, err)
		}
		if memMiB == 0 {
			memMiB = img.MemMiB
		}
		if vcpus == 0 {
			vcpus = 2
		}
		ms, err := r.forkFromSnapshot(name, img.Snapshot)
		if err != nil {
			return nil, err
		}
		m, _ := r.cfg.LoadMeta(name)
		m.Image = image
		m.MemMiB, m.VCPUs = memMiB, vcpus
		_ = r.cfg.SaveMeta(m)
		ingress, err := r.applyNetworkConfig(name, netPath)
		if err != nil {
			return nil, err
		}
		return &CreateResult{Name: name, ReadyMs: ms, PID: m.PID, Image: image, Ingress: host.IngressOrEmpty(ingress)}, nil
	}
	if memMiB <= 0 {
		memMiB = 256
	}
	if vcpus <= 0 {
		vcpus = 2
	}
	rootfs := filepath.Join(r.cfg.Assets, "rootfs-base.ext4")
	if err := r.createFromRootfs(name, rootfs, memMiB, vcpus); err != nil {
		return nil, err
	}
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return nil, err
	}
	ingress, err := r.applyNetworkConfig(name, netPath)
	if err != nil {
		return nil, err
	}
	return &CreateResult{Name: name, ReadyMs: time.Since(t0).Milliseconds(), PID: m.PID, Ingress: host.IngressOrEmpty(ingress)}, nil
}

func (r *Runtime) createFromRootfs(name, rootfs string, memMiB, vcpus int) error {
	t0 := time.Now()
	v, err := fc.Start(r.cfg.Firecracker, name, r.cfg.VMDir(name), func(v *fc.VM) error {
		return r.cfg.SaveMeta(&host.Meta{
			Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
			CreatedAt: host.NowRFC3339(),
		})
	})
	if err != nil {
		return err
	}
	if err := fc.Boot(v, filepath.Join(r.cfg.Assets, fc.Kernel), rootfs, memMiB, vcpus); err != nil {
		v.Kill()
		return err
	}
	if err := r.waitReady(v); err != nil {
		v.Kill()
		return err
	}
	if err := r.cfg.SaveMeta(&host.Meta{
		Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
		MemMiB: memMiB, VCPUs: vcpus, Rootfs: rootfs,
		ReadyMs: time.Since(t0).Milliseconds(), CreatedAt: host.NowRFC3339(),
	}); err != nil {
		v.Kill()
		return err
	}
	return nil
}

func (r *Runtime) forkFromSnapshot(name, snapDir string) (int64, error) {
	t0 := time.Now()
	v, err := fc.Start(r.cfg.Firecracker, name, r.cfg.VMDir(name), func(v *fc.VM) error {
		return r.cfg.SaveMeta(&host.Meta{
			Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
			CreatedAt: host.NowRFC3339(),
		})
	})
	if err != nil {
		return 0, err
	}
	if err := fc.Restore(v, snapDir); err != nil {
		v.Kill()
		return 0, err
	}
	if err := r.waitReady(v); err != nil {
		v.Kill()
		return 0, err
	}
	ms := time.Since(t0).Milliseconds()
	if err := r.cfg.SaveMeta(&host.Meta{
		Name: name, PID: v.PID, Vsock: v.Vsock, API: v.API,
		Rootfs: "", Snapshot: snapDir, ReadyMs: ms, CreatedAt: host.NowRFC3339(),
	}); err != nil {
		v.Kill()
		return 0, err
	}
	return ms, nil
}

func (r *Runtime) waitReady(v *fc.VM) error {
	client := guest.New(v.Vsock)
	defer client.Close()
	return client.WaitReady(10 * time.Second)
}

func (r *Runtime) Exec(name string, argv []string, user, cwd string, env map[string]string, timeout time.Duration) (string, string, int, error) {
	_, client, err := r.attach(name)
	if err != nil {
		return "", "", -1, err
	}
	defer client.Close()
	if timeout <= 0 {
		timeout = 30 * time.Minute
	}
	return client.Exec(argv, cwd, env, user, timeout)
}

func (r *Runtime) Probe(name string, port int) error {
	_, client, err := r.attach(name)
	if err != nil {
		return err
	}
	defer client.Close()
	return client.Probe(port)
}

func (r *Runtime) Snapshot(name, out string) (*SnapshotResult, error) {
	m, _, err := r.attach(name)
	if err != nil {
		return nil, err
	}
	if out == "" {
		out = filepath.Join(r.cfg.VMDir(name), "snapshot")
	}
	v := &fc.VM{Name: m.Name, Dir: r.cfg.VMDir(name), API: m.API, Vsock: m.Vsock, PID: m.PID}
	ms, err := v.Snapshot(out)
	if err != nil {
		return nil, err
	}
	v.Kill()
	return &SnapshotResult{Name: name, Snapshot: out, SnapshotMs: ms}, nil
}

func (r *Runtime) Fork(name, snap string) (*ForkResult, error) {
	if _, err := os.Stat(r.cfg.VMDir(name)); err == nil {
		return nil, fmt.Errorf("sandbox %q already exists", name)
	}
	ms, err := r.forkFromSnapshot(name, snap)
	if err != nil {
		return nil, err
	}
	m, _ := r.cfg.LoadMeta(name)
	return &ForkResult{Name: name, ReadyMs: ms, PID: m.PID}, nil
}

func (r *Runtime) Push(name, localDir, dest, chown string) error {
	_, client, err := r.attach(name)
	if err != nil {
		return err
	}
	defer client.Close()
	if dest == "" {
		dest = "/workspace"
	}
	return client.Put(dest, localDir, chown)
}

func (r *Runtime) Pull(name, remote, localDir string) error {
	_, client, err := r.attach(name)
	if err != nil {
		return err
	}
	defer client.Close()
	if localDir == "" {
		localDir = "."
	}
	return client.Get("/workspace", []string{remote}, localDir)
}

func (r *Runtime) Ls() ([]SandboxInfo, error) {
	entries, err := os.ReadDir(r.cfg.Home)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var out []SandboxInfo
	for _, e := range entries {
		if e.Name() == "images" {
			continue
		}
		m, err := r.cfg.LoadMeta(e.Name())
		if err != nil {
			continue
		}
		status := "stopped"
		if host.ProcessAlive(m.PID) {
			status = "running"
		}
		out = append(out, SandboxInfo{
			Name: m.Name, Status: status, PID: m.PID, MemMiB: m.MemMiB, VCPUs: m.VCPUs,
			ReadyMs: m.ReadyMs, Image: m.Image, CreatedAt: m.CreatedAt,
			Ingress: host.IngressOrEmpty(m.Ingress),
		})
	}
	return out, nil
}

func (r *Runtime) Ports(name string) ([]host.ResolvedIngress, error) {
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return nil, err
	}
	return host.IngressOrEmpty(m.Ingress), nil
}

func (r *Runtime) Policy(name string) (host.NetworkConfig, error) {
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return host.NetworkConfig{}, err
	}
	return m.Network, nil
}

// Remove stops the network process and VM, then deletes the sandbox state.
// It is idempotent and keeps state when cleanup fails so it can be retried.
func (r *Runtime) Remove(name string) error {
	netErr := r.stopNetd(name)
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		if !os.IsNotExist(err) {
			return errors.Join(netErr, err)
		}
		if netErr != nil {
			return netErr
		}
		return os.RemoveAll(r.cfg.VMDir(name))
	}
	if err := errors.Join(netErr, host.Kill(m.PID)); err != nil {
		return err
	}
	return os.RemoveAll(r.cfg.VMDir(name))
}

// ServeNetd runs the per-sandbox network process for an existing sandbox.
func (r *Runtime) ServeNetd(name string) error {
	m, err := r.cfg.LoadMeta(name)
	if err != nil {
		return err
	}
	return network.Serve(name, r.cfg.VMDir(name), m.Vsock, m.Network)
}

// ---------------------------------------------------------------- bench

func (r *Runtime) Stat() (*Stat, error) {
	entries, err := os.ReadDir(r.cfg.Home)
	if err != nil {
		return nil, err
	}
	out := &Stat{VMs: []VMStat{}}
	for _, e := range entries {
		if e.Name() == "images" {
			continue
		}
		m, err := r.cfg.LoadMeta(e.Name())
		if err != nil || !host.ProcessAlive(m.PID) {
			continue
		}
		rss, pss := procRSS(m.PID)
		out.TotalRSSKB += rss
		out.TotalPSSKB += pss
		out.Running++
		out.VMs = append(out.VMs, VMStat{Name: m.Name, RSSKB: rss, PSSKB: pss})
	}
	return out, nil
}

func (r *Runtime) BenchExec(name string, n int) (*BenchResult, error) {
	_, client, err := r.attach(name)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	if _, _, _, err := client.Exec([]string{"true"}, "", nil, "", 5*time.Second); err != nil {
		return nil, err
	}
	noop := make([]time.Duration, n)
	write := make([]time.Duration, n)
	for i := 0; i < n; i++ {
		t0 := time.Now()
		if _, _, code, err := client.Exec([]string{"true"}, "", nil, "", 5*time.Second); err != nil || code != 0 {
			return nil, fmt.Errorf("noop exec failed: %v", err)
		}
		noop[i] = time.Since(t0)

		t0 = time.Now()
		out, _, code, err := client.Exec([]string{"sh", "-c", fmt.Sprintf("echo %d > /workspace/f%d && cat /workspace/f%d", i, i%8, i%8)}, "/workspace", nil, "", 5*time.Second)
		if err != nil || code != 0 || out != strconv.Itoa(i)+"\n" {
			return nil, fmt.Errorf("write exec failed: %v code=%d out=%q", err, code, out)
		}
		write[i] = time.Since(t0)
	}
	return &BenchResult{N: n, Noop: latency(noop), Write: latency(write)}, nil
}

func latency(d []time.Duration) Latency {
	if len(d) == 0 {
		return Latency{}
	}
	sort.Slice(d, func(i, j int) bool { return d[i] < d[j] })
	at := func(q float64) int64 { return d[int(q*float64(len(d)-1))].Microseconds() }
	return Latency{Min: d[0].Microseconds(), P50: at(0.50), P95: at(0.95), Max: d[len(d)-1].Microseconds()}
}

func AgentHash(cfg host.Config) (string, error) {
	f, err := os.Open(filepath.Join(cfg.Assets, "guest-agent"))
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	// Version the imported-image layout (seeded paths, environment and hosts).
	h.Write([]byte("biodome-image-v3\x00"))
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	// Guest initialization is part of the image contract too. A home/workspace
	// mount fix must not silently reuse an older baked snapshot.
	init, err := os.ReadFile(filepath.Join(host.RepoRoot(), "guest", "sbx-init.sh"))
	if err != nil {
		return "", err
	}
	h.Write([]byte("\x00sbx-init\x00"))
	h.Write(init)
	return hex.EncodeToString(h.Sum(nil)), nil
}
