import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { fileURLToPath, pathToFileURL } from "node:url";
import { Effect } from "effect";
import { createPlan } from "../../core/plan.js";
import { RuntimeError } from "../../core/errors.js";
import { capabilitiesOf } from "../../core/capabilities.js";
import type { ExecutionPlan } from "../../orchestration/execution-plan.js";
import { validateCompatibility } from "../../orchestration/compatibility.js";
import { defaultWorkspaceStrategy, providerProfile } from "../../orchestration/compiler.js";
import {
  buildMicrovmCreateArgs,
  buildMicrovmExecArgs,
  buildMicrovmPushArgs,
  microvmImageName,
  mergeMicrovmNetwork,
  microvmDriver,
  microvmBin,
  microvmEnvironment,
  microvmEnvironmentArgs,
  microvmHostEnvironment,
  resolveMicrovmBin,
  waitForMicrovmReady,
} from "../../runtime/microvm.js";

function plan(overrides: Partial<ExecutionPlan["task"]> = {}): ExecutionPlan {
  return {
    version: 2,
    project: "demo",
    target: { name: "local", provider: "microvm", options: {} },
    task: {
      name: "review",
      command: ["npm", "test"],
      intent: "Review this repository",
      input: {},
      timeout: "30m",
      cleanup: "always",
      requiredServices: [],
      requiredProcesses: [],
      capabilities: [{ capability: "exec.inplace", level: "required", reason: "action" }],
      network: { egress: [], ingress: [] },
      secrets: [],
      workspace: { strategy: "upload" },
      artifacts: [],
      validationCommands: [],
      ...overrides,
    },
    services: [],
    processes: [],
  };
}

describe("microVM runtime driver", () => {
  it("forwards literal/profile values and only declared host references at runtime", () => {
    const p = createPlan("environment");
    p.runtime.environment = { VITE_CONVEX_URL: "http://127.0.0.1:3210", SHARED: "baseline" };
    p.runtime.envVars = [
      { key: "SHARED", scope: "runtime", value: "profile" },
      { key: "TOKEN", scope: "runtime", from: { env: "HOST_TOKEN" }, required: true },
      { key: "FALLBACK", scope: "both", from: { env: "EMPTY" }, default: "default" },
      { key: "OPTIONAL", scope: "runtime", from: { env: "MISSING" } },
      { key: "BUILD_ONLY", scope: "build", value: "excluded" },
    ];
    const values = microvmEnvironment(p, {
      HOST_TOKEN: "sensitive\nvalue=$literal",
      EMPTY: "",
      UNDECLARED: "excluded",
    });
    expect(values).toEqual({
      VITE_CONVEX_URL: "http://127.0.0.1:3210",
      SHARED: "profile",
      TOKEN: "sensitive\nvalue=$literal",
      FALLBACK: "default",
      OPTIONAL: "",
    });
    const args = buildMicrovmExecArgs("demo", ["true"], "biodome", undefined, values);
    expect(args).toEqual([
      "exec",
      "demo",
      "--user",
      "biodome",
      "--cwd",
      "/workspace",
      "--env",
      "HOME=/home/biodome",
      "--env-from-host",
      "FALLBACK=BIODOME_MICROVM_ENV_FALLBACK",
      "--env",
      "OPTIONAL=",
      "--env-from-host",
      "SHARED=BIODOME_MICROVM_ENV_SHARED",
      "--env-from-host",
      "TOKEN=BIODOME_MICROVM_ENV_TOKEN",
      "--env-from-host",
      "VITE_CONVEX_URL=BIODOME_MICROVM_ENV_VITE_CONVEX_URL",
      "--",
      "true",
    ]);
    expect(args.join(" ")).not.toContain("sensitive");
    expect(args.join(" ")).not.toContain("profile");
    expect(microvmEnvironmentArgs({ HOME: "/guest/home", PATH: "/guest/bin" })).toEqual([
      "--env-from-host",
      "HOME=BIODOME_MICROVM_ENV_HOME",
      "--env-from-host",
      "PATH=BIODOME_MICROVM_ENV_PATH",
    ]);
    expect(microvmHostEnvironment(values)).toEqual({
      BIODOME_MICROVM_ENV_VITE_CONVEX_URL: "http://127.0.0.1:3210",
      BIODOME_MICROVM_ENV_SHARED: "profile",
      BIODOME_MICROVM_ENV_TOKEN: "sensitive\nvalue=$literal",
      BIODOME_MICROVM_ENV_FALLBACK: "default",
      BIODOME_MICROVM_ENV_OPTIONAL: "",
    });
    expect(microvmEnvironmentArgs({ TOKEN: "value", EMPTY: "" })).toEqual([
      "--env",
      "EMPTY=",
      "--env-from-host",
      "TOKEN=BIODOME_MICROVM_ENV_TOKEN",
    ]);
    expect(microvmEnvironmentArgs({ http_proxy: "http://proxy", Mixed_2: "yes" })).toEqual([
      "--env-from-host",
      "Mixed_2=BIODOME_MICROVM_ENV_Mixed_2",
      "--env-from-host",
      "http_proxy=BIODOME_MICROVM_ENV_http_proxy",
    ]);
    const hostControls = microvmHostEnvironment({
      HOME: "/guest/home",
      PATH: "/guest/bin",
      http_proxy: "http://proxy",
    });
    expect(hostControls).toEqual({
      BIODOME_MICROVM_ENV_HOME: "/guest/home",
      BIODOME_MICROVM_ENV_PATH: "/guest/bin",
      BIODOME_MICROVM_ENV_http_proxy: "http://proxy",
    });
    expect(hostControls).not.toHaveProperty("HOME");
    expect(hostControls).not.toHaveProperty("PATH");
    expect(hostControls).not.toHaveProperty("http_proxy");
    expect(() => microvmEnvironmentArgs({ "bad-name": "value" })).toThrow(/letters, digits/);
    expect(() => microvmEnvironmentArgs({ "9BAD": "value" })).toThrow(/letters, digits/);
    expect(() => microvmEnvironmentArgs({ TOKEN: "bad\0value" })).toThrow(/NUL/);
  });

  it("fails clearly on missing required references and unsupported AWS secrets", () => {
    const p = createPlan("environment");
    p.runtime.envVars = [
      { key: "TOKEN", scope: "runtime", from: { env: "HOST_TOKEN" }, required: true },
    ];
    expect(() => microvmEnvironment(p, {})).toThrow(/HOST_TOKEN.*required/);
    p.runtime.envVars = [
      {
        key: "TOKEN",
        scope: "runtime",
        from: { secretArn: "arn:aws:ssm:us-east-1:123456789012:parameter/test" },
      },
    ];
    expect(() => microvmEnvironment(p, {})).toThrow(/cannot resolve AWS secret ARN/);
  });

  it("waits for readiness rather than accepting the first unsuccessful probe", async () => {
    let attempts = 0;
    await Effect.runPromise(
      waitForMicrovmReady(
        Effect.sync(() => ++attempts === 2),
        "fixture",
        1000,
      ),
    );
    expect(attempts).toBe(2);
  });

  it("fails closed on readiness timeout and propagates terminal startup failure", async () => {
    await expect(
      Effect.runPromise(waitForMicrovmReady(Effect.succeed(false), "TCP port 8080", 10)),
    ).rejects.toThrow(/readiness timed out.*TCP port 8080/);
    await expect(
      Effect.runPromise(
        waitForMicrovmReady(
          Effect.fail(new RuntimeError({ message: "entrypoint exited" })),
          "fixture",
        ),
      ),
    ).rejects.toThrow(/entrypoint exited/);
  });
  it("finds the trusted in-repo Blood runtime without depending on the caller's working directory", () => {
    vi.stubEnv("BIODOME_MICROVM_BIN", undefined);
    try {
      expect(microvmBin()).toBe(
        fileURLToPath(new URL("../../../../../blood/bin/microvm", import.meta.url)),
      );
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("allows an explicitly selected absolute external binary", () => {
    vi.stubEnv("BIODOME_MICROVM_BIN", "/custom/microvm");
    try {
      expect(microvmBin()).toBe("/custom/microvm");
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("rejects relative, empty, or control-character BIODOME_MICROVM_BIN values", () => {
    for (const value of ["microvm", "blood/bin/microvm", "", "/tmp/bad\0path", "/tmp/bad\npath"]) {
      expect(() => resolveMicrovmBin(import.meta.url, { BIODOME_MICROVM_BIN: value })).toThrow(
        /BIODOME_MICROVM_BIN must be an absolute path/,
      );
    }
  });

  it("explains installation requirements for an external package without PATH fallback", () => {
    const externalModule = pathToFileURL(
      "/nonexistent/node_modules/@kotarcreative/biodome-core/dist/runtime/microvm.js",
    ).href;
    expect(() => resolveMicrovmBin(externalModule, {})).toThrow(
      /blood\/bin\/microvm.*BIODOME_MICROVM_BIN.*absolute path/,
    );
  });

  it("requires the packages/core source layout and ignores an unrelated installed blood dependency", () => {
    const root = mkdtempSync(join(tmpdir(), "biodome-external-"));
    try {
      const installedModule = join(
        root,
        "node_modules",
        "@kotarcreative",
        "biodome-core",
        "dist",
        "runtime",
        "microvm.js",
      );
      mkdirSync(dirname(installedModule), { recursive: true });
      writeFileSync(installedModule, "");
      mkdirSync(join(root, "node_modules", "blood", "bin"), { recursive: true });
      writeFileSync(join(root, "node_modules", "blood", "main.blood"), "");
      writeFileSync(join(root, "node_modules", "blood", "package.blood"), "");
      writeFileSync(join(root, "node_modules", "blood", "bin", "microvm"), "");

      expect(() => resolveMicrovmBin(pathToFileURL(installedModule).href, {})).toThrow(
        /blood\/bin\/microvm.*BIODOME_MICROVM_BIN.*absolute path/,
      );
      expect(
        resolveMicrovmBin(pathToFileURL(installedModule).href, {
          BIODOME_MICROVM_BIN: "/custom/microvm",
        }),
      ).toBe("/custom/microvm");

      const sourceModule = join(root, "packages", "core", "dist", "runtime", "microvm.js");
      mkdirSync(dirname(sourceModule), { recursive: true });
      writeFileSync(sourceModule, "");
      expect(resolveMicrovmBin(pathToFileURL(sourceModule).href, {})).toBe(
        join(root, "blood", "bin", "microvm"),
      );
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("declares only the lifecycle and execution surfaces it implements", () => {
    expect(microvmDriver.id).toBe("microvm");
    expect(microvmDriver.capabilities).toEqual(
      capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "exec.inplace",
        "status.read",
        "artifact.collect",
      ),
    );
  });

  it("forks from a baked image and pushes the workspace as the workload user", () => {
    expect(buildMicrovmCreateArgs("demo-abc", "demo-abc-123")).toEqual([
      "create",
      "demo-abc",
      "--image",
      "demo-abc-123",
    ]);
    expect(buildMicrovmCreateArgs("demo-abc", "demo-abc-123", "/tmp/net.json")).toEqual([
      "create",
      "demo-abc",
      "--image",
      "demo-abc-123",
      "--network",
      "/tmp/net.json",
    ]);
    expect(buildMicrovmPushArgs("demo-abc", "/src/repo", "biodome")).toEqual([
      "push",
      "demo-abc",
      "/src/repo",
      "--dest",
      "/workspace",
      "--chown",
      "biodome",
    ]);
  });

  it("passes exclusions to the native workspace push as separate arguments", () => {
    expect(buildMicrovmPushArgs("vm", "/src", "user", [".git", "build logs"]).slice(-4)).toEqual([
      "--exclude",
      ".git",
      "--exclude",
      "build logs",
    ]);
    expect(() => buildMicrovmPushArgs("vm", "/src", "user", [""])).toThrow(/workspaceExclude/);
  });

  it("distinguishes baked images with different guest resources and agent hashes", () => {
    const key = microvmImageName("demo", "digest", "12345678a", 256, 1);
    expect(microvmImageName("demo", "digest\n", "12345678a\n", 256, 1)).toBe(key);
    expect(microvmImageName("demo", "digest", "12345678b", 256, 1)).not.toBe(key);
    expect(microvmImageName("demo", "digest", "12345678a", 512, 1)).not.toBe(key);
    expect(microvmImageName("demo", "digest", "12345678a", 256, 2)).not.toBe(key);
  });

  it("unions target and task network policy without letting a task remove rules", () => {
    expect(
      mergeMicrovmNetwork(
        { egress: ["registry.npmjs.org:443"], ingress: [{ port: 3000 }] },
        { egress: ["*", "registry.npmjs.org:443"], ingress: [{ port: 3000, wait: true }] },
      ),
    ).toEqual({
      egress: ["registry.npmjs.org:443", "*"],
      ingress: [{ port: 3000, wait: true }],
    });
    expect(mergeMicrovmNetwork(undefined, undefined)).toEqual({ egress: [], ingress: [] });
  });

  it("runs commands as the workload identity in /workspace", () => {
    expect(buildMicrovmExecArgs("demo-abc", ["npm", "test"], "biodome", 5000)).toEqual([
      "exec",
      "demo-abc",
      "--user",
      "biodome",
      "--cwd",
      "/workspace",
      "--env",
      "HOME=/home/biodome",
      "--timeout-ms",
      "5000",
      "--",
      "npm",
      "test",
    ]);
    expect(buildMicrovmExecArgs("demo-abc", ["true"], "biodome")).not.toContain("--timeout-ms");
  });

  it("defaults to an uploaded workspace and offline networking", () => {
    expect(defaultWorkspaceStrategy("microvm")).toEqual({ strategy: "upload" });
    const profile = providerProfile(microvmDriver);
    expect(profile.networkOff).toBe(true);
    expect(profile.networkAllowlist).toBe(true);
    expect(profile.ingressPorts).toBe(true);
    expect(profile.workspaceStrategies).toEqual(["upload"]);
    expect(validateCompatibility(plan(), profile).compatible).toBe(true);
  });

  it("accepts egress allowlists, allow-all, and ingress forwards", () => {
    const profile = providerProfile(microvmDriver);
    expect(
      validateCompatibility(
        plan({ network: { egress: ["registry.npmjs.org:443"], ingress: [] } }),
        profile,
      ).compatible,
    ).toBe(true);
    expect(
      validateCompatibility(plan({ network: { egress: ["*"], ingress: [] } }), profile).compatible,
    ).toBe(true);
    expect(
      validateCompatibility(plan({ network: { egress: [], ingress: [{ port: 3000 }] } }), profile)
        .compatible,
    ).toBe(true);
  });
});
