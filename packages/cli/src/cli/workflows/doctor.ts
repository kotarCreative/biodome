import { spawn } from "node:child_process";
import { accessSync, constants, existsSync, lstatSync, readdirSync } from "node:fs";
import { createServer } from "node:net";
import { join } from "node:path";
import { Effect } from "effect";
import { validateFeaturesEffect } from "@kotarcreative/biodome-core";
import {
  NoOpEventStoreLive,
  PlanError,
  collectEnvReferencesFromOptions,
  createTargetOperation,
  ensureGitignoreEntries,
  isSandboxError,
  mergeDotenv,
  preflightTargetCompatibility,
  providerProfile,
  readDotenv,
  sandboxErrorMessage,
  supportsAvailability,
  supportsTargetValidation,
  writeDotenv,
} from "@kotarcreative/biodome-core/operations";
import type {
  SandboxError,
  TargetOperation,
  TargetOperationDependencies,
} from "@kotarcreative/biodome-core/operations";
import { createPromptSession } from "./env.js";
import type { PromptFn, PromptSession } from "./env.js";
import { initWorkflow } from "./project.js";
import { liveTargetOperationDependencies, operationInput } from "../target-operation.js";

export type DoctorCheckStatus = "pass" | "fail" | "warn" | "skip";

export interface DoctorCheck {
  readonly name: string;
  readonly status: DoctorCheckStatus;
  readonly message: string;
  readonly hint?: string;
}

export interface DoctorRepair {
  readonly kind: "init" | "environment";
  readonly status: "applied" | "declined" | "skipped" | "failed";
  readonly message: string;
}

export interface DoctorReport {
  readonly ok: boolean;
  readonly target: string;
  readonly driver?: string;
  readonly checks: readonly DoctorCheck[];
  readonly summary: Readonly<Record<DoctorCheckStatus, number>>;
  readonly repairs?: readonly DoctorRepair[];
}

export interface ProbeResult {
  readonly exitCode: number | null;
  readonly stdout: string;
  readonly stderr: string;
  readonly notFound: boolean;
  readonly timedOut: boolean;
}

export type CommandRunner = (command: string, args: readonly string[]) => Promise<ProbeResult>;

export type PortAvailability = "available" | "in-use" | "unverified";
export type PortChecker = (port: number, host: string) => Promise<PortAvailability>;

export type ConfirmFn = (question: string) => Promise<boolean>;

export interface DoctorDependencies {
  readonly buildTargetPlan?: TargetOperationDependencies["buildTargetPlan"];
  readonly getDriver?: TargetOperationDependencies["getDriver"];
  readonly runCommand?: CommandRunner;
  readonly checkPort?: PortChecker;
  readonly env?: Readonly<Record<string, string | undefined>>;
  readonly fix?: boolean;
  readonly interactive?: boolean;
  readonly confirm?: ConfirmFn;
  readonly prompt?: PromptFn;
  readonly output?: NodeJS.WriteStream;
  readonly init?: typeof initWorkflow;
}

const PROBE_TIMEOUT_MS = 15_000;
const PROBE_OUTPUT_LIMIT = 64 * 1024;
const LOCAL_DOCKER_HOST = "127.0.0.1";

function isNotFound(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    "code" in error &&
    (error as NodeJS.ErrnoException).code === "ENOENT"
  );
}

function defaultRunCommand(command: string, args: readonly string[]): Promise<ProbeResult> {
  return new Promise((resolve) => {
    let stdout = "";
    let stderr = "";
    let settled = false;
    let timedOut = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const finish = (result: ProbeResult) => {
      if (settled) return;
      settled = true;
      if (timer !== undefined) clearTimeout(timer);
      resolve(result);
    };

    const append = (current: string, chunk: unknown): string => {
      if (current.length >= PROBE_OUTPUT_LIMIT) return current;
      const text = typeof chunk === "string" ? chunk : String(chunk);
      return current + text.slice(0, PROBE_OUTPUT_LIMIT - current.length);
    };

    let child;
    try {
      child = spawn(command, [...args], {
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
      });
    } catch (error) {
      finish({
        exitCode: null,
        stdout,
        stderr,
        notFound: isNotFound(error),
        timedOut: false,
      });
      return;
    }

    timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGKILL");
      finish({ exitCode: null, stdout, stderr, notFound: false, timedOut: true });
    }, PROBE_TIMEOUT_MS);

    child.stdout?.on("data", (chunk) => {
      stdout = append(stdout, chunk);
    });
    child.stderr?.on("data", (chunk) => {
      stderr = append(stderr, chunk);
    });
    child.on("error", (error) => {
      finish({
        exitCode: null,
        stdout,
        stderr,
        notFound: isNotFound(error),
        timedOut,
      });
    });
    child.on("close", (code) => {
      finish({ exitCode: code, stdout, stderr, notFound: false, timedOut });
    });
  });
}

function defaultCheckPort(port: number, host: string): Promise<PortAvailability> {
  return new Promise((resolve) => {
    const server = createServer();
    server.unref();
    server.once("error", (error) => {
      resolve((error as NodeJS.ErrnoException).code === "EADDRINUSE" ? "in-use" : "unverified");
    });
    server.listen({ port, host, exclusive: true }, () => {
      server.close(() => resolve("available"));
    });
  });
}

function check(
  name: string,
  status: DoctorCheckStatus,
  message: string,
  hint?: string,
): DoctorCheck {
  return hint === undefined ? { name, status, message } : { name, status, message, hint };
}

function report(
  target: string,
  driver: string | undefined,
  checks: readonly DoctorCheck[],
): DoctorReport {
  const summary: Record<DoctorCheckStatus, number> = { pass: 0, fail: 0, warn: 0, skip: 0 };
  for (const entry of checks) summary[entry.status] += 1;
  return {
    ok: summary.fail === 0,
    target,
    ...(driver === undefined ? {} : { driver }),
    checks,
    summary,
  };
}

function skippedDependents(reason: string): DoctorCheck[] {
  return [
    check("provider", "skip", reason),
    check("environment", "skip", reason),
    check("runtime", "skip", reason),
    check("ports", "skip", reason),
  ];
}

function availableTargetNames(rootDir: string): string[] {
  const targetsDir = join(rootDir, ".biodome", "targets");
  if (!existsSync(targetsDir)) return [];
  try {
    const names = readdirSync(targetsDir)
      .filter((entry) => entry.endsWith(".mjs") || entry.endsWith(".js"))
      .map((entry) => entry.replace(/\.(mjs|js)$/, ""));
    return [...new Set(names)].sort();
  } catch {
    return [];
  }
}

interface PathState {
  readonly exists: boolean;
  readonly symlink: boolean;
  readonly file: boolean;
  readonly directory: boolean;
  readonly error?: string;
}

function inspectPath(path: string): PathState {
  try {
    const stat = lstatSync(path);
    return {
      exists: true,
      symlink: stat.isSymbolicLink(),
      file: stat.isFile(),
      directory: stat.isDirectory(),
    };
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      return { exists: false, symlink: false, file: false, directory: false };
    }
    return {
      exists: true,
      symlink: false,
      file: false,
      directory: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

function isWritableFile(path: string): string | undefined {
  try {
    accessSync(path, constants.R_OK | constants.W_OK);
    return undefined;
  } catch (error) {
    return error instanceof Error ? error.message : String(error);
  }
}

function configHint(rootDir: string, message: string): string {
  if (/Missing biodome config file/i.test(message)) {
    const biodome = inspectPath(join(rootDir, ".biodome"));
    if (!biodome.exists) {
      return 'Run "biodome init" from the project root to create .biodome/config.json, or change to the directory that contains .biodome/.';
    }
    if (biodome.error !== undefined) {
      return `Cannot inspect .biodome/: ${biodome.error}. Check its permissions or path, then rerun "biodome doctor".`;
    }
    if (biodome.symlink) {
      return ".biodome/ is a symbolic link and is missing config.json. Restore .biodome/config.json in the intended directory or change to the correct project root.";
    }
    if (!biodome.directory) {
      return '.biodome exists but is not a directory. Move or remove that entry yourself, then rerun "biodome doctor" or "biodome init".';
    }
    return ".biodome/ exists but .biodome/config.json is missing. Restore that file from version control or fix the directory; biodome init will not overwrite an existing .biodome/.";
  }
  if (/Invalid JSON|Invalid config/i.test(message)) {
    return 'Fix .biodome/config.json and rerun "biodome doctor".';
  }
  if (/module|Failed to load/i.test(message)) {
    return 'Fix the .biodome configuration module error and rerun "biodome doctor".';
  }
  return 'Fix the reported problem in .biodome/ and rerun "biodome doctor".';
}

function initWriteBlockReason(rootDir: string): string | undefined {
  const biodome = inspectPath(join(rootDir, ".biodome"));
  if (biodome.exists) {
    if (biodome.error !== undefined) {
      return `Cannot inspect .biodome/: ${biodome.error}. Check its permissions or path before initializing.`;
    }
    if (biodome.symlink) {
      return ".biodome is a symbolic link; refusing to initialize through it. Replace it with a regular directory or fix the link yourself.";
    }
    return ".biodome/ already exists; refusing to overwrite it.";
  }
  const gitignore = inspectPath(join(rootDir, ".gitignore"));
  if (!gitignore.exists) return undefined;
  if (gitignore.error !== undefined) {
    return `Cannot inspect .gitignore: ${gitignore.error}. Check its permissions before initializing.`;
  }
  if (gitignore.symlink) {
    return ".gitignore is a symbolic link; refusing to write through it. Add .env and .biodome-build/ to your ignore rules manually or replace .gitignore with a regular file.";
  }
  if (!gitignore.file) {
    return ".gitignore is not a regular file; refusing to modify it.";
  }
  const writableError = isWritableFile(join(rootDir, ".gitignore"));
  if (writableError !== undefined) {
    return `Cannot read or write .gitignore: ${writableError}`;
  }
  return undefined;
}

function environmentWriteBlockReason(rootDir: string): string | undefined {
  const biodome = inspectPath(join(rootDir, ".biodome"));
  if (!biodome.exists) return ".biodome/ is missing; cannot save .biodome/.env.";
  if (biodome.error !== undefined) {
    return `Cannot inspect .biodome/: ${biodome.error}. Check its permissions before saving .biodome/.env.`;
  }
  if (biodome.symlink) {
    return ".biodome/ is a symbolic link; refusing to write .biodome/.env through it. Replace it with a regular directory or set the variables in your shell.";
  }
  if (!biodome.directory) {
    return ".biodome is not a directory; refusing to write .biodome/.env.";
  }

  const envPath = join(rootDir, ".biodome", ".env");
  const envFile = inspectPath(envPath);
  if (envFile.exists) {
    if (envFile.error !== undefined) {
      return `Cannot inspect .biodome/.env: ${envFile.error}. Check its permissions before saving.`;
    }
    if (envFile.symlink) {
      return ".biodome/.env is a symbolic link; refusing to write through it. Replace it with a regular file or set the variables in your shell.";
    }
    if (!envFile.file) {
      return ".biodome/.env is not a regular file; refusing to modify it.";
    }
    const writableError = isWritableFile(envPath);
    if (writableError !== undefined) {
      return `Cannot read or write .biodome/.env: ${writableError}`;
    }
  }

  const gitignorePath = join(rootDir, ".gitignore");
  const gitignore = inspectPath(gitignorePath);
  if (gitignore.exists) {
    if (gitignore.error !== undefined) {
      return `Cannot inspect .gitignore: ${gitignore.error}. Check its permissions before saving .biodome/.env.`;
    }
    if (gitignore.symlink) {
      return '.gitignore is a symbolic link; refusing to update it. Add .env to your ignore rules manually or replace .gitignore with a regular file, then set the variables in your shell or rerun "biodome doctor --fix".';
    }
    if (!gitignore.file) {
      return ".gitignore is not a regular file; refusing to update it.";
    }
    const writableError = isWritableFile(gitignorePath);
    if (writableError !== undefined) {
      return `Cannot read or write .gitignore: ${writableError}`;
    }
  }
  return undefined;
}

function targetHint(rootDir: string, message: string): string {
  if (/not found/i.test(message)) {
    const names = availableTargetNames(rootDir);
    return names.length > 0
      ? `Available targets: ${names.join(", ")}. Run "biodome doctor <target>".`
      : "No target modules were found in .biodome/targets/. Add a target module such as .biodome/targets/local.mjs.";
  }
  if (/Ambiguous target/i.test(message)) {
    return "Keep only one of the .mjs or .js target files for this name.";
  }
  if (/Host port \d+ is used by both/i.test(message)) {
    return 'Change one of the conflicting declared ports in .biodome/ and rerun "biodome doctor".';
  }
  return 'Fix the reported target or plan problem in .biodome/ and rerun "biodome doctor".';
}

function providerHint(driverId: string): string {
  if (driverId === "aws-ecs") {
    return 'Fix the aws-ecs target options or secret references in .biodome/targets/, then rerun "biodome doctor".';
  }
  return 'Adjust the target options or remove the unsupported requirements, then rerun "biodome doctor".';
}

function runtimeFailureHint(driverId: string): string {
  switch (driverId) {
    case "docker-compose":
      return 'Confirm "docker info" succeeds. If multiple Docker engines or contexts are configured, check "docker context show" and select the intended engine.';
    case "docker-sandbox":
      return 'Install Docker Sandboxes and run "sbx login", then confirm "sbx version" succeeds.';
    case "microvm":
      return "Build blood/bin/microvm in the Biodome source checkout or set BIODOME_MICROVM_BIN to the absolute executable path.";
    case "aws-ecs":
      return "Verify Docker, AWS credentials, region, and access to the configured ECR repository, then retry.";
    default:
      return 'Fix the provider error above and rerun "biodome doctor".';
  }
}

function probeDetail(probe: ProbeResult): string {
  if (probe.timedOut) return "timed out";
  const text = (probe.stderr.trim() || probe.stdout.trim()).replace(/\s+/g, " ");
  if (text === "") return `exited with code ${probe.exitCode ?? "unknown"}`;
  return text.length > 240 ? `${text.slice(0, 237)}...` : text;
}

async function diagnoseDockerCompose(
  runCommand: CommandRunner,
  providerMessage: string,
): Promise<{ message: string; hint?: string }> {
  const cli = await runCommand("docker", ["--version"]);
  if (cli.notFound) {
    return {
      message: "Docker CLI was not found on PATH.",
      hint: "Install Docker Engine or Docker Desktop and ensure the `docker` command is available on PATH.",
    };
  }
  if (cli.timedOut || cli.exitCode !== 0) {
    return {
      message: `Docker CLI is not runnable: ${probeDetail(cli)}.`,
      hint: 'Check "docker --version" and your PATH, then rerun "biodome doctor".',
    };
  }

  const daemon = await runCommand("docker", ["info"]);
  if (daemon.notFound) {
    return {
      message: "Docker CLI was not found on PATH.",
      hint: "Install Docker Engine or Docker Desktop and ensure the `docker` command is available on PATH.",
    };
  }
  if (daemon.timedOut) {
    return {
      message: `Timed out waiting for the Docker daemon ("docker info" did not finish in ${PROBE_TIMEOUT_MS / 1000}s).`,
      hint: 'Start the Docker engine and confirm "docker info" succeeds. If multiple engines are configured, check "docker context show".',
    };
  }
  if (daemon.exitCode !== 0) {
    return {
      message: `Docker CLI is installed, but the Docker daemon is not reachable: ${probeDetail(daemon)}.`,
      hint: 'Start the Docker engine and confirm "docker info" succeeds. If multiple engines or remote contexts are configured, check "docker context show" and select the intended engine.',
    };
  }

  const compose = await runCommand("docker", ["compose", "version"]);
  if (compose.notFound) {
    return {
      message: "Docker Compose is not available (the `docker compose` plugin was not found).",
      hint: 'Install the Docker Compose plugin and confirm "docker compose version" succeeds.',
    };
  }
  if (compose.timedOut || compose.exitCode !== 0) {
    return {
      message: `Docker Compose is not usable: ${probeDetail(compose)}.`,
      hint: 'Install or repair the Docker Compose plugin and confirm "docker compose version" succeeds.',
    };
  }

  return {
    message: `Docker availability check failed: ${providerMessage}`,
    hint: 'Run "docker version" and "docker info" to inspect the Docker connection, then rerun "biodome doctor".',
  };
}

function runtimeCheck(
  operation: TargetOperation,
  dependencies: DoctorDependencies,
): Effect.Effect<DoctorCheck> {
  return Effect.gen(function* () {
    const driver = operation.driver;
    if (!supportsAvailability(driver)) {
      return check(
        "runtime",
        "skip",
        `Runtime provider "${driver.id}" does not expose an availability check.`,
      );
    }
    const availability = yield* Effect.result(
      driver.ensureAvailable(operation.target).pipe(Effect.provide(NoOpEventStoreLive("doctor"))),
    );
    if (availability._tag === "Failure") {
      const failure = availability.failure;
      const message = isSandboxError(failure) ? sandboxErrorMessage(failure) : String(failure);
      if (driver.id === "docker-compose") {
        const diagnosis = yield* Effect.promise(() =>
          diagnoseDockerCompose(dependencies.runCommand ?? defaultRunCommand, message),
        );
        return check("runtime", "fail", diagnosis.message, diagnosis.hint);
      }
      return check("runtime", "fail", message, runtimeFailureHint(driver.id));
    }

    if (driver.id === "docker-compose") {
      const compose = yield* Effect.promise(() =>
        (dependencies.runCommand ?? defaultRunCommand)("docker", ["compose", "version"]),
      );
      if (compose.notFound) {
        return check(
          "runtime",
          "fail",
          "Docker Compose is not available (the `docker compose` plugin was not found).",
          'Install the Docker Compose plugin and confirm "docker compose version" succeeds.',
        );
      }
      if (compose.timedOut || compose.exitCode !== 0) {
        return check(
          "runtime",
          "fail",
          `Docker Compose is not usable: ${probeDetail(compose)}.`,
          'Install or repair the Docker Compose plugin and confirm "docker compose version" succeeds.',
        );
      }
      return check("runtime", "pass", "Docker CLI, daemon, and Compose plugin are available.");
    }
    return check("runtime", "pass", `Runtime provider "${driver.id}" is available.`);
  });
}

interface EnvRequirement {
  readonly name: string;
  readonly required: boolean;
  readonly hasDefault: boolean;
}

interface EnvironmentCheckResult {
  readonly check: DoctorCheck;
  readonly missingRequired: readonly string[];
}

function environmentCheck(
  rootDir: string,
  targetName: string,
  operation: TargetOperation,
  dependencies: DoctorDependencies,
): EnvironmentCheckResult {
  const requirements: EnvRequirement[] = [];
  const unsupported: string[] = [];
  const driverId = operation.driver.id;

  for (const reference of collectEnvReferencesFromOptions(operation.target.options)) {
    requirements.push({
      name: reference.name,
      required: reference.required,
      hasDefault: false,
    });
  }

  if (driverId !== "aws-ecs") {
    for (const envVar of operation.plan.runtime.envVars) {
      if (!envVar.from) continue;
      if ("env" in envVar.from) {
        requirements.push({
          name: envVar.from.env,
          required: envVar.required === true,
          hasDefault: envVar.default !== undefined,
        });
        continue;
      }
      // Secret ARN references have no local host-environment analog except in
      // the Compose-based drivers, which interpolate them from a host variable
      // named after the declared key.
      if (driverId === "docker-compose" || driverId === "docker-sandbox") {
        requirements.push({
          name: envVar.key,
          required: true,
          hasDefault: envVar.default !== undefined,
        });
      } else if (driverId === "microvm") {
        unsupported.push(
          `microvm cannot resolve AWS secret ARN reference for "${envVar.key}"; use a host environment reference instead`,
        );
      }
    }
  }

  if (requirements.length === 0 && unsupported.length === 0) {
    return {
      check: check("environment", "pass", "No environment variables are required for this target."),
      missingRequired: [],
    };
  }

  const fileValues = new Map<string, string>();
  for (const entry of readDotenv(join(rootDir, ".biodome", ".env")).entries) {
    fileValues.set(entry.key, entry.value);
  }
  const hostEnv = dependencies.env ?? process.env;
  const valueFor = (name: string): string | undefined => {
    const hostValue = hostEnv[name];
    return hostValue !== undefined ? hostValue : fileValues.get(name);
  };

  const missingRequired = new Set<string>();
  const missingOptional = new Set<string>();
  for (const requirement of requirements) {
    if (requirement.hasDefault) continue;
    const value = valueFor(requirement.name);
    if (value !== undefined && value !== "") continue;
    if (requirement.required) missingRequired.add(requirement.name);
    else missingOptional.add(requirement.name);
  }
  for (const name of missingRequired) missingOptional.delete(name);

  const requiredNames = [...missingRequired].sort();
  const optionalNames = [...missingOptional].sort();
  const details: string[] = [];
  if (requiredNames.length > 0) {
    details.push(`Missing required environment variables: ${requiredNames.join(", ")}.`);
  }
  details.push(...unsupported.map((message) => `${message}.`));
  if (optionalNames.length > 0) {
    details.push(`Optional environment variables are not set: ${optionalNames.join(", ")}.`);
  }
  const hint =
    requiredNames.length > 0
      ? `Set the missing variables in the shell or .biodome/.env, or run "biodome config env ${targetName}" to collect them.`
      : undefined;

  if (requiredNames.length > 0 || unsupported.length > 0) {
    return {
      check: check("environment", "fail", details.join(" "), hint),
      missingRequired: requiredNames,
    };
  }
  if (optionalNames.length > 0) {
    return {
      check: check(
        "environment",
        "warn",
        `Optional environment variables are not set: ${optionalNames.join(", ")}.`,
      ),
      missingRequired: [],
    };
  }
  return {
    check: check("environment", "pass", "All required environment variables are set."),
    missingRequired: [],
  };
}

interface PublishedPort {
  readonly host: number;
  readonly container: number;
  readonly owner: string;
}

function publishedPorts(operation: TargetOperation): PublishedPort[] {
  const ports: PublishedPort[] = [];
  for (const process of operation.plan.runtime.processes) {
    if (process.mode !== "daemon") continue;
    for (const port of process.ports) {
      ports.push({
        host: port.host,
        container: port.container,
        owner: `process "${process.name}"`,
      });
    }
  }
  for (const service of operation.plan.runtime.services) {
    for (const port of service.ports) {
      ports.push({
        host: port.host,
        container: port.container,
        owner: `service "${service.name}"`,
      });
    }
  }
  const seen = new Set<number>();
  return ports.filter((port) => {
    if (seen.has(port.host)) return false;
    seen.add(port.host);
    return true;
  });
}

function portsCheck(
  operation: TargetOperation,
  dependencies: DoctorDependencies,
): Effect.Effect<DoctorCheck> {
  return Effect.gen(function* () {
    if (operation.driver.id !== "docker-compose") {
      return check(
        "ports",
        "skip",
        `Local host port checks apply only to the docker-compose runtime; skipped for "${operation.driver.id}".`,
      );
    }
    const ports = publishedPorts(operation);
    if (ports.length === 0) {
      return check("ports", "pass", "No host ports are published by this target.");
    }
    const checkPort = dependencies.checkPort ?? defaultCheckPort;
    const inUse: PublishedPort[] = [];
    const unverified: PublishedPort[] = [];
    for (const port of ports) {
      const availability = yield* Effect.promise(() => checkPort(port.host, LOCAL_DOCKER_HOST));
      if (availability === "in-use") inUse.push(port);
      else if (availability === "unverified") unverified.push(port);
    }
    const labels = (items: PublishedPort[]) =>
      items.map((port) => `${LOCAL_DOCKER_HOST}:${port.host} (${port.owner})`).join(", ");

    if (inUse.length > 0) {
      const unverifiedMessage =
        unverified.length > 0 ? ` Could not verify host ports: ${labels(unverified)}.` : "";
      return check(
        "ports",
        "fail",
        `Host ports are already in use: ${labels(inUse)}.${unverifiedMessage}`,
        `Run "biodome status ${operation.target.name}" to check whether this target is already running. If it is, stop it with "biodome down ${operation.target.name}". Otherwise stop the process using those ports or change the declared host ports in .biodome/ and rerun "biodome doctor".`,
      );
    }
    if (unverified.length > 0) {
      return check(
        "ports",
        "warn",
        `Could not verify host ports: ${labels(unverified)}.`,
        "Check whether those ports are free before starting the target.",
      );
    }
    return check("ports", "pass", "All published host ports are available.");
  });
}

interface DoctorDiagnosis {
  readonly report: DoctorReport;
  readonly missingRequiredEnv: readonly string[];
}

function diagnoseDoctor(
  rootDir: string,
  targetName: string,
  dependencies: DoctorDependencies,
): Effect.Effect<DoctorDiagnosis, SandboxError> {
  return Effect.gen(function* () {
    const checks: DoctorCheck[] = [];
    const configResult = yield* Effect.result(validateFeaturesEffect(rootDir));
    if (configResult._tag === "Failure") {
      const message = sandboxErrorMessage(configResult.failure);
      checks.push(check("config", "fail", message, configHint(rootDir, message)));
      checks.push(check("target", "skip", "Skipped because project configuration is invalid."));
      checks.push(...skippedDependents("Skipped because project configuration is invalid."));
      return { report: report(targetName, undefined, checks), missingRequiredEnv: [] };
    }
    checks.push(check("config", "pass", "Project configuration and modules are valid."));

    const operationResult = yield* Effect.result(
      createTargetOperation(
        rootDir,
        targetName,
        { dryRun: true },
        {
          buildTargetPlan:
            dependencies.buildTargetPlan ?? liveTargetOperationDependencies.buildTargetPlan,
          getDriver: dependencies.getDriver ?? liveTargetOperationDependencies.getDriver,
        },
      ),
    );
    if (operationResult._tag === "Failure") {
      const message = sandboxErrorMessage(operationResult.failure);
      checks.push(check("target", "fail", message, targetHint(rootDir, message)));
      checks.push(...skippedDependents("Skipped because target validation failed."));
      return { report: report(targetName, undefined, checks), missingRequiredEnv: [] };
    }

    const operation = operationResult.success;
    const driver = operation.driver;
    checks.push(
      check(
        "target",
        "pass",
        `Target "${targetName}" and its computed plan are valid (provider: ${driver.id}).`,
      ),
    );

    let providerFailed = false;
    const compatibility = preflightTargetCompatibility(operation.plan, providerProfile(driver));
    if (!compatibility.compatible) {
      const details = compatibility.missing
        .map((issue) => `${issue.subject}${issue.reason ? ` (${issue.reason})` : ""}`)
        .join(", ");
      checks.push(
        check(
          "provider",
          "fail",
          `Target "${targetName}" is incompatible with provider "${driver.id}": ${details || "requirements are unsupported"}.`,
          providerHint(driver.id),
        ),
      );
      providerFailed = true;
    } else if (supportsTargetValidation(driver)) {
      const validation = yield* Effect.result(driver.validateTarget(operationInput(operation)));
      if (validation._tag === "Failure") {
        const message = isSandboxError(validation.failure)
          ? sandboxErrorMessage(validation.failure)
          : String(validation.failure);
        checks.push(check("provider", "fail", message, providerHint(driver.id)));
        providerFailed = true;
      } else {
        checks.push(
          check(
            "provider",
            "pass",
            `Provider "${driver.id}" configuration is valid for target "${targetName}".`,
          ),
        );
      }
    } else {
      checks.push(
        check(
          "provider",
          "pass",
          `Target "${targetName}" is compatible with provider "${driver.id}".`,
        ),
      );
    }

    const environment = environmentCheck(rootDir, targetName, operation, dependencies);
    checks.push(environment.check);

    if (providerFailed) {
      const reason = "Skipped because provider validation failed.";
      checks.push(check("runtime", "skip", reason));
      checks.push(check("ports", "skip", reason));
    } else {
      checks.push(yield* runtimeCheck(operation, dependencies));
      checks.push(yield* portsCheck(operation, dependencies));
    }

    return {
      report: report(targetName, driver.id, checks),
      missingRequiredEnv: environment.missingRequired,
    };
  });
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function doctorWorkflow(
  rootDir: string,
  targetName = "local",
  dependencies: DoctorDependencies = {},
): Effect.Effect<DoctorReport, SandboxError> {
  return Effect.gen(function* () {
    let diagnosis = yield* diagnoseDoctor(rootDir, targetName, dependencies);
    const canPrompt =
      dependencies.interactive ??
      (dependencies.prompt !== undefined ||
        dependencies.confirm !== undefined ||
        (process.stdin.isTTY === true && process.stdout.isTTY === true));
    if (!dependencies.fix || !canPrompt) return diagnosis.report;

    let session: PromptSession | undefined;
    const output = dependencies.output ?? process.stdout;
    const getPrompt = (): PromptFn => {
      if (dependencies.prompt !== undefined) return dependencies.prompt;
      session ??= createPromptSession(process.stdin, output);
      return session.prompt;
    };
    const askConfirmation = async (question: string): Promise<boolean> => {
      if (dependencies.confirm !== undefined) return dependencies.confirm(question);
      const answer = await getPrompt()(question);
      if (answer === undefined) return false;
      const normalized = answer.trim().toLowerCase();
      return normalized === "y" || normalized === "yes";
    };

    const repairs: DoctorRepair[] = [];
    const attempted = new Set<string>();
    const repairEffect = Effect.gen(function* () {
      for (let round = 0; round < 3; round++) {
        const reportValue = diagnosis.report;
        const configCheck = reportValue.checks.find((entry) => entry.name === "config");
        const initNeeded =
          configCheck?.status === "fail" &&
          /Missing biodome config file/i.test(configCheck.message) &&
          !inspectPath(join(rootDir, ".biodome")).exists;

        if (initNeeded) {
          if (attempted.has("init")) break;
          attempted.add("init");
          const blockReason = initWriteBlockReason(rootDir);
          if (blockReason !== undefined) {
            repairs.push({ kind: "init", status: "skipped", message: blockReason });
            break;
          }
          const question = `Create .biodome/ configuration files in ${rootDir} with "biodome init" and update .gitignore? [y/N]`;
          const confirmed = yield* Effect.result(
            Effect.tryPromise({
              try: () => askConfirmation(question),
              catch: (error) => new PlanError({ message: errorMessage(error) }),
            }),
          );
          if (confirmed._tag === "Failure") {
            repairs.push({
              kind: "init",
              status: "failed",
              message: `Could not read confirmation: ${sandboxErrorMessage(confirmed.failure)}`,
            });
            break;
          }
          if (!confirmed.success) {
            repairs.push({
              kind: "init",
              status: "declined",
              message: "Initialization declined; no files were written.",
            });
            break;
          }
          const initResult = yield* Effect.result(
            (dependencies.init ?? initWorkflow)(rootDir, false),
          );
          if (initResult._tag === "Failure") {
            const message = sandboxErrorMessage(initResult.failure);
            repairs.push({
              kind: "init",
              status: "failed",
              message: `Initialization failed: ${message}`,
            });
            diagnosis = yield* diagnoseDoctor(rootDir, targetName, dependencies);
            break;
          }
          repairs.push({ kind: "init", status: "applied", message: initResult.success.message });
          diagnosis = yield* diagnoseDoctor(rootDir, targetName, dependencies);
          continue;
        }

        if (diagnosis.missingRequiredEnv.length > 0) {
          if (attempted.has("environment")) break;
          attempted.add("environment");
          const blockReason = environmentWriteBlockReason(rootDir);
          if (blockReason !== undefined) {
            repairs.push({ kind: "environment", status: "skipped", message: blockReason });
            break;
          }
          const names = [...diagnosis.missingRequiredEnv].sort();
          const question = `Missing required environment variables: ${names.join(", ")}. Save values you enter to .biodome/.env and ensure .env is ignored in .gitignore? [y/N]`;
          const confirmed = yield* Effect.result(
            Effect.tryPromise({
              try: () => askConfirmation(question),
              catch: (error) => new PlanError({ message: errorMessage(error) }),
            }),
          );
          if (confirmed._tag === "Failure") {
            repairs.push({
              kind: "environment",
              status: "failed",
              message: `Could not read confirmation: ${sandboxErrorMessage(confirmed.failure)}`,
            });
            break;
          }
          if (!confirmed.success) {
            repairs.push({
              kind: "environment",
              status: "declined",
              message: "Environment repair declined; no files were written.",
            });
            break;
          }

          const updates: Record<string, string> = {};
          let promptFailure: string | undefined;
          for (const name of names) {
            const answerResult = yield* Effect.result(
              Effect.tryPromise({
                try: () => getPrompt()(`${name} (required, leave blank to skip)`),
                catch: (error) => new PlanError({ message: errorMessage(error) }),
              }),
            );
            if (answerResult._tag === "Failure") {
              promptFailure = sandboxErrorMessage(answerResult.failure);
              break;
            }
            const answer = answerResult.success;
            if (answer === undefined || answer.trim() === "") continue;
            updates[name] = answer;
          }
          if (promptFailure !== undefined) {
            repairs.push({
              kind: "environment",
              status: "failed",
              message: `Failed to read environment values: ${promptFailure}. No files were written.`,
            });
            break;
          }
          if (Object.keys(updates).length === 0) {
            repairs.push({
              kind: "environment",
              status: "skipped",
              message: "No values entered; .biodome/.env and .gitignore were not changed.",
            });
            break;
          }
          const writeBlock = environmentWriteBlockReason(rootDir);
          if (writeBlock !== undefined) {
            repairs.push({ kind: "environment", status: "skipped", message: writeBlock });
            break;
          }
          const writeResult = yield* Effect.result(
            Effect.try({
              try: () => {
                const envPath = join(rootDir, ".biodome", ".env");
                const merged = mergeDotenv(readDotenv(envPath), updates);
                // Doctor is a read-only invocation during startup, so protect
                // the env file explicitly before saving any secrets.
                ensureGitignoreEntries(rootDir, [".env"]);
                writeDotenv(envPath, merged);
              },
              catch: (error) =>
                new PlanError({ message: `Failed to save .biodome/.env: ${errorMessage(error)}` }),
            }),
          );
          if (writeResult._tag === "Failure") {
            repairs.push({
              kind: "environment",
              status: "failed",
              message: sandboxErrorMessage(writeResult.failure),
            });
            diagnosis = yield* diagnoseDoctor(rootDir, targetName, dependencies);
            break;
          }
          repairs.push({
            kind: "environment",
            status: "applied",
            message: `Saved ${Object.keys(updates).length} variable(s) to .biodome/.env; .env is ignored in .gitignore.`,
          });
          diagnosis = yield* diagnoseDoctor(rootDir, targetName, dependencies);
          continue;
        }

        break;
      }
    }).pipe(Effect.ensuring(Effect.sync(() => session?.close())));

    yield* repairEffect;
    return repairs.length === 0 ? diagnosis.report : { ...diagnosis.report, repairs };
  });
}

export function formatDoctorReport(reportValue: DoctorReport): string {
  const heading =
    reportValue.driver === undefined
      ? `Biodome doctor: target "${reportValue.target}"`
      : `Biodome doctor: target "${reportValue.target}" (${reportValue.driver})`;
  const lines = [heading];
  for (const entry of reportValue.checks) {
    lines.push(`[${entry.status.toUpperCase()}] ${entry.name}: ${entry.message}`);
    if (entry.hint !== undefined) lines.push(`  Hint: ${entry.hint}`);
  }
  if (reportValue.repairs !== undefined && reportValue.repairs.length > 0) {
    lines.push("Repairs:");
    for (const repair of reportValue.repairs) {
      lines.push(`  [${repair.status.toUpperCase()}] ${repair.kind}: ${repair.message}`);
    }
  }
  const failed = reportValue.summary.fail;
  lines.push(
    reportValue.ok ? "Result: ready" : `Result: ${failed} check${failed === 1 ? "" : "s"} failed`,
  );
  return lines.join("\n");
}
