import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { Effect } from "effect";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createEnvironment, downWorkflow, withEnvironment } from "../environment.js";
import { buildTargetPlan } from "../builder/index.js";
import { capabilitiesOf } from "../core/capabilities.js";
import { RuntimeError } from "../core/errors.js";
import { NoOpEventStoreLive } from "../core/events.js";
import { profileTargetName } from "../core/profiles.js";
import { registerDriver } from "../runtime/registry.js";
import { readState, removeState, statePath, writeState } from "../runtime/state.js";
import type {
  AvailableDriver,
  BuildableDriver,
  ExecutableDriver,
  ExecInput,
  RenderableDriver,
  RuntimeDriver,
  StartableDriver,
  StoppableDriver,
} from "../runtime/driver.js";

type FakeDriver = RuntimeDriver &
  RenderableDriver &
  AvailableDriver &
  BuildableDriver &
  StartableDriver &
  StoppableDriver &
  ExecutableDriver;

let nextDriver = 0;

function makeDriver(overrides: Partial<FakeDriver> = {}) {
  const id = `environment-fake-${++nextDriver}`;
  const calls = {
    ensureAvailable: vi.fn(),
    render: vi.fn(),
    build: vi.fn(),
    start: vi.fn(),
    stop: vi.fn(),
    exec: vi.fn(),
  };
  const base: FakeDriver = {
    id,
    capabilities: capabilitiesOf(
      "lifecycle.build",
      "lifecycle.start",
      "lifecycle.stop",
      "exec.inplace",
    ),
    ensureAvailable: () =>
      Effect.sync(() => {
        calls.ensureAvailable();
      }),
    render: () =>
      Effect.sync(() => {
        calls.render();
        return [];
      }),
    build: (input) =>
      Effect.sync(() => {
        calls.build(input);
        return { imageRef: `sha256:${"a".repeat(64)}`, digest: `sha256:${"a".repeat(64)}` };
      }),
    start: (input) =>
      Effect.sync(() => {
        calls.start(input);
        return {
          driver: id,
          deploymentId: input.deploymentId,
          resourceIds: {},
          createdAt: new Date().toISOString(),
        };
      }),
    stop: (input) =>
      Effect.sync(() => {
        calls.stop(input);
      }),
    exec: (input) =>
      Effect.sync(() => {
        calls.exec(input);
        return {
          exitCode: 0,
          stdout: `ran ${input.command.join(" ")}`,
          stderr: "",
          durationMs: 3,
        };
      }),
    ...overrides,
  };
  registerDriver(id, async () => base);
  return { id, driver: base, calls };
}

function writeFile(root: string, path: string, content: string) {
  const target = join(root, path);
  mkdirSync(dirname(target), { recursive: true });
  writeFileSync(target, content);
}

function createProject(driverId: string) {
  const root = mkdtempSync(join(tmpdir(), "biodome-environment-"));
  writeFile(root, ".biodome/config.json", JSON.stringify({ project: { name: "env-project" } }));
  writeFile(
    root,
    ".biodome/targets/local.mjs",
    `export default ctx => ctx.useRuntime("${driverId}");`,
  );
  return root;
}

describe("programmable target lifecycle", () => {
  let roots: string[] = [];
  const project = (driverId: string) => {
    const root = createProject(driverId);
    roots.push(root);
    return root;
  };

  afterEach(() => {
    for (const root of roots) rmSync(root, { recursive: true, force: true });
    roots = [];
  });

  it("builds, starts, executes in place, and destroys its own deployment", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const environment = await createEnvironment({ project: root, target: "local" });

    expect(environment.project).toBe(root);
    expect(environment.rootDir).toBe(root);
    expect(environment.target).toBe("local");
    expect(environment.scopedTarget).toBe("local");
    expect(environment.profile).toBeUndefined();
    expect(environment.driver).toBe(id);
    expect(environment.owned).toBe(true);
    expect(calls.ensureAvailable).toHaveBeenCalledOnce();
    expect(calls.render).toHaveBeenCalledOnce();
    expect(calls.build).toHaveBeenCalledOnce();
    expect(calls.start).toHaveBeenCalledOnce();
    expect(existsSync(statePath(root, "local"))).toBe(true);

    const result = await environment.exec(["echo", "hello"], { timeoutMs: 2500 });
    expect(result).toMatchObject({ exitCode: 0, stdout: "ran echo hello", stderr: "" });
    expect(calls.exec).toHaveBeenCalledOnce();
    expect(calls.exec.mock.calls[0][0]).toMatchObject({
      command: ["echo", "hello"],
      timeoutMs: 2500,
    });

    await environment.destroy();
    expect(calls.stop).toHaveBeenCalledOnce();
    expect(existsSync(statePath(root, "local"))).toBe(false);

    await environment.destroy();
    expect(calls.stop).toHaveBeenCalledOnce();
    await expect(environment.exec(["true"])).rejects.toThrow(/has been destroyed/);
  });

  it("rejects existing running deployment state without touching it", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const plan = await buildTargetPlan(root, "local");
    const deploymentId = plan.deployment!.deploymentId;
    writeState(root, "local", {
      driver: id,
      deploymentId,
      resourceIds: { keep: "me" },
      createdAt: new Date().toISOString(),
      status: "running",
    });
    const before = readFileSync(statePath(root, "local"), "utf8");

    await expect(createEnvironment({ project: root, target: "local" })).rejects.toThrow(
      /already has deployment state/,
    );
    expect(calls.ensureAvailable).not.toHaveBeenCalled();
    expect(calls.render).not.toHaveBeenCalled();
    expect(calls.build).not.toHaveBeenCalled();
    expect(calls.start).not.toHaveBeenCalled();
    expect(calls.stop).not.toHaveBeenCalled();
    expect(readFileSync(statePath(root, "local"), "utf8")).toBe(before);
  });

  it("rolls back a partially started deployment after start failure", async () => {
    const setup = makeDriver();
    const id = setup.id;
    const root = project(id);
    let failed = false;
    const { driver } = makeDriver({});
    // Re-register the same id with a start that persists partial state before failing.
    const failingStart = vi.fn((input) => {
      writeState(input.rootDir, input.target.name, {
        driver: id,
        deploymentId: input.deploymentId,
        resourceIds: { partial: "yes" },
        createdAt: new Date().toISOString(),
      });
      failed = true;
      return Effect.fail(new RuntimeError({ message: "start exploded" }));
    });
    registerDriver(id, async () => ({
      ...driver,
      id,
      start: failingStart as unknown as FakeDriver["start"],
      stop: vi.fn(() => Effect.succeed(undefined)) as unknown as FakeDriver["stop"],
    }));
    // Recreate project target id uses same driver id.
    rmSync(root, { recursive: true, force: true });
    const fresh = project(id);

    await expect(createEnvironment({ project: fresh, target: "local" })).rejects.toThrow(
      /start exploded/,
    );
    expect(failed).toBe(true);
    expect(existsSync(statePath(fresh, "local"))).toBe(false);
  });

  it("reports rollback failure and retains state for retry", async () => {
    const id = `environment-fake-${++nextDriver}`;
    const root = project(id);
    const stop = vi.fn(() => Effect.fail(new RuntimeError({ message: "stop exploded" })));
    let attempts = 0;
    const start = vi.fn((input: ExecInput) => {
      attempts += 1;
      writeState(input.rootDir, input.target.name, {
        driver: id,
        deploymentId: input.deploymentId,
        resourceIds: { partial: "yes" },
        createdAt: new Date().toISOString(),
      });
      return Effect.fail(new RuntimeError({ message: "start exploded" }));
    });
    registerDriver(id, async () => ({
      id,
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "exec.inplace",
      ),
      ensureAvailable: () => Effect.void,
      render: () => Effect.succeed([]),
      build: () => Effect.succeed({ digest: `sha256:${"b".repeat(64)}` }),
      start: start as unknown as FakeDriver["start"],
      stop: stop as unknown as FakeDriver["stop"],
      exec: () => Effect.succeed({ exitCode: 0, stdout: "", stderr: "", durationMs: 0 }),
    }));

    await expect(createEnvironment({ project: root, target: "local" })).rejects.toThrow(
      /start exploded.*rollback also failed.*stop exploded/s,
    );
    expect(attempts).toBe(1);
    expect(stop).toHaveBeenCalledOnce();
    expect(existsSync(statePath(root, "local"))).toBe(true);
  });

  it("withEnvironment returns the callback result and cleans up", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const result = await withEnvironment(
      { project: root, target: "local" },
      async (environment) => {
        expect(environment.owned).toBe(true);
        return (await environment.exec(["pwd"])).stdout;
      },
    );
    expect(result).toBe("ran pwd");
    expect(calls.start).toHaveBeenCalledOnce();
    expect(calls.stop).toHaveBeenCalledOnce();
    expect(existsSync(statePath(root, "local"))).toBe(false);
  });

  it("withEnvironment cleans up and preserves a callback error", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const failure = new Error("callback failed");
    await expect(
      withEnvironment({ project: root, target: "local" }, async () => {
        throw failure;
      }),
    ).rejects.toBe(failure);
    expect(calls.stop).toHaveBeenCalledOnce();
    expect(existsSync(statePath(root, "local"))).toBe(false);
  });

  it("withEnvironment reports both callback and cleanup failures", async () => {
    const { id } = makeDriver();
    const root = project(id);
    const stop = vi.fn(() => Effect.fail(new RuntimeError({ message: "cleanup exploded" })));
    registerDriver(id, async () => ({
      id,
      capabilities: capabilitiesOf(
        "lifecycle.build",
        "lifecycle.start",
        "lifecycle.stop",
        "exec.inplace",
      ),
      ensureAvailable: () => Effect.void,
      render: () => Effect.succeed([]),
      build: () => Effect.succeed({ digest: `sha256:${"c".repeat(64)}` }),
      start: (input: ExecInput) =>
        Effect.succeed({
          driver: id,
          deploymentId: input.deploymentId,
          resourceIds: {},
          createdAt: new Date().toISOString(),
        }),
      stop: stop as unknown as FakeDriver["stop"],
      exec: () => Effect.succeed({ exitCode: 0, stdout: "", stderr: "", durationMs: 0 }),
    }));

    const failure = new Error("callback exploded");
    const error = await withEnvironment({ project: root, target: "local" }, async () => {
      throw failure;
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(AggregateError);
    expect((error as AggregateError).errors).toEqual([failure, expect.any(RuntimeError)]);
    expect((error as Error).message).toMatch(/callback exploded.*cleanup exploded/s);
    expect(stop).toHaveBeenCalledOnce();
  });

  it("rejects stale handles after an external down/up reuses the deployment id", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const first = await createEnvironment({ project: root, target: "local" });
    const deploymentId = first.deploymentId;
    const firstState = readState(root, "local", deploymentId, id);
    expect(typeof firstState.ownerToken).toBe("string");

    await Effect.runPromise(
      downWorkflow(root, "local").pipe(Effect.provide(NoOpEventStoreLive("external-down"))),
    );
    expect(calls.stop).toHaveBeenCalledTimes(1);

    const second = await createEnvironment({ project: root, target: "local" });
    expect(second.deploymentId).toBe(deploymentId);
    const secondState = readState(root, "local", deploymentId, id);
    expect(typeof secondState.ownerToken).toBe("string");
    expect(secondState.ownerToken).not.toBe(firstState.ownerToken);

    await expect(first.destroy()).rejects.toThrow(/ownership mismatch/);
    expect(calls.stop).toHaveBeenCalledTimes(1);
    await expect(first.exec(["echo", "stale"])).rejects.toThrow(/ownership mismatch/);
    expect(calls.exec).not.toHaveBeenCalled();

    await expect(second.exec(["echo", "fresh"])).resolves.toMatchObject({
      stdout: "ran echo fresh",
    });
    await second.destroy();
    expect(calls.stop).toHaveBeenCalledTimes(2);
    expect(existsSync(statePath(root, "local"))).toBe(false);
  });

  it("rejects exec when deployment state is missing or owned without a token", async () => {
    const { id, calls } = makeDriver();
    const root = project(id);
    const environment = await createEnvironment({ project: root, target: "local" });

    removeState(root, "local");
    await expect(environment.exec(["true"])).rejects.toThrow(/No deployment state found/);
    expect(calls.exec).not.toHaveBeenCalled();

    writeState(root, "local", {
      driver: id,
      deploymentId: environment.deploymentId,
      resourceIds: {},
      createdAt: new Date().toISOString(),
    });
    await expect(environment.destroy()).rejects.toThrow(/ownership mismatch/);
    await expect(environment.exec(["true"])).rejects.toThrow(/ownership mismatch/);
    expect(calls.stop).not.toHaveBeenCalled();
    expect(calls.exec).not.toHaveBeenCalled();
  });

  it("scopes profile environments to the profile namespace and propagates exec failures", async () => {
    const exec = vi.fn((input: ExecInput) =>
      Effect.succeed({
        exitCode: 7,
        stdout: "",
        stderr: "failed",
        durationMs: 1,
        timedOut: input.command[0] === "timeout",
      }),
    );
    const { id } = makeDriver({ exec });
    const root = project(id);
    writeFile(root, ".biodome/profiles/qa.json", "{}");

    const environment = await createEnvironment({ project: root, target: "local", profile: "qa" });
    expect(environment.target).toBe("local");
    expect(environment.profile).toBe("qa");
    expect(environment.scopedTarget).toBe(profileTargetName("local", "qa"));
    expect(environment.scopedTarget).not.toBe("local");
    expect(existsSync(statePath(root, environment.scopedTarget))).toBe(true);
    expect(existsSync(statePath(root, "local"))).toBe(false);

    await expect(environment.exec(["false"])).rejects.toMatchObject({ exitCode: 7 });
    await expect(environment.exec(["timeout"])).rejects.toThrow("Command timed out");
    expect(exec).toHaveBeenCalledTimes(2);

    await environment.destroy();
    expect(existsSync(statePath(root, environment.scopedTarget))).toBe(false);
  });
});
