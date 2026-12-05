package sandbox

import (
	"bufio"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
)

// A real child listener exercises release of the port, not just removal of a
// PID file. It does not need Firecracker or KVM.
func TestCleanupHelper(t *testing.T) {
	if os.Getenv("MICROVM_CLEANUP_HELPER") != "1" {
		return
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		os.Exit(2)
	}
	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM)
	_, _ = os.Stdout.WriteString(ln.Addr().String() + "\n")
	<-ch
	ln.Close()
	os.Exit(0)
}

func withTestConfig(t *testing.T) (*Runtime, host.Config) {
	t.Helper()
	cfg := host.Config{Home: t.TempDir()}
	return New(cfg), cfg
}

func listenerProcess(t *testing.T) (*exec.Cmd, string) {
	t.Helper()
	cmd := exec.Command(os.Args[0], "-test.run=^TestCleanupHelper$")
	cmd.Env = append(os.Environ(), "MICROVM_CLEANUP_HELPER=1")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cmd.Process.Kill(); cmd.Wait() })
	line, err := bufio.NewReader(stdout).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	return cmd, line[:len(line)-1]
}

func TestRmStopsVMAndNetworkAndReleasesPort(t *testing.T) {
	rt, cfg := withTestConfig(t)
	vmProcess, _ := listenerProcess(t)
	netProcess, addr := listenerProcess(t)
	if err := os.MkdirAll(cfg.VMDir("run"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := cfg.SaveMeta(&host.Meta{Name: "run", PID: vmProcess.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := host.WriteJSON(filepath.Join(cfg.VMDir("run"), "netd-process.json"), host.NetdInfo{PID: netProcess.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := rt.Remove("run"); err != nil {
		t.Fatal(err)
	}
	if host.ProcessAlive(vmProcess.Process.Pid) || host.ProcessAlive(netProcess.Process.Pid) {
		t.Fatal("sandbox process survived removal")
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		t.Fatalf("network listener survived removal: %v", err)
	}
	ln.Close()
	if _, err := os.Stat(cfg.VMDir("run")); !os.IsNotExist(err) {
		t.Fatal("sandbox state was not removed")
	}
	if err := rt.Remove("run"); err != nil {
		t.Fatalf("removal should be idempotent: %v", err)
	}
}

func TestRmPreservesFailedCleanupState(t *testing.T) {
	rt, cfg := withTestConfig(t)
	if err := os.MkdirAll(cfg.VMDir("run"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := cfg.SaveMeta(&host.Meta{Name: "run", PID: 0}); err != nil {
		t.Fatal(err)
	}
	if err := rt.Remove("run"); err == nil {
		t.Fatal("invalid process identity should fail cleanup")
	}
	if _, err := os.Stat(filepath.Join(cfg.VMDir("run"), "vm.json")); err != nil {
		t.Fatalf("failed cleanup state must remain: %v", err)
	}
}

func TestCreateFailureRemovesPartialDirectory(t *testing.T) {
	rt, cfg := withTestConfig(t)
	cfg.Firecracker = filepath.Join(cfg.Home, "missing-firecracker")
	rt = New(cfg)
	if _, err := rt.Create("broken", 256, 1, "", ""); err == nil {
		t.Fatal("expected startup failure")
	}
	if _, err := os.Stat(cfg.VMDir("broken")); !os.IsNotExist(err) {
		t.Fatal("partial sandbox directory survived failed create")
	}
}

func TestInvalidProcessIDsAreNeverSignalled(t *testing.T) {
	for _, pid := range []int{-1, 0, 1} {
		if err := host.Signal(pid, syscall.SIGTERM); err == nil {
			t.Fatalf("accepted dangerous pid %d", pid)
		}
		if host.ProcessAlive(pid) {
			t.Fatalf("accepted dangerous pid %d as running", pid)
		}
	}
}

func TestStopNetdWithoutVMMetadata(t *testing.T) {
	rt, cfg := withTestConfig(t)
	child, _ := listenerProcess(t)
	if err := os.MkdirAll(cfg.VMDir("partial"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := host.WriteJSON(filepath.Join(cfg.VMDir("partial"), "netd-process.json"), host.NetdInfo{PID: child.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := rt.Remove("partial"); err != nil {
		t.Fatal(err)
	}
	if !host.WaitStopped(child.Process.Pid, time.Second) {
		t.Fatal("network process survived incomplete VM state")
	}
}
