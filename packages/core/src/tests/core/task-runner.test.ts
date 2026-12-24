import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { existsSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { randomUUID } from "node:crypto";
import { Effect } from "effect";
import {
  executeTask,
  actionCommand,
  shouldRunCleanup,
  type TaskResult,
} from "../../core/task-runner.js";
import { Plan, createPlan } from "../../core/plan.js";
import type {
  RuntimeDriver,
  RenderableDriver,
  AvailableDriver,
  BuildableDriver,
  StartableDriver,
  StoppableDriver,
  ExecutableDriver,
  JobDriver,
  ArtifactDriver,
  StatusDriver,
  CommandResult,
  Artifact,
  DeploymentState,
  StatusResult,
} from "../../runtime/driver.js";
import { capabilitiesOf } from "../../core/capabilities.js";
import { EventStore } from "../../core/events.js";
import { RuntimeError } from "../../core/errors.js";
import { targetBuildDir } from "../../runtime/output.js";
import { writeState } from "../../runtime/state.js";
import { writeBuildManifest } from "../../runtime/build-manifest.js";

function fakeEventStore(): EventStore {
  return {
    runId: "test",
    emit: () => Effect.void,
    events: () => Effect.succeed([]),
    close: () => Effect.void,
  };
}

/** Full driver surface executeTask may exercise on a task-capable backend. */
type TestDriver = RuntimeDriver &
  RenderableDriver &
  AvailableDriver &
  BuildableDriver &
  StartableDriver &
  StoppableDriver &
  ExecutableDriver &
  ArtifactDriver &
  StatusDriver;

function createFakeDriver(overrides?: Partial<TestDriver>): TestDriver {
  return {
    id: "fake-driver",
    capabilities: capabilitiesOf(
      "lifecycle.build",
      "lifecycle.start",
      "lifecycle.stop",
      "status.read",
      "exec.inplace",
      "artifact.collect",
    ),
    render: () => Effect.succeed([]),
    ensureAvailable: () => Effect.void,
    build: () => Effect.succeed({ imageRef: "fake:image" }),
    start: () =>
      Effect.succeed<DeploymentState>({
        driver: "fake-driver",
        deploymentId: "test-deploy",
        resourceIds: {},
        createdAt: new Date().toISOString(),
      }),
    stop: () => Effect.void,
    exec: () =>
      Effect.succeed<CommandResult>({
        exitCode: 0,
        stdout: "",
        stderr: "",
        durationMs: 100,
      }),
    collectArtifacts: () =>
      Effect.succeed<Artifact[]>([
        { path: "review.md", sizeBytes: 42, localPath: "/tmp/artifacts/review.md" },
      ]),
    status: () => Effect.succeed<StatusResult>({ state: "running" }),
    ...overrides,
  };
}

function planWithTask(options?: {
  cleanup?: "always" | "on-success" | "never";
  artifacts?: string[];
  deploymentId?: string;
  taskName?: string;
  timeout?: string;
  result?: string;
}): Plan {
  const plan = createPlan("test-project");
  plan.deployment = {
    target: { name: "local", driver: "docker-compose", options: {} },
    deploymentId: options?.deploymentId ?? "test-deploy",
    task: {
      name: options?.taskName ?? "review-pr",
      command: ["npm", "test"],
      intent: "Review the code",
      input: {},
      artifacts: options?.artifacts ?? ["review.md"],
      timeout: options?.timeout ?? "5m",
      cleanup: options?.cleanup ?? "always",
      ...(options?.result ? { result: options.result } : {}),
    },
  };
  return plan;
}

function setupStateFile(rootDir: string, plan: Plan): void {
  const targetName = plan.deployment!.target.name;
  const dir = targetBuildDir(rootDir, targetName);
  mkdirSync(dir, { recursive: true });
  writeState(rootDir, targetName, {
    driver: "fake-driver",
    deploymentId: plan.deployment!.deploymentId,
    createdAt: new Date().toISOString(),
    resourceIds: {},
  });
  writeBuildManifest(rootDir, targetName, {
    schemaVersion: 1,
    target: targetName,
    driver: "fake-driver",
    deploymentId: plan.deployment!.deploymentId,
    imageRef: `sha256:${"a".repeat(64)}`,
    digest: `sha256:${"a".repeat(64)}`,
    contentId: "fake-content",
    createdAt: new Date().toISOString(),
    provider: {},
  });
}

describe("actionCommand", () => {
  it("passes intent, inputs, and outputs as data without shell interpolation", () => {
    const task = planWithTask().deployment!.task!;
    task.input = { route: "$(touch /tmp/should-not-exist)", users: 5 };
    expect(actionCommand(task)).toEqual([
      "env",
      "BIODOME_ACTION_NAME=review-pr",
      "BIODOME_ACTION_INTENT=Review the code",
      `BIODOME_ACTION_INPUT=${JSON.stringify(task.input)}`,
      'BIODOME_ACTION_OUTPUTS=["review.md"]',
      "npm",
      "test",
    ]);
  });

  it("passes the current run ID, workspace and absolute result filename as data", () => {
    const task = planWithTask({ artifacts: [], result: "qa/result.json" }).deployment!.task!;
    expect(actionCommand(task, "run-123")).toEqual(
      expect.arrayContaining([
        "BIODOME_RUN_ID=run-123",
        "BIODOME_WORKSPACE=/workspace",
        "BIODOME_ACTION_RESULT=/workspace/qa/result.json",
        'BIODOME_ACTION_OUTPUTS=["qa/result.json"]',
      ]),
    );
  });
});

describe("executeTask", () => {
  let rootDir: string;

  beforeEach(() => {
    rootDir = join(tmpdir(), `task-runner-test-${randomUUID()}`);
  });

  afterEach(() => {
    rmSync(rootDir, { recursive: true, force: true });
  });

  function runTask(
    driver: RuntimeDriver,
    plan: Plan,
  ): Effect.Effect<TaskResult, RuntimeError, never> {
    return executeTask(rootDir, plan, driver).pipe(
      Effect.provideService(EventStore, fakeEventStore()),
    );
  }

  function resultCollector(document: unknown): TestDriver["collectArtifacts"] {
    return (input) =>
      Effect.sync(() => {
        const text = JSON.stringify(document);
        return input.paths.map((path) => {
          const localPath = join(input.artifactDir!, path);
          mkdirSync(dirname(localPath), { recursive: true });
          writeFileSync(localPath, text);
          return { path, localPath, sizeBytes: Buffer.byteLength(text) };
        });
      });
  }

  it("returns the result inline, without turning a reproduced bug into an execution failure", async () => {
    const plan = planWithTask({ artifacts: [], result: "qa/result.json" });
    const result = await Effect.runPromise(
      runTask(
        createFakeDriver({
          collectArtifacts: resultCollector({
            runId: "test",
            result: { verdict: "reproduced", exitCode: 99 },
          }),
        }),
        plan,
      ),
    );
    expect(result.exitCode).toBe(0);
    expect(result.result).toEqual({ verdict: "reproduced", exitCode: 99 });
    expect(result.artifacts).toHaveLength(1);
    expect(result.durationMs).toBe(result.timings?.totalMs);
  });

  it("fails on an invalid result but preserves its collected file and cleans up", async () => {
    const plan = planWithTask({ artifacts: [], result: "qa/result.json" });
    setupStateFile(rootDir, plan);
    const stop = vi.fn(() => Effect.void);
    const outcome = await Effect.runPromise(
      Effect.result(
        runTask(
          createFakeDriver({
            stop,
            collectArtifacts: resultCollector({ runId: "stale", result: { verdict: "passed" } }),
          }),
          plan,
        ),
      ),
    );
    expect(outcome._tag).toBe("Failure");
    if (outcome._tag !== "Failure") throw new Error("Expected invalid result failure");
    expect(outcome.failure.message).toContain("runId");
    expect(outcome.failure.resultError).toContain("runId");
    expect(outcome.failure.result).toBeUndefined();
    expect(outcome.failure.artifacts).toHaveLength(1);
    expect(outcome.failure.timings).toBeDefined();
    expect(stop).toHaveBeenCalledOnce();
  });

  it.each([false, true])(
    "keeps valid partial results without hiding command failures (timeout=%s)",
    async (timedOut) => {
      const plan = planWithTask({ artifacts: [], result: "qa/result.json" });
      const outcome = await Effect.runPromise(
        Effect.result(
          runTask(
            createFakeDriver({
              exec: () =>
                Effect.succeed({
                  exitCode: timedOut ? 124 : 7,
                  timedOut,
                  stdout: "",
                  stderr: "",
                  durationMs: 1,
                }),
              collectArtifacts: resultCollector({ runId: "test", result: { verdict: "blocked" } }),
            }),
            plan,
          ),
        ),
      );
      if (outcome._tag !== "Failure") throw new Error("Expected execution failure");
      expect(outcome.failure.exitCode).toBe(timedOut ? 124 : 7);
      expect(outcome.failure.result).toEqual({ verdict: "blocked" });
    },
  );

  it("preserves the command error when the partial result is also invalid", async () => {
    const plan = planWithTask({ artifacts: [], result: "qa/result.json" });
    const outcome = await Effect.runPromise(
      Effect.result(
        runTask(
          createFakeDriver({
            exec: () => Effect.succeed({ exitCode: 9, stdout: "", stderr: "", durationMs: 1 }),
            collectArtifacts: resultCollector({ runId: "old", result: {} }),
          }),
          plan,
        ),
      ),
    );
    if (outcome._tag !== "Failure") throw new Error("Expected command failure");
    expect(outcome.failure.message).toContain("exit code 9");
    expect(outcome.failure.exitCode).toBe(9);
    expect(outcome.failure.resultError).toContain("runId");
  });

  it("preserves the result when another required artifact is missing", async () => {
    const plan = planWithTask({ artifacts: ["missing.png"], result: "qa/result.json" });
    const collect = resultCollector({ runId: "test", result: { verdict: "reproduced" } });
    const outcome = await Effect.runPromise(
      Effect.result(
        runTask(
          createFakeDriver({
            collectArtifacts: (input) =>
              input.paths[0] === "missing.png"
                ? Effect.fail(new RuntimeError({ message: "missing screenshot" }))
                : collect(input),
          }),
          plan,
        ),
      ),
    );
    if (outcome._tag !== "Failure") throw new Error("Expected evidence failure");
    expect(outcome.failure.message).toContain("missing screenshot");
    expect(outcome.failure.result).toEqual({ verdict: "reproduced" });
    expect(outcome.failure.artifacts).toHaveLength(1);
  });

  it("keeps artifacts collected before interruption and retries only unfinished paths", async () => {
    const plan = planWithTask({ artifacts: ["before.png"], result: "qa/result.json" });
    setupStateFile(rootDir, plan);
    const collect = resultCollector({ runId: "test", result: { partial: true } });
    let ready!: () => void;
    const collecting = new Promise<void>((resolve) => {
      ready = resolve;
    });
    let held = false;
    const paths: string[] = [];
    const onPhase = vi.fn(() => Effect.void);
    const driver = createFakeDriver({
      collectArtifacts: (input) => {
        paths.push(input.paths[0]);
        if (input.paths[0] === "qa/result.json" && !held) {
          held = true;
          return Effect.sync(ready).pipe(Effect.andThen(Effect.never));
        }
        return collect(input);
      },
    });
    const controller = new AbortController();
    const outcome = Effect.runPromise(
      executeTask(rootDir, plan, driver, undefined, onPhase).pipe(
        Effect.provideService(EventStore, fakeEventStore()),
      ),
      { signal: controller.signal },
    ).catch(() => undefined);
    await collecting;
    controller.abort();
    await outcome;
    expect(paths).toEqual(["before.png", "qa/result.json", "qa/result.json"]);
    expect(onPhase).toHaveBeenLastCalledWith(
      "interrupted",
      expect.objectContaining({
        result: { partial: true },
        artifacts: expect.arrayContaining([
          expect.objectContaining({ path: "before.png" }),
          expect.objectContaining({ path: "qa/result.json" }),
        ]),
      }),
    );
  });

  it.each(["always", "on-success", "never"] as const)(
    "collects interruption evidence and honors %s cleanup",
    async (cleanup) => {
      const plan = planWithTask({ artifacts: [], result: "qa/result.json", cleanup });
      setupStateFile(rootDir, plan);
      const order: string[] = [];
      let ready!: () => void;
      const executing = new Promise<void>((resolve) => {
        ready = resolve;
      });
      const collect = resultCollector({ runId: "test", result: { partial: true } });
      const driver = createFakeDriver({
        exec: () => Effect.sync(ready).pipe(Effect.andThen(Effect.never)),
        collectArtifacts: (input) => {
          order.push("collect");
          return collect(input);
        },
        stop: () =>
          Effect.sync(() => {
            order.push("stop");
          }),
      });
      const controller = new AbortController();
      const onPhase = vi.fn(() => Effect.void);
      const outcome = Effect.runPromise(
        executeTask(rootDir, plan, driver, undefined, onPhase).pipe(
          Effect.provideService(EventStore, fakeEventStore()),
        ),
        { signal: controller.signal },
      ).catch(() => undefined);
      await executing;
      controller.abort();
      await outcome;
      expect(order).toEqual(cleanup === "always" ? ["collect", "stop"] : ["collect"]);
      expect(existsSync(join(targetBuildDir(rootDir, "local"), "state.json"))).toBe(
        cleanup !== "always",
      );
      expect(onPhase).toHaveBeenLastCalledWith(
        "interrupted",
        expect.objectContaining({ result: { partial: true }, timings: expect.any(Object) }),
      );
    },
  );

  it("runs a task to completion and collects artifacts", async () => {
    const driver = createFakeDriver();
    const plan = planWithTask();
    const result = await Effect.runPromise(runTask(driver, plan));
    expect(result.exitCode).toBe(0);
    const artifacts = result.artifacts;
    expect(artifacts).toBeDefined();
    if (artifacts === undefined) throw new Error("expected artifacts to be collected");
    expect(artifacts[0].path).toBe("review.md");
  });

  it("keeps available failure evidence before cleanup without hiding the original exit code", async () => {
    const order: string[] = [];
    const plan = planWithTask({ artifacts: ["missing.png", "review.md"] });
    const driver = createFakeDriver({
      exec: () =>
        Effect.succeed({ exitCode: 7, stdout: "failed assertion", stderr: "", durationMs: 1 }),
      collectArtifacts: (input) => {
        order.push(input.paths[0]);
        expect(input.artifactDir).toContain("artifacts/test");
        return input.paths[0] === "missing.png"
          ? Effect.fail(new RuntimeError({ message: "Screenshot unavailable" }))
          : Effect.succeed([{ path: "review.md", sizeBytes: 42, localPath: "/tmp/review.md" }]);
      },
      stop: () =>
        Effect.sync(() => {
          order.push("stop");
        }),
    });
    setupStateFile(rootDir, plan);
    const result = await Effect.runPromise(Effect.result(runTask(driver, plan)));
    expect(result._tag).toBe("Failure");
    if (result._tag !== "Failure") throw new Error("Expected failed QA");
    expect(result.failure.exitCode).toBe(7);
    expect(result.failure.message).toContain("exit code 7");
    expect(result.failure.artifacts?.map((artifact) => artifact.path)).toEqual(["review.md"]);
    expect(order).toEqual(["missing.png", "review.md", "stop"]);
  });

  it("exposes cleanup failures independently of a successful QA outcome", async () => {
    const plan = planWithTask();
    setupStateFile(rootDir, plan);
    const result = await Effect.runPromise(
      runTask(
        createFakeDriver({
          stop: () => Effect.fail(new RuntimeError({ message: "Provider refused cleanup" })),
        }),
        plan,
      ),
    );
    expect(result.exitCode).toBe(0);
    expect(result.cleanupFailed).toBe(true);
  });

  it("retains unvalidated deployment state for recovery instead of deleting it during cleanup", async () => {
    const plan = planWithTask();
    setupStateFile(rootDir, plan);
    const stop = vi.fn(() => Effect.void);
    const result = await Effect.runPromise(
      runTask(
        createFakeDriver({
          stop,
          exec: () =>
            Effect.sync(() => {
              writeState(rootDir, "local", {
                driver: "fake-driver",
                deploymentId: "unrelated",
                resourceIds: {},
                createdAt: new Date().toISOString(),
              });
              return { exitCode: 0, stdout: "", stderr: "", durationMs: 1 };
            }),
        }),
        plan,
      ),
    );
    expect(result.cleanupFailed).toBe(true);
    expect(stop).not.toHaveBeenCalled();
    expect(existsSync(join(targetBuildDir(rootDir, "local"), "state.json"))).toBe(true);
  });

  it("executes validation commands after the agent", async () => {
    const execFn = vi
      .fn()
      .mockReturnValue(
        Effect.succeed<CommandResult>({ exitCode: 0, stdout: "", stderr: "", durationMs: 1 }),
      );
    const plan = planWithTask({ artifacts: [] });
    plan.deployment!.task!.validationCommands = [
      ["npm", "test"],
      ["npm", "run", "lint"],
    ];
    await Effect.runPromise(runTask(createFakeDriver({ exec: execFn }), plan));
    expect(execFn).toHaveBeenCalledTimes(3);
    expect(execFn.mock.calls[1][0].command).toEqual(["npm", "test"]);
    expect(execFn.mock.calls[2][0].command).toEqual(["npm", "run", "lint"]);
  });

  it("passes validation commands into one provider-native job", async () => {
    const runJob = vi
      .fn()
      .mockReturnValue(
        Effect.succeed<CommandResult>({ exitCode: 0, stdout: "", stderr: "", durationMs: 1 }),
      );
    const plan = planWithTask({ artifacts: ["review.md"] });
    plan.deployment!.task!.validationCommands = [
      ["npm", "test"],
      ["npm", "run", "lint"],
    ];
    const driver = {
      ...createFakeDriver(),
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "status.read",
        "job.run",
        "artifact.collect",
      ),
      runJob,
    } satisfies TestDriver & JobDriver;

    await Effect.runPromise(runTask(driver, plan));

    expect(runJob).toHaveBeenCalledTimes(1);
    expect(runJob).toHaveBeenCalledWith(
      expect.objectContaining({
        artifactPaths: ["review.md"],
        validationCommands: [
          ["npm", "test"],
          ["npm", "run", "lint"],
        ],
      }),
    );
  });

  it("reuses a running deployment", async () => {
    const statusFn = vi.fn().mockReturnValue(Effect.succeed<StatusResult>({ state: "running" }));
    const driver = createFakeDriver({ status: statusFn });
    const plan = planWithTask();
    setupStateFile(rootDir, plan);

    await Effect.runPromise(runTask(driver, plan));
    expect(statusFn).toHaveBeenCalled();
  });

  it("rebuilds when status is not running", async () => {
    const statusFn = vi.fn().mockReturnValue(Effect.succeed<StatusResult>({ state: "stopped" }));
    const stopFn = vi.fn().mockReturnValue(Effect.void);
    const buildFn = vi.fn().mockReturnValue(Effect.succeed({}));
    const renderFn = vi.fn().mockReturnValue(Effect.succeed([]));
    const startFn = vi.fn().mockReturnValue(
      Effect.succeed<DeploymentState>({
        driver: "fake-driver",
        deploymentId: planWithTask().deployment!.deploymentId,
        resourceIds: {},
        createdAt: new Date().toISOString(),
      }),
    );
    const driver = createFakeDriver({
      status: statusFn,
      stop: stopFn,
      build: buildFn,
      render: renderFn,
      start: startFn,
    });
    const plan = planWithTask();
    setupStateFile(rootDir, plan);

    await Effect.runPromise(runTask(driver, plan));
    expect(statusFn).toHaveBeenCalled();
    expect(stopFn).toHaveBeenCalled();
    expect(buildFn).toHaveBeenCalled();
  });

  it("fails before runtime calls if exec.inplace is missing", async () => {
    const renderFn = vi.fn().mockReturnValue(Effect.succeed([]));
    const execFn = vi.fn().mockReturnValue(
      Effect.succeed({
        exitCode: 0,
        stdout: "",
        stderr: "",
        durationMs: 0,
      }),
    );
    const driver = createFakeDriver({
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "artifact.collect",
      ),
      render: renderFn,
      exec: execFn,
    });
    const plan = planWithTask();
    await expect(Effect.runPromise(runTask(driver, plan))).rejects.toThrow(
      /Driver "fake-driver" does not support/,
    );
    expect(renderFn).not.toHaveBeenCalled();
    expect(execFn).not.toHaveBeenCalled();
  });

  it("fails before runtime calls if artifact.collect is missing for declared artifacts", async () => {
    const driver = createFakeDriver({
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "status.read",
        "exec.inplace",
      ),
    });
    const plan = planWithTask({ artifacts: ["review.md"] });
    await expect(Effect.runPromise(runTask(driver, plan))).rejects.toThrow(
      /does not support artifact collection/,
    );
  });

  it("fails before runtime calls when required lifecycle capabilities are missing", async () => {
    const render = vi.fn().mockReturnValue(Effect.succeed([]));
    const driver = createFakeDriver({
      capabilities: capabilitiesOf("exec.inplace", "artifact.collect"),
      render,
    });
    await expect(Effect.runPromise(runTask(driver, planWithTask()))).rejects.toThrow(
      /does not support lifecycle.build and lifecycle.start/,
    );
    expect(render).not.toHaveBeenCalled();
  });

  it("runs an OpenCode task via its generated task wrapper", async () => {
    const execFn = vi.fn().mockReturnValue(
      Effect.succeed<CommandResult>({
        exitCode: 0,
        stdout: "",
        stderr: "",
        durationMs: 10,
      }),
    );
    const driver = createFakeDriver({
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "status.read",
        "exec.inplace",
        "artifact.collect",
      ),
      exec: execFn,
      start: () =>
        Effect.succeed({
          driver: "fake-driver",
          deploymentId: "test",
          resourceIds: {},
          createdAt: new Date().toISOString(),
        }),
    });
    const plan = createPlan("test-project");
    plan.deployment = {
      target: { name: "local", driver: "docker-compose", options: {} },
      deploymentId: "test",
      task: {
        name: "t",
        command: ["npm", "test"],
        intent: "Check the branch",
        input: {},
        artifacts: [],
        timeout: "1m",
        cleanup: "always",
      },
    };
    const result = await Effect.runPromise(runTask(driver, plan));
    expect(result.exitCode).toBe(0);
    expect(execFn).toHaveBeenCalledWith(
      expect.objectContaining({
        command: expect.arrayContaining(["npm", "test"]),
      }),
    );
  });

  it("succeeds with required task operations and no artifact support for an artifact-free task", async () => {
    const driver = createFakeDriver({
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "status.read",
        "exec.inplace",
      ),
    });
    const plan = planWithTask({ artifacts: [] });
    const result = await Effect.runPromise(runTask(driver, plan));
    expect(result.exitCode).toBe(0);
    expect(result.artifacts).toBeUndefined();
  });

  it("passes the task timeout to exec in milliseconds", async () => {
    const execFn = vi.fn().mockReturnValue(
      Effect.succeed<CommandResult>({
        exitCode: 0,
        stdout: "",
        stderr: "",
        durationMs: 10,
      }),
    );
    const plan = planWithTask({ artifacts: [], timeout: "30s" });

    await Effect.runPromise(runTask(createFakeDriver({ exec: execFn }), plan));

    expect(execFn).toHaveBeenCalledWith(
      expect.objectContaining({ timeoutMs: 30_000, artifactPaths: [] }),
    );
  });

  it("emits exactly one task.failed event when exec times out", async () => {
    const emitted: string[] = [];
    const store: EventStore = {
      ...fakeEventStore(),
      emit: (type) =>
        Effect.sync(() => {
          emitted.push(type);
        }),
    };
    const driver = createFakeDriver({
      exec: () =>
        Effect.succeed({
          exitCode: 124,
          stdout: "",
          stderr: "",
          durationMs: 1_000,
          timedOut: true,
        }),
    });
    const plan = planWithTask({ artifacts: [], cleanup: "never", timeout: "1s" });
    const effect = executeTask(rootDir, plan, driver).pipe(
      Effect.provideService(EventStore, store),
    );

    await expect(Effect.runPromise(effect)).rejects.toThrow(/timed out after 1s/);
    expect(emitted.filter((type) => type === "task.failed")).toHaveLength(1);
    expect(emitted).not.toContain("task.completed");
  });
});

describe("shouldRunCleanup", () => {
  it("always cleans up regardless of exit code", () => {
    expect(shouldRunCleanup("always", 0)).toBe(true);
    expect(shouldRunCleanup("always", 1)).toBe(true);
  });

  it("cleans up on success only for a zero exit code", () => {
    expect(shouldRunCleanup("on-success", 0)).toBe(true);
    expect(shouldRunCleanup("on-success", 1)).toBe(false);
  });

  it("never cleans up when cleanup is disabled", () => {
    expect(shouldRunCleanup("never", 0)).toBe(false);
    expect(shouldRunCleanup("never", 1)).toBe(false);
  });
});
