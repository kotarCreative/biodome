package main

import (
	"encoding/base64"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"testing"
)

func TestImageEnvironment(t *testing.T) {
	t.Setenv("IMAGE_FIXTURE", "old")
	path := filepath.Join(t.TempDir(), "environment.json")
	data, _ := json.Marshal([]string{"IMAGE_FIXTURE=value=with\nnewline"})
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := loadImageEnvironment(path); err != nil {
		t.Fatal(err)
	}
	if os.Getenv("IMAGE_FIXTURE") != "value=with\nnewline" {
		t.Fatal("image environment not loaded verbatim")
	}
	if err := loadImageEnvironment(path + "-missing"); err != nil {
		t.Fatal(err)
	}
}

func TestRequestEnvironmentOverridesUserHome(t *testing.T) {
	result := runExec(request{
		Cmd:  []string{"sh", "-c", `printf '%s' "$HOME:$FIXTURE_VALUE"`},
		User: strconv.Itoa(os.Getuid()),
		Env:  map[string]string{"HOME": "/guest/home", "FIXTURE_VALUE": "literal=$value\nsecond line"},
	})
	out, err := base64.StdEncoding.DecodeString(result.Stdout)
	if err != nil || result.Exit != 0 || string(out) != "/guest/home:literal=$value\nsecond line" {
		t.Fatalf("request environment was not preserved: %+v %q %v", result, out, err)
	}
}

func TestGuestTCPReadiness(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	_, rawPort, _ := net.SplitHostPort(listener.Addr().String())
	port, _ := strconv.Atoi(rawPort)
	if result := handle(request{Op: "probe", Port: port}); result.Exit != 0 {
		t.Fatalf("live listener rejected: %+v", result)
	}
	listener.Close()
	if result := handle(request{Op: "probe", Port: port}); result.Exit == 0 {
		t.Fatal("absent service reported ready")
	}
	if result := handle(request{Op: "probe", Port: -1}); result.Exit == 0 {
		t.Fatal("invalid port accepted")
	}
}
