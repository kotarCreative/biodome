package main

import "testing"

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
