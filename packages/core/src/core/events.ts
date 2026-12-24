// Structured event capture for sandbox operations.
// Every significant lifecycle step (plan, build, hook, runtime command, etc.)
// is emitted as a typed, append-only event so that a run can be replayed or
// audited later.

import { Effect, Context, Schema, Layer } from "effect";

import {
  mkdirSync,
  appendFileSync,
  readFileSync,
  existsSync,
  statSync,
  readdirSync,
  renameSync,
  chmodSync,
  rmSync,
} from "node:fs";
import { dirname, join } from "node:path";
import { randomUUID } from "node:crypto";
import { runtimeLayout } from "../runtime/layout.js";
import { RuntimeError } from "./errors.js";
import { redactSecrets } from "./secrets.js";
import { createProcessOutput, ProcessOutput, type ActionReport } from "./process-output.js";
import type { ActionExecutionMetadata } from "./action-result.js";

export const EVENT_TYPES = [
  "run.started",
  "run.completed",
  "run.failed",
  "plan.loaded",
  "files.generated",
  "runtime.ensureAvailable",
  "hook.started",
  "hook.completed",
  "hook.failed",
  "runtime.build.started",
  "runtime.build.completed",
  "runtime.build.failed",
  "runtime.start.started",
  "runtime.start.completed",
  "runtime.start.failed",
  "runtime.stop.started",
  "runtime.stop.completed",
  "runtime.stop.failed",
  "runtime.exec.started",
  "runtime.exec.completed",
  "runtime.exec.failed",
  "runtime.job.started",
  "runtime.job.completed",
  "runtime.job.failed",
  "runtime.restart.started",
  "runtime.restart.completed",
  "runtime.restart.failed",
  "runtime.logs.started",
  "runtime.logs.completed",
  "runtime.logs.failed",
  "runtime.status.started",
  "runtime.status.completed",
  "runtime.status.failed",
  "service.start.started",
  "service.start.completed",
  "service.start.failed",
  "service.stop.started",
  "service.stop.completed",
  "service.stop.failed",
  "service.health_check",
  "config.validated",
  "task.started",
  "task.completed",
  "task.failed",
  "source.resolved",
  "profile.resolved",
  "environment.ready",
  "action.phase",
  "action.report",
  "action.report.invalid",
  "artifact.collected",
  "artifact.failed",
  "cleanup.completed",
  "cleanup.failed",
  "runtime.output",
  "runtime.output.truncated",
  "runtime.heartbeat",
  "action.result",
] as const;

export type EventType = (typeof EVENT_TYPES)[number];

export const EventTypeSchema = Schema.Literals(EVENT_TYPES);

export const EventScopeSchema = Schema.Struct({
  runId: Schema.String,
  target: Schema.optional(Schema.String),
  provider: Schema.optional(Schema.String),
});

/** Common run/target/provider scope carried by every lifecycle and task event. */
export type EventScope = typeof EventScopeSchema.Type;

export const SandboxEventSchema = Schema.Struct({
  id: Schema.String,
  runId: Schema.String,
  sequence: Schema.Number,
  timestamp: Schema.String,
  type: EventTypeSchema,
  scope: EventScopeSchema,
  data: Schema.Unknown,
});

export type SandboxEvent = typeof SandboxEventSchema.Type;

export interface CommandMetadata {
  executable: string;
  argumentCount: number;
}

export interface EventData {
  "profile.resolved": {
    name: string;
    fingerprint: string;
    features: string[];
    environmentKeys: string[];
  };
  "environment.ready": {
    imageRef?: string;
    digest?: string;
    deploymentId?: string;
    isolated?: boolean;
  };
  "source.resolved": { revision?: string; trackedChanges?: boolean; untrackedFiles?: number };
  "action.phase": { phase: string; action: string; message?: string };
  "action.report": { operation: string; reported: true; report: ActionReport };
  "action.report.invalid": { operation: string; reason: string };
  "artifact.collected": { path: string; sizeBytes: number; localPath: string };
  "artifact.failed": { path: string; error: string };
  "cleanup.completed": { target: string };
  "cleanup.failed": { target: string; error: string };
  "runtime.output": { operation: string; stream: "stdout" | "stderr"; text: string };
  "runtime.output.truncated": {
    operation: string;
    stream: "stdout" | "stderr";
    limitBytes: number;
    droppedBytes: number;
  };
  "runtime.heartbeat": { operation: string; elapsedMs: number };
  "action.result": ActionExecutionMetadata & {
    action: string;
    exitCode?: number;
    artifacts: Array<{ path: string; sizeBytes: number; localPath: string }>;
    error?: string;
    cleanupFailed?: boolean;
    interrupted?: boolean;
  };
  "run.started": { command: string; cwd: string };
  "run.completed": { command: string; durationMs: number };
  "run.failed": { command: string; durationMs: number; error: string };
  "plan.loaded": { project: string; languages: string[]; services: string[]; processes: string[] };
  "files.generated": { rootDir: string; files: string[] };
  "runtime.ensureAvailable": { backend: string };
  "hook.started": { name: string; point: string; command: string[]; location: "host" | "sandbox" };
  "hook.completed": { name: string; point: string; durationMs: number };
  "hook.failed": { name: string; point: string; durationMs: number; error: string };
  "runtime.build.started": { rootDir: string };
  "runtime.build.completed": { rootDir: string; durationMs: number };
  "runtime.build.failed": { rootDir: string; durationMs: number; error: string };
  "runtime.start.started": { rootDir: string; build: boolean };
  "runtime.start.completed": { rootDir: string; durationMs: number; build: boolean };
  "runtime.start.failed": { rootDir: string; durationMs: number; build: boolean; error: string };
  "runtime.stop.started": { rootDir?: string };
  "runtime.stop.completed": { rootDir?: string; durationMs: number };
  "runtime.stop.failed": { rootDir?: string; durationMs: number; error: string };
  "runtime.exec.started": CommandMetadata;
  "runtime.exec.completed": CommandMetadata & { durationMs: number };
  "runtime.exec.failed": CommandMetadata & { durationMs: number; error: string };
  "runtime.job.started": CommandMetadata;
  "runtime.job.completed": CommandMetadata & { durationMs: number };
  "runtime.job.failed": CommandMetadata & { durationMs: number; error: string };
  "runtime.restart.started": { processName: string };
  "runtime.restart.completed": { processName: string; durationMs: number };
  "runtime.restart.failed": { processName: string; durationMs: number; error: string };
  "runtime.logs.started": { processName?: string };
  "runtime.logs.completed": { processName?: string };
  "runtime.logs.failed": { processName?: string; durationMs: number; error: string };
  "runtime.status.started": {};
  "runtime.status.completed": { durationMs: number };
  "runtime.status.failed": { durationMs: number; error: string };
  "service.start.started": { name: string };
  "service.start.completed": { name: string; state: string; health?: string };
  "service.start.failed": { name: string; exitCode?: number; error?: string };
  "service.stop.started": { name: string };
  "service.stop.completed": { name: string };
  "service.stop.failed": { name: string; error: string };
  "service.health_check": { name: string; status: string; failingStreak?: number };
  "config.validated": { project: string; valid: boolean };
  "task.started": { target: string; driver: string; task: string };
  "task.completed": {
    target: string;
    driver: string;
    task: string;
    durationMs: number;
    exitCode: number;
    artifacts?: Array<{ path: string; sizeBytes: number; localPath: string }>;
  };
  "task.failed": {
    target: string;
    driver: string;
    task: string;
    durationMs: number;
    exitCode?: number;
    error: string;
  };
}

export interface EventStore {
  readonly runId: string;
  readonly path?: string;
  readonly emit: <T extends EventType>(
    type: T,
    data: EventData[T],
    scope?: EventScope,
  ) => Effect.Effect<void, never, never>;
  readonly events: () => Effect.Effect<readonly SandboxEvent[]>;
  readonly close: () => Effect.Effect<void>;
}

export const EventStore = Context.Service<EventStore>("@biodome/EventStore");

const DEFAULT_MAX_LOG_SIZE = 10 * 1024 * 1024; // 10 MB
const DEFAULT_MAX_LOG_ROTATIONS = 5;
const DEFAULT_MAX_LOG_FILES = 100;
export const DEFAULT_EVENT_QUERY_LIMIT = 100;
export const MAX_EVENT_QUERY_LIMIT = 1_000;

export interface EventQuery {
  readonly runId?: string;
  readonly limit: number;
}

export interface EventDiagnostic {
  readonly path: string;
  readonly line: number;
  readonly message: string;
}

export interface EventReadResult {
  readonly events: readonly SandboxEvent[];
  readonly diagnostics: readonly EventDiagnostic[];
}

export interface FileEventStoreOptions {
  readonly runId: string;
  readonly path: string;
  readonly clock?: () => Date;
  readonly maxSize?: number;
  readonly maxRotations?: number;
  readonly maxFiles?: number;
  readonly target?: string;
  readonly provider?: string;
  readonly onEvent?: (event: SandboxEvent) => void;
}

export function createFileEventStore(options: FileEventStoreOptions): EventStore {
  const runId = options.runId;
  const path = options.path;
  const now = options.clock ?? (() => new Date());
  const maxSize = options.maxSize ?? DEFAULT_MAX_LOG_SIZE;
  const maxRotations = options.maxRotations ?? DEFAULT_MAX_LOG_ROTATIONS;
  const maxFiles = options.maxFiles ?? DEFAULT_MAX_LOG_FILES;
  let sequence = 0;
  let closed = false;
  let bytes = 0;
  // A log inherited from a previous run may carry stale permissions; normalize
  // once instead of chmod-ing after every append. Files created here get
  // 0o600 directly from appendFileSync.
  const preExisting = existsSync(path);
  if (preExisting) {
    bytes = statSync(path).size;
    try {
      chmodSync(path, 0o600);
    } catch {
      // Best effort; the store still functions with inherited permissions.
    }
  }
  let dirReady = false;
  let pruned = false;
  let writes = Promise.resolve();

  const defaultScope = (override?: EventScope): EventScope => ({
    runId,
    target: override?.target ?? options.target,
    provider: override?.provider ?? options.provider,
  });

  const ensureDir = () => {
    if (dirReady) return;
    const dir = dirname(path);
    if (!existsSync(dir)) {
      mkdirSync(dir, { recursive: true, mode: 0o700 });
    }
    chmodSync(dir, 0o700);
    dirReady = true;
  };

  const prune = () => {
    if (maxFiles <= 0) return;
    const files = readdirSync(dirname(path))
      .filter((file) => /^events-.+\.jsonl(?:\.\d+)?$/.test(file))
      .map((file) => ({
        path: join(dirname(path), file),
        modified: statSync(join(dirname(path), file)).mtimeMs,
      }))
      .sort((a, b) => a.modified - b.modified);
    for (const file of files.slice(0, Math.max(0, files.length - maxFiles))) rmSync(file.path);
  };

  const write = (type: EventType, data: EventData[EventType], scope: EventScope) => {
    if (closed) {
      throw new Error("EventStore is closed");
    }
    sequence += 1;
    const event: SandboxEvent = {
      id: randomUUID(),
      runId,
      sequence,
      timestamp: now().toISOString(),
      type,
      scope,
      data: redactSecrets(data),
    };
    ensureDir();
    const line = JSON.stringify(event) + "\n";
    const lineBytes = Buffer.byteLength(line);
    if (maxSize > 0) {
      try {
        // Rotate before writing so every JSONL record remains intact.
        if (bytes > 0 && bytes + lineBytes > maxSize) {
          const oldestPath = `${path}.${maxRotations}`;
          if (existsSync(oldestPath)) {
            rmSync(oldestPath);
          }
          for (let index = maxRotations - 1; index >= 1; index--) {
            const rotatedPath = `${path}.${index}`;
            if (existsSync(rotatedPath)) {
              renameSync(rotatedPath, `${path}.${index + 1}`);
            }
          }
          renameSync(path, `${path}.1`);
          bytes = 0;
          // Rotated files may exceed the retention cap; re-check on this write.
          pruned = false;
        }
      } catch {
        // Best-effort rotation; write anyway on error.
      }
    }
    appendFileSync(path, line, { mode: 0o600 });
    options.onEvent?.(event);
    bytes += lineBytes;
    // Pruning scans the whole log directory, so it runs once per store and
    // again only when a rotation adds a new rotated file.
    if (!pruned) {
      prune();
      pruned = true;
    }
  };

  const emit: EventStore["emit"] = <T extends EventType>(
    type: T,
    data: EventData[T],
    scope?: EventScope,
  ) =>
    Effect.promise(() => {
      const writeNext = writes.then(() => write(type, data, defaultScope(scope)));
      writes = writeNext.catch(() => undefined);
      return writeNext;
    });

  const events: EventStore["events"] = () =>
    Effect.sync(() => {
      if (!existsSync(path)) {
        return [];
      }
      const text = readFileSync(path, "utf-8");
      return text
        .split("\n")
        .filter((line) => line.trim().length > 0)
        .map((line) => JSON.parse(line) as SandboxEvent);
    });

  const close: EventStore["close"] = () =>
    Effect.sync(() => {
      closed = true;
    });

  return { runId, path, emit, events, close };
}

export const FileEventStoreLive = (options: FileEventStoreOptions): Layer.Layer<EventStore> =>
  Layer.succeed(EventStore, createFileEventStore(options));

export const NoOpEventStoreLive = (runId = "noop"): Layer.Layer<EventStore> =>
  Layer.succeed(EventStore, {
    runId,
    emit: () => Effect.void,
    events: () => Effect.succeed([]),
    close: () => Effect.void,
  });
export function eventLogPath(rootDir: string, runId: string, targetName?: string): string {
  return join(runtimeLayout(rootDir, targetName).host.logs, `events-${runId}.jsonl`);
}

export function formatEvent(event: SandboxEvent): string {
  const data =
    typeof event.data === "object" && event.data !== null
      ? JSON.stringify(event.data)
      : String(event.data);
  return `[${event.timestamp}] ${event.type.padEnd(32)} #${event.sequence} ${data}`;
}

export function readEventFile(path: string): EventReadResult {
  if (!existsSync(path)) return { events: [], diagnostics: [] };
  const events: SandboxEvent[] = [];
  const diagnostics: EventDiagnostic[] = [];
  const text = readFileSync(path, "utf-8");
  const lines = text.split("\n");
  for (const [index, line] of lines.entries()) {
    if (line.trim().length === 0) continue;
    try {
      const parsed: unknown = JSON.parse(line);
      // Scope was added after event logs were already persisted. Preserve
      // readability of legacy records by deriving their minimal scope.
      const normalized =
        typeof parsed === "object" &&
        parsed !== null &&
        !Array.isArray(parsed) &&
        !Object.prototype.hasOwnProperty.call(parsed, "scope")
          ? { ...parsed, scope: { runId: (parsed as { runId?: unknown }).runId } }
          : parsed;
      const decoded = Schema.decodeUnknownSync(SandboxEventSchema)(normalized);
      events.push(decoded);
    } catch (error) {
      // Readers may observe an in-flight final append. Re-read it on the next poll.
      if (!text.endsWith("\n") && index === lines.length - 1) continue;
      diagnostics.push({
        path,
        line: index + 1,
        message: error instanceof Error ? error.message : String(error),
      });
    }
  }
  return { events, diagnostics };
}

export function readEventsFromPath(path: string): Effect.Effect<readonly SandboxEvent[]> {
  return Effect.sync(() => {
    return readEventFile(path).events;
  });
}

// --- Runtime operation instrumentation ---

export type RuntimeOperationKind =
  | "build"
  | "start"
  | "stop"
  | "exec"
  | "job"
  | "logs"
  | "status"
  | "restart";

const runtimeOperationTypes: Readonly<
  Record<RuntimeOperationKind, readonly [EventType, EventType, EventType]>
> = {
  build: ["runtime.build.started", "runtime.build.completed", "runtime.build.failed"],
  start: ["runtime.start.started", "runtime.start.completed", "runtime.start.failed"],
  stop: ["runtime.stop.started", "runtime.stop.completed", "runtime.stop.failed"],
  exec: ["runtime.exec.started", "runtime.exec.completed", "runtime.exec.failed"],
  job: ["runtime.job.started", "runtime.job.completed", "runtime.job.failed"],
  logs: ["runtime.logs.started", "runtime.logs.completed", "runtime.logs.failed"],
  status: ["runtime.status.started", "runtime.status.completed", "runtime.status.failed"],
  restart: ["runtime.restart.started", "runtime.restart.completed", "runtime.restart.failed"],
};

/**
 * Emit started/completed/failed events around a single driver operation at the
 * orchestration or workflow boundary. Drivers themselves never emit lifecycle
 * events; this is the single instrumentation point.
 */
export function instrumentOperation<A, R>(
  store: EventStore,
  scope: EventScope,
  kind: RuntimeOperationKind,
  started: EventData[(typeof runtimeOperationTypes)[RuntimeOperationKind][0]],
  effect: Effect.Effect<A, RuntimeError, R>,
): Effect.Effect<A, RuntimeError, R> {
  const [startedType, completedType, failedType] = runtimeOperationTypes[kind];
  return Effect.gen(function* () {
    yield* store.emit(startedType, started, scope);
    const startedAt = Date.now();
    const output = createProcessOutput(store, scope, kind);
    yield* Effect.forkScoped(
      Effect.forever(
        Effect.sleep("5 seconds").pipe(
          Effect.andThen(
            Effect.suspend(() =>
              store.emit(
                "runtime.heartbeat",
                { operation: kind, elapsedMs: Date.now() - startedAt },
                scope,
              ),
            ),
          ),
        ),
      ),
    );
    const result = yield* effect.pipe(
      Effect.provideService(ProcessOutput, output),
      Effect.ensuring(output.flush()),
      Effect.tap((value) => {
        const failed =
          value !== null &&
          typeof value === "object" &&
          "exitCode" in value &&
          typeof value.exitCode === "number" &&
          value.exitCode !== 0;
        return failed
          ? store.emit(
              failedType,
              {
                ...started,
                durationMs: Date.now() - startedAt,
                error: `Command exited with code ${value.exitCode}`,
              },
              scope,
            )
          : store.emit(completedType, { ...started, durationMs: Date.now() - startedAt }, scope);
      }),
      Effect.catch((error) =>
        Effect.gen(function* () {
          const message = error instanceof Error ? error.message : String(error);
          yield* store.emit(
            failedType,
            { ...started, durationMs: Date.now() - startedAt, error: message },
            scope,
          );
          return yield* Effect.fail(error);
        }),
      ),
    );
    return result;
  }).pipe(Effect.scoped);
}

/** Preserve useful command telemetry without persisting prompts or arguments. */
export function commandMetadata(command: readonly string[]): CommandMetadata {
  return { executable: command[0] ?? "", argumentCount: Math.max(0, command.length - 1) };
}
