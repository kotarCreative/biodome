package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestWritableStatePreservesImageDependenciesAndHomes(t *testing.T) {
	root := t.TempDir()
	for _, name := range []string{"workspace/node_modules/fixture", "home/biodome", "root"} {
		if err := os.MkdirAll(filepath.Join(root, name), 0o750); err != nil {
			t.Fatal(err)
		}
	}
	dependency := "workspace/node_modules/fixture/index.js"
	if err := os.WriteFile(filepath.Join(root, dependency), []byte("dependency"), 0o640); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("fixture/index.js", filepath.Join(root, "workspace/node_modules/link")); err != nil {
		t.Fatal(err)
	}
	if err := prepareWritableState(root); err != nil {
		t.Fatal(err)
	}
	seed := filepath.Join(root, "etc/sbx/seed")
	data, err := os.ReadFile(filepath.Join(seed, dependency))
	if err != nil || string(data) != "dependency" {
		t.Fatalf("dependency lost: %q, %v", data, err)
	}
	info, err := os.Stat(filepath.Join(seed, "home/biodome"))
	if err != nil || info.Mode().Perm() != 0o750 {
		t.Fatalf("home permissions changed: %v", err)
	}
	link, err := os.Readlink(filepath.Join(seed, "workspace/node_modules/link"))
	if err != nil || link != "fixture/index.js" {
		t.Fatalf("dependency symlink lost: %s %v", link, err)
	}
	for _, name := range []string{"workspace", "home", "root"} {
		entries, err := os.ReadDir(filepath.Join(root, name))
		if err != nil || len(entries) != 0 {
			t.Fatalf("mountpoint %s must be empty: %v", name, err)
		}
	}
}

func TestEnvironmentReferencesKeepValuesOutOfArguments(t *testing.T) {
	t.Setenv("SECRET_SOURCE", "line1\nline2=$literal")
	env, err := envPairs([]string{"--env", "HOME=/home/guest", "--env-from-host", "TOKEN=SECRET_SOURCE", "--", "echo", "--env", "TOKEN=not-a-runtime-option"})
	if err != nil {
		t.Fatal(err)
	}
	if env["TOKEN"] != "line1\nline2=$literal" || env["HOME"] != "/home/guest" {
		t.Fatalf("incorrect environment: %v", env)
	}
	if _, err := envPairs([]string{"--env-from-host", "TOKEN=MISSING_TEST_ENV_REFERENCE"}); err == nil {
		t.Fatal("missing reference accepted")
	}
}
