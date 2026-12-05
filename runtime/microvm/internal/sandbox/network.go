package sandbox

import (
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"syscall"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/guest"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
)

func (r *Runtime) applyNetworkConfig(name, netPath string) ([]host.ResolvedIngress, error) {
	cfg, err := host.LoadNetworkFile(netPath)
	if err != nil {
		return nil, err
	}
	if cfg.Empty() {
		return nil, nil
	}
	return r.applyNetwork(name, cfg)
}

// applyNetwork starts netd, configures the guest shims, and records the
// resolved ingress ports on the sandbox.
func (r *Runtime) applyNetwork(name string, cfg host.NetworkConfig) ([]host.ResolvedIngress, error) {
	meta, err := r.cfg.LoadMeta(name)
	if err != nil {
		return nil, err
	}
	meta.Network = cfg
	if err := r.cfg.SaveMeta(meta); err != nil {
		return nil, err
	}
	dir := r.cfg.VMDir(name)

	// Start netd first: the guest connects out to its unix sockets as soon as
	// the shims are configured.
	self, err := os.Executable()
	if err != nil {
		return nil, err
	}
	logFile, err := os.Create(filepath.Join(dir, "netd.log"))
	if err != nil {
		return nil, err
	}
	defer logFile.Close()
	cmd := exec.Command(self, "netd", "--sandbox", name)
	cmd.Stdout, cmd.Stderr = logFile, logFile
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	infoPath := filepath.Join(dir, "netd.json")
	_ = os.Remove(infoPath)
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start netd: %w", err)
	}
	go cmd.Wait()
	// Separate ownership from readiness, which netd publishes itself. If the
	// short-lived CLI is interrupted while waiting, rm still knows what to stop.
	if err := host.WriteJSON(filepath.Join(dir, "netd-process.json"), host.NetdInfo{PID: cmd.Process.Pid}); err != nil {
		_ = host.Kill(cmd.Process.Pid)
		return nil, err
	}
	// Own the child immediately, even if it fails before publishing readiness.
	ready := false
	defer func() {
		if !ready {
			_ = host.Kill(cmd.Process.Pid)
		}
	}()

	deadline := time.Now().Add(5 * time.Second)
	var info host.NetdInfo
	for time.Now().Before(deadline) {
		b, err := os.ReadFile(infoPath)
		if err == nil {
			if err := json.Unmarshal(b, &info); err == nil {
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if info.PID == 0 {
		return nil, fmt.Errorf("netd did not become ready")
	}

	ports := make([]int, 0, len(cfg.Ingress))
	for _, rule := range cfg.Ingress {
		ports = append(ports, rule.Port)
	}
	client := guest.New(meta.Vsock)
	err = client.Configure(len(cfg.Egress) > 0, ports)
	client.Close()
	if err != nil {
		return nil, fmt.Errorf("configure guest network: %w", err)
	}

	// Optionally wait for the guest service to accept through the forward.
	for _, rule := range cfg.Ingress {
		if !rule.Wait {
			continue
		}
		var hostPort int
		for _, r := range info.Ingress {
			if r.GuestPort == rule.Port {
				hostPort = r.HostPort
			}
		}
		if hostPort == 0 {
			continue
		}
		waitDeadline := time.Now().Add(30 * time.Second)
		for time.Now().Before(waitDeadline) {
			c, err := net.DialTimeout("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(hostPort)), 500*time.Millisecond)
			if err == nil {
				c.Close()
				break
			}
			time.Sleep(50 * time.Millisecond)
		}
	}

	meta, _ = r.cfg.LoadMeta(name)
	meta.Ingress = info.Ingress
	_ = r.cfg.SaveMeta(meta)
	ready = true
	return info.Ingress, nil
}

func (r *Runtime) stopNetd(name string) error {
	dir := r.cfg.VMDir(name)
	ownerPath := filepath.Join(dir, "netd-process.json")
	b, err := os.ReadFile(ownerPath)
	if os.IsNotExist(err) {
		b, err = os.ReadFile(filepath.Join(dir, "netd.json"))
	}
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	var info host.NetdInfo
	if err := json.Unmarshal(b, &info); err != nil {
		return fmt.Errorf("read netd state: %w", err)
	}
	if err := host.Signal(info.PID, syscall.SIGTERM); err != nil {
		return fmt.Errorf("stop netd: %w", err)
	}
	if !host.WaitStopped(info.PID, time.Second) {
		if err := host.Kill(info.PID); err != nil {
			return fmt.Errorf("kill netd: %w", err)
		}
	}
	if err := os.Remove(filepath.Join(dir, "netd.json")); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := os.Remove(ownerPath); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}
