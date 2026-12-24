import { closeSync, constants, fstatSync, openSync, readSync, realpathSync } from "node:fs";
import { sep } from "node:path";
import { Schema } from "effect";

export const ACTION_RESULT_MAX_BYTES = 64 * 1024;

export const ActionTimingsSchema = Schema.Struct({
  prepareMs: Schema.Number,
  executeMs: Schema.Number,
  collectMs: Schema.Number,
  cleanupMs: Schema.Number,
  totalMs: Schema.Number,
});
export type ActionTimings = typeof ActionTimingsSchema.Type;

export const ActionExecutionMetadataFields = {
  result: Schema.optional(Schema.Record(Schema.String, Schema.Unknown)),
  resultError: Schema.optional(Schema.String),
  timings: Schema.optional(ActionTimingsSchema),
};
export interface ActionExecutionMetadata {
  result?: Record<string, unknown>;
  resultError?: string;
  timings?: ActionTimings;
}

const ResultDocumentSchema = Schema.Struct({
  runId: Schema.String,
  result: Schema.Record(Schema.String, Schema.Unknown),
});
export type ActionResultDocument = typeof ResultDocumentSchema.Type;

// Bound nesting too: a small but deeply nested JSON file can exhaust serializers.
function validateJson(value: unknown, depth = 0): void {
  if (depth > 64) throw new Error("result JSON must not exceed 64 nesting levels");
  if (typeof value === "number" && !Number.isFinite(value))
    throw new Error("result JSON numbers must be finite");
  if (value !== null && typeof value === "object")
    for (const child of Object.values(value)) validateJson(child, depth + 1);
}

/** Read only the bounded, collected copy, never an arbitrary guest/host path. */
export function readActionResult(
  localPath: string,
  artifactDir: string,
  runId: string,
): Pick<ActionExecutionMetadata, "result"> {
  const root = realpathSync(artifactDir);
  const path = realpathSync(localPath);
  if (!path.startsWith(`${root}${sep}`))
    throw new Error("result must be a collected file inside this run's artifact directory");
  const fd = openSync(localPath, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  let bytes: Buffer;
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile()) throw new Error("result must be a regular file");
    if (stat.size > ACTION_RESULT_MAX_BYTES)
      throw new Error(`result must not exceed ${ACTION_RESULT_MAX_BYTES} bytes`);
    const buffer = Buffer.alloc(ACTION_RESULT_MAX_BYTES + 1);
    let size = 0;
    while (size < buffer.length) {
      const count = readSync(fd, buffer, size, buffer.length - size, null);
      if (count === 0) break;
      size += count;
    }
    if (size > ACTION_RESULT_MAX_BYTES)
      throw new Error(`result must not exceed ${ACTION_RESULT_MAX_BYTES} bytes`);
    bytes = buffer.subarray(0, size);
  } finally {
    closeSync(fd);
  }
  const json: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  validateJson(json);
  const document = Schema.decodeUnknownSync(ResultDocumentSchema)(json);
  if (document.runId !== runId) throw new Error("result runId does not match this invocation");
  return {
    result: document.result,
  };
}

/** Stage timings include cleanup; durationMs is the same executor-wide total. */
export function createActionTimer(clock = () => performance.now()) {
  const started = clock();
  let last = started;
  let current: keyof Omit<ActionTimings, "totalMs"> = "prepareMs";
  const elapsed = { prepareMs: 0, executeMs: 0, collectMs: 0, cleanupMs: 0 };
  const tick = () => {
    const now = clock();
    elapsed[current] += Math.max(0, now - last);
    last = now;
    return now;
  };
  return {
    phase(phase: string) {
      tick();
      if (phase === "executing" || phase === "validating") current = "executeMs";
      else if (phase === "collecting") current = "collectMs";
      else if (phase === "cleaning-up") current = "cleanupMs";
    },
    snapshot(): ActionTimings {
      const now = tick();
      return { ...elapsed, totalMs: Math.max(0, now - started) };
    },
  };
}
