import { describe, expect, it } from "vitest";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import {
  initializeCliEnvironment,
  invocationCommand,
  isReadOnlyInvocation,
  loadBiodomeEnv,
} from "../../../../cli/src/cli/load-env.js";

describe("loadBiodomeEnv", () => {
  it("loads .biodome/.env into process.env without overwriting existing values", () => {
    const rootDir = mkdtempSync(join(tmpdir(), "load-env-"));
    try {
      mkdirSync(join(rootDir, ".biodome"), { recursive: true });
      writeFileSync(join(rootDir, ".biodome", ".env"), "FROM_FILE=value\nALSO_SET=from-file\n");
      process.env.ALSO_SET = "from-process";
      loadBiodomeEnv(rootDir);
      expect(process.env.FROM_FILE).toBe("value");
      expect(process.env.ALSO_SET).toBe("from-process");
      delete process.env.FROM_FILE;
      delete process.env.ALSO_SET;
    } finally {
      rmSync(rootDir, { recursive: true, force: true });
    }
  });

  it("does nothing when .biodome/.env is absent", () => {
    const rootDir = mkdtempSync(join(tmpdir(), "load-env-missing-"));
    try {
      loadBiodomeEnv(rootDir);
      expect(process.env.BIODOME_LOAD_ENV_TEST).toBeUndefined();
    } finally {
      rmSync(rootDir, { recursive: true, force: true });
    }
  });
});

describe("initializeCliEnvironment", () => {
  it("adds .env to .gitignore before loading the biodome environment", () => {
    const rootDir = mkdtempSync(join(tmpdir(), "initialize-cli-env-"));
    try {
      mkdirSync(join(rootDir, ".biodome"), { recursive: true });
      writeFileSync(join(rootDir, ".biodome", ".env"), "BIODOME_INITIALIZED=value\n");

      initializeCliEnvironment(rootDir);

      expect(readFileSync(join(rootDir, ".gitignore"), "utf8")).toBe(".env\n");
      expect(process.env.BIODOME_INITIALIZED).toBe("value");
    } finally {
      delete process.env.BIODOME_INITIALIZED;
      rmSync(rootDir, { recursive: true, force: true });
    }
  });

  it("skips .gitignore updates for read-only invocations while still loading .biodome/.env", () => {
    const rootDir = mkdtempSync(join(tmpdir(), "initialize-cli-env-readonly-"));
    try {
      mkdirSync(join(rootDir, ".biodome"), { recursive: true });
      writeFileSync(join(rootDir, ".biodome", ".env"), "BIODOME_READONLY_LOADED=value\n");

      initializeCliEnvironment(rootDir, { updateGitignore: false });

      expect(existsSync(join(rootDir, ".gitignore"))).toBe(false);
      expect(process.env.BIODOME_READONLY_LOADED).toBe("value");
    } finally {
      delete process.env.BIODOME_READONLY_LOADED;
      rmSync(rootDir, { recursive: true, force: true });
    }
  });

  it("recognizes doctor invocations with global flags", () => {
    expect(invocationCommand(["--no-events", "gc", "--dry-run"])).toBe("gc");
    expect(isReadOnlyInvocation(["gc"])).toBe(true);
    expect(isReadOnlyInvocation(["doctor"])).toBe(true);
    expect(isReadOnlyInvocation(["doctor", "staging", "--json"])).toBe(true);
    expect(isReadOnlyInvocation(["doctor", "--fix"])).toBe(true);
    expect(isReadOnlyInvocation(["doctor", "local", "--fix", "--json"])).toBe(true);
    expect(isReadOnlyInvocation(["--no-events", "doctor"])).toBe(true);
    expect(isReadOnlyInvocation(["--profile", "qa", "doctor", "local"])).toBe(true);
    expect(isReadOnlyInvocation(["build", "local"])).toBe(false);
    expect(isReadOnlyInvocation(["exec", "local", "doctor"])).toBe(false);
  });
});
