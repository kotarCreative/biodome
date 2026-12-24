import { createHash } from "node:crypto";
import { existsSync, mkdirSync, rmSync, renameSync, writeFileSync } from "node:fs";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { Effect } from "effect";
import { generateCompose } from "../docker/generators/compose.js";
import { RuntimeError } from "../core/errors.js";
import { isSecretArnReference } from "../core/secrets.js";
import { needsStartupScript } from "../docker/generators/startup.js";
import { shellQuote } from "../docker/generators/shell.js";
import { capabilitiesOf } from "../core/capabilities.js";
import type { EventStore } from "../core/events.js";
import type { Plan, RuntimeTarget } from "../core/plan.js";
import { runtimeLayout } from "./layout.js";
import { renderCommonArtifacts, writeArtifacts } from "./artifacts.js";
import {
  captureTimedExec,
  collectArtifactsByCopying,
  ensureCliAvailable,
  workloadUser,
} from "./driver-kit.js";
import {
  captureCommandOutput,
  captureProcess,
  hostIdentityMappingEnv,
  imageRefFromLocalDigest,
  platformErrorMessage,
  runProcess,
  stagingImageRef,
  toRuntimeError,
} from "./proc.js";
import type {
  Artifact,
  ArtifactDriver,
  AvailableDriver,
  BuildResult,
  BuildableDriver,
  CommandResult,
  DeploymentState,
  ExecutableDriver,
  RenderableDriver,
  RuntimeDriver,
  RuntimeOperationInput,
  StartInput,
  StartableDriver,
  StatusDriver,
  StatusResult,
  StoppableDriver,
} from "./driver.js";

/**
 * Options for the local Firecracker runtime. The root filesystem is baked from
 * the target's dev image once per build; each start is a fork of that warm
 * snapshot, so the sandbox keeps an isolated copy-on-write state.
 */
export interface MicrovmNetwork {
  /** Outbound allowlist. Empty means no egress; ["*"] means all public. */
  egress?: string[];
  /** Host-to-guest TCP forwards. */
  ingress?: Array<{ port: number; hostPort?: number; bind?: string; wait?: boolean }>;
}

export interface MicrovmOptions {
  /** Guest RAM. Snapshot size follows this, so keep it close to what the workload needs. */
  memoryMiB?: number;
  /** Guest vCPUs per sandbox. */
  cpus?: number;
  /** Directory pushed into /workspace instead of the project root. */
  workspacePath?: string;
  /** Paths to omit from the push. No exclusions by default. */
  workspaceExclude?: string[];
  /** Baseline network policy for every sandbox in this target. */
  network?: MicrovmNetwork;
}

const MICROVM_ENVIRONMENT_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
const MICROVM_HOST_ENV_PREFIX = "BIODOME_MICROVM_ENV_";

/**
 * Resolve the Blood-compatible microVM runtime without searching PATH or
 * depending on the caller's working directory. Source checkouts use the
 * trusted absolute blood/bin/microvm path; installed packages require an
 * explicit absolute BIODOME_MICROVM_BIN.
 */
export function resolveMicrovmBin(
  moduleUrl: string = import.meta.url,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const configured = env.BIODOME_MICROVM_BIN;
  if (configured !== undefined) {
    if (configured.length === 0 || hasControlCharacter(configured) || !isAbsolute(configured)) {
      throw new RuntimeError({
        message:
          "BIODOME_MICROVM_BIN must be an absolute path to the Blood-compatible microvm binary",
      });
    }
    return configured;
  }
  const modulePath = fileURLToPath(moduleUrl);
  const sourceRoot = resolve(dirname(modulePath), "../../../..");
  const moduleParts = relative(sourceRoot, modulePath).split(/[\\/]/);
  const sourceCheckoutModule =
    moduleParts.length === 5 &&
    moduleParts[0] === "packages" &&
    moduleParts[1] === "core" &&
    moduleParts[3] === "runtime" &&
    ((moduleParts[2] === "src" && moduleParts[4] === "microvm.ts") ||
      (moduleParts[2] === "dist" && moduleParts[4] === "microvm.js"));
  if (sourceCheckoutModule) {
    return join(sourceRoot, "blood", "bin", "microvm");
  }
  throw new RuntimeError({
    message:
      "microVM runtime requires the Blood-compatible blood/bin/microvm binary. Build it in a Biodome source checkout or install it separately, then set BIODOME_MICROVM_BIN to its absolute path.",
  });
}

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

export function microvmBin(): string {
  return resolveMicrovmBin();
}

function validateMicrovmEnvironment(environment: Record<string, string>): void {
  for (const [key, value] of Object.entries(environment)) {
    if (!MICROVM_ENVIRONMENT_NAME.test(key)) {
      throw new RuntimeError({
        message: `microVM environment variable name ${JSON.stringify(key)} must use letters, digits, and underscore`,
      });
    }
    if (typeof value !== "string" || value.includes("\0")) {
      throw new RuntimeError({
        message: `microVM environment variable ${key} must be a string without NUL bytes`,
      });
    }
  }
}

function options(target: RuntimeTarget): MicrovmOptions {
  return (target.options ?? {}) as MicrovmOptions;
}

export function microvmImageName(
  deploymentId: string,
  digest: string,
  agentHash: string,
  memoryMiB: number,
  cpus: number,
): string {
  const identity = JSON.stringify([deploymentId, digest.trim(), agentHash.trim(), memoryMiB, cpus]);
  return `biodome-${createHash("sha256").update(identity).digest("hex").slice(0, 32)}`;
}

function composePath(outputDir: string): string {
  return join(outputDir, "docker-compose.yaml");
}

/** Fork a sandbox from a baked image snapshot. */
export function buildMicrovmCreateArgs(name: string, image: string, policyPath?: string): string[] {
  const args = ["create", name, "--image", image];
  if (policyPath) args.push("--network", policyPath);
  return args;
}

/** Save a paused copy-on-write snapshot of a running sandbox. */
export function buildMicrovmSnapshotArgs(name: string, out: string): string[] {
  return ["snapshot", name, "--out", out];
}

/** Restore a fresh sandbox from an explicit prepared snapshot directory. */
export function buildMicrovmForkArgs(name: string, snapshot: string): string[] {
  return ["fork", name, "--snapshot", snapshot];
}

/**
 * Target policy is the baseline; a task may add egress destinations and
 * ingress forwards but cannot remove them.
 */
export function mergeMicrovmNetwork(
  target: MicrovmNetwork | undefined,
  task: MicrovmNetwork | undefined,
): Required<MicrovmNetwork> {
  const egress = [...new Set([...(target?.egress ?? []), ...(task?.egress ?? [])])];
  const byPort = new Map<number, NonNullable<MicrovmNetwork["ingress"]>[number]>();
  for (const rule of [...(target?.ingress ?? []), ...(task?.ingress ?? [])]) {
    byPort.set(rule.port, rule);
  }
  return { egress, ingress: [...byPort.values()] };
}

/** Push the project workspace into the sandbox as the workload user. */
export function buildMicrovmPushArgs(
  name: string,
  workspace: string,
  user: string,
  exclude: readonly string[] = [],
): string[] {
  if (!Array.isArray(exclude) || exclude.some((path) => typeof path !== "string" || !path.trim())) {
    throw new RuntimeError({ message: "workspaceExclude must be an array of non-empty strings" });
  }
  const args = ["push", name, workspace, "--dest", "/workspace", "--chown", user];
  for (const path of exclude) args.push("--exclude", path);
  return args;
}

export function buildMicrovmExecArgs(
  name: string,
  command: string[],
  user: string,
  timeoutMs?: number,
  environment: Record<string, string> = {},
): string[] {
  const args = ["exec", name, "--user", user, "--cwd", "/workspace"];
  if (!Object.prototype.hasOwnProperty.call(environment, "HOME")) {
    args.push("--env", `HOME=/home/${user}`);
  }
  args.push(...microvmEnvironmentArgs(environment));
  if (timeoutMs !== undefined) args.push("--timeout-ms", String(timeoutMs));
  return [...args, "--", ...command];
}

/** Resolve only declared runtime values; never pass the caller's whole environment. */
export function microvmEnvironment(plan: Plan, host: NodeJS.ProcessEnv = process.env) {
  const environment = { ...plan.runtime.environment };
  for (const variable of plan.runtime.envVars) {
    if (variable.scope === "build") continue;
    if (variable.value !== undefined) {
      environment[variable.key] = variable.value;
    } else if (variable.from) {
      if (isSecretArnReference(variable.from)) {
        throw new RuntimeError({
          message: `microvm cannot resolve AWS secret ARN for "${variable.key}"; use a host environment reference`,
        });
      }
      const value = host[variable.from.env] || variable.default;
      if (value === undefined && variable.required) {
        throw new RuntimeError({
          message: `Environment variable "${variable.from.env}" is required by "${variable.key}"`,
        });
      }
      environment[variable.key] = value ?? "";
    }
  }
  return environment;
}

/**
 * Values travel in the child environment, not argv, state, manifests or files.
 * Non-empty values use client alias forwarding (`KEY=BIODOME_MICROVM_ENV_KEY`)
 * with case-sensitive mixed names while keeping host controls untouched; empty
 * values use an explicit empty assignment because the client rejects empty
 * host values.
 */
export function microvmEnvironmentArgs(environment: Record<string, string>): string[] {
  validateMicrovmEnvironment(environment);
  return Object.keys(environment)
    .sort()
    .flatMap((key) =>
      environment[key] === ""
        ? ["--env", `${key}=`]
        : ["--env-from-host", `${key}=${MICROVM_HOST_ENV_PREFIX}${key}`],
    );
}

export function microvmHostEnvironment(environment: Record<string, string>) {
  validateMicrovmEnvironment(environment);
  return Object.fromEntries(
    Object.entries(environment).map(([key, value]) => [`${MICROVM_HOST_ENV_PREFIX}${key}`, value]),
  );
}

export const waitForMicrovmReady = Effect.fn("waitForMicrovmReady")(function* (
  probe: Effect.Effect<boolean, RuntimeError>,
  description: string,
  timeoutMs = 30_000,
) {
  yield* Effect.gen(function* () {
    while (!(yield* probe)) yield* Effect.sleep("100 millis");
  }).pipe(
    Effect.timeoutOrElse({
      duration: `${timeoutMs} millis`,
      orElse: () =>
        Effect.fail(
          new RuntimeError({ message: `microVM readiness timed out waiting for ${description}` }),
        ),
    }),
  );
});

/** Start the image entrypoint and wait for generated readiness checks when required. */
export function startMicrovmEntrypoint(
  name: string,
  plan: Plan,
  rootDir: string,
  scopedTarget: string,
  environment: Record<string, string>,
): Effect.Effect<void, RuntimeError, never> {
  return Effect.gen(function* () {
    const env = microvmHostEnvironment(environment);
    yield* runProcess({
      command: microvmBin(),
      args: [
        "exec",
        name,
        ...microvmEnvironmentArgs(environment),
        "--cwd",
        "/",
        "--",
        "sh",
        "-c",
        'if [ -x /etc/sbx/entrypoint.sh ]; then rm -f /run/biodome-entrypoint.exit; nohup sh -c \'/etc/sbx/entrypoint.sh; code=$?; echo "$code" > /run/biodome-entrypoint.exit; exit "$code"\' >/var/log/entrypoint.log 2>&1 </dev/null & fi',
      ],
      cwd: rootDir,
      env,
    });
    if (needsStartupScript(plan)) {
      const healthcheck = `${runtimeLayout(rootDir, scopedTarget).container.healthchecks}/all.sh`;
      yield* waitForMicrovmReady(
        captureProcess({
          command: microvmBin(),
          args: [
            "exec",
            name,
            ...microvmEnvironmentArgs(environment),
            "--timeout-ms",
            "3000",
            "--",
            "sh",
            "-c",
            `if [ -f /run/biodome-entrypoint.exit ]; then tail -c 4096 /var/log/entrypoint.log >&2; exit 3; fi; sh ${shellQuote(healthcheck)}`,
          ],
          env,
        }).pipe(
          Effect.flatMap((result) =>
            result.exitCode === 3
              ? Effect.fail(
                  new RuntimeError({
                    message:
                      "microVM entrypoint exited before application readiness; see /var/log/entrypoint.log",
                  }),
                )
              : Effect.succeed(result.exitCode === 0),
          ),
        ),
        "application health checks",
      );
    }
  });
}

/** Resolve runtime environment and execute as the workload identity in /workspace. */
export function execMicrovmCommand(
  name: string,
  plan: Plan,
  rootDir: string,
  command: readonly string[],
  timeoutMs?: number,
): Effect.Effect<CommandResult, RuntimeError, never> {
  return Effect.gen(function* () {
    const environment = yield* Effect.try({
      try: () => microvmEnvironment(plan),
      catch: toRuntimeError,
    });
    const args = yield* Effect.try({
      try: () =>
        buildMicrovmExecArgs(name, [...command], workloadUser(plan), timeoutMs, environment),
      catch: toRuntimeError,
    });
    return yield* captureTimedExec({
      command: microvmBin(),
      args,
      cwd: rootDir,
      timeoutMs,
      env: microvmHostEnvironment(environment),
    });
  });
}

export const microvmDriver: RuntimeDriver &
  AvailableDriver &
  RenderableDriver &
  BuildableDriver &
  StartableDriver &
  StoppableDriver &
  ExecutableDriver &
  ArtifactDriver &
  StatusDriver = {
  id: "microvm",

  capabilities: capabilitiesOf(
    "lifecycle.build",
    "lifecycle.start",
    "lifecycle.stop",
    "exec.inplace",
    "status.read",
    "artifact.collect",
  ),

  render(input: {
    rootDir: string;
    outputDir: string;
    plan: Plan;
    target: RuntimeTarget;
  }): Effect.Effect<string[], RuntimeError, never> {
    return Effect.try({
      try: () => {
        const layout = runtimeLayout(input.rootDir, input.target.name);
        const buildContext = relative(input.outputDir, input.rootDir) || ".";
        const dockerfile = relative(input.rootDir, layout.host.dockerfile);
        return Array.from(
          Effect.runSync(
            writeArtifacts(input.rootDir, [
              ...renderCommonArtifacts(input.plan, layout),
              {
                relativePath: relative(input.rootDir, layout.host.composeFile),
                content: generateCompose(input.plan, {
                  buildContext,
                  dockerfile,
                  workspace: buildContext,
                }),
              },
            ]),
          ),
        );
      },
      catch: (error) =>
        new RuntimeError({
          message: `Failed to render microVM target: ${platformErrorMessage(error)}`,
        }),
    });
  },

  ensureAvailable(): Effect.Effect<void, RuntimeError, EventStore> {
    return Effect.suspend(() => {
      try {
        const binary = microvmBin();
        if (!existsSync(binary)) {
          return Effect.fail(
            new RuntimeError({
              message: `microVM runtime binary is not built at ${binary}. Build blood/bin/microvm in the Biodome source checkout or set BIODOME_MICROVM_BIN to an absolute executable path.`,
            }),
          );
        }
        return ensureCliAvailable(
          binary,
          "microVM runtime is not available. Build blood/bin/microvm in the Biodome source checkout or set BIODOME_MICROVM_BIN to an absolute executable path.",
        );
      } catch (error) {
        return Effect.fail(toRuntimeError(error));
      }
    });
  },

  build(input: RuntimeOperationInput): Effect.Effect<BuildResult, RuntimeError, EventStore> {
    return Effect.gen(function* () {
      const targetOptions = options(input.target);
      const stagingImage = stagingImageRef(input);
      yield* runProcess({
        command: "docker",
        args: ["compose", "-f", composePath(input.outputDir), "-p", input.deploymentId, "build"],
        cwd: input.outputDir,
        env: { BIODOME_DEV_IMAGE: stagingImage, ...hostIdentityMappingEnv() },
      });
      const digest = yield* captureCommandOutput({
        command: "docker",
        args: ["image", "inspect", "--format", "{{.Id}}", stagingImage],
      }).pipe(
        Effect.mapError(
          (error) =>
            new RuntimeError({
              message: `Failed to inspect Docker image ${stagingImage}: ${error.message}`,
            }),
        ),
      );
      const imageRef = imageRefFromLocalDigest(digest);
      // The guest agent is baked into the rootfs; include its hash so an agent
      // change invalidates the cached image instead of silently reusing it.
      const agentHash = yield* captureCommandOutput({
        command: microvmBin(),
        args: ["agent-hash"],
      });
      const memoryMiB = targetOptions.memoryMiB ?? 2048;
      const cpus = targetOptions.cpus ?? 2;
      const image = microvmImageName(input.deploymentId, digest, agentHash, memoryMiB, cpus);
      yield* runProcess({
        command: microvmBin(),
        args: [
          "image",
          "import",
          "--docker",
          imageRef,
          "--name",
          image,
          "--mem",
          String(memoryMiB),
          "--vcpu",
          String(cpus),
        ],
        cwd: input.rootDir,
      });
      return { imageRef, digest, provider: { image } };
    });
  },

  start(input: StartInput): Effect.Effect<DeploymentState, RuntimeError, EventStore> {
    return Effect.suspend(() => {
      let ownsSandbox = false;
      return Effect.gen(function* () {
        const image = input.buildManifest.provider.image;
        if (!image) {
          return yield* new RuntimeError({
            message: "microVM build manifest is missing its baked image identity",
          });
        }
        const user = workloadUser(input.plan);
        const pushArgs = yield* Effect.try({
          try: () =>
            buildMicrovmPushArgs(
              input.deploymentId,
              options(input.target).workspacePath ?? input.rootDir,
              user,
              options(input.target).workspaceExclude,
            ),
          catch: toRuntimeError,
        });
        const environment = yield* Effect.try({
          try: () => microvmEnvironment(input.plan),
          catch: toRuntimeError,
        });
        const network = mergeMicrovmNetwork(
          options(input.target).network,
          input.executionPlan?.task.network,
        );
        const policyPath = join(input.outputDir, "microvm-network.json");
        // The runtime's own `wait` blocks create, which would deadlock: services
        // start only after the workspace is uploaded. The driver waits instead.
        const policy = {
          egress: network.egress,
          ingress: network.ingress.map(({ wait: _wait, ...rule }) => rule),
        };
        writeFileSync(policyPath, JSON.stringify(policy, null, 2));
        yield* runProcess({ command: microvmBin(), args: ["rm", input.deploymentId] }).pipe(
          // rm is idempotent; a real cleanup failure must not be hidden.
          Effect.mapError(
            (error) =>
              new RuntimeError({ message: `Cannot clear sandbox before start: ${error.message}` }),
          ),
        );
        ownsSandbox = true;
        yield* runProcess({
          command: microvmBin(),
          args: buildMicrovmCreateArgs(input.deploymentId, image, policyPath),
          cwd: input.rootDir,
        });
        yield* runProcess({
          command: microvmBin(),
          args: pushArgs,
          cwd: input.rootDir,
        });
        // Start the image's supervised processes only after the workspace exists.
        yield* startMicrovmEntrypoint(
          input.deploymentId,
          input.plan,
          input.rootDir,
          input.target.name,
          environment,
        );
        const mappings = yield* captureCommandOutput({
          command: microvmBin(),
          args: ["ports", input.deploymentId, "--json"],
          cwd: input.rootDir,
        });
        const ports = JSON.parse(mappings) as Array<{
          guest_port: number;
          host_port: number;
          bind: string;
        }>;
        if (network.ingress.some((rule) => rule.wait)) {
          const waiting = network.ingress.filter((candidate) => candidate.wait === true);
          for (const rule of waiting) {
            const mapping = ports.find((candidate) => candidate.guest_port === rule.port);
            if (!mapping) {
              return yield* new RuntimeError({
                message: `microVM did not allocate ingress for guest port ${rule.port}`,
              });
            }
            yield* waitForMicrovmReady(
              // Ingress is TCP, not necessarily HTTP. Probe inside the guest;
              // the host listener itself accepts even before the service is up.
              captureProcess({
                command: microvmBin(),
                args: ["probe", input.deploymentId, "--port", String(rule.port)],
              }).pipe(Effect.map((result) => result.exitCode === 0)),
              `guest TCP port ${rule.port}`,
            );
          }
        }
        const resourceIds: Record<string, string> = { sandbox: input.deploymentId, image };
        for (const mapping of ports) {
          resourceIds[`ingress.${mapping.guest_port}`] = `${mapping.bind}:${mapping.host_port}`;
        }
        return {
          driver: "microvm",
          deploymentId: input.deploymentId,
          resourceIds,
          createdAt: new Date().toISOString(),
        };
      }).pipe(
        Effect.onError(() =>
          ownsSandbox
            ? runProcess({ command: microvmBin(), args: ["rm", input.deploymentId] }).pipe(
                Effect.catch((error) =>
                  Effect.logWarning(
                    `microVM startup rollback failed; native state retained for retry: ${error.message}`,
                  ),
                ),
              )
            : Effect.void,
        ),
      );
    });
  },

  stop(input: RuntimeOperationInput): Effect.Effect<void, RuntimeError, EventStore> {
    return runProcess({
      command: microvmBin(),
      args: ["rm", input.deploymentId],
      cwd: input.rootDir,
    });
  },

  exec(
    input: RuntimeOperationInput & { command: string[]; timeoutMs?: number },
  ): Effect.Effect<CommandResult, RuntimeError, EventStore> {
    return execMicrovmCommand(
      input.deploymentId,
      input.plan,
      input.rootDir,
      input.command,
      input.timeoutMs,
    );
  },

  collectArtifacts(
    input: RuntimeOperationInput & { paths: string[]; artifactDir?: string },
  ): Effect.Effect<Artifact[], RuntimeError, EventStore> {
    const id = input.deploymentId;
    return collectArtifactsByCopying({
      outputDir: input.outputDir,
      artifactDir: input.artifactDir,
      paths: input.paths,
      copy: (path, localPath) =>
        Effect.gen(function* () {
          const tmp = join(input.outputDir, ".microvm-pull");
          rmSync(tmp, { recursive: true, force: true });
          mkdirSync(tmp, { recursive: true });
          yield* captureCommandOutput({
            command: microvmBin(),
            args: ["pull", id, path, tmp],
            cwd: input.rootDir,
          });
          mkdirSync(dirname(localPath), { recursive: true });
          renameSync(join(tmp, path), localPath);
          rmSync(tmp, { recursive: true, force: true });
          return localPath;
        }),
      describeMissing: (path) => `Artifact "${path}" was not found in the microVM workspace`,
    });
  },

  status(input: RuntimeOperationInput): Effect.Effect<StatusResult, RuntimeError, EventStore> {
    return Effect.gen(function* () {
      const output = yield* captureCommandOutput({
        command: microvmBin(),
        args: ["ls", "--json"],
        cwd: input.rootDir,
      }).pipe(
        Effect.mapError(
          (error) =>
            new RuntimeError({ message: `Failed to query microVM status: ${error.message}` }),
        ),
      );
      const rows = JSON.parse(output) as Array<{ name: string; status: string }>;
      const row = rows.find((candidate) => candidate.name === input.deploymentId);
      if (!row) return { state: "unknown" as const, message: "Sandbox not found" };
      if (row.status === "running")
        return { state: "running" as const, message: "Sandbox running" };
      return { state: "stopped" as const, message: "Sandbox stopped" };
    });
  },
};
