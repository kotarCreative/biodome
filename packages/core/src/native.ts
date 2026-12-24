/**
 * Experimental adapter for the native Blood CLI.
 *
 * This module is intentionally independent from the rest of Core's engine,
 * runtime, and builder internals. Callers supply a trusted absolute binary
 * path and project root; arguments are validated and passed directly to
 * `spawn` with `shell: false`.
 */

import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { lstatSync } from "node:fs";
import { isAbsolute, join, resolve } from "node:path";

export const DEFAULT_NATIVE_CONFIG_PATH = ".biodome/biodome.toml";

export interface NativeBiodomeOptions {
  /** Trusted absolute path to the native `biodome` executable. */
  readonly binaryPath: string;
  /** Trusted absolute path used as the working directory for every command. */
  readonly projectRoot: string;
  /** Optional host environment additions/overrides; `process.env` is inherited. */
  readonly env?: Readonly<Record<string, string | undefined>>;
}

export interface NativeResolveInput {
  /** Config file relative to the project root or absolute. Defaults to `.biodome/biodome.toml`. */
  readonly file?: string;
  readonly target?: string;
  readonly profile?: string;
  readonly action?: string;
}

export interface NativeRecipeResolution {
  readonly source: string;
}

export interface NativeProcessResolution {
  readonly command: readonly string[];
  readonly port: number;
  readonly health: string;
}

export interface NativeResolveResult {
  readonly project: string;
  readonly target: string;
  readonly runtime: string;
  readonly profile: string;
  readonly env: Readonly<Record<string, string>>;
  readonly recipes: Readonly<Record<string, NativeRecipeResolution>>;
  readonly processes: Readonly<Record<string, NativeProcessResolution>>;
  readonly action: string;
  /** Optional action metadata declared in the native configuration. */
  readonly intent?: string;
  /** Optional secret environment variable names declared by the action. */
  readonly secrets?: readonly string[];
  readonly command: readonly string[];
  readonly outputs: readonly string[];
  /** Optional expected result path declared for the action. */
  readonly result?: string;
  readonly requires: readonly string[];
  readonly timeout: string;
  readonly cleanup: string;
  readonly input: Readonly<Record<string, unknown>>;
}

export interface NativeResult {
  readonly exitCode: number | null;
  readonly signal: NodeJS.Signals | null;
  readonly stdout: string;
  readonly stderr: string;
  /** Non-empty stderr lines, trimmed at line ends; `stderr` remains untouched. */
  readonly diagnostics: readonly string[];
}

export interface NativeByteResult {
  readonly exitCode: number | null;
  readonly signal: NodeJS.Signals | null;
  readonly stdout: Uint8Array;
  readonly stderr: Uint8Array;
  /** Non-empty stderr lines decoded as UTF-8, trimmed at line ends. */
  readonly diagnostics: readonly string[];
}

export interface NativeCommandOptions {
  readonly target?: string;
  readonly profile?: string;
  readonly file?: string;
  /** Per-call host environment additions/overrides. */
  readonly env?: Readonly<Record<string, string | undefined>>;
}

export interface NativeRunOptions extends NativeCommandOptions {}

export interface NativeExecOptions extends NativeCommandOptions {}

export interface NativePrepareTemplateOptions {
  readonly target: string;
  readonly profile?: string;
  readonly file?: string;
}

export interface NativeParallelOptions {
  readonly jobs?: number;
  /** Per-invocation environment overrides; pinned `BIODOME_TEMPLATE` always wins. */
  readonly env?: Readonly<Record<string, string | undefined>>;
}

export interface NativeTemplateRunOptions {
  /** Per-invocation environment overrides; pinned `BIODOME_TEMPLATE` always wins. */
  readonly env?: Readonly<Record<string, string | undefined>>;
}

export interface NativePushOptions {
  readonly dest?: string;
  readonly chown?: string;
  readonly exclude?: readonly string[];
}

export interface NativePullOptions {
  readonly cwd?: string;
}

export interface NativePruneTemplatesOptions {
  /** Minimum age in hours; must be a positive safe integer. */
  readonly olderThanHours: number;
  /** Explicitly apply deletion; omitted/false keeps the default dry-run. */
  readonly apply?: boolean;
}

export interface NativeEnvironment {
  readonly name: string;
  readonly id: string;
  readonly deploymentId: string;
  readonly binaryPath: string;
  readonly projectRoot: string;
  readonly rootDir: string;
  readonly target: string;
  readonly profile: string;
  readonly templatePath: string;
  readonly snapshotPath: string;
  readonly owned: true;
  exec(argv: readonly string[]): Promise<NativeByteResult>;
  push(localDir: string, options?: NativePushOptions): Promise<NativeByteResult>;
  pull(
    remotePath: string,
    localDir: string,
    options?: NativePullOptions,
  ): Promise<NativeByteResult>;
  destroy(): Promise<void>;
}

export interface NativeTemplate {
  readonly binaryPath: string;
  readonly projectRoot: string;
  readonly rootDir: string;
  readonly target: string;
  readonly profile: string;
  readonly configPath: string;
  readonly file: string;
  /** Absolute immutable template directory printed by `biodome prepare`. */
  readonly templatePath: string;
  /** Absolute snapshot directory passed to `biodome vm fork`. */
  readonly snapshotPath: string;
  run(action: string, options?: NativeTemplateRunOptions): Promise<NativeResult>;
  parallel(actions: readonly string[], options?: NativeParallelOptions): Promise<NativeResult>;
  fork(): Promise<NativeEnvironment>;
  withEnvironment<T>(callback: (environment: NativeEnvironment) => T | Promise<T>): Promise<T>;
}

export class NativeBiodomeError extends Error {
  readonly exitCode: number | null;
  readonly signal: NodeJS.Signals | null;
  readonly stdout: string;
  readonly stderr: string;
  readonly diagnostics: readonly string[];

  constructor(message: string, details: Partial<NativeResult> = {}) {
    super(message);
    this.name = "NativeBiodomeError";
    this.exitCode = details.exitCode ?? null;
    this.signal = details.signal ?? null;
    this.stdout = details.stdout ?? "";
    this.stderr = details.stderr ?? "";
    this.diagnostics = details.diagnostics ?? diagnosticsFromStderr(this.stderr);
  }
}

export interface NativeBiodome {
  readonly binaryPath: string;
  readonly projectRoot: string;
  readonly configPath: string;
  resolve(input?: NativeResolveInput): Promise<NativeResolveResult>;
  run(action: string, options?: NativeRunOptions): Promise<NativeResult>;
  build(options?: NativeCommandOptions): Promise<NativeResult>;
  prepare(options?: NativeCommandOptions): Promise<NativeResult>;
  prepareTemplate(options: NativePrepareTemplateOptions): Promise<NativeTemplate>;
  up(options?: NativeCommandOptions): Promise<NativeResult>;
  down(options?: NativeCommandOptions): Promise<NativeResult>;
  status(options?: NativeCommandOptions): Promise<NativeResult>;
  exec(command: readonly string[], options?: NativeExecOptions): Promise<NativeResult>;
  listTemplates(): Promise<NativeResult>;
  pruneTemplates(options: NativePruneTemplatesOptions): Promise<NativeResult>;
}

interface SpawnedBytes {
  readonly exitCode: number | null;
  readonly signal: NodeJS.Signals | null;
  readonly stdout: Buffer;
  readonly stderr: Buffer;
  readonly diagnostics: readonly string[];
}

function diagnosticsFromStderr(stderr: string): readonly string[] {
  return stderr
    .split(/\r?\n/)
    .filter((line) => line.trim().length > 0)
    .map((line) => line.trimEnd());
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function combineCleanupFailure(primary: unknown, cleanup: unknown, label: string): AggregateError {
  const combined = new AggregateError(
    [primary, cleanup],
    `${label} (${messageOf(primary)}) and cleanup failed (${messageOf(cleanup)})`,
  );
  combined.cause = primary;
  return combined;
}

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

function assertTrustedAbsolutePath(label: string, value: unknown): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} must be a non-empty absolute path`);
  }
  if (hasControlCharacter(value)) {
    throw new TypeError(`${label} must not contain control characters`);
  }
  if (!isAbsolute(value)) {
    throw new TypeError(`${label} must be an absolute path`);
  }
  return value;
}

function assertSafeOption(label: string, value: unknown): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} must be a non-empty string`);
  }
  if (hasControlCharacter(value)) {
    throw new TypeError(`${label} must not contain control characters`);
  }
  if (value.startsWith("-")) {
    throw new TypeError(`${label} must not start with "-"`);
  }
  return value;
}

function assertSafeFile(value: unknown): string {
  return assertSafeOption("file", value);
}

function assertSafeCommand(command: unknown): readonly string[] {
  if (!Array.isArray(command) || command.length === 0) {
    throw new TypeError("command must be a non-empty array of strings");
  }
  const result: string[] = [];
  for (let index = 0; index < command.length; index += 1) {
    const argument = command[index];
    if (typeof argument !== "string") {
      throw new TypeError("command must contain only strings");
    }
    if (argument.includes("\0")) {
      throw new TypeError("command arguments must not contain NUL bytes");
    }
    if (index === 0 && argument.length === 0) {
      throw new TypeError("command executable must be a non-empty string");
    }
    result.push(argument);
  }
  return result;
}

function assertSafeActionList(actions: unknown): readonly string[] {
  if (!Array.isArray(actions) || actions.length === 0) {
    throw new TypeError("actions must be a non-empty array of action names");
  }
  const result = actions.map((action, index) => assertSafeOption(`actions[${index}]`, action));
  if (new Set(result).size !== result.length) {
    throw new TypeError("actions must be distinct");
  }
  return result;
}

function assertJobs(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 1 || value > 8) {
    throw new TypeError("jobs must be a positive integer between 1 and 8");
  }
  return value;
}

function assertOlderThanHours(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    throw new TypeError("olderThanHours must be a non-negative finite number");
  }
  return value;
}

function formatHoursArgument(value: number): string {
  const raw = String(value);
  if (!/[eE]/.test(raw)) return raw;
  const [mantissa = "", exponentText = "0"] = raw.split(/[eE]/);
  const exponent = Number.parseInt(exponentText, 10);
  const negative = mantissa.startsWith("-");
  const unsigned = negative ? mantissa.slice(1) : mantissa;
  const dot = unsigned.indexOf(".");
  const digits = unsigned.replace(".", "");
  const decimalPosition = (dot === -1 ? digits.length : dot) + exponent;
  let expanded: string;
  if (decimalPosition <= 0) {
    expanded = `0.${"0".repeat(-decimalPosition)}${digits}`;
  } else if (decimalPosition >= digits.length) {
    expanded = `${digits}${"0".repeat(decimalPosition - digits.length)}`;
  } else {
    expanded = `${digits.slice(0, decimalPosition)}.${digits.slice(decimalPosition)}`;
  }
  return negative ? `-${expanded}` : expanded;
}

function mergeEnvironment(
  base: Readonly<Record<string, string | undefined>>,
  ...overrides: ReadonlyArray<Readonly<Record<string, string | undefined>> | undefined>
): NodeJS.ProcessEnv {
  const result: NodeJS.ProcessEnv = {};
  for (const source of [base, ...overrides]) {
    if (!source) continue;
    for (const [key, value] of Object.entries(source)) {
      if (value === undefined) {
        delete result[key];
      } else {
        result[key] = value;
      }
    }
  }
  return result;
}

function record(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value as Record<string, unknown>;
}

function stringValue(value: unknown, label: string): string {
  if (typeof value !== "string") {
    throw new TypeError(`${label} must be a string`);
  }
  return value;
}

function stringArray(value: unknown, label: string): readonly string[] {
  if (!Array.isArray(value) || value.some((item) => typeof item !== "string")) {
    throw new TypeError(`${label} must be an array of strings`);
  }
  return value as string[];
}

function secretNames(value: unknown, label: string): readonly string[] {
  if (!Array.isArray(value)) {
    throw new TypeError(`${label} must be an array of secret names`);
  }
  return value.map((item, index) => {
    if (
      typeof item !== "string" ||
      item.length === 0 ||
      hasControlCharacter(item) ||
      item.includes("=")
    ) {
      throw new TypeError(
        `${label}[${index}] must be a non-empty environment variable name without '=' or control characters`,
      );
    }
    return item;
  });
}

function parseResolveResult(stdout: string, result: NativeResult): NativeResolveResult {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stdout);
  } catch {
    throw new NativeBiodomeError("native resolve returned invalid JSON", result);
  }
  try {
    const root = record(parsed, "resolve result");
    const env = record(root.env, "resolve result env");
    const recipes = record(root.recipes, "resolve result recipes");
    const processes = record(root.processes, "resolve result processes");
    const input = record(root.input, "resolve result input");

    const parsedEnv: Record<string, string> = {};
    for (const [key, value] of Object.entries(env)) {
      parsedEnv[key] = stringValue(value, `resolve result env.${key}`);
    }

    const parsedRecipes: Record<string, NativeRecipeResolution> = {};
    for (const [key, value] of Object.entries(recipes)) {
      const recipe = record(value, `resolve result recipes.${key}`);
      parsedRecipes[key] = {
        source: stringValue(recipe.source, `resolve result recipes.${key}.source`),
      };
    }

    const parsedProcesses: Record<string, NativeProcessResolution> = {};
    for (const [key, value] of Object.entries(processes)) {
      const processInfo = record(value, `resolve result processes.${key}`);
      if (
        typeof processInfo.port !== "number" ||
        !Number.isInteger(processInfo.port) ||
        processInfo.port < 0
      ) {
        throw new TypeError(`resolve result processes.${key}.port must be a non-negative integer`);
      }
      parsedProcesses[key] = {
        command: stringArray(processInfo.command, `resolve result processes.${key}.command`),
        port: processInfo.port,
        health: stringValue(processInfo.health, `resolve result processes.${key}.health`),
      };
    }

    const intent =
      root.intent === undefined ? undefined : stringValue(root.intent, "resolve result intent");
    const secrets =
      root.secrets === undefined ? undefined : secretNames(root.secrets, "resolve result secrets");
    const result =
      root.result === undefined ? undefined : stringValue(root.result, "resolve result result");

    return {
      project: stringValue(root.project, "resolve result project"),
      target: stringValue(root.target, "resolve result target"),
      runtime: stringValue(root.runtime, "resolve result runtime"),
      profile: stringValue(root.profile, "resolve result profile"),
      env: parsedEnv,
      recipes: parsedRecipes,
      processes: parsedProcesses,
      action: stringValue(root.action, "resolve result action"),
      ...(intent !== undefined ? { intent } : {}),
      ...(secrets !== undefined ? { secrets } : {}),
      command: stringArray(root.command, "resolve result command"),
      outputs: stringArray(root.outputs, "resolve result outputs"),
      ...(result !== undefined ? { result } : {}),
      requires: stringArray(root.requires, "resolve result requires"),
      timeout: stringValue(root.timeout, "resolve result timeout"),
      cleanup: stringValue(root.cleanup, "resolve result cleanup"),
      input,
    };
  } catch (error) {
    if (error instanceof NativeBiodomeError) throw error;
    const message = error instanceof Error ? error.message : "invalid resolve result";
    throw new NativeBiodomeError(`native resolve returned malformed result: ${message}`, result);
  }
}

function validateEnvironment(env: Readonly<Record<string, string | undefined>> | undefined) {
  if (env === undefined) return;
  if (typeof env !== "object" || env === null || Array.isArray(env)) {
    throw new TypeError("environment overrides must be an object");
  }
  for (const [key, value] of Object.entries(env)) {
    if (key.length === 0 || key.includes("=") || key.includes("\0")) {
      throw new TypeError(
        "environment variable names must be non-empty and must not contain '=' or NUL",
      );
    }
    if (value !== undefined && typeof value !== "string") {
      throw new TypeError(`environment variable ${key} must be a string`);
    }
    if (value !== undefined && value.includes("\0")) {
      throw new TypeError(`environment variable ${key} must not contain NUL bytes`);
    }
  }
}

function rawError(message: string, raw: SpawnedBytes): NativeBiodomeError {
  const stdout = raw.stdout.toString("utf8");
  const stderr = raw.stderr.toString("utf8");
  return new NativeBiodomeError(message, {
    exitCode: raw.exitCode,
    signal: raw.signal,
    stdout,
    stderr,
    diagnostics: raw.diagnostics,
  });
}

function byteResult(raw: SpawnedBytes): NativeByteResult {
  return {
    exitCode: raw.exitCode,
    signal: raw.signal,
    stdout: raw.stdout,
    stderr: raw.stderr,
    diagnostics: raw.diagnostics,
  };
}

function assertTemplateDirectory(templatePath: string, result: NativeResult): string {
  let templateInfo;
  try {
    templateInfo = lstatSync(templatePath);
  } catch (error) {
    throw new NativeBiodomeError(
      `native prepare template path is not accessible: ${templatePath} (${messageOf(error)})`,
      result,
    );
  }
  if (templateInfo.isSymbolicLink() || !templateInfo.isDirectory()) {
    throw new NativeBiodomeError(
      `native prepare template path must be a real directory: ${templatePath}`,
      result,
    );
  }
  const snapshotPath = join(templatePath, "snapshot");
  let snapshotInfo;
  try {
    snapshotInfo = lstatSync(snapshotPath);
  } catch (error) {
    throw new NativeBiodomeError(
      `native prepare template snapshot is not accessible: ${snapshotPath} (${messageOf(error)})`,
      result,
    );
  }
  if (snapshotInfo.isSymbolicLink() || !snapshotInfo.isDirectory()) {
    throw new NativeBiodomeError(
      `native prepare template snapshot must be a real directory: ${snapshotPath}`,
      result,
    );
  }
  return snapshotPath;
}

function parseTemplatePath(stdout: string, result: NativeResult): string {
  const lines = stdout.split(/\r?\n/);
  let index = lines.length - 1;
  while (index >= 0 && lines[index] === "") index -= 1;
  if (index < 0) {
    throw new NativeBiodomeError("native prepare did not print BIODOME_TEMPLATE", result);
  }
  const finalLine = lines[index] ?? "";
  const prefix = "BIODOME_TEMPLATE=";
  if (!finalLine.startsWith(prefix)) {
    throw new NativeBiodomeError(
      "native prepare final stdout line must be BIODOME_TEMPLATE=/absolute/path",
      result,
    );
  }
  const rawPath = finalLine.slice(prefix.length);
  if (rawPath.length === 0 || hasControlCharacter(rawPath)) {
    throw new NativeBiodomeError("native prepare printed an invalid template path", result);
  }
  if (!isAbsolute(rawPath)) {
    throw new NativeBiodomeError("native prepare template path must be absolute", result);
  }
  return resolve(rawPath);
}

export function createNativeBiodome(options: NativeBiodomeOptions): NativeBiodome {
  if (typeof options !== "object" || options === null) {
    throw new TypeError("native options must be an object");
  }
  const binaryPath = assertTrustedAbsolutePath("binaryPath", options.binaryPath);
  const projectRoot = assertTrustedAbsolutePath("projectRoot", options.projectRoot);
  validateEnvironment(options.env);
  const baseEnv = options.env ? Object.freeze({ ...options.env }) : undefined;
  const configPath = DEFAULT_NATIVE_CONFIG_PATH;
  const allocatedNames = new Set<string>();

  function fileOrDefault(file: string | undefined): string {
    return file === undefined ? configPath : assertSafeFile(file);
  }

  function spawnBytes(
    args: readonly string[],
    callEnv?: Readonly<Record<string, string | undefined>>,
  ): Promise<SpawnedBytes> {
    validateEnvironment(callEnv);
    const env = mergeEnvironment(process.env, baseEnv, callEnv);
    return new Promise((resolvePromise, reject) => {
      let child;
      try {
        child = spawn(binaryPath, [...args], {
          cwd: projectRoot,
          env,
          shell: false,
          stdio: ["ignore", "pipe", "pipe"],
          windowsHide: true,
        });
      } catch (error) {
        const message = error instanceof Error ? error.message : "failed to spawn native CLI";
        reject(new NativeBiodomeError(`native CLI spawn failed: ${message}`));
        return;
      }

      const stdoutChunks: Buffer[] = [];
      const stderrChunks: Buffer[] = [];
      child.stdout.on("data", (chunk: Buffer) => stdoutChunks.push(chunk));
      child.stderr.on("data", (chunk: Buffer) => stderrChunks.push(chunk));
      child.once("error", (error) => {
        reject(new NativeBiodomeError(`native CLI spawn failed: ${error.message}`));
      });
      child.once("close", (exitCode, signal) => {
        const stdoutBuffer = Buffer.concat(stdoutChunks);
        const stderrBuffer = Buffer.concat(stderrChunks);
        const stderr = stderrBuffer.toString("utf8");
        resolvePromise({
          exitCode,
          signal,
          stdout: stdoutBuffer,
          stderr: stderrBuffer,
          diagnostics: diagnosticsFromStderr(stderr),
        });
      });
    });
  }

  async function execute(
    args: readonly string[],
    callEnv?: Readonly<Record<string, string | undefined>>,
  ): Promise<NativeResult> {
    const raw = await spawnBytes(args, callEnv);
    return {
      exitCode: raw.exitCode,
      signal: raw.signal,
      stdout: raw.stdout.toString("utf8"),
      stderr: raw.stderr.toString("utf8"),
      diagnostics: raw.diagnostics,
    };
  }

  function lifecycleArgs(command: string, callOptions: NativeCommandOptions): string[] {
    const args = [command];
    if (callOptions.target !== undefined) {
      args.push(assertSafeOption("target", callOptions.target));
    }
    if (callOptions.profile !== undefined) {
      args.push("--profile", assertSafeOption("profile", callOptions.profile));
    }
    args.push("--file", fileOrDefault(callOptions.file));
    return args;
  }

  function lifecycle(
    command: string,
    callOptions: NativeCommandOptions = {},
  ): Promise<NativeResult> {
    return execute(lifecycleArgs(command, callOptions), callOptions.env);
  }

  function allocateForkName(): string {
    for (let attempt = 0; attempt < 8; attempt += 1) {
      const name = `fork-${randomBytes(12).toString("hex")}`;
      if (!allocatedNames.has(name)) {
        allocatedNames.add(name);
        return name;
      }
    }
    throw new NativeBiodomeError("cannot allocate a unique native sandbox name");
  }

  function createEnvironmentHandle(
    name: string,
    templatePath: string,
    snapshotPath: string,
    target: string,
    profile: string,
  ): NativeEnvironment {
    let destroyed = false;
    let destroyPromise: Promise<void> | undefined;

    function assertLive(): void {
      if (destroyed) {
        throw new NativeBiodomeError(`Native environment "${name}" has been destroyed`);
      }
    }

    const environment: NativeEnvironment = {
      name,
      id: name,
      deploymentId: name,
      binaryPath,
      projectRoot,
      rootDir: projectRoot,
      target,
      profile,
      templatePath,
      snapshotPath,
      owned: true,
      async exec(argv: readonly string[]): Promise<NativeByteResult> {
        assertLive();
        const safeArgv = assertSafeCommand(argv);
        const raw = await spawnBytes(["vm", "exec", name, "--", ...safeArgv]);
        return byteResult(raw);
      },
      async push(localDir: string, pushOptions: NativePushOptions = {}): Promise<NativeByteResult> {
        assertLive();
        if (typeof pushOptions !== "object" || pushOptions === null) {
          throw new TypeError("push options must be an object");
        }
        const args = ["vm", "push", name, assertSafeOption("localDir", localDir)];
        if (pushOptions.dest !== undefined) {
          args.push("--dest", assertSafeOption("dest", pushOptions.dest));
        }
        if (pushOptions.chown !== undefined) {
          args.push("--chown", assertSafeOption("chown", pushOptions.chown));
        }
        if (pushOptions.exclude !== undefined) {
          if (!Array.isArray(pushOptions.exclude)) {
            throw new TypeError("exclude must be an array of strings");
          }
          for (let index = 0; index < pushOptions.exclude.length; index += 1) {
            args.push(
              "--exclude",
              assertSafeOption(`exclude[${index}]`, pushOptions.exclude[index]),
            );
          }
        }
        const raw = await spawnBytes(args);
        return byteResult(raw);
      },
      async pull(
        remotePath: string,
        localDir: string,
        pullOptions: NativePullOptions = {},
      ): Promise<NativeByteResult> {
        assertLive();
        if (typeof pullOptions !== "object" || pullOptions === null) {
          throw new TypeError("pull options must be an object");
        }
        const args = [
          "vm",
          "pull",
          name,
          assertSafeOption("remotePath", remotePath),
          assertSafeOption("localDir", localDir),
        ];
        if (pullOptions.cwd !== undefined) {
          args.push("--cwd", assertSafeOption("cwd", pullOptions.cwd));
        }
        const raw = await spawnBytes(args);
        return byteResult(raw);
      },
      destroy(): Promise<void> {
        if (destroyed) return Promise.resolve();
        if (destroyPromise) return destroyPromise;
        destroyPromise = (async () => {
          try {
            const raw = await spawnBytes(["vm", "rm", name]);
            if (raw.exitCode !== 0) {
              throw rawError(`native vm rm failed with exit code ${raw.exitCode ?? "null"}`, raw);
            }
            destroyed = true;
            allocatedNames.delete(name);
          } catch (error) {
            destroyPromise = undefined;
            throw error;
          }
        })();
        return destroyPromise;
      },
    };
    return Object.freeze(environment);
  }

  async function forkFromSnapshot(
    snapshotPath: string,
    templatePath: string,
    target: string,
    profile: string,
  ): Promise<NativeEnvironment> {
    const name = allocateForkName();
    let result: NativeResult;
    try {
      result = await execute(["vm", "fork", name, "--snapshot", snapshotPath]);
    } catch (error) {
      allocatedNames.delete(name);
      throw error;
    }
    if (result.exitCode !== 0) {
      const primary = new NativeBiodomeError(
        `native vm fork failed with exit code ${result.exitCode ?? "null"}`,
        result,
      );
      let cleanupError: unknown;
      try {
        const cleanup = await execute(["vm", "rm", name]);
        if (cleanup.exitCode !== 0) {
          cleanupError = new NativeBiodomeError(
            `native vm rm failed with exit code ${cleanup.exitCode ?? "null"}`,
            cleanup,
          );
        }
      } catch (error) {
        cleanupError = error;
      }
      allocatedNames.delete(name);
      if (cleanupError !== undefined) {
        throw combineCleanupFailure(primary, cleanupError, "Native environment fork failed");
      }
      throw primary;
    }
    return createEnvironmentHandle(name, templatePath, snapshotPath, target, profile);
  }

  function createTemplateHandle(
    templatePath: string,
    snapshotPath: string,
    target: string,
    profile: string,
    file: string,
  ): NativeTemplate {
    const templateEnv: Readonly<Record<string, string>> = Object.freeze({
      BIODOME_TEMPLATE: templatePath,
    });

    function invocationEnv(
      overrides: Readonly<Record<string, string | undefined>> | undefined,
    ): Readonly<Record<string, string | undefined>> {
      if (overrides === undefined) return templateEnv;
      validateEnvironment(overrides);
      return { ...overrides, BIODOME_TEMPLATE: templatePath };
    }

    async function fork(): Promise<NativeEnvironment> {
      return forkFromSnapshot(snapshotPath, templatePath, target, profile);
    }

    const template: NativeTemplate = {
      binaryPath,
      projectRoot,
      rootDir: projectRoot,
      target,
      profile,
      configPath,
      file,
      templatePath,
      snapshotPath,
      async run(action: string, runOptions: NativeTemplateRunOptions = {}): Promise<NativeResult> {
        if (typeof runOptions !== "object" || runOptions === null || Array.isArray(runOptions)) {
          throw new TypeError("run options must be an object");
        }
        const safeAction = assertSafeOption("action", action);
        const args = ["run", safeAction, "--target", target];
        args.push("--file", file);
        args.push("--profile", profile);
        return execute(args, invocationEnv(runOptions.env));
      },
      async parallel(
        actions: readonly string[],
        parallelOptions: NativeParallelOptions = {},
      ): Promise<NativeResult> {
        if (
          typeof parallelOptions !== "object" ||
          parallelOptions === null ||
          Array.isArray(parallelOptions)
        ) {
          throw new TypeError("parallel options must be an object");
        }
        const safeActions = assertSafeActionList(actions);
        const args = ["parallel", ...safeActions, "--target", target];
        if (file !== configPath) {
          args.push("--file", file);
        }
        args.push("--profile", profile);
        if (parallelOptions.jobs !== undefined) {
          args.push("--jobs", String(assertJobs(parallelOptions.jobs)));
        }
        return execute(args, invocationEnv(parallelOptions.env));
      },
      fork,
      async withEnvironment<T>(
        callback: (environment: NativeEnvironment) => T | Promise<T>,
      ): Promise<T> {
        if (typeof callback !== "function") {
          throw new TypeError("callback must be a function");
        }
        const environment = await fork();
        let result: T;
        try {
          result = await callback(environment);
        } catch (error) {
          try {
            await environment.destroy();
          } catch (cleanupError) {
            throw combineCleanupFailure(error, cleanupError, "Native environment callback failed");
          }
          throw error;
        }
        await environment.destroy();
        return result;
      },
    };
    return Object.freeze(template);
  }

  async function resolveInput(input: NativeResolveInput = {}): Promise<NativeResolveResult> {
    const args = ["resolve", fileOrDefault(input.file)];
    if (input.target !== undefined) {
      args.push("--target", assertSafeOption("target", input.target));
    }
    if (input.profile !== undefined) {
      args.push("--profile", assertSafeOption("profile", input.profile));
    }
    if (input.action !== undefined) {
      args.push("--action", assertSafeOption("action", input.action));
    }
    const result = await execute(args);
    if (result.exitCode !== 0) {
      throw new NativeBiodomeError(
        `native resolve failed with exit code ${result.exitCode ?? "null"}`,
        result,
      );
    }
    return parseResolveResult(result.stdout, result);
  }

  return {
    binaryPath,
    projectRoot,
    configPath,
    async resolve(input: NativeResolveInput = {}): Promise<NativeResolveResult> {
      return resolveInput(input);
    },
    async run(action: string, callOptions: NativeRunOptions = {}): Promise<NativeResult> {
      const safeAction = assertSafeOption("action", action);
      const args = ["run", safeAction];
      if (callOptions.target !== undefined) {
        args.push("--target", assertSafeOption("target", callOptions.target));
      }
      args.push("--file", fileOrDefault(callOptions.file));
      if (callOptions.profile !== undefined) {
        args.push("--profile", assertSafeOption("profile", callOptions.profile));
      }
      return execute(args, callOptions.env);
    },
    async build(callOptions?: NativeCommandOptions): Promise<NativeResult> {
      return lifecycle("build", callOptions);
    },
    async prepare(callOptions?: NativeCommandOptions): Promise<NativeResult> {
      return lifecycle("prepare", callOptions);
    },
    async prepareTemplate(input: NativePrepareTemplateOptions): Promise<NativeTemplate> {
      if (typeof input !== "object" || input === null) {
        throw new TypeError("prepareTemplate options must be an object");
      }
      const target = assertSafeOption("target", input.target);
      const file = fileOrDefault(input.file);
      let profile =
        input.profile === undefined ? undefined : assertSafeOption("profile", input.profile);
      if (profile === undefined) {
        const resolved = await resolveInput({ file, target });
        profile = assertSafeOption("resolved profile", resolved.profile);
      }
      const args = ["prepare", target, "--profile", profile, "--file", file];
      const result = await execute(args);
      if (result.exitCode !== 0) {
        throw new NativeBiodomeError(
          `native prepare failed with exit code ${result.exitCode ?? "null"}`,
          result,
        );
      }
      const templatePath = parseTemplatePath(result.stdout, result);
      const snapshotPath = assertTemplateDirectory(templatePath, result);
      return createTemplateHandle(templatePath, snapshotPath, target, profile, file);
    },
    async up(callOptions?: NativeCommandOptions): Promise<NativeResult> {
      return lifecycle("up", callOptions);
    },
    async down(callOptions?: NativeCommandOptions): Promise<NativeResult> {
      return lifecycle("down", callOptions);
    },
    async status(callOptions?: NativeCommandOptions): Promise<NativeResult> {
      return lifecycle("status", callOptions);
    },
    async exec(
      command: readonly string[],
      callOptions: NativeExecOptions = {},
    ): Promise<NativeResult> {
      const safeCommand = assertSafeCommand(command);
      const args = ["exec"];
      if (callOptions.target !== undefined) {
        args.push("--target", assertSafeOption("target", callOptions.target));
      }
      args.push("--file", fileOrDefault(callOptions.file));
      if (callOptions.profile !== undefined) {
        args.push("--profile", assertSafeOption("profile", callOptions.profile));
      }
      args.push("--", ...safeCommand);
      return execute(args, callOptions.env);
    },
    async listTemplates(): Promise<NativeResult> {
      return execute(["cache", "ls", "--json"]);
    },
    async pruneTemplates(input: NativePruneTemplatesOptions): Promise<NativeResult> {
      if (typeof input !== "object" || input === null || Array.isArray(input)) {
        throw new TypeError("pruneTemplates options must be an object");
      }
      const olderThanHours = assertOlderThanHours(input.olderThanHours);
      if (input.apply !== undefined && typeof input.apply !== "boolean") {
        throw new TypeError("apply must be a boolean");
      }
      const args = ["cache", "prune", "--older-than", formatHoursArgument(olderThanHours)];
      if (input.apply === true) {
        args.push("--apply");
      }
      args.push("--json");
      return execute(args);
    },
  };
}
