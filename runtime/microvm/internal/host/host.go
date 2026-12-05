// Package host owns host-side configuration, persisted sandbox state, and
// process helpers. It has no dependency on the other runtime packages.
package host

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Config is the host-side runtime configuration. It is built once by the CLI
// and passed explicitly so tests can point at temporary directories.
type Config struct {
	Home        string
	Assets      string
	Firecracker string
}

// FromEnv reads the runtime configuration from the environment.
func FromEnv() Config {
	home := os.Getenv("HOME")
	if home == "" {
		home = "/tmp"
	}
	root := RepoRoot()
	return Config{
		Home:        EnvOr("MICROVM_HOME", filepath.Join(home, ".local", "state", "microvm")),
		Assets:      EnvOr("MICROVM_ASSETS", filepath.Join(root, "assets")),
		Firecracker: EnvOr("MICROVM_FIRECRACKER", filepath.Join(root, "bin", "firecracker")),
	}
}

// RepoRoot is the runtime checkout that contains assets/ and bin/.
func RepoRoot() string {
	if exe, err := os.Executable(); err == nil {
		return filepath.Dir(filepath.Dir(exe))
	}
	wd, _ := os.Getwd()
	return wd
}

func EnvOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

// VMDir is the state directory for one sandbox.
func (c Config) VMDir(name string) string { return filepath.Join(c.Home, name) }

func (c Config) ImagesDir() string { return filepath.Join(c.Home, "images") }

func (c Config) ImageDir(name string) string { return filepath.Join(c.ImagesDir(), name) }

// ---------------------------------------------------------------- sandbox state

// NetworkConfig is the per-sandbox network policy persisted in vm.json.
type NetworkConfig struct {
	Egress  []string      `json:"egress,omitempty"`
	Ingress []IngressRule `json:"ingress,omitempty"`
}

// IngressRule requests a host TCP forward to a guest port.
type IngressRule struct {
	Port     int    `json:"port"`
	HostPort int    `json:"host_port,omitempty"`
	Bind     string `json:"bind,omitempty"`
	Wait     bool   `json:"wait,omitempty"`
}

// ResolvedIngress is an ingress rule after the host listener is bound.
type ResolvedIngress struct {
	GuestPort int    `json:"guest_port"`
	HostPort  int    `json:"host_port"`
	Bind      string `json:"bind"`
}

func (n NetworkConfig) Empty() bool { return len(n.Egress) == 0 && len(n.Ingress) == 0 }

// LoadNetworkFile parses a network policy file. An empty path means no policy.
func LoadNetworkFile(path string) (NetworkConfig, error) {
	var cfg NetworkConfig
	if path == "" {
		return cfg, nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return cfg, err
	}
	if err := json.Unmarshal(b, &cfg); err != nil {
		return cfg, fmt.Errorf("parse network policy: %w", err)
	}
	for i, rule := range cfg.Ingress {
		if rule.Port <= 0 || rule.Port > 65535 {
			return cfg, fmt.Errorf("ingress[%d]: invalid guest port %d", i, rule.Port)
		}
	}
	return cfg, nil
}

// NetdInfo is the readiness/ownership record of the per-sandbox network process.
type NetdInfo struct {
	PID     int               `json:"pid"`
	Ingress []ResolvedIngress `json:"ingress"`
}

// Meta is the persisted state of one sandbox.
type Meta struct {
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

func (c Config) LoadMeta(name string) (*Meta, error) {
	b, err := os.ReadFile(filepath.Join(c.VMDir(name), "vm.json"))
	if err != nil {
		return nil, err
	}
	var m Meta
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func (c Config) SaveMeta(m *Meta) error {
	b, _ := json.MarshalIndent(m, "", "  ")
	return os.WriteFile(filepath.Join(c.VMDir(m.Name), "vm.json"), b, 0o644)
}

// ---------------------------------------------------------------- image state

// Image is a Docker image imported into a bootable rootfs and warm snapshot.
type Image struct {
	Name       string   `json:"name"`
	Docker     string   `json:"docker_ref"`
	Digest     string   `json:"digest"`
	MemMiB     int      `json:"mem_mib"`
	VCPUs      int      `json:"vcpus"`
	Entrypoint []string `json:"entrypoint,omitempty"`
	User       string   `json:"user"`
	Rootfs     string   `json:"rootfs"`
	Snapshot   string   `json:"snapshot"`
	CreatedAt  string   `json:"created_at"`
}

func (c Config) LoadImage(name string) (*Image, error) {
	b, err := os.ReadFile(filepath.Join(c.ImageDir(name), "image.json"))
	if err != nil {
		return nil, err
	}
	var m Image
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	return &m, nil
}

func (c Config) SaveImage(m *Image) error {
	return WriteJSON(filepath.Join(c.ImageDir(m.Name), "image.json"), m)
}

// ---------------------------------------------------------------- helpers

func WriteJSON(path string, v any) error {
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, b, 0o644)
}

func NowRFC3339() string { return time.Now().Format(time.RFC3339) }

// IngressOrEmpty normalizes a nil slice for JSON output.
func IngressOrEmpty(in []ResolvedIngress) []ResolvedIngress {
	if in == nil {
		return []ResolvedIngress{}
	}
	return in
}

// ---------------------------------------------------------------- processes

func ProcessAlive(pid int) bool {
	if pid <= 1 || syscall.Kill(pid, 0) != nil {
		return false
	}
	// A child may be dead but not yet reaped by its parent.
	if stat, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat")); err == nil {
		if end := strings.LastIndexByte(string(stat), ')'); end >= 0 && len(stat) > end+2 && stat[end+2] == 'Z' {
			return false
		}
	}
	return true
}

func Signal(pid int, sig syscall.Signal) error {
	if pid <= 1 {
		return fmt.Errorf("refusing to signal invalid pid %d", pid)
	}
	err := syscall.Kill(pid, sig)
	if errors.Is(err, syscall.ESRCH) {
		return nil
	}
	return err
}

func WaitStopped(pid int, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for ProcessAlive(pid) {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(5 * time.Millisecond)
	}
	return true
}

func Kill(pid int) error {
	if err := Signal(pid, syscall.SIGKILL); err != nil {
		return err
	}
	if !WaitStopped(pid, time.Second) {
		return fmt.Errorf("process %d did not stop", pid)
	}
	return nil
}
