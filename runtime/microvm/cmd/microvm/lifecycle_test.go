package main

import (
	"bufio"
	"fmt"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"syscall"
	"testing"
	"time"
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
	fmt.Println(ln.Addr().String())
	<-ch
	ln.Close()
	os.Exit(0)
}

func withTestConfig(t *testing.T) {
	t.Helper()
	old := cfg
	cfg.home = t.TempDir()
	t.Cleanup(func() { cfg = old })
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
	withTestConfig(t)
	vmProcess, _ := listenerProcess(t)
	netProcess, addr := listenerProcess(t)
	if err := os.MkdirAll(vmDir("run"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := saveMeta(&vmMeta{Name: "run", PID: vmProcess.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := writeJSON(filepath.Join(vmDir("run"), "netd.json"), netdInfo{PID: netProcess.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := cmdRm("run"); err != nil {
		t.Fatal(err)
	}
	if processAlive(vmProcess.Process.Pid) || processAlive(netProcess.Process.Pid) {
		t.Fatal("sandbox process survived removal")
	}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		t.Fatalf("network listener survived removal: %v", err)
	}
	ln.Close()
	if _, err := os.Stat(vmDir("run")); !os.IsNotExist(err) {
		t.Fatal("sandbox state was not removed")
	}
	if err := cmdRm("run"); err != nil {
		t.Fatalf("removal should be idempotent: %v", err)
	}
}

func TestRmPreservesFailedCleanupState(t *testing.T) {
	withTestConfig(t)
	if err := os.MkdirAll(vmDir("run"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := saveMeta(&vmMeta{Name: "run", PID: 0}); err != nil {
		t.Fatal(err)
	}
	if err := cmdRm("run"); err == nil {
		t.Fatal("invalid process identity should fail cleanup")
	}
	if _, err := os.Stat(filepath.Join(vmDir("run"), "vm.json")); err != nil {
		t.Fatalf("failed cleanup state must remain: %v", err)
	}
}

func TestCreateFailureRemovesPartialDirectory(t *testing.T) {
	withTestConfig(t)
	cfg.fc = filepath.Join(cfg.home, "missing-firecracker")
	if err := cmdCreate("broken", 256, 1, "", ""); err == nil {
		t.Fatal("expected startup failure")
	}
	if _, err := os.Stat(vmDir("broken")); !os.IsNotExist(err) {
		t.Fatal("partial sandbox directory survived failed create")
	}
}

func TestInvalidProcessIDsAreNeverSignalled(t *testing.T) {
	for _, pid := range []int{-1, 0, 1} {
		if err := signalProcess(pid, syscall.SIGTERM); err == nil {
			t.Fatalf("accepted dangerous pid %d", pid)
		}
		if processAlive(pid) {
			t.Fatalf("accepted dangerous pid %d as running", pid)
		}
	}
}

func TestStopNetdWithoutVMMetadata(t *testing.T) {
	withTestConfig(t)
	child, _ := listenerProcess(t)
	if err := os.MkdirAll(vmDir("partial"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := writeJSON(filepath.Join(vmDir("partial"), "netd-process.json"), netdInfo{PID: child.Process.Pid}); err != nil {
		t.Fatal(err)
	}
	if err := cmdRm("partial"); err != nil {
		t.Fatal(err)
	}
	if !waitStopped(child.Process.Pid, time.Second) {
		t.Fatal("network process survived incomplete VM state")
	}
}
