import { mkdtempSync, readFileSync, rmSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Effect } from "effect";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { executeTask } from "../../core/task-runner.js";
import { isolatedActionIdentity } from "../../core/isolated-action.js";
import { createPlan } from "../../core/plan.js";
import { EventStore } from "../../core/events.js";
import { RuntimeError } from "../../core/errors.js";
import { capabilitiesOf } from "../../core/capabilities.js";
import { buildManifestPath, writeBuildManifest } from "../../runtime/build-manifest.js";
import { readState, statePath, writeState } from "../../runtime/state.js";
import type {
  StartInput,
  ExecInput,
  RuntimeOperationInput,
  DeploymentState,
} from "../../runtime/driver.js";

describe("isolated microVM actions", () => {
  let root: string;
  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), "isolated-action-"));
  });
  afterEach(() => {
    rmSync(root, { recursive: true, force: true });
  });

  function setup() {
    const plan = createPlan("demo");
    plan.deployment = {
      target: { name: "local", driver: "microvm", options: {} },
      deploymentId: "shared-target",
      task: {
        name: "qa",
        command: ["test"],
        intent: "Check revision",
        input: {},
        artifacts: ["result.json"],
        timeout: "5s",
        cleanup: "never",
      },
    };
    writeBuildManifest(root, "local", {
      schemaVersion: 1,
      target: "local",
      driver: "microvm",
      deploymentId: "shared-target",
      digest: `sha256:${"a".repeat(64)}`,
      imageRef: `sha256:${"a".repeat(64)}`,
      contentId: "prepared",
      createdAt: new Date().toISOString(),
      provider: { image: "baked-image" },
    });
    writeState(root, "local", {
      driver: "microvm",
      deploymentId: "shared-target",
      resourceIds: { sandbox: "persistent" },
      createdAt: new Date().toISOString(),
    });
    const driver = {
      id: "microvm",
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "status.read",
        "exec.inplace",
        "artifact.collect",
      ),
      render: vi.fn(() => Effect.succeed([])),
      build: vi.fn(() => Effect.succeed({})),
      status: vi.fn(() => Effect.succeed({ state: "running" as const })),
      start: vi.fn(
        (input: StartInput): Effect.Effect<DeploymentState, RuntimeError> =>
          Effect.succeed({
            driver: "microvm",
            deploymentId: input.deploymentId,
            resourceIds: { sandbox: input.deploymentId },
            createdAt: new Date().toISOString(),
          }),
      ),
      exec: vi.fn((_input: ExecInput) =>
        Effect.sleep("10 millis").pipe(
          Effect.as({ exitCode: 0, stdout: "ok", stderr: "", durationMs: 10 }),
        ),
      ),
      collectArtifacts: vi.fn((input: RuntimeOperationInput & { artifactDir?: string }) =>
        Effect.succeed([
          { path: "result.json", localPath: join(input.artifactDir!, "result.json"), sizeBytes: 2 },
        ]),
      ),
      stop: vi.fn(
        (_input: RuntimeOperationInput): Effect.Effect<void, RuntimeError> => Effect.void,
      ),
    };
    return { plan, driver };
  }

  function run(runId: string, data: ReturnType<typeof setup>) {
    const store: EventStore = {
      runId,
      emit: () => Effect.void,
      events: () => Effect.succeed([]),
      close: () => Effect.void,
    };
    return executeTask(root, data.plan, data.driver, undefined, undefined, { isolated: true }).pipe(
      Effect.provideService(EventStore, store),
    );
  }

  it("forks concurrent runs from one manifest without touching the persistent target", async () => {
    const data = setup();
    const beforeState = readFileSync(statePath(root, "local"), "utf8");
    const beforeManifest = readFileSync(buildManifestPath(root, "local"), "utf8");
    const results = await Promise.all([
      Effect.runPromise(run("review", data)),
      Effect.runPromise(run("qa", data)),
    ]);
    expect(results.map((result) => result.exitCode)).toEqual([0, 0]);
    expect(new Set(results.map((result) => result.outputDir)).size).toBe(2);
    expect(new Set(results.map((result) => result.artifacts![0].localPath)).size).toBe(2);
    expect(data.driver.start).toHaveBeenCalledTimes(2);
    const starts = data.driver.start.mock.calls.map(([input]) => input);
    expect(new Set(starts.map((input) => input.deploymentId)).size).toBe(2);
    expect(starts.every((input) => input.buildManifest.provider.image === "baked-image")).toBe(
      true,
    );
    expect(data.driver.build).not.toHaveBeenCalled();
    expect(data.driver.render).not.toHaveBeenCalled();
    expect(data.driver.status).not.toHaveBeenCalled();
    expect(data.driver.stop).toHaveBeenCalledTimes(2);
    for (const [input] of data.driver.stop.mock.calls) {
      expect(input.deploymentId).not.toBe("shared-target");
      expect(existsSync(statePath(root, "local", input.outputDir))).toBe(false);
    }
    expect(readFileSync(statePath(root, "local"), "utf8")).toBe(beforeState);
    expect(readFileSync(buildManifestPath(root, "local"), "utf8")).toBe(beforeManifest);
  });

  it("collects failure evidence before destroying only that run", async () => {
    const data = setup();
    const order: string[] = [];
    data.driver.exec.mockImplementation(() =>
      Effect.succeed({ exitCode: 7, stdout: "bad", stderr: "", durationMs: 1 }),
    );
    data.driver.collectArtifacts.mockImplementation((input) =>
      Effect.sync(() => {
        order.push("collect");
        return [
          { path: "result.json", localPath: join(input.artifactDir!, "result.json"), sizeBytes: 2 },
        ];
      }),
    );
    data.driver.stop.mockImplementation(() =>
      Effect.sync(() => {
        order.push("stop");
      }),
    );
    const result = await Effect.runPromise(Effect.result(run("failed", data)));
    expect(result._tag).toBe("Failure");
    if (result._tag !== "Failure") throw new Error("Expected failure");
    expect(result.failure.exitCode).toBe(7);
    expect(result.failure.artifacts).toHaveLength(1);
    expect(order).toEqual(["collect", "stop"]);
  });

  it("cleans up a partially started VM", async () => {
    const data = setup();
    data.driver.start.mockImplementation(() =>
      Effect.fail(new RuntimeError({ message: "upload failed" })),
    );
    await expect(Effect.runPromise(run("partial", data))).rejects.toThrow("upload failed");
    expect(data.driver.stop).toHaveBeenCalledTimes(1);
    expect(data.driver.stop.mock.calls[0][0].state?.status).toBe("provisioning");
  });

  it("cleans up timed-out commands after attempting evidence collection", async () => {
    const data = setup();
    data.driver.exec.mockImplementation(() =>
      Effect.succeed({ exitCode: 124, stdout: "", stderr: "", durationMs: 5000, timedOut: true }),
    );
    const result = await Effect.runPromise(Effect.result(run("timeout", data)));
    expect(result._tag).toBe("Failure");
    if (result._tag !== "Failure") throw new Error("Expected timeout");
    expect(result.failure.timedOut).toBe(true);
    expect(result.failure.artifacts).toHaveLength(1);
    expect(data.driver.stop).toHaveBeenCalledTimes(1);
  });

  it("cleans up on interruption", async () => {
    const data = setup();
    let started!: () => void;
    const executing = new Promise<void>((resolve) => {
      started = resolve;
    });
    data.driver.exec.mockImplementation(() =>
      Effect.sync(started).pipe(Effect.andThen(Effect.never)),
    );
    const controller = new AbortController();
    const promise = Effect.runPromise(run("cancelled", data), { signal: controller.signal });
    const outcome = promise.catch(() => undefined);
    await executing;
    controller.abort();
    await outcome;
    expect(data.driver.stop).toHaveBeenCalledTimes(1);
  });

  it("keeps failed cleanup state and reports it separately", async () => {
    const data = setup();
    data.driver.stop.mockImplementation(() =>
      Effect.fail(new RuntimeError({ message: "stop failed" })),
    );
    const result = await Effect.runPromise(run("leaked", data));
    expect(result.exitCode).toBe(0);
    expect(result.cleanupFailed).toBe(true);
    const identity = isolatedActionIdentity(root, "local", "leaked");
    expect(
      readState(root, "local", identity.deploymentId, "microvm", identity.outputDir).deploymentId,
    ).toBe(identity.deploymentId);
  });

  it("requires a prepared manifest before starting resources", async () => {
    const data = setup();
    rmSync(buildManifestPath(root, "local"));
    await expect(Effect.runPromise(run("unbuilt", data))).rejects.toThrow(/biodome build/);
    expect(data.driver.start).not.toHaveBeenCalled();
    expect(data.driver.stop).not.toHaveBeenCalled();
  });

  it("does not adopt or clean up a reused run identity", async () => {
    const data = setup();
    data.driver.stop.mockImplementation(() =>
      Effect.fail(new RuntimeError({ message: "keep ownership" })),
    );
    await Effect.runPromise(run("same", data));
    data.driver.stop.mockClear();
    await expect(Effect.runPromise(run("same", data))).rejects.toThrow(
      /Cannot prepare isolated run/,
    );
    expect(data.driver.stop).not.toHaveBeenCalled();
    expect(data.driver.start).toHaveBeenCalledTimes(1);
  });

  it("bounds and sanitizes provider identities", () => {
    const identity = isolatedActionIdentity(root, "local", "../../escape/".repeat(100));
    expect(identity.deploymentId).toMatch(/^action-[a-f0-9]{32}$/);
    expect(identity.outputDir).toMatch(/\/runs\/[a-f0-9]{32}$/);
  });
});
