import { describe, expect, it, vi } from "vitest";
import { fileURLToPath } from "node:url";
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
  mergeMicrovmNetwork,
  microvmDriver,
  microvmBin,
  microvmEnvironment,
  microvmEnvironmentArgs,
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
    expect(args).toContain("TOKEN=BIODOME_MICROVM_ENV_TOKEN");
    expect(args.join(" ")).not.toContain("sensitive");
    expect(microvmEnvironmentArgs({ HOME: "/guest/home", PATH: "/guest/bin" })).toEqual([
      "--env-from-host",
      "HOME=BIODOME_MICROVM_ENV_HOME",
      "--env-from-host",
      "PATH=BIODOME_MICROVM_ENV_PATH",
    ]);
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
  it("finds the bundled runtime without depending on the caller's working directory", () => {
    vi.stubEnv("BIODOME_MICROVM_BIN", undefined);
    try {
      expect(microvmBin()).toBe(
        fileURLToPath(new URL("../../../runtime/microvm/bin/microvm", import.meta.url)),
      );
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("allows an explicitly selected external binary", () => {
    vi.stubEnv("BIODOME_MICROVM_BIN", "/custom/microvm");
    try {
      expect(microvmBin()).toBe("/custom/microvm");
    } finally {
      vi.unstubAllEnvs();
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
