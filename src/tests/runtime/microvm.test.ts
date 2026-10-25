import { describe, expect, it, vi } from "vitest";
import { fileURLToPath } from "node:url";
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
