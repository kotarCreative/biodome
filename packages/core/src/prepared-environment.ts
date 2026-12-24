import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, rmdirSync, rmSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { Effect } from "effect";
import { EventStore, NoOpEventStoreLive } from "./core/events.js";
import { RuntimeError } from "./core/errors.js";
import type { Plan } from "./core/plan.js";
import { assertProfileManifest } from "./core/profiles.js";
import {
  combineCleanupFailure,
  createTargetOperation,
  ensureTargetCompatible,
  eventScope,
  renderAndBuild,
  validateProviderTarget,
  type Environment,
  type EnvironmentExecOptions,
  type EnvironmentExecResult,
  type EnvironmentOptions,
  type TargetOperation,
} from "./environment.js";
import { supportsAvailability, supportsBuild, supportsRender } from "./runtime/driver.js";
import { workloadUser } from "./runtime/driver-kit.js";
import {
  buildMicrovmCreateArgs,
  buildMicrovmForkArgs,
  buildMicrovmPushArgs,
  buildMicrovmSnapshotArgs,
  execMicrovmCommand,
  mergeMicrovmNetwork,
  microvmBin,
  microvmEnvironment,
  startMicrovmEntrypoint,
  type MicrovmNetwork,
} from "./runtime/microvm.js";
import { captureCommandOutput, runProcess, toRuntimeError } from "./runtime/proc.js";

/** Inputs for preparing an immutable, snapshot-backed Firecracker template. */
export interface PreparedEnvironmentOptions extends EnvironmentOptions {
  /** Shared by all forks; each fork has a unique sandbox name and private state. */
  readonly project: string;
  readonly target: string;
  readonly profile?: string;
}

/**
 * An immutable prepared snapshot of a microVM target and its staged workspace.
 *
 * `fork()` restores an independent copy-on-write guest from the snapshot.
 * Forks preserve the target's workload identity and runtime environment
 * resolution, but native snapshot restore does not carry network policies or
 * ingress forwards, so those settings are rejected at preparation time.
 */
export interface PreparedEnvironment {
  readonly project: string;
  readonly rootDir: string;
  readonly target: string;
  readonly profile?: string;
  readonly scopedTarget: string;
  readonly driver: "microvm";
  /** Stable identifier for this prepared snapshot. */
  readonly id: string;
  /** Host directory holding the immutable Firecracker snapshot. */
  readonly snapshotPath: string;
  /** Baked image referenced by the prepared snapshot. */
  readonly image: string;
  /** Immutable plan captured when this template was prepared. */
  readonly plan: Plan;
  /** Restore an independent running environment from the snapshot. */
  fork(): Promise<Environment>;
  /** Fork, run the callback, and always destroy the fork. */
  withEnvironment<T>(callback: (environment: Environment) => T | Promise<T>): Promise<T>;
  /**
   * Destroy all live forks created by this template, then remove the snapshot.
   * Idempotent. If cleanup fails, retained resources stay owned for retry.
   */
  destroy(): Promise<void>;
}

interface PreparedTargetConfig {
  readonly user: string;
  readonly workspaceInput: string;
  readonly workspacePath: string;
  readonly exclude: readonly string[];
}

function withPreparedEvents<A, E>(effect: Effect.Effect<A, E, EventStore>): Promise<A> {
  return Effect.runPromise(effect.pipe(Effect.provide(NoOpEventStoreLive("prepared-environment"))));
}

function runEffect<A, E>(effect: Effect.Effect<A, E, never>): Promise<A> {
  return Effect.runPromise(effect);
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function withCleanupFailure(
  primary: unknown,
  cleanupErrors: readonly unknown[],
  label: string,
): Error {
  if (cleanupErrors.length === 0) {
    return primary instanceof Error ? primary : new Error(messageOf(primary));
  }
  const combined = new AggregateError(
    [primary, ...cleanupErrors],
    `${label} (${messageOf(primary)}) and cleanup failed (${cleanupErrors.map(messageOf).join("; ")})`,
  );
  combined.cause = primary;
  return combined;
}

function deepFreeze<T>(value: T): T {
  if (value !== null && typeof value === "object") {
    for (const key of Reflect.ownKeys(value as object)) {
      const child = (value as Record<PropertyKey, unknown>)[key];
      if (child !== null && typeof child === "object") deepFreeze(child);
    }
    Object.freeze(value);
  }
  return value;
}

function immutablePlan(plan: Plan): Plan {
  return deepFreeze(structuredClone(plan));
}

function pathContains(parent: string, child: string): boolean {
  const rel = relative(parent, child);
  return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

function resolvedMicrovmHome(rootDir: string): string {
  const configured = process.env.MICROVM_HOME;
  const base =
    configured !== undefined && configured.trim() !== ""
      ? configured
      : join(homedir(), ".local", "state", "microvm");
  return isAbsolute(base) ? resolve(base) : resolve(rootDir, base);
}

/**
 * Validate everything the native snapshot/fork path cannot safely preserve
 * before a build or any sandbox is created.
 */
function validatePreparedMicrovmTarget(
  operation: TargetOperation,
  snapshotPath: string,
): PreparedTargetConfig {
  const raw = (operation.target.options ?? {}) as Record<string, unknown>;
  const supported = new Set(["memoryMiB", "cpus", "workspacePath", "workspaceExclude", "network"]);
  const unsupported = Object.keys(raw)
    .filter((key) => !supported.has(key))
    .sort();
  if (unsupported.length > 0) {
    throw new RuntimeError({
      message: `Prepared microVM target "${operation.target.name}" uses unsupported option(s): ${unsupported.join(", ")}`,
    });
  }

  for (const key of ["memoryMiB", "cpus"] as const) {
    const value = raw[key];
    if (
      value !== undefined &&
      (typeof value !== "number" || !Number.isInteger(value) || value <= 0)
    ) {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" option "${key}" must be a positive integer`,
      });
    }
  }

  const rawNetwork = raw.network;
  if (rawNetwork !== undefined) {
    if (typeof rawNetwork !== "object" || rawNetwork === null || Array.isArray(rawNetwork)) {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" network option must be an object`,
      });
    }
    const networkRecord = rawNetwork as Record<string, unknown>;
    if (
      networkRecord.egress !== undefined &&
      (!Array.isArray(networkRecord.egress) ||
        networkRecord.egress.some((item) => typeof item !== "string"))
    ) {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" network.egress must be an array of strings`,
      });
    }
    if (networkRecord.ingress !== undefined && !Array.isArray(networkRecord.ingress)) {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" network.ingress must be an array`,
      });
    }
    const network = mergeMicrovmNetwork(rawNetwork as MicrovmNetwork, undefined);
    if (network.egress.length > 0 || network.ingress.length > 0) {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" declares network egress/ingress. Native snapshot forks cannot restore netd or allocate ingress listeners; remove network from the target or use createEnvironment().`,
      });
    }
  }

  if (operation.plan.runtime.volumes.length > 0) {
    throw new RuntimeError({
      message: `Prepared microVM target "${operation.target.name}" declares volumes, which are not supported by the microVM provider`,
    });
  }

  let workspaceInput = operation.rootDir;
  const rawWorkspace = raw.workspacePath;
  if (rawWorkspace !== undefined) {
    if (typeof rawWorkspace !== "string" || rawWorkspace.trim() === "") {
      throw new RuntimeError({
        message: `Prepared microVM target "${operation.target.name}" workspacePath must be a non-empty path`,
      });
    }
    workspaceInput = rawWorkspace;
  }
  const workspacePath = resolve(operation.rootDir, workspaceInput);
  let workspaceStat;
  try {
    workspaceStat = statSync(workspacePath);
  } catch (error) {
    throw new RuntimeError({
      message: `Prepared microVM target "${operation.target.name}" workspace does not exist at ${workspacePath}: ${messageOf(error)}`,
    });
  }
  if (!workspaceStat.isDirectory()) {
    throw new RuntimeError({
      message: `Prepared microVM target "${operation.target.name}" workspacePath must be a directory: ${workspacePath}`,
    });
  }

  const rawExclude = raw.workspaceExclude;
  if (rawExclude !== undefined && !Array.isArray(rawExclude)) {
    throw new RuntimeError({
      message: "workspaceExclude must be an array of non-empty strings",
    });
  }
  const exclude = (rawExclude ?? []) as readonly string[];

  let user: string;
  try {
    user = workloadUser(operation.plan);
  } catch (error) {
    throw toRuntimeError(error);
  }
  try {
    buildMicrovmPushArgs("prepared-probe", workspaceInput, user, exclude);
  } catch (error) {
    throw toRuntimeError(error);
  }

  // Keep prepared snapshots out of the upload tree; otherwise later
  // preparations of the same checkout would copy a multi-hundred-MiB memory
  // snapshot into the guest workspace.
  if (pathContains(workspacePath, snapshotPath)) {
    throw new RuntimeError({
      message: `Prepared microVM snapshots must be stored outside the staged workspace (MICROVM_HOME resolves to ${resolvedMicrovmHome(operation.rootDir)}, workspace is ${workspacePath}). Set MICROVM_HOME outside the workspace or stage a narrower workspacePath.`,
    });
  }

  return { user, workspaceInput, workspacePath, exclude };
}

async function listSandboxNames(rootDir: string): Promise<Set<string>> {
  const raw = await runEffect(
    captureCommandOutput({
      command: microvmBin(),
      args: ["ls", "--json"],
      cwd: rootDir,
    }),
  );
  if (raw === "") return new Set();
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (error) {
    throw new RuntimeError({
      message: `Cannot parse microVM sandbox list: ${messageOf(error)}`,
    });
  }
  if (!Array.isArray(parsed)) {
    throw new RuntimeError({ message: "microVM sandbox list did not return a JSON array" });
  }
  const names = new Set<string>();
  for (const row of parsed) {
    if (
      row !== null &&
      typeof row === "object" &&
      typeof (row as { name?: unknown }).name === "string"
    ) {
      names.add((row as { name: string }).name);
    }
  }
  return names;
}

function uniqueSandboxName(prefix: string, existing: Set<string>): string {
  for (let attempt = 0; attempt < 8; attempt += 1) {
    const name = `${prefix}-${randomBytes(12).toString("hex")}`;
    if (!existing.has(name)) {
      existing.add(name);
      return name;
    }
  }
  throw new RuntimeError({
    message: `Cannot allocate a unique ${prefix} microVM sandbox name`,
  });
}

async function cleanupSandbox(name: string, rootDir: string): Promise<unknown | undefined> {
  try {
    await runEffect(runProcess({ command: microvmBin(), args: ["rm", name], cwd: rootDir }));
    return undefined;
  } catch (error) {
    return error;
  }
}

function cleanupSnapshotDirectory(path: string): unknown | undefined {
  try {
    rmSync(path, { recursive: true, force: true });
    try {
      rmdirSync(dirname(path));
    } catch {
      // Another prepared snapshot may still live in the shared parent.
    }
    return undefined;
  } catch (error) {
    return error;
  }
}

function assertCompleteSnapshot(path: string): void {
  for (const filename of ["snapshot.vmstate", "snapshot.mem"]) {
    const file = join(path, filename);
    if (!existsSync(file)) {
      throw new RuntimeError({ message: `microVM snapshot is incomplete: missing ${filename}` });
    }
    const info = statSync(file);
    if (!info.isFile() || info.size === 0) {
      throw new RuntimeError({
        message: `microVM snapshot is incomplete: ${filename} is empty or not a regular file`,
      });
    }
  }
}

function resolvePreparedEnvironmentOptions(options: PreparedEnvironmentOptions): string {
  if (typeof options.project !== "string" || options.project.trim() === "") {
    throw new RuntimeError({ message: "Prepared environment project must be a non-empty path" });
  }
  if (typeof options.target !== "string" || options.target.trim() === "") {
    throw new RuntimeError({ message: "Prepared environment target must be a non-empty name" });
  }
  return resolve(options.project);
}

/**
 * Prepare an immutable Firecracker snapshot once so callers can fork many
 * independent environments without rebuilding or re-uploading the workspace.
 */
export async function prepareEnvironment(
  options: PreparedEnvironmentOptions,
): Promise<PreparedEnvironment> {
  const rootDir = resolvePreparedEnvironmentOptions(options);
  const operation = await runEffect(
    createTargetOperation(
      rootDir,
      options.target,
      options.profile === undefined ? {} : { profile: options.profile },
    ).pipe(
      Effect.mapError((error) =>
        error instanceof RuntimeError
          ? error
          : new RuntimeError({
              message: `Cannot resolve prepared environment target "${options.target}": ${error.message}`,
            }),
      ),
    ),
  );
  const driver = operation.driver;
  if (driver.id !== "microvm") {
    throw new RuntimeError({
      message: `Prepared environments currently support only the Firecracker microvm driver; target "${operation.target.name}" uses "${driver.id}"`,
    });
  }

  const snapshotId = randomBytes(16).toString("hex");
  const snapshotPath = join(resolvedMicrovmHome(rootDir), "prepared", snapshotId);
  if (existsSync(snapshotPath)) {
    throw new RuntimeError({
      message: `Prepared snapshot directory already exists: ${snapshotPath}`,
    });
  }
  const config = validatePreparedMicrovmTarget(operation, snapshotPath);

  await runEffect(ensureTargetCompatible(operation));
  await runEffect(validateProviderTarget(operation));
  if (!supportsAvailability(driver)) {
    throw new RuntimeError({
      message: `Driver "${driver.id}" does not support availability checks`,
    });
  }
  if (!supportsRender(driver)) {
    throw new RuntimeError({
      message: `Driver "${driver.id}" does not support lifecycle.build`,
    });
  }
  if (!supportsBuild(driver)) {
    throw new RuntimeError({
      message: `Driver "${driver.id}" does not support lifecycle.build`,
    });
  }
  await withPreparedEvents(driver.ensureAvailable(operation.target));
  const manifest = await withPreparedEvents(
    Effect.gen(function* () {
      const store = yield* EventStore;
      const scope = eventScope(operation, store);
      return yield* renderAndBuild(operation, store, scope, { ensureAvailability: false });
    }),
  );
  await runEffect(assertProfileManifest(operation.plan, manifest));
  const image = manifest.provider.image;
  if (!image) {
    throw new RuntimeError({
      message: "microVM build manifest is missing its baked image identity",
    });
  }

  const plan = immutablePlan(operation.plan);
  const scopedTarget = operation.target.name;
  const names = await listSandboxNames(rootDir);
  const sourceName = uniqueSandboxName("prep", names);
  let ownsSource = false;
  try {
    await runEffect(
      runProcess({
        command: microvmBin(),
        args: buildMicrovmCreateArgs(sourceName, image),
        cwd: rootDir,
      }),
    );
    ownsSource = true;
    await runEffect(
      runProcess({
        command: microvmBin(),
        args: buildMicrovmPushArgs(sourceName, config.workspaceInput, config.user, config.exclude),
        cwd: rootDir,
      }),
    );
    if (existsSync(snapshotPath)) {
      throw new RuntimeError({
        message: `Prepared snapshot directory unexpectedly exists before snapshot: ${snapshotPath}`,
      });
    }
    // The Blood host creates only the final snapshot directory; ensure its
    // managed parent exists while keeping it private.
    mkdirSync(dirname(snapshotPath), { recursive: true, mode: 0o700 });
    await runEffect(
      runProcess({
        command: microvmBin(),
        args: buildMicrovmSnapshotArgs(sourceName, snapshotPath),
        cwd: rootDir,
      }),
    );
    assertCompleteSnapshot(snapshotPath);
    // Snapshot leaves the paused source's state directory behind; remove it
    // before exposing the template so no disposable source sandbox leaks.
    await runEffect(runProcess({ command: microvmBin(), args: ["rm", sourceName], cwd: rootDir }));
    ownsSource = false;
  } catch (error) {
    const cleanupErrors: unknown[] = [];
    if (ownsSource) {
      const cleanupError = await cleanupSandbox(sourceName, rootDir);
      if (cleanupError !== undefined) cleanupErrors.push(cleanupError);
    }
    const snapshotError = cleanupSnapshotDirectory(snapshotPath);
    if (snapshotError !== undefined) cleanupErrors.push(snapshotError);
    throw withCleanupFailure(
      error,
      cleanupErrors,
      `Prepared environment creation for target "${scopedTarget}" failed`,
    );
  }

  let templateDestroyed = false;
  let templateDestroyPromise: Promise<void> | undefined;
  let closing = false;
  let pendingForks = 0;
  const activeForks = new Map<string, () => Promise<void>>();

  const createFork = async (): Promise<Environment> => {
    if (templateDestroyed) {
      throw new RuntimeError({
        message: `Prepared environment for target "${scopedTarget}" has been destroyed`,
      });
    }
    if (closing) {
      throw new RuntimeError({
        message: `Prepared environment for target "${scopedTarget}" is being destroyed`,
      });
    }
    pendingForks += 1;
    try {
      let environmentValues: Record<string, string>;
      try {
        environmentValues = microvmEnvironment(plan);
      } catch (error) {
        throw toRuntimeError(error);
      }
      const existingNames = await listSandboxNames(rootDir);
      const forkName = uniqueSandboxName("fork", existingNames);
      let forkCleanupErrors: unknown[] = [];
      try {
        await runEffect(
          runProcess({
            command: microvmBin(),
            args: buildMicrovmForkArgs(forkName, snapshotPath),
            cwd: rootDir,
          }),
        );
        await runEffect(
          startMicrovmEntrypoint(forkName, plan, rootDir, scopedTarget, environmentValues),
        );
      } catch (error) {
        const cleanupError = await cleanupSandbox(forkName, rootDir);
        if (cleanupError !== undefined) forkCleanupErrors = [cleanupError];
        throw withCleanupFailure(error, forkCleanupErrors, "Prepared environment fork failed");
      }

      let forkDestroyed = false;
      let forkDestroyPromise: Promise<void> | undefined;
      const destroyFork = (): Promise<void> => {
        if (forkDestroyed) return Promise.resolve();
        if (forkDestroyPromise) return forkDestroyPromise;
        forkDestroyPromise = (async () => {
          try {
            await runEffect(
              runProcess({ command: microvmBin(), args: ["rm", forkName], cwd: rootDir }),
            );
            forkDestroyed = true;
            activeForks.delete(forkName);
          } catch (error) {
            forkDestroyPromise = undefined;
            throw error;
          }
        })();
        return forkDestroyPromise;
      };

      const exec = (
        command: readonly string[],
        execOptions: EnvironmentExecOptions = {},
      ): Promise<EnvironmentExecResult> => {
        if (forkDestroyed || templateDestroyed) {
          return Promise.reject(
            new RuntimeError({
              message: `Environment for target "${scopedTarget}" has been destroyed`,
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
        return runEffect(
          execMicrovmCommand(forkName, plan, rootDir, [...command], execOptions.timeoutMs),
        ).then((result) => {
          if (result.exitCode !== 0 || result.timedOut) {
            throw new RuntimeError({
              message: result.timedOut
                ? "Command timed out"
                : `Command failed with exit code ${result.exitCode}`,
              exitCode: result.exitCode,
              timedOut: result.timedOut,
            });
          }
          return result;
        });
      };

      const environment: Environment = {
        project: rootDir,
        rootDir,
        target: options.target,
        ...(options.profile !== undefined ? { profile: options.profile } : {}),
        scopedTarget,
        driver: "microvm",
        deploymentId: forkName,
        owned: true,
        plan,
        exec,
        destroy: destroyFork,
      };
      activeForks.set(forkName, destroyFork);
      return environment;
    } finally {
      pendingForks -= 1;
    }
  };

  const withForkEnvironment = async <T>(
    callback: (environment: Environment) => T | Promise<T>,
  ): Promise<T> => {
    if (templateDestroyed) {
      throw new RuntimeError({
        message: `Prepared environment for target "${scopedTarget}" has been destroyed`,
      });
    }
    if (closing) {
      throw new RuntimeError({
        message: `Prepared environment for target "${scopedTarget}" is being destroyed`,
      });
    }
    const environment = await createFork();
    let result: T;
    try {
      result = await callback(environment);
    } catch (error) {
      try {
        await environment.destroy();
      } catch (cleanupError) {
        throw combineCleanupFailure(error, cleanupError, "Prepared environment callback failed");
      }
      throw error;
    }
    await environment.destroy();
    return result;
  };

  const destroyTemplate = (): Promise<void> => {
    if (templateDestroyed) return Promise.resolve();
    if (templateDestroyPromise) return templateDestroyPromise;
    if (pendingForks > 0) {
      return Promise.reject(
        new RuntimeError({
          message: `Cannot destroy prepared environment for target "${scopedTarget}" while fork() is in progress`,
        }),
      );
    }
    closing = true;
    templateDestroyPromise = (async () => {
      const cleanupErrors: unknown[] = [];
      for (const destroyFork of activeForks.values()) {
        try {
          await destroyFork();
        } catch (error) {
          cleanupErrors.push(error);
        }
      }
      // Keep the snapshot when a live fork could not be removed so a retry can
      // finish cleanup safely.
      if (cleanupErrors.length === 0) {
        const snapshotError = cleanupSnapshotDirectory(snapshotPath);
        if (snapshotError !== undefined) cleanupErrors.push(snapshotError);
      }
      if (cleanupErrors.length > 0) {
        closing = false;
        templateDestroyPromise = undefined;
        throw new AggregateError(
          cleanupErrors,
          `Prepared environment destroy failed for target "${scopedTarget}": ${cleanupErrors.map(messageOf).join("; ")}`,
        );
      }
      templateDestroyed = true;
      closing = false;
    })();
    return templateDestroyPromise;
  };

  return {
    project: rootDir,
    rootDir,
    target: options.target,
    ...(options.profile !== undefined ? { profile: options.profile } : {}),
    scopedTarget,
    driver: "microvm",
    id: snapshotId,
    snapshotPath,
    image,
    plan,
    fork: createFork,
    withEnvironment: withForkEnvironment,
    destroy: destroyTemplate,
  } satisfies PreparedEnvironment;
}
