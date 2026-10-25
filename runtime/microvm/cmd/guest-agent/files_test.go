package main

import (
	"archive/tar"
	"bytes"
	"encoding/base64"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestPutOwnsDestinationAndFiles(t *testing.T) {
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	if err := tw.WriteHeader(&tar.Header{Name: "input.txt", Mode: 0o644, Size: 2}); err != nil {
		t.Fatal(err)
	}
	if _, err := tw.Write([]byte("ok")); err != nil {
		t.Fatal(err)
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(t.TempDir(), "workspace")
	resp := runPut(request{
		Dest: dest, Tar: base64.StdEncoding.EncodeToString(buf.Bytes()),
		Chown: fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
	})
	if resp.Err != "" || resp.Exit != 0 {
		t.Fatalf("put failed: %+v", resp)
	}
	for _, path := range []string{dest, filepath.Join(dest, "input.txt")} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		stat := info.Sys().(*syscall.Stat_t)
		if stat.Uid != uint32(os.Getuid()) || stat.Gid != uint32(os.Getgid()) {
			t.Fatalf("incorrect ownership for %s", path)
		}
	}
}

func TestExecTimeoutStopsShellDescendants(t *testing.T) {
	start := time.Now()
	resp := runExec(request{Cmd: []string{"sh", "-c", "sleep 10 & wait"}, TimeoutMS: 50})
	if resp.Exit != 124 || resp.Err != "timeout" {
		t.Fatalf("expected timeout, got %+v", resp)
	}
	if time.Since(start) > 2*time.Second {
		t.Fatal("shell descendants kept the exec pipes open after timeout")
	}
}
