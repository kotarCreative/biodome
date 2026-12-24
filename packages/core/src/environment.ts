import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { Effect } from "effect";
import { buildTargetPlanEffect } from "./builder/index.js";
import type { Plan, RuntimeTarget } from "./core/plan.js";
import { PlanError, RuntimeError } from "./core/errors.js";
import type { SandboxError } from "./core/errors.js";
import {
  EventStore,
  NoOpEventStoreLive,
  commandMetadata,
  instrumentOperation,
  type EventScope,
} from "./core/events.js";
import { assertProfileManifest, assertProfileState, emitProfileResolved } from "./core/profiles.js";
import { runtimeLayout, type RuntimeLayout } from "./runtime/layout.js";
import { getDriver } from "./runtime/registry.js";
import {
  supportsAvailability,
  supportsBuild,
  supportsInplaceExec,
  supportsLogs,
  supportsRender,
  supportsRestart,
  supportsShell,
  supportsStart,
  supportsStatus,
  supportsStop,
  supportsTargetValidation,
} from "./runtime/driver.js";
import type { CommandResult, RuntimeDriver } from "./runtime/driver.js";
import {
  manifestFromBuildResult,
  readBuildManifest,
  writeBuildManifest,
  type BuildManifest,
} from "./runtime/build-manifest.js";
import { readState, removeState, statePath, writeState } from "./runtime/state.js";
import { preflightTargetCompatibility } from "./orchestration/compatibility.js";
import { providerProfile } from "./orchestration/compiler.js";

export interface TargetOperation {
  readonly rootDir: string;
  readonly plan: Plan;
  readonly target: RuntimeTarget;
  readonly driver: RuntimeDriver;
  readonly layout: RuntimeLayout;
  readonly deploymentId: string;
}

export interface TargetOperationDependencies {
  readonly buildTargetPlan: (
    rootDir: string,
    targetName: string,
    options?: { readonly dryRun?: boolean; readonly profile?: string },
  ) => Effect.Effect<Plan, SandboxError>;
  readonly getDriver: (id: string) => Effect.Effect<RuntimeDriver, SandboxError>;
}

export const liveTargetOperationDependencies: TargetOperationDependencies = {
  buildTargetPlan: buildTargetPlanEffect,
  getDriver,
};

export function createTargetOperation(
  rootDir: string,
  targetName: string,
  options: { readonly dryRun?: boolean; readonly profile?: string } = {},
  dependencies: TargetOperationDependencies = liveTargetOperationDependencies,
): Effect.Effect<TargetOperation, SandboxError> {
  return Effect.gen(function* () {
    const plan = yield* dependencies.buildTargetPlan(rootDir, targetName, options);
    const deployment = plan.deployment;
    // Target plans always carry deployment data; preserve a typed failure if that invariant changes.
    if (!deployment) {
      return yield* new PlanError({ message: `Target plan "${targetName}" has no deployment` });
    }
    const driver = yield* dependencies.getDriver(deployment.target.driver);
    yield* emitProfileResolved(plan);
    return {
      rootDir,
      plan,
      target: deployment.target,
      driver,
      layout: runtimeLayout(rootDir, deployment.target.name),
      deploymentId: deployment.deploymentId,
    };
  });
}

export function operationInput(operation: TargetOperation) {
  return {
    rootDir: operation.rootDir,
    outputDir: operation.layout.host.root,
    plan: operation.plan,
    target: operation.target,
    deploymentId: operation.deploymentId,
  };
}

/** Pass validated deployment state and the durable build manifest to an operation. */
function operationInputWithState(operation: TargetOperation) {
  const state = readState(
    operation.rootDir,
    operation.target.name,
    operation.deploymentId,
    operation.driver.id,
  );
  const buildManifest = readBuildManifest(
    operation.rootDir,
    operation.target.name,
    operation.deploymentId,
    operation.driver.id,
  );
  return { ...operationInput(operation), state, buildManifest };
}

function operationInputWithValidatedState(operation: TargetOperation) {
  return {
    ...operationInput(operation),
    state: readState(
      operation.rootDir,
      operation.target.name,
      operation.deploymentId,
      operation.driver.id,
    ),
  };
}

function persistBuildManifest(
  operation: TargetOperation,
  buildResult: { imageRef?: string; digest?: string; provider?: Readonly<Record<string, string>> },
): BuildManifest {
  const manifest = manifestFromBuildResult({
    rootDir: operation.rootDir,
    targetName: operation.target.name,
    driver: operation.driver.id,
    deploymentId: operation.deploymentId,
    buildResult,
    contentId: buildResult.digest ?? operation.deploymentId,
    provider: {
      ...buildResult.provider,
      ...(operation.plan.profile
        ? { "biodome.profileFingerprint": operation.plan.profile.fingerprint }
        : {}),
    },
  });
  writeBuildManifest(operation.rootDir, operation.target.name, manifest);
  return manifest;
}

function readCurrentBuildManifest(operation: TargetOperation): BuildManifest | undefined {
  try {
    return readBuildManifest(
      operation.rootDir,
      operation.target.name,
      operation.deploymentId,
      operation.driver.id,
    );
  } catch {
    return undefined;
  }
}

function planLoaded(
  operation: {
    plan: {
      project: string;
      build: { languageRequests: { name: string }[] };
      runtime: { services: { name: string }[]; processes: { name: string }[] };
    };
  },
  targetName: string,
) {
  return Effect.gen(function* () {
    const store = yield* EventStore;
    yield* store.emit("plan.loaded", {
      project: operation.plan.project,
      languages: operation.plan.build.languageRequests.map((language) => language.name),
      services: operation.plan.runtime.services.map((service) => service.name),
      processes: operation.plan.runtime.processes.map((process) => process.name),
      ...(targetName ? { target: targetName } : {}),
    });
  });
}

export function ensureTargetCompatible(
  operation: TargetOperation,
): Effect.Effect<void, RuntimeError, never> {
  const compatibility = preflightTargetCompatibility(
    operation.plan,
    providerProfile(operation.driver),
  );
  if (compatibility.compatible) return Effect.void;
  const details = compatibility.missing
    .map((issue) => `${issue.subject}${issue.reason ? ` (${issue.reason})` : ""}`)
    .join(", ");
  return Effect.fail(
    new RuntimeError({
      message: `Target "${operation.target.name}" is incompatible with provider "${operation.driver.id}": ${details}`,
    }),
  );
}

export function validateProviderTarget(operation: TargetOperation) {
  return supportsTargetValidation(operation.driver)
    ? operation.driver.validateTarget(operationInput(operation))
    : Effect.void;
}

function unsupported(driverId: string, operation: string): RuntimeError {
  return new RuntimeError({ message: `Driver "${driverId}" does not support ${operation}` });
}

export function eventScope(operation: TargetOperation, store: EventStore): EventScope {
  return {
    runId: store.runId,
    target: operation.target.name,
    provider: operation.driver.id,
  };
}

/** Shared render + immutable build persistence used by build/up/environment creation. */
export function renderAndBuild(
  operation: TargetOperation,
  store: EventStore,
  scope: EventScope,
  options: { readonly ensureAvailability: boolean },
) {
  return Effect.gen(function* () {
    const { driver } = operation;
    if (options.ensureAvailability) {
      if (!supportsAvailability(driver)) {
        return yield* unsupported(driver.id, "availability checks");
      }
      yield* driver.ensureAvailable(operation.target);
    }
    if (!supportsRender(driver)) {
      return yield* unsupported(driver.id, "lifecycle.build");
    }
    if (!supportsBuild(driver)) {
      return yield* unsupported(driver.id, "lifecycle.build");
    }
    yield* driver.render(operationInput(operation));
    const buildResult = yield* instrumentOperation(
      store,
      scope,
      "build",
      { rootDir: operation.rootDir },
      driver.build(operationInput(operation)),
    );
    return persistBuildManifest(operation, buildResult);
  });
}

/** Shared start + durable state write used by up and environment creation. */
function startAndPersist(
  operation: TargetOperation,
  store: EventStore,
  scope: EventScope,
  manifest: BuildManifest,
  options: { readonly build: boolean; readonly ownerToken?: string },
) {
  return Effect.gen(function* () {
    const { driver } = operation;
    if (!supportsStart(driver)) {
      return yield* unsupported(driver.id, "lifecycle.start");
    }
    const state = yield* instrumentOperation(
      store,
      scope,
      "start",
      { rootDir: operation.rootDir, build: options.build },
      driver.start({
        ...operationInput(operation),
        buildManifest: manifest,
      }),
    );
    writeState(operation.rootDir, operation.target.name, {
      ...state,
      profileFingerprint: operation.plan.profile?.fingerprint,
      ...(options.ownerToken !== undefined ? { ownerToken: options.ownerToken } : {}),
    });
    return readState(
      operation.rootDir,
      operation.target.name,
      operation.deploymentId,
      operation.driver.id,
    );
  });
}

/** Shared validated stop + state removal used by down and Environment.destroy. */
function stopAndRemoveState(
  operation: TargetOperation,
  store: EventStore,
  scope: EventScope,
  state: ReturnType<typeof readState>,
) {
  return Effect.gen(function* () {
    if (!supportsStop(operation.driver)) {
      return yield* unsupported(operation.driver.id, "lifecycle.stop");
    }
    yield* instrumentOperation(
      store,
      scope,
      "stop",
      { rootDir: operation.rootDir },
      operation.driver.stop({ ...operationInput(operation), state }),
    );
    removeState(operation.rootDir, operation.target.name);
  });
}

export function buildWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(rootDir, targetName, {}, dependencies);
    yield* planLoaded(operation, targetName);
    yield* ensureTargetCompatible(operation);
    yield* validateProviderTarget(operation);
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    yield* renderAndBuild(operation, store, scope, { ensureAvailability: true });
    return { message: `Target "${targetName}" built` };
  });
}

export function upWorkflow(
  rootDir: string,
  targetName: string,
  options: { readonly build?: boolean; readonly wait?: boolean },
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(rootDir, targetName, {}, dependencies);
    const scopedTarget = operation.target.name;
    if (operation.plan.profile && existsSync(statePath(rootDir, scopedTarget)))
      yield* assertProfileState(
        operation.plan,
        readState(rootDir, scopedTarget, operation.deploymentId, operation.driver.id),
      );
    yield* planLoaded(operation, targetName);
    yield* ensureTargetCompatible(operation);
    yield* validateProviderTarget(operation);
    const { driver } = operation;
    if (!supportsAvailability(driver)) return yield* unsupported(driver.id, "availability checks");
    if (!supportsStart(driver)) return yield* unsupported(driver.id, "lifecycle.start");
    yield* driver.ensureAvailable(operation.target);
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    let buildManifest: BuildManifest | undefined = readCurrentBuildManifest(operation);
    if (options.build) {
      buildManifest = yield* renderAndBuild(operation, store, scope, {
        ensureAvailability: false,
      });
    }
    const manifest =
      buildManifest ??
      (yield* new RuntimeError({
        message: `No build manifest found for target "${targetName}". Run "biodome build ${targetName}" first.`,
      }));
    yield* assertProfileManifest(operation.plan, manifest);
    const validated = yield* startAndPersist(operation, store, scope, manifest, {
      build: options.build ?? false,
    });
    yield* Effect.sync(() => console.log(`Target "${targetName}" is running`));
    if (options.wait) {
      if (!supportsStop(driver)) return yield* unsupported(driver.id, "lifecycle.stop");
      yield* Effect.sync(() => console.log("Press Ctrl+C to stop"));
      yield* Effect.callback<void, never, never>((resume) => {
        process.on("SIGINT", () => resume(Effect.void));
      });
      yield* stopAndRemoveState(operation, store, scope, validated);
    }
    return { message: `Target "${targetName}" is running`, waiting: Boolean(options.wait) };
  }).pipe(Effect.scoped);
}

export function downWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    const state = readState(
      rootDir,
      operation.target.name,
      operation.deploymentId,
      operation.driver.id,
    );
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    yield* stopAndRemoveState(operation, store, scope, state);
    return { message: `Target "${targetName}" stopped` };
  });
}

interface ExecOperationOptions {
  readonly timeoutMs?: number;
  readonly echo?: boolean;
  readonly ownerToken?: string;
}

/** Shared in-place exec implementation. Rejects on timeout or non-zero exit. */
function execOperation(
  operation: TargetOperation,
  command: string[],
  options: ExecOperationOptions = {},
) {
  return Effect.gen(function* () {
    if (!supportsInplaceExec(operation.driver)) {
      return yield* unsupported(operation.driver.id, "in-place command execution");
    }
    const input = yield* Effect.try({
      try: () => operationInputWithState(operation),
      catch: (error) =>
        new RuntimeError({
          message: error instanceof Error ? error.message : String(error),
        }),
    });
    if (options.ownerToken !== undefined && input.state.ownerToken !== options.ownerToken) {
      return yield* new RuntimeError({
        message: `Deployment state ownership mismatch for target "${operation.target.name}"; refusing to execute in a replaced deployment`,
      });
    }
    yield* assertProfileState(operation.plan, input.state);
    yield* assertProfileManifest(operation.plan, input.buildManifest);
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    const result = yield* instrumentOperation(
      store,
      scope,
      "exec",
      commandMetadata(command),
      operation.driver.exec({
        ...input,
        command,
        ...(options.timeoutMs !== undefined ? { timeoutMs: options.timeoutMs } : {}),
      }),
    );
    if (options.echo) {
      yield* Effect.sync(() => {
        process.stdout.write(result.stdout);
        process.stderr.write(result.stderr);
      });
    }
    if (result.exitCode !== 0 || result.timedOut) {
      return yield* new RuntimeError({
        message: result.timedOut
          ? "Command timed out"
          : `Command failed with exit code ${result.exitCode}`,
        exitCode: result.exitCode,
        timedOut: result.timedOut,
      });
    }
    return result;
  });
}

export function execWorkflow(
  rootDir: string,
  targetName: string,
  command: string[],
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(rootDir, targetName, {}, dependencies);
    yield* planLoaded(operation, targetName);
    yield* execOperation(operation, command, { echo: true });
    return { message: `Command completed on target "${targetName}"` };
  }).pipe(Effect.scoped);
}

export function shellWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    if (!supportsShell(operation.driver)) {
      return yield* unsupported(operation.driver.id, "interactive shells");
    }
    const input = operationInputWithState(operation);
    yield* assertProfileState(operation.plan, input.state);
    yield* assertProfileManifest(operation.plan, input.buildManifest);
    yield* operation.driver.shell(input);
  }).pipe(Effect.scoped);
}

export function logsWorkflow(
  rootDir: string,
  targetName: string,
  processName?: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    if (!supportsLogs(operation.driver))
      return yield* unsupported(operation.driver.id, "logs.stream");
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    yield* instrumentOperation(
      store,
      scope,
      "logs",
      { processName },
      operation.driver.logs({ ...operationInputWithValidatedState(operation), processName }),
    );
  }).pipe(Effect.scoped);
}

export function psWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    if (!supportsStatus(operation.driver))
      return yield* unsupported(operation.driver.id, "status.read");
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    const status = yield* instrumentOperation(
      store,
      scope,
      "status",
      {},
      operation.driver.status(operationInputWithValidatedState(operation)),
    );
    return { status };
  });
}

export function statusWorkflow(
  rootDir: string,
  targetName: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(
      rootDir,
      targetName,
      { dryRun: true },
      dependencies,
    );
    if (!supportsStatus(operation.driver))
      return yield* unsupported(operation.driver.id, "status.read");
    const input = operationInputWithState(operation);
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    const status = yield* instrumentOperation(
      store,
      scope,
      "status",
      {},
      operation.driver.status(input),
    );
    let processStatus: string | undefined;
    if (
      operation.driver.capabilities.has("process.status") &&
      supportsInplaceExec(operation.driver)
    ) {
      const result = yield* instrumentOperation(
        store,
        scope,
        "exec",
        {
          ...commandMetadata([
            "supervisorctl",
            "-c",
            operation.layout.container.supervisordConfig,
            "status",
          ]),
        },
        operation.driver.exec({
          ...input,
          command: ["supervisorctl", "-c", operation.layout.container.supervisordConfig, "status"],
        }),
      );
      processStatus = result.stdout || result.stderr;
    }
    return {
      status,
      ...(processStatus ? { processStatus } : {}),
      hasProcessStatus:
        operation.driver.capabilities.has("process.status") &&
        supportsInplaceExec(operation.driver),
    };
  }).pipe(Effect.scoped);
}

export function restartWorkflow(
  rootDir: string,
  targetName: string,
  processName?: string,
  dependencies?: TargetOperationDependencies,
) {
  return Effect.gen(function* () {
    const operation = yield* createTargetOperation(rootDir, targetName, {}, dependencies);
    yield* planLoaded(operation, targetName);
    if (processName) {
      yield* assertProfileState(operation.plan, operationInputWithValidatedState(operation).state);
      if (!supportsRestart(operation.driver)) {
        return yield* unsupported(operation.driver.id, "process.signal");
      }
      const store = yield* EventStore;
      const scope = eventScope(operation, store);
      yield* instrumentOperation(
        store,
        scope,
        "restart",
        { processName },
        operation.driver.restart({ ...operationInputWithValidatedState(operation), processName }),
      );
    } else {
      const skipped: string[] = [];
      const input = operationInputWithValidatedState(operation);
      yield* assertProfileState(operation.plan, input.state);
      const store = yield* EventStore;
      const scope = eventScope(operation, store);
      for (const process of operation.plan.runtime.processes.filter(
        (item) => item.mode === "daemon",
      )) {
        if (!supportsRestart(operation.driver)) {
          skipped.push(process.name);
          yield* Effect.sync(() =>
            console.error(
              `Driver "${operation.driver.id}" does not support process.signal, skipping ${process.name}`,
            ),
          );
          continue;
        }
        yield* instrumentOperation(
          store,
          scope,
          "restart",
          { processName: process.name },
          operation.driver.restart({ ...input, processName: process.name }),
        );
      }
      return { message: `Restart completed on target "${targetName}"`, skipped };
    }
    return { message: `Restart completed on target "${targetName}"`, skipped: [] };
  }).pipe(Effect.scoped);
}

// --- Public programmable target lifecycle ---

export interface EnvironmentOptions {
  /**
   * Project directory containing `.biodome/`. The environment is bound to this
   * checkout's configured target and profile namespace, not a copy of it.
   */
  readonly project: string;
  /** Target name declared under `.biodome/targets/<target>.{mjs,js}`. */
  readonly target: string;
  /** Optional profile name declared under `.biodome/profiles/<profile>.json`. */
  readonly profile?: string;
}

export interface EnvironmentExecOptions {
  /** Optional command timeout passed through to the runtime driver. */
  readonly timeoutMs?: number;
}

export type EnvironmentExecResult = CommandResult;

export interface Environment {
  /** Absolute project directory used to resolve this target. */
  readonly project: string;
  readonly rootDir: string;
  /** Requested target name (unscoped). */
  readonly target: string;
  readonly profile?: string;
  /** Effective target namespace, including any profile hash. */
  readonly scopedTarget: string;
  readonly driver: string;
  readonly deploymentId: string;
  /** Whether this handle owns the deployment and will stop it on destroy(). */
  readonly owned: boolean;
  readonly plan: Plan;
  /**
   * Run a command in-place in the target workspace. Rejects on non-zero exit,
   * timeout, stale profile configuration, or after destroy(). Output is
   * returned, not written to the host terminal.
   */
  exec(
    command: readonly string[],
    options?: EnvironmentExecOptions,
  ): Promise<EnvironmentExecResult>;
  /**
   * Stop the deployment this handle created. Idempotent. Does not stop or
   * remove deployment state that this handle did not create.
   */
  destroy(): Promise<void>;
}

function withDefaultEvents<A, E>(effect: Effect.Effect<A, E, EventStore>) {
  return Effect.runPromise(effect.pipe(Effect.provide(NoOpEventStoreLive("environment"))));
}

function cleanupFailedStart(
  operation: TargetOperation,
): Effect.Effect<void, RuntimeError, EventStore> {
  return Effect.gen(function* () {
    const path = statePath(operation.rootDir, operation.target.name);
    if (!existsSync(path)) return;
    const state = yield* Effect.try({
      try: () =>
        readState(
          operation.rootDir,
          operation.target.name,
          operation.deploymentId,
          operation.driver.id,
        ),
      catch: (error) =>
        new RuntimeError({
          message: `Cannot validate partial deployment state during rollback: ${error instanceof Error ? error.message : String(error)}`,
        }),
    });
    if (!supportsStop(operation.driver)) {
      return yield* new RuntimeError({
        message: `Driver "${operation.driver.id}" cannot roll back a partially started deployment`,
      });
    }
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    yield* instrumentOperation(
      store,
      scope,
      "stop",
      { rootDir: operation.rootDir },
      operation.driver.stop({ ...operationInput(operation), state }),
    );
    removeState(operation.rootDir, operation.target.name);
  });
}

function createEnvironmentEffect(
  options: EnvironmentOptions,
): Effect.Effect<Environment, RuntimeError, EventStore> {
  return Effect.gen(function* () {
    if (typeof options.project !== "string" || options.project.trim() === "") {
      return yield* new RuntimeError({ message: "Environment project must be a non-empty path" });
    }
    if (typeof options.target !== "string" || options.target.trim() === "") {
      return yield* new RuntimeError({ message: "Environment target must be a non-empty name" });
    }
    const rootDir = resolve(options.project);
    const operation = yield* createTargetOperation(
      rootDir,
      options.target,
      options.profile === undefined ? {} : { profile: options.profile },
    ).pipe(
      Effect.mapError((error) =>
        error instanceof RuntimeError
          ? error
          : new RuntimeError({
              message: `Cannot resolve environment target "${options.target}": ${error.message}`,
            }),
      ),
    );
    const { driver } = operation;
    const existingState = statePath(rootDir, operation.target.name);
    if (existsSync(existingState)) {
      return yield* new RuntimeError({
        message: `Target "${operation.target.name}" already has deployment state at ${existingState}. createEnvironment only manages deployments it creates and will not adopt or tear down a pre-existing target. Stop it with "biodome down ${options.target}${options.profile ? ` --profile ${options.profile}` : ""}" or choose another target/profile.`,
      });
    }
    yield* ensureTargetCompatible(operation);
    yield* validateProviderTarget(operation);
    if (!supportsAvailability(driver)) {
      return yield* unsupported(driver.id, "availability checks");
    }
    if (!supportsRender(driver)) {
      return yield* unsupported(driver.id, "lifecycle.build");
    }
    if (!supportsBuild(driver)) {
      return yield* unsupported(driver.id, "lifecycle.build");
    }
    if (!supportsStart(driver)) {
      return yield* unsupported(driver.id, "lifecycle.start");
    }
    if (!supportsStop(driver)) {
      return yield* unsupported(driver.id, "lifecycle.stop");
    }
    yield* driver.ensureAvailable(operation.target);
    const store = yield* EventStore;
    const scope = eventScope(operation, store);
    const manifest = yield* renderAndBuild(operation, store, scope, {
      ensureAvailability: false,
    });
    yield* assertProfileManifest(operation.plan, manifest);
    const ownerToken = randomUUID();
    const started = yield* Effect.result(
      startAndPersist(operation, store, scope, manifest, { build: true, ownerToken }),
    );
    if (started._tag === "Failure") {
      const rollback = yield* Effect.result(cleanupFailedStart(operation));
      if (rollback._tag === "Failure") {
        return yield* new RuntimeError({
          message: `${started.failure.message}; rollback also failed: ${rollback.failure.message}`,
          cleanupFailed: true,
        });
      }
      return yield* Effect.fail(started.failure);
    }
    let destroyed = false;
    let destroyPromise: Promise<void> | undefined;

    const destroy = (): Promise<void> => {
      if (destroyed) return Promise.resolve();
      if (destroyPromise) return destroyPromise;
      destroyPromise = withDefaultEvents(
        Effect.gen(function* () {
          const path = statePath(rootDir, operation.target.name);
          if (!existsSync(path)) {
            destroyed = true;
            return;
          }
          const state = yield* Effect.try({
            try: () => readState(rootDir, operation.target.name, operation.deploymentId, driver.id),
            catch: (error) =>
              new RuntimeError({
                message: error instanceof Error ? error.message : String(error),
              }),
          });
          if (state.ownerToken !== ownerToken) {
            return yield* new RuntimeError({
              message: `Deployment state ownership mismatch for target "${operation.target.name}"; refusing to destroy a replaced deployment`,
            });
          }
          const destroyStore = yield* EventStore;
          const destroyScope = eventScope(operation, destroyStore);
          yield* stopAndRemoveState(operation, destroyStore, destroyScope, state);
          destroyed = true;
        }),
      ).catch((error: unknown) => {
        destroyPromise = undefined;
        throw error;
      });
      return destroyPromise;
    };

    const exec = (
      command: readonly string[],
      execOptions: EnvironmentExecOptions = {},
    ): Promise<EnvironmentExecResult> => {
      if (destroyed) {
        return Promise.reject(
          new RuntimeError({
            message: `Environment for target "${operation.target.name}" has been destroyed`,
          }),
        );
      }
      if (
        !Array.isArray(command) ||
        command.length === 0 ||
        command.some((part) => typeof part !== "string")
      ) {
        return Promise.reject(
          new RuntimeError({ message: "Command must be a non-empty string array" }),
        );
      }
      if (execOptions.timeoutMs !== undefined && !(execOptions.timeoutMs > 0)) {
        return Promise.reject(
          new RuntimeError({ message: "Command timeoutMs must be a positive number" }),
        );
      }
      return withDefaultEvents(
        execOperation(operation, [...command], {
          timeoutMs: execOptions.timeoutMs,
          echo: false,
          ownerToken,
        }).pipe(Effect.scoped),
      );
    };

    return {
      project: rootDir,
      rootDir,
      target: options.target,
      ...(options.profile !== undefined ? { profile: options.profile } : {}),
      scopedTarget: operation.target.name,
      driver: driver.id,
      deploymentId: operation.deploymentId,
      owned: true,
      plan: operation.plan,
      exec,
      destroy,
    } satisfies Environment;
  });
}

/**
 * Provision and start a single configured target for programmatic use.
 *
 * Scope and limits: the environment is attached to the selected target (and
 * optional profile namespace) inside the given project directory. It reuses
 * that target's workspace, generated files, network/ports, and provider state;
 * it is not a filesystem, process, credential, or concurrency sandbox.
 * Pre-existing deployment state is refused rather than adopted or torn down.
 */
export async function createEnvironment(options: EnvironmentOptions): Promise<Environment> {
  return withDefaultEvents(createEnvironmentEffect(options));
}

export function combineCleanupFailure(
  primary: unknown,
  cleanup: unknown,
  label = "Environment callback failed",
): Error {
  const primaryMessage = primary instanceof Error ? primary.message : String(primary);
  const cleanupMessage = cleanup instanceof Error ? cleanup.message : String(cleanup);
  const combined = new AggregateError(
    [primary, cleanup],
    `${label} (${primaryMessage}) and cleanup failed (${cleanupMessage})`,
  );
  combined.cause = primary;
  return combined;
}

/**
 * Run a callback with a freshly created target environment and always attempt
 * teardown on exit. The callback's result or error is preserved when cleanup
 * succeeds; both errors are reported when cleanup also fails.
 */
export async function withEnvironment<T>(
  options: EnvironmentOptions,
  callback: (environment: Environment) => T | Promise<T>,
): Promise<T> {
  const environment = await createEnvironment(options);
  let result: T;
  try {
    result = await callback(environment);
  } catch (error) {
    try {
      await environment.destroy();
    } catch (cleanupError) {
      throw combineCleanupFailure(error, cleanupError);
    }
    throw error;
  }
  await environment.destroy();
  return result;
}
