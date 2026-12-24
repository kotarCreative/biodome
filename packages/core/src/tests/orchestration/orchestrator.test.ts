import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { randomUUID } from "node:crypto";
import { Effect } from "effect";
import { createPlan, type Plan } from "../../core/plan.js";
import { capabilitiesOf } from "../../core/capabilities.js";
import type {
  RuntimeDriver,
  RenderableDriver,
  AvailableDriver,
  BuildableDriver,
  StartableDriver,
  StoppableDriver,
  ExecutableDriver,
  ArtifactDriver,
  StatusDriver,
} from "../../runtime/driver.js";
import { EventStore, type EventStore as EventStoreService } from "../../core/events.js";
import { orchestrateTask } from "../../orchestration/orchestrator.js";
import { readRunRecordEffect } from "../../orchestration/run-store.js";
import { RuntimeError } from "../../core/errors.js";

function eventStore(): EventStoreService {
  return {
    runId: "test",
    emit: () => Effect.void,
    events: () => Effect.succeed([]),
    close: () => Effect.void,
  };
}

function taskPlan(): Plan {
  const plan = createPlan("orchestration-test");
  plan.deployment = {
    target: { name: "local", driver: "fake", options: {} },
    deploymentId: "orchestration-test-local",
    task: {
      name: "review",
      command: ["npm", "test"],
      intent: "Review this project",
      input: {},
      artifacts: ["review.md"],
      timeout: "1m",
      cleanup: "always",
      workspace: { strategy: "clone" },
    },
  };
  return plan;
}

/** Full driver surface orchestrateTask may exercise on a task-capable backend. */
type TestDriver = RuntimeDriver &
  RenderableDriver &
  AvailableDriver &
  BuildableDriver &
  StartableDriver &
  StoppableDriver &
  ExecutableDriver &
  ArtifactDriver &
  StatusDriver;

function driver(): TestDriver {
  return {
    id: "fake",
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
      Effect.succeed({
        driver: "fake",
        deploymentId: "orchestration-test-local",
        resourceIds: {},
        createdAt: new Date().toISOString(),
      }),
    stop: () => Effect.void,
    exec: () => Effect.succeed({ exitCode: 0, stdout: "", stderr: "", durationMs: 1 }),
    collectArtifacts: (input) =>
      Effect.succeed(
        input.paths.map((path) => ({ path, sizeBytes: 12, localPath: `/tmp/${path}` })),
      ),
    status: () => Effect.succeed({ state: "running" }),
  };
}

describe("orchestrateTask", () => {
  let rootDir: string;

  beforeEach(() => {
    rootDir = join(tmpdir(), `biodome-orchestrator-${randomUUID()}`);
    mkdirSync(rootDir, { recursive: true });
  });

  afterEach(() => rmSync(rootDir, { recursive: true, force: true }));

  it("preflights, executes, collects artifacts, and persists a completed run", async () => {
    const result = await Effect.runPromise(
      orchestrateTask(rootDir, taskPlan(), driver()).pipe(
        Effect.provideService(EventStore, eventStore()),
      ),
    );
    expect(result.run.status).toBe("complete");
    expect(result.run.artifacts[0]).toMatchObject({ path: "review.md", sizeBytes: 12 });
    expect(
      (await Effect.runPromise(readRunRecordEffect(rootDir, "local", result.run.runId))).status,
    ).toBe("complete");
  });

  it("rejects incompatible providers before provisioning", async () => {
    const base = driver();
    const start = vi.fn(base.start);
    const incompatible: TestDriver = {
      ...base,
      capabilities: capabilitiesOf("exec.inplace"),
      start,
    };
    const outcome = await Effect.runPromise(
      orchestrateTask(rootDir, taskPlan(), incompatible).pipe(
        Effect.provideService(EventStore, eventStore()),
        Effect.match({
          onFailure: (error) => ({ ok: false, error }),
          onSuccess: (result) => ({ ok: true, result }),
        }),
      ),
    );
    expect(outcome.ok).toBe(false);
    expect(start).not.toHaveBeenCalled();
  });

  it("persists structured results and full executor timings", async () => {
    const plan = taskPlan();
    plan.deployment!.task!.result = "qa/result.json";
    const base = driver();
    const resultDriver: TestDriver = {
      ...base,
      collectArtifacts: (input) =>
        Effect.sync(() =>
          input.paths.map((path) => {
            const localPath = join(input.artifactDir!, path);
            const text = JSON.stringify({ runId: "test", result: { verdict: "reproduced" } });
            mkdirSync(dirname(localPath), { recursive: true });
            writeFileSync(localPath, text);
            return { path, localPath, sizeBytes: Buffer.byteLength(text) };
          }),
        ),
    };
    const result = await Effect.runPromise(
      orchestrateTask(rootDir, plan, resultDriver).pipe(
        Effect.provideService(EventStore, eventStore()),
      ),
    );
    const stored = await Effect.runPromise(readRunRecordEffect(rootDir, "local", "test"));
    expect(stored.result).toEqual({ verdict: "reproduced" });
    expect(stored.timings).toEqual(result.timings);
    expect(stored.outcome).toBe("succeeded");
  });

  it.each([false, true])(
    "persists interruption and actual cleanup status (cleanup fails=%s)",
    async (cleanupFails) => {
      let ready!: () => void;
      const executing = new Promise<void>((resolve) => {
        ready = resolve;
      });
      const base = driver();
      const controller = new AbortController();
      const interruptedDriver: TestDriver = {
        ...base,
        exec: () => Effect.sync(ready).pipe(Effect.andThen(Effect.never)),
        stop: () =>
          cleanupFails ? Effect.fail(new RuntimeError({ message: "stop refused" })) : Effect.void,
      };
      const effect = orchestrateTask(rootDir, taskPlan(), interruptedDriver).pipe(
        Effect.provideService(EventStore, eventStore()),
      );
      const outcome = Effect.runPromise(effect, { signal: controller.signal }).catch(
        () => undefined,
      );
      await executing;
      controller.abort();
      await outcome;
      const stored = await Effect.runPromise(readRunRecordEffect(rootDir, "local", "test"));
      expect(stored.status).toBe("complete");
      expect(stored.outcome).toBe("interrupted");
      expect(stored.cleanupStatus).toBe(cleanupFails ? "failed" : "completed");
      expect(stored.artifacts).toHaveLength(1);
      expect(stored.timings).toBeDefined();
      expect(stored.attempts[0].error).toBe("Action interrupted");
    },
  );

  it("maps missing run records to RuntimeError", async () => {
    await expect(
      Effect.runPromise(readRunRecordEffect(rootDir, "local", "missing")),
    ).rejects.toMatchObject({
      _tag: "RuntimeError",
      message: expect.stringContaining("Run record not found"),
    });
  });
});
