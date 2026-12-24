import { existsSync } from "node:fs";
import { join } from "node:path";
import { assertProfileManifest, assertProfileState } from "./profiles.js";
import { Effect } from "effect";
import {
  parseDuration,
  taskArtifactPaths,
  type Plan,
  type RuntimeTarget,
  type Task,
} from "./plan.js";
import {
  createActionTimer,
  readActionResult,
  type ActionExecutionMetadata,
} from "./action-result.js";
import type { RuntimeDriver } from "../runtime/driver.js";
import { runtimeLayout } from "../runtime/layout.js";
import {
  statePath,
  readState,
  writeState,
  removeState,
  type DeploymentState,
} from "../runtime/state.js";
import {
  manifestFromBuildResult,
  writeBuildManifest,
  readBuildManifest,
  type BuildManifest,
} from "../runtime/build-manifest.js";
import { EventStore, commandMetadata, instrumentOperation, type EventScope } from "./events.js";
import { RuntimeError } from "./errors.js";
import {
  supportsArtifacts,
  supportsBuild,
  supportsInplaceExec,
  supportsJob,
  supportsRender,
  supportsStart,
  supportsStatus,
  supportsStop,
  supportsLogs,
} from "../runtime/driver.js";
import type {
  Artifact,
  BuildableDriver,
  CommandResult,
  RenderableDriver,
  RuntimeOperationInput,
  StartableDriver,
  StatusDriver,
  StoppableDriver,
} from "../runtime/driver.js";
import type { ExecutionPlan } from "../orchestration/execution-plan.js";
import { actionCommand } from "./action-command.js";
import {
  isolatedActionIdentity,
  startIsolatedAction,
  type TaskExecutionOptions,
} from "./isolated-action.js";
export { actionCommand } from "./action-command.js";

export interface TaskResult extends ActionExecutionMetadata {
  exitCode: number;
  outputDir: string;
  durationMs: number;
  stdout?: string;
  stderr?: string;
  cleanupFailed?: boolean;
  artifacts?: Array<{ path: string; sizeBytes: number; localPath: string }>;
}

export type TaskSnapshot = Omit<TaskResult, "exitCode"> & { exitCode?: number };

export function shouldRunCleanup(policy: Task["cleanup"], exitCode: number): boolean {
  return policy === "always" || (policy === "on-success" && exitCode === 0);
}

/** Driver surface required to deploy a target and run tasks against it. */
type LifecycleCapableDriver = RuntimeDriver &
  RenderableDriver &
  BuildableDriver &
  StartableDriver &
  StoppableDriver &
  StatusDriver;

/** Inputs every driver operation receives for a single task run. */
interface TaskRunContext {
  readonly rootDir: string;
  readonly outputDir: string;
  readonly plan: Plan;
  readonly target: RuntimeTarget;
  readonly deploymentId: string;
  readonly executionPlan?: ExecutionPlan;
  readonly isolated?: boolean;
}

interface TaskCommandInput extends RuntimeOperationInput {
  readonly state: DeploymentState;
  readonly buildManifest: BuildManifest;
}

interface ResolvedDeployment {
  state: DeploymentState;
  buildManifest: ReturnType<typeof readBuildManifest>;
}

function ensureDriverCapabilities(
  driver: RuntimeDriver,
  requiresArtifacts: boolean,
): Effect.Effect<LifecycleCapableDriver, RuntimeError> {
  if (!supportsJob(driver) && !supportsInplaceExec(driver)) {
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driver.id}" does not support command execution`,
      }),
    );
  }

  if (requiresArtifacts && !supportsArtifacts(driver)) {
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driver.id}" does not support artifact collection`,
      }),
    );
  }

  if (!supportsRender(driver) || !supportsBuild(driver) || !supportsStart(driver)) {
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driver.id}" does not support lifecycle.build and lifecycle.start`,
      }),
    );
  }
  if (!supportsStop(driver) || !supportsStatus(driver)) {
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driver.id}" does not support lifecycle.stop and status.read`,
      }),
    );
  }
  const capable: LifecycleCapableDriver = driver;
  return Effect.succeed(capable);
}

function buildAndStartDeployment(
  driverOps: LifecycleCapableDriver,
  context: TaskRunContext,
  store: EventStore,
  scope: EventScope,
): Effect.Effect<ResolvedDeployment, RuntimeError, EventStore> {
  return Effect.gen(function* () {
    const targetName = context.target.name;
    const generated = yield* driverOps.render(context);
    yield* store.emit("files.generated", { rootDir: context.rootDir, files: generated }, scope);
    const buildResult = yield* instrumentOperation(
      store,
      scope,
      "build",
      { rootDir: context.rootDir },
      driverOps.build(context),
    );
    const manifest = manifestFromBuildResult({
      rootDir: context.rootDir,
      targetName,
      driver: driverOps.id,
      deploymentId: context.deploymentId,
      buildResult,
      contentId: buildResult.digest ?? context.deploymentId,
      provider: {
        ...buildResult.provider,
        ...(context.plan.profile
          ? { "biodome.profileFingerprint": context.plan.profile.fingerprint }
          : {}),
      },
    });
    writeBuildManifest(context.rootDir, targetName, manifest);
    const newState = yield* instrumentOperation(
      store,
      scope,
      "start",
      { rootDir: context.rootDir, build: true },
      driverOps.start({ ...context, buildManifest: manifest }),
    );
    writeState(context.rootDir, targetName, {
      ...newState,
      profileFingerprint: context.plan.profile?.fingerprint,
    });
    return {
      state: readState(context.rootDir, targetName, context.deploymentId, driverOps.id),
      buildManifest: readBuildManifest(
        context.rootDir,
        targetName,
        context.deploymentId,
        driverOps.id,
      ),
    };
  });
}

function ensureDeployed(
  driverOps: LifecycleCapableDriver,
  context: TaskRunContext,
  store: EventStore,
  scope: EventScope,
): Effect.Effect<ResolvedDeployment, RuntimeError, EventStore> {
  const targetName = context.target.name;
  if (!existsSync(statePath(context.rootDir, targetName))) {
    return buildAndStartDeployment(driverOps, context, store, scope);
  }
  return Effect.gen(function* () {
    const existing = readState(context.rootDir, targetName, context.deploymentId, driverOps.id);
    yield* assertProfileState(context.plan, existing);
    const st = yield* instrumentOperation(
      store,
      scope,
      "status",
      {},
      driverOps.status({ ...context, state: existing }),
    );
    if (st.state === "running") {
      const manifest = readBuildManifest(
        context.rootDir,
        targetName,
        context.deploymentId,
        driverOps.id,
      );
      yield* assertProfileManifest(context.plan, manifest);
      return {
        state: existing,
        buildManifest: manifest,
      };
    }
    yield* instrumentOperation(
      store,
      scope,
      "stop",
      { rootDir: context.rootDir },
      driverOps.stop({ ...context, state: existing }),
    );
    removeState(context.rootDir, targetName);
    return yield* buildAndStartDeployment(driverOps, context, store, scope);
  });
}

function createCommandRunner(
  driverOps: LifecycleCapableDriver,
  commandInput: TaskCommandInput,
  timeoutMs: number,
  store: EventStore,
  scope: EventScope,
): (
  command: string[],
  artifactPaths?: string[],
  validationCommands?: string[][],
) => Effect.Effect<CommandResult, RuntimeError, EventStore> {
  return (command, artifactPaths, validationCommands) => {
    if (supportsJob(driverOps)) {
      return instrumentOperation(
        store,
        scope,
        "job",
        commandMetadata(command),
        driverOps.runJob({
          ...commandInput,
          command,
          validationCommands,
          timeoutMs,
          artifactPaths,
        }),
      );
    }
    if (supportsInplaceExec(driverOps)) {
      return instrumentOperation(
        store,
        scope,
        "exec",
        commandMetadata(command),
        driverOps.exec({ ...commandInput, command, timeoutMs, artifactPaths }),
      );
    }
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driverOps.id}" does not support command execution`,
      }),
    );
  };
}

function collectTaskArtifacts(
  driver: RuntimeDriver,
  commandInput: TaskCommandInput,
  paths: string[],
  bestEffort = false,
  onCollected?: (artifact: Artifact) => void,
): Effect.Effect<Artifact[], RuntimeError, EventStore> {
  if (!supportsArtifacts(driver)) {
    return Effect.fail(
      new RuntimeError({
        message: `Driver "${driver.id}" does not support artifact collection`,
      }),
    );
  }
  return Effect.gen(function* () {
    const store = yield* EventStore;
    const collected: Artifact[] = [];
    const failures: string[] = [];
    for (const path of paths) {
      const result = yield* Effect.result(
        driver.collectArtifacts({
          ...commandInput,
          paths: [path],
          artifactDir: join(commandInput.outputDir, "artifacts", store.runId),
        }),
      );
      if (result._tag === "Failure") {
        failures.push(result.failure.message);
        yield* store.emit("artifact.failed", { path, error: result.failure.message });
      } else {
        for (const artifact of result.success) {
          collected.push(artifact);
          onCollected?.(artifact);
          yield* store.emit("artifact.collected", artifact);
        }
      }
    }
    if (!bestEffort && failures.length > 0)
      return yield* new RuntimeError({ message: failures.join("; "), artifacts: collected });
    return collected;
  });
}

function createCleanupEffect(
  context: TaskRunContext,
  driver: RuntimeDriver,
): Effect.Effect<void, RuntimeError, EventStore> {
  return Effect.gen(function* () {
    const store = yield* EventStore;
    const scope: EventScope = {
      runId: store.runId,
      target: context.target.name,
      provider: driver.id,
    };
    const stateDir = context.isolated ? context.outputDir : undefined;
    if (
      supportsStop(driver) &&
      existsSync(statePath(context.rootDir, context.target.name, stateDir))
    ) {
      try {
        const validatedState = readState(
          context.rootDir,
          context.target.name,
          context.deploymentId,
          driver.id,
          stateDir,
        );
        yield* instrumentOperation(
          store,
          scope,
          "stop",
          { rootDir: context.rootDir },
          driver.stop({ ...context, state: validatedState }),
        );
      } catch (readError) {
        return yield* new RuntimeError({
          message: `Cannot validate ${context.isolated ? "isolated " : ""}cleanup state: ${String(readError)}`,
        });
      }
    }
    removeState(context.rootDir, context.target.name, stateDir);
  });
}

function suppressCleanupFailure(
  cleanup: Effect.Effect<void, RuntimeError, EventStore>,
  taskName: string,
  target: string,
  onFailure: () => void,
): Effect.Effect<void, never, EventStore> {
  return cleanup.pipe(
    Effect.tap(() =>
      Effect.gen(function* () {
        const store = yield* EventStore;
        yield* store.emit("cleanup.completed", { target });
      }),
    ),
    Effect.catch((cleanupError) =>
      Effect.gen(function* () {
        onFailure();
        const store = yield* EventStore;
        yield* store.emit("cleanup.failed", { target, error: cleanupError.message });
        yield* Effect.logWarning(
          `Task cleanup failed for "${taskName}": ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`,
        );
      }),
    ),
  );
}

function applyCleanupPolicy(
  effect: Effect.Effect<TaskResult, unknown, EventStore>,
  runCleanup: () => Effect.Effect<void, never, EventStore>,
  policy: Task["cleanup"],
): Effect.Effect<TaskResult, RuntimeError, EventStore> {
  return effect.pipe(
    Effect.mapError((error) =>
      error instanceof RuntimeError ? error : new RuntimeError({ message: String(error) }),
    ),
    Effect.tap((result) => {
      if (shouldRunCleanup(policy, result.exitCode)) {
        return runCleanup();
      }
      return Effect.void;
    }),
    Effect.catch((error) => {
      if (policy === "always") {
        return runCleanup().pipe(Effect.andThen(Effect.fail(error)));
      }
      return Effect.fail(error);
    }),
  );
}

export function executeTask(
  rootDir: string,
  plan: Plan,
  driver: RuntimeDriver,
  executionPlan?: ExecutionPlan,
  onPhase?: (phase: string, snapshot?: TaskSnapshot) => Effect.Effect<void, RuntimeError>,
  options: TaskExecutionOptions = {},
): Effect.Effect<TaskResult, RuntimeError, EventStore> {
  const deployment = plan.deployment;
  const task = deployment?.task;
  if (!deployment || !task) {
    return Effect.fail(new RuntimeError({ message: "No task declared in plan" }));
  }
  if (options.isolated && driver.id !== "microvm") {
    return Effect.fail(
      new RuntimeError({ message: "Isolated actions currently require the microvm runtime" }),
    );
  }

  const target = deployment.target;
  const artifactPaths = taskArtifactPaths(task);
  const targetName = target.name;
  let outputDir = runtimeLayout(rootDir, targetName).host.root;
  const timer = createActionTimer();
  let context: TaskRunContext = {
    rootDir,
    outputDir,
    plan,
    target,
    deploymentId: deployment.deploymentId,
    executionPlan,
  };
  let ownsIsolated = false;
  let evidenceInput: TaskCommandInput | undefined;
  let collectionAttempted = false;
  let cleanupFailed = false;
  let cleanupFinished = false;
  let collectedArtifacts: Artifact[] = [];
  const rememberArtifact = (artifact: Artifact) => {
    collectedArtifacts.push(artifact);
  };
  let metadata: ActionExecutionMetadata = {};
  let resultAttempted = false;
  const readResult = (artifacts: readonly Artifact[], strict: boolean) =>
    Effect.gen(function* () {
      if (!task.result || resultAttempted) return;
      resultAttempted = true;
      const store = yield* EventStore;
      const artifact = artifacts.find((candidate) => candidate.path === task.result);
      const parsed = yield* Effect.result(
        Effect.try({
          try: () => {
            if (!artifact) throw new Error("result file was not collected");
            return readActionResult(
              artifact.localPath,
              join(outputDir, "artifacts", store.runId),
              store.runId,
            );
          },
          catch: (error) =>
            new RuntimeError({
              message: `Invalid action result "${task.result}": ${String(error)}`,
            }),
        }),
      );
      if (parsed._tag === "Success") metadata = parsed.success;
      else {
        metadata = { resultError: parsed.failure.message };
        if (strict) return yield* parsed.failure;
      }
    });
  const snapshotLogs = () =>
    Effect.gen(function* () {
      if (!evidenceInput || !supportsLogs(driver) || supportsJob(driver)) return;
      const processes = plan.runtime.processes.filter((process) => process.mode === "daemon");
      if (processes.length === 0) return;
      const store = yield* EventStore;
      for (const processName of [undefined, ...processes.map((process) => process.name)]) {
        yield* instrumentOperation(
          store,
          { runId: store.runId, target: targetName, provider: driver.id },
          "logs",
          { processName },
          driver.logs({ ...evidenceInput, processName, follow: false }),
        ).pipe(Effect.ignore);
      }
    });
  const phase = (value: string, snapshot?: TaskSnapshot) =>
    Effect.gen(function* () {
      timer.phase(value);
      const store = yield* EventStore;
      yield* store.emit(
        "action.phase",
        { phase: value, action: task.name },
        { runId: store.runId, target: targetName, provider: driver.id },
      );
      if (onPhase) yield* onPhase(value, snapshot);
    });

  const runEffect = Effect.gen(function* () {
    yield* phase("preparing");

    const driverOps = yield* ensureDriverCapabilities(driver, artifactPaths.length > 0);
    const timeoutSeconds = parseDuration(task.timeout);
    const timeoutMs = timeoutSeconds * 1000;
    const store = yield* EventStore;
    const cmd = actionCommand(task, store.runId);
    if (options.isolated) {
      const identity = isolatedActionIdentity(rootDir, targetName, store.runId);
      outputDir = identity.outputDir;
      context = { ...context, ...identity, isolated: true };
    }
    const scope: EventScope = {
      runId: store.runId,
      target: targetName,
      provider: driver.id,
    };

    yield* store.emit(
      "task.started",
      {
        target: targetName,
        driver: driver.id,
        task: task.name,
      },
      scope,
    );

    const deployed = yield* options.isolated
      ? instrumentOperation(
          store,
          scope,
          "start",
          { isolated: true, deploymentId: context.deploymentId },
          startIsolatedAction(context, driverOps, () => {
            ownsIsolated = true;
          }),
        )
      : ensureDeployed(driverOps, context, store, scope);
    yield* phase("ready");
    yield* store.emit(
      "environment.ready",
      {
        imageRef: deployed.buildManifest.imageRef,
        digest: deployed.buildManifest.digest,
        deploymentId: context.deploymentId,
        isolated: Boolean(options.isolated),
      },
      scope,
    );
    const commandInput: TaskCommandInput = {
      ...context,
      state: deployed.state,
      buildManifest: deployed.buildManifest,
    };
    evidenceInput = commandInput;
    yield* phase("executing");
    const runCommand = createCommandRunner(driverOps, commandInput, timeoutMs, store, scope);

    const usesOneShotJob = supportsJob(driverOps);
    const validationCommands = task.validationCommands ?? [];
    const execResult = yield* runCommand(
      cmd,
      artifactPaths,
      usesOneShotJob ? validationCommands : undefined,
    );

    const durationMs = timer.snapshot().totalMs;

    if (execResult.timedOut) {
      yield* store.emit(
        "task.failed",
        {
          target: targetName,
          driver: driver.id,
          task: task.name,
          durationMs,
          error: `timed out after ${task.timeout}`,
        },
        scope,
      );
      return yield* Effect.fail(
        new RuntimeError({
          message: `Task "${task.name}" timed out after ${task.timeout}`,
          exitCode: execResult.exitCode,
          timedOut: true,
        }),
      );
    }

    if (execResult.exitCode !== 0) {
      yield* store.emit(
        "task.failed",
        {
          target: targetName,
          driver: driver.id,
          task: task.name,
          durationMs,
          exitCode: execResult.exitCode,
          error: `exit code ${execResult.exitCode}`,
        },
        scope,
      );
      return yield* Effect.fail(
        new RuntimeError({
          message: `Task "${task.name}" failed with exit code ${execResult.exitCode}`,
          exitCode: execResult.exitCode,
        }),
      );
    }

    for (const validationCommand of usesOneShotJob ? [] : validationCommands) {
      yield* phase("validating");
      const validation = yield* runCommand(validationCommand);
      if (validation.timedOut || validation.exitCode !== 0) {
        const reason = validation.timedOut
          ? `validation timed out: ${validationCommand.join(" ")}`
          : `validation failed with exit code ${validation.exitCode}: ${validationCommand.join(" ")}`;
        yield* store.emit(
          "task.failed",
          {
            target: targetName,
            driver: driver.id,
            task: task.name,
            durationMs: timer.snapshot().totalMs,
            exitCode: validation.exitCode,
            error: reason,
          },
          scope,
        );
        return yield* Effect.fail(
          new RuntimeError({
            message: reason,
            exitCode: validation.exitCode,
            timedOut: validation.timedOut,
          }),
        );
      }
    }

    let taskArtifacts: Artifact[] | undefined;
    if (artifactPaths.length > 0) {
      yield* phase("collecting");
      collectionAttempted = true;
      taskArtifacts = yield* collectTaskArtifacts(
        driver,
        commandInput,
        artifactPaths,
        false,
        rememberArtifact,
      );
      collectedArtifacts = taskArtifacts;
    }
    yield* readResult(collectedArtifacts, true);

    yield* store.emit(
      "task.completed",
      {
        target: targetName,
        driver: driver.id,
        task: task.name,
        durationMs,
        exitCode: execResult.exitCode,
        artifacts: taskArtifacts,
      },
      scope,
    );
    yield* snapshotLogs();

    return {
      exitCode: execResult.exitCode,
      outputDir,
      artifacts: taskArtifacts,
      ...metadata,
      durationMs: timer.snapshot().totalMs,
      stdout: execResult.stdout,
      stderr: execResult.stderr,
    };
  });

  const withEvidence = runEffect.pipe(
    Effect.catch((cause) =>
      Effect.gen(function* () {
        const error =
          cause instanceof RuntimeError ? cause : new RuntimeError({ message: String(cause) });
        let artifacts = error.artifacts ? [...error.artifacts] : [...collectedArtifacts];
        if (evidenceInput && !collectionAttempted && artifactPaths.length > 0) {
          yield* phase("collecting");
          collectionAttempted = true;
          artifacts = yield* collectTaskArtifacts(
            driver,
            evidenceInput,
            artifactPaths,
            true,
            rememberArtifact,
          );
        }
        collectedArtifacts = artifacts;
        yield* readResult(artifacts, false);
        yield* snapshotLogs();
        yield* phase(error.timedOut ? "timed-out" : "failed");
        return yield* new RuntimeError({
          message: error.message,
          command: error.command,
          exitCode: error.exitCode,
          timedOut: error.timedOut,
          artifacts,
          ...metadata,
        });
      }),
    ),
  );

  const cleanup = Effect.suspend(() =>
    options.isolated && !ownsIsolated ? Effect.void : createCleanupEffect(context, driver),
  );
  const runCleanup = () =>
    Effect.suspend(() =>
      cleanupFinished
        ? Effect.void
        : phase("cleaning-up").pipe(
            Effect.ignore,
            Effect.andThen(
              suppressCleanupFailure(cleanup, task.name, targetName, () => {
                cleanupFailed = true;
              }),
            ),
            Effect.tap(() =>
              Effect.sync(() => {
                cleanupFinished = true;
              }),
            ),
          ),
    );
  return applyCleanupPolicy(
    withEvidence,
    runCleanup,
    options.isolated ? "always" : task.cleanup,
  ).pipe(
    Effect.onInterrupt(() =>
      Effect.gen(function* () {
        const remaining = artifactPaths.filter(
          (path) => !collectedArtifacts.some((artifact) => artifact.path === path),
        );
        if (evidenceInput && remaining.length > 0) {
          yield* phase("collecting").pipe(Effect.ignore);
          collectionAttempted = true;
          yield* collectTaskArtifacts(
            driver,
            evidenceInput,
            remaining,
            true,
            rememberArtifact,
          ).pipe(Effect.orElseSucceed(() => []));
        }
        yield* readResult(collectedArtifacts, false).pipe(Effect.ignore);
        yield* snapshotLogs().pipe(Effect.ignore);
        if (options.isolated || task.cleanup === "always") yield* runCleanup();
        const timings = timer.snapshot();
        yield* phase("interrupted", {
          outputDir,
          durationMs: timings.totalMs,
          timings,
          artifacts: collectedArtifacts,
          cleanupFailed,
          ...metadata,
        }).pipe(Effect.ignore);
      }),
    ),
    Effect.map((result) => {
      const timings = timer.snapshot();
      return { ...result, durationMs: timings.totalMs, timings, cleanupFailed };
    }),
    Effect.mapError(
      (error) =>
        new RuntimeError({
          message: error.message,
          command: error.command,
          exitCode: error.exitCode,
          timedOut: error.timedOut,
          artifacts: error.artifacts,
          result: error.result,
          resultError: error.resultError,
          timings: timer.snapshot(),
          cleanupFailed,
        }),
    ),
  );
}
