import { execFile } from "node:child_process";
import {
  BIODOME_DOCKER_LABELS,
  BIODOME_DOCKER_RESOURCE_KINDS,
} from "../docker/generators/compose.js";
import type { GcItem, GcOptions, GcResult } from "./types.js";

interface DockerCommandResult {
  exitCode: number;
  stdout: string;
  stderr: string;
}

type DockerRunner = (args: string[]) => Promise<DockerCommandResult>;

interface CollectorContext {
  options: GcOptions;
  result: GcResult;
  docker: DockerRunner;
}

interface ContainerUsage {
  imageRefs: Set<string>;
  volumes: Set<string>;
}

interface ImageRecord {
  id: string;
  repoTags: string[];
  createdMs: number;
  size?: number;
  labels: Record<string, string>;
}

interface VolumeRecord {
  name: string;
  createdMs: number;
  labels: Record<string, string>;
  driver?: string;
  scope?: string;
  hasDriverOptions: boolean;
}

const MAX_COMMAND_BUFFER = 64 * 1024 * 1024;
const COMPOSE_PROJECT_LABEL = "com.docker.compose.project";
const COMPOSE_EXTERNAL_LABEL = "com.docker.compose.volume.external";
const NODE_MODULES_VOLUME_SUFFIX = "_node_modules";
// Deployment IDs are a slug followed by an 8-hex content hash. Requiring the
// exact staging shape prevents deleting user images that inherit our labels.
const STAGING_DEPLOYMENT_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]*-[0-9a-f]{8}$/;

function runDocker(args: string[], env: NodeJS.ProcessEnv): Promise<DockerCommandResult> {
  return new Promise((resolve) => {
    execFile(
      "docker",
      args,
      { encoding: "utf8", maxBuffer: MAX_COMMAND_BUFFER, env },
      (error, stdout, stderr) => {
        if (error) {
          const code = (error as { code?: unknown }).code;
          resolve({
            exitCode: typeof code === "number" ? code : 1,
            stdout: stdout ?? "",
            stderr: stderr || error.message,
          });
          return;
        }
        resolve({ exitCode: 0, stdout: stdout ?? "", stderr: stderr ?? "" });
      },
    );
  });
}

function createDockerRunner(env: NodeJS.ProcessEnv, signal?: AbortSignal): DockerRunner {
  const commandEnv = { ...env };
  return async (args) => {
    signal?.throwIfAborted();
    return runDocker(args, commandEnv);
  };
}

function pinnedDockerEnvironment(endpoint: string): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, DOCKER_HOST: endpoint };
  // Pin every later command to the resolved local daemon endpoint instead of
  // re-resolving a context that could change during collection.
  delete env.DOCKER_CONTEXT;
  return env;
}

function redactUrlCredentialsInText(text: string): string {
  return text.replace(/([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)[^/\s@]*@/g, "$1");
}

function commandFailure(action: string, result: DockerCommandResult): string {
  const detail = redactUrlCredentialsInText((result.stderr || result.stdout).trim());
  return detail ? `${action}: ${detail}` : `${action} (exit code ${result.exitCode})`;
}

function uniqueLines(output: string): string[] {
  return Array.from(
    new Set(
      output
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function parseInspectArray(output: string): unknown[] | undefined {
  const trimmed = output.trim();
  if (!trimmed) return [];
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (Array.isArray(parsed)) return parsed;
    if (isRecord(parsed)) return [parsed];
    return undefined;
  } catch {
    return undefined;
  }
}

function normalizeLabels(labels: unknown): Record<string, string> {
  const normalized: Record<string, string> = {};
  if (!isRecord(labels)) return normalized;
  for (const [key, value] of Object.entries(labels)) {
    if (typeof value === "string") normalized[key] = value;
  }
  return normalized;
}

function labelsFromRecord(record: Record<string, unknown>): Record<string, string> {
  const direct = normalizeLabels(record.Labels);
  if (Object.keys(direct).length > 0) return direct;
  if (isRecord(record.Config)) return normalizeLabels(record.Config.Labels);
  return direct;
}

function isLocalDockerEndpoint(endpoint: string): boolean {
  const value = endpoint.trim().toLowerCase();
  return value.startsWith("unix://") || value.startsWith("npipe://") || value.startsWith("fd://");
}

function redactDockerEndpoint(endpoint: string): string {
  try {
    const url = new URL(endpoint);
    if (!url.username && !url.password) return endpoint;
    url.username = "";
    url.password = "";
    const rendered = url.toString();
    return endpoint.endsWith("/") ? rendered : rendered.replace(/\/$/, "");
  } catch {
    return endpoint.replace(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)[^/@]*@/, "$1");
  }
}

async function resolveLocalDockerEndpoint(
  result: GcResult,
  options: GcOptions,
): Promise<string | undefined> {
  options.signal?.throwIfAborted();
  const initialDocker = createDockerRunner(process.env, options.signal);
  const dockerHost = process.env.DOCKER_HOST?.trim();
  if (dockerHost && !isLocalDockerEndpoint(dockerHost)) {
    result.warnings.push(
      `Skipping Docker GC: DOCKER_HOST (${redactDockerEndpoint(dockerHost)}) is not a local Docker endpoint`,
    );
    return undefined;
  }

  const dockerContext = process.env.DOCKER_CONTEXT?.trim();
  if (dockerHost && !dockerContext) return dockerHost;

  const shown = await initialDocker(["context", "show"]);
  options.signal?.throwIfAborted();
  if (shown.exitCode !== 0) {
    result.errors.push(commandFailure("Failed to determine the active Docker context", shown));
    return undefined;
  }
  const contextName = shown.stdout.trim();
  if (!contextName) {
    if (dockerHost) return dockerHost;
    result.errors.push("Failed to determine the active Docker context: Docker returned no context");
    return undefined;
  }

  const inspected = await initialDocker(["context", "inspect", contextName]);
  options.signal?.throwIfAborted();
  if (inspected.exitCode !== 0) {
    result.errors.push(
      commandFailure(`Failed to inspect Docker context "${contextName}"`, inspected),
    );
    return undefined;
  }
  const parsed = parseInspectArray(inspected.stdout);
  if (!parsed || parsed.length === 0) {
    result.errors.push(`Failed to parse Docker context inspect output for "${contextName}"`);
    return undefined;
  }
  const context =
    parsed.find((entry) => isRecord(entry) && entry.Name === contextName) ?? parsed[0];
  if (!isRecord(context)) {
    result.errors.push(`Failed to parse Docker context inspect output for "${contextName}"`);
    return undefined;
  }
  const endpoints = isRecord(context.Endpoints)
    ? context.Endpoints
    : isRecord(context.endpoints)
      ? context.endpoints
      : undefined;
  const dockerEndpoint = endpoints && isRecord(endpoints.docker) ? endpoints.docker : undefined;
  const endpoint = dockerEndpoint?.Host ?? dockerEndpoint?.host;
  if (typeof endpoint !== "string" || !endpoint.trim()) {
    result.errors.push(`Docker context "${contextName}" has no Docker endpoint`);
    return undefined;
  }
  if (!isLocalDockerEndpoint(endpoint)) {
    result.warnings.push(
      `Skipping Docker GC: Docker context "${contextName}" uses non-local endpoint ${redactDockerEndpoint(endpoint)}`,
    );
    return undefined;
  }
  return endpoint.trim();
}

async function runChecked(
  ctx: CollectorContext,
  args: string[],
  action: string,
): Promise<DockerCommandResult | undefined> {
  const output = await ctx.docker(args);
  ctx.options.signal?.throwIfAborted();
  if (output.exitCode !== 0) {
    ctx.result.errors.push(commandFailure(action, output));
    return undefined;
  }
  return output;
}

async function listIds(
  ctx: CollectorContext,
  args: string[],
  action: string,
): Promise<string[] | undefined> {
  const output = await runChecked(ctx, args, action);
  return output ? uniqueLines(output.stdout) : undefined;
}

async function inspectJson(
  ctx: CollectorContext,
  command: "image" | "volume" | "container",
  names: string[],
  action: string,
): Promise<unknown[] | undefined> {
  if (names.length === 0) return [];
  const output = await runChecked(ctx, [command, "inspect", ...names], action);
  if (!output) return undefined;
  const parsed = parseInspectArray(output.stdout);
  if (!parsed) {
    ctx.result.errors.push(`Failed to parse Docker ${command} inspect output`);
    return undefined;
  }
  return parsed;
}

function addImageReference(references: Set<string>, value: unknown): void {
  if (typeof value !== "string") return;
  const ref = value.trim();
  if (!ref) return;
  references.add(ref);
  if (/^sha256:[a-f0-9]+$/i.test(ref)) {
    references.add(ref.slice("sha256:".length));
  } else if (/^[a-f0-9]{12,64}$/i.test(ref)) {
    references.add(`sha256:${ref}`);
  }
}

function volumeNamesFromBinds(binds: unknown): string[] {
  if (!Array.isArray(binds)) return [];
  const names: string[] = [];
  for (const bind of binds) {
    if (typeof bind !== "string") continue;
    const source = bind.split(":")[0]?.trim();
    if (!source) continue;
    if (source.startsWith("/") || source.startsWith(".") || source.startsWith("~")) continue;
    if (source.includes("/") || source.includes("\\")) continue;
    names.push(source);
  }
  return names;
}

async function collectContainerUsage(ctx: CollectorContext): Promise<ContainerUsage | null> {
  const ids = await listIds(
    ctx,
    ["ps", "--all", "--quiet", "--no-trunc"],
    "Failed to list Docker containers",
  );
  if (!ids) return null;
  const usage: ContainerUsage = { imageRefs: new Set(), volumes: new Set() };
  const records = await inspectJson(ctx, "container", ids, "Failed to inspect Docker containers");
  if (!records) return null;
  for (const entry of records) {
    ctx.options.signal?.throwIfAborted();
    if (!isRecord(entry)) continue;
    addImageReference(usage.imageRefs, entry.Image);
    if (isRecord(entry.Config)) addImageReference(usage.imageRefs, entry.Config.Image);
    if (Array.isArray(entry.Mounts)) {
      for (const mount of entry.Mounts) {
        if (!isRecord(mount)) continue;
        if (mount.Type === "volume" && typeof mount.Name === "string" && mount.Name) {
          usage.volumes.add(mount.Name);
        }
      }
    }
    if (isRecord(entry.HostConfig)) {
      for (const name of volumeNamesFromBinds(entry.HostConfig.Binds)) {
        usage.volumes.add(name);
      }
    }
  }
  return usage;
}

function isTrueLabel(value: string | undefined): boolean {
  return value !== undefined && value.trim().toLowerCase() === "true";
}

function managedProject(labels: Record<string, string>): string | undefined {
  const project = labels[BIODOME_DOCKER_LABELS.project];
  return project && project.trim() ? project : undefined;
}

function hasPositivelyManagedLabels(
  labels: Record<string, string>,
  kind: string,
): { project: string } | undefined {
  const project = managedProject(labels);
  if (!project) return undefined;
  if (!isTrueLabel(labels[BIODOME_DOCKER_LABELS.managed])) return undefined;
  if (!isTrueLabel(labels[BIODOME_DOCKER_LABELS.rebuildable])) return undefined;
  if (labels[BIODOME_DOCKER_LABELS.kind] !== kind) return undefined;
  return { project };
}

function isStagingTagForProject(tag: string, project: string): boolean {
  const prefix = `${project}-dev:`;
  if (!tag.startsWith(prefix) || !tag.endsWith("-build")) return false;
  const deploymentId = tag.slice(prefix.length, -"-build".length);
  return STAGING_DEPLOYMENT_ID_PATTERN.test(deploymentId);
}

function imageRecord(value: unknown): ImageRecord | undefined {
  if (!isRecord(value)) return undefined;
  if (typeof value.Id !== "string" || !value.Id) return undefined;
  const created = typeof value.Created === "string" ? Date.parse(value.Created) : Number.NaN;
  if (!Number.isFinite(created)) return undefined;
  const repoTags = Array.isArray(value.RepoTags)
    ? value.RepoTags.filter((tag): tag is string => typeof tag === "string")
    : [];
  const size =
    typeof value.Size === "number" && Number.isFinite(value.Size) && value.Size >= 0
      ? value.Size
      : undefined;
  return {
    id: value.Id,
    repoTags,
    createdMs: created,
    size,
    labels: labelsFromRecord(value),
  };
}

function volumeRecord(value: unknown): VolumeRecord | undefined {
  if (!isRecord(value)) return undefined;
  if (typeof value.Name !== "string" || !value.Name) return undefined;
  const created = typeof value.CreatedAt === "string" ? Date.parse(value.CreatedAt) : Number.NaN;
  if (!Number.isFinite(created)) return undefined;
  let hasDriverOptions = false;
  if (value.Options !== undefined && value.Options !== null) {
    hasDriverOptions = !isRecord(value.Options) || Object.keys(value.Options).length > 0;
  }
  return {
    name: value.Name,
    createdMs: created,
    labels: normalizeLabels(value.Labels),
    driver: typeof value.Driver === "string" ? value.Driver : undefined,
    scope: typeof value.Scope === "string" ? value.Scope : undefined,
    hasDriverOptions,
  };
}

function imageIsUsed(image: ImageRecord, usage: ContainerUsage): boolean {
  if (usage.imageRefs.has(image.id)) return true;
  const bareId = image.id.startsWith("sha256:") ? image.id.slice("sha256:".length) : image.id;
  if (usage.imageRefs.has(bareId) || usage.imageRefs.has(`sha256:${bareId}`)) return true;
  return image.repoTags.some((tag) => usage.imageRefs.has(tag));
}

function eligibleImageItem(
  image: ImageRecord,
  usage: ContainerUsage,
  cutoffMs: number,
): GcItem | undefined {
  const managed = hasPositivelyManagedLabels(image.labels, BIODOME_DOCKER_RESOURCE_KINDS.devImage);
  if (!managed) return undefined;
  if (!(image.createdMs < cutoffMs)) return undefined;
  const tags = Array.from(new Set(image.repoTags));
  if (tags.length !== 1) return undefined;
  const tag = tags[0];
  if (!isStagingTagForProject(tag, managed.project)) return undefined;
  if (imageIsUsed(image, usage)) return undefined;
  const item: GcItem = {
    kind: "image",
    id: image.id,
    tag,
    timestampMs: image.createdMs,
    removed: false,
  };
  if (image.size !== undefined) item.bytes = image.size;
  return item;
}

function volumeIsExternal(volume: VolumeRecord): boolean {
  return (
    isTrueLabel(volume.labels[COMPOSE_EXTERNAL_LABEL]) ||
    isTrueLabel(volume.labels["biodome.external"]) ||
    isTrueLabel(volume.labels["biodome.volume.external"])
  );
}

function eligibleVolumeItem(
  volume: VolumeRecord,
  usage: ContainerUsage,
  cutoffMs: number,
): GcItem | undefined {
  const managed = hasPositivelyManagedLabels(
    volume.labels,
    BIODOME_DOCKER_RESOURCE_KINDS.nodeModulesVolume,
  );
  if (!managed) return undefined;
  if (!volume.name.endsWith(NODE_MODULES_VOLUME_SUFFIX)) return undefined;
  const volumePrefix = volume.name.slice(0, -NODE_MODULES_VOLUME_SUFFIX.length);
  const composeProject = volume.labels[COMPOSE_PROJECT_LABEL];
  if (!volumePrefix || !composeProject || volumePrefix !== composeProject) return undefined;
  if (volumeIsExternal(volume)) return undefined;
  if (volume.scope !== "local" || volume.driver !== "local" || volume.hasDriverOptions) {
    return undefined;
  }
  if (!(volume.createdMs < cutoffMs)) return undefined;
  if (usage.volumes.has(volume.name)) return undefined;
  return {
    kind: "volume",
    id: volume.name,
    timestampMs: volume.createdMs,
    removed: false,
  };
}

async function discoverImages(ctx: CollectorContext, usage: ContainerUsage): Promise<GcItem[]> {
  const ids = await listIds(
    ctx,
    ["image", "ls", "--quiet", "--no-trunc"],
    "Failed to list Docker images",
  );
  if (!ids) return [];
  const records = await inspectJson(ctx, "image", ids, "Failed to inspect Docker images");
  if (!records) return [];
  const items: GcItem[] = [];
  const seen = new Set<string>();
  for (const entry of records) {
    ctx.options.signal?.throwIfAborted();
    const image = imageRecord(entry);
    if (!image || seen.has(image.id)) continue;
    seen.add(image.id);
    const item = eligibleImageItem(image, usage, ctx.options.cutoffMs);
    if (item) items.push(item);
  }
  return items.sort((a, b) => a.id.localeCompare(b.id));
}

async function discoverVolumes(ctx: CollectorContext, usage: ContainerUsage): Promise<GcItem[]> {
  const names = await listIds(ctx, ["volume", "ls", "--quiet"], "Failed to list Docker volumes");
  if (!names) return [];
  const records = await inspectJson(ctx, "volume", names, "Failed to inspect Docker volumes");
  if (!records) return [];
  const items: GcItem[] = [];
  const seen = new Set<string>();
  for (const entry of records) {
    ctx.options.signal?.throwIfAborted();
    const volume = volumeRecord(entry);
    if (!volume || seen.has(volume.name)) continue;
    seen.add(volume.name);
    const item = eligibleVolumeItem(volume, usage, ctx.options.cutoffMs);
    if (item) items.push(item);
  }
  return items.sort((a, b) => a.id.localeCompare(b.id));
}

async function recheckCandidate(
  ctx: CollectorContext,
  candidate: GcItem,
): Promise<GcItem | undefined> {
  ctx.options.signal?.throwIfAborted();
  const usage = await collectContainerUsage(ctx);
  if (!usage) return undefined;
  ctx.options.signal?.throwIfAborted();

  const command = candidate.kind === "image" ? "image" : "volume";
  const inspected = await ctx.docker([command, "inspect", candidate.id]);
  ctx.options.signal?.throwIfAborted();
  if (inspected.exitCode !== 0) {
    const detail = redactUrlCredentialsInText(
      (inspected.stderr || inspected.stdout).trim() || `exit code ${inspected.exitCode}`,
    );
    ctx.result.warnings.push(
      `Skipping Docker ${candidate.kind} ${candidate.id}: re-check failed: ${detail}`,
    );
    return undefined;
  }
  const parsed = parseInspectArray(inspected.stdout);
  const record = parsed && parsed.length > 0 ? parsed[0] : undefined;
  const fresh =
    candidate.kind === "image"
      ? (() => {
          const image = imageRecord(record);
          return image ? eligibleImageItem(image, usage, ctx.options.cutoffMs) : undefined;
        })()
      : (() => {
          const volume = volumeRecord(record);
          return volume ? eligibleVolumeItem(volume, usage, ctx.options.cutoffMs) : undefined;
        })();
  if (!fresh) {
    ctx.result.warnings.push(
      `Skipping Docker ${candidate.kind} ${candidate.id}: it is no longer eligible`,
    );
    return undefined;
  }
  if (
    fresh.id !== candidate.id ||
    fresh.tag !== candidate.tag ||
    fresh.timestampMs !== candidate.timestampMs
  ) {
    ctx.result.warnings.push(
      `Skipping Docker ${candidate.kind} ${candidate.id}: resource identity changed during re-check`,
    );
    return undefined;
  }
  return fresh;
}

export async function collectDocker(options: GcOptions): Promise<GcResult> {
  options.signal?.throwIfAborted();
  const result: GcResult = { items: [], warnings: [], errors: [] };
  const endpoint = await resolveLocalDockerEndpoint(result, options);
  if (!endpoint) return result;

  const ctx: CollectorContext = {
    options,
    result,
    docker: createDockerRunner(pinnedDockerEnvironment(endpoint), options.signal),
  };
  const localUsage = await collectContainerUsage(ctx);
  if (!localUsage) return result;

  const images = await discoverImages(ctx, localUsage);
  const volumes = await discoverVolumes(ctx, localUsage);
  const candidates = [...images, ...volumes];

  for (const candidate of candidates) {
    options.signal?.throwIfAborted();
    if (!options.apply) {
      result.items.push({ ...candidate, removed: false });
      continue;
    }

    const fresh = await recheckCandidate(ctx, candidate);
    if (!fresh) continue;
    // Never remove a resource based on a stale snapshot; re-check immediately
    // before the destructive call and fail closed on cancellation.
    options.signal?.throwIfAborted();
    const args =
      fresh.kind === "image" ? ["image", "rm", "--no-prune", fresh.id] : ["volume", "rm", fresh.id];
    const removed = await ctx.docker(args);
    if (removed.exitCode === 0) {
      result.items.push({ ...fresh, removed: true });
    } else {
      result.items.push({ ...fresh, removed: false });
      result.errors.push(
        commandFailure(`Failed to remove Docker ${fresh.kind} ${fresh.id}`, removed),
      );
    }
  }

  return result;
}
