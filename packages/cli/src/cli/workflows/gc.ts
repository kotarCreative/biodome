import { InvalidArgumentError } from "commander";
import { Effect } from "effect";
import { collectGarbage, RuntimeError } from "@kotarcreative/biodome-core/operations";
import type { CollectionOptions, GcResult } from "@kotarcreative/biodome-core/operations";

export function parseAge(value: string): number {
  const match = /^([1-9]\d*)(h|d)$/.exec(value);
  if (!match) throw new InvalidArgumentError("Use positive whole hours or days, e.g. 24h or 7d");
  const ms = Number(match[1]) * (match[2] === "d" ? 24 : 1) * 3_600_000;
  if (!Number.isSafeInteger(ms) || ms > Date.now()) {
    throw new InvalidArgumentError("Age exceeds the supported date range");
  }
  return ms;
}

export function gcWorkflow(options: CollectionOptions) {
  return Effect.tryPromise({
    try: (signal) => collectGarbage({ ...options, signal }),
    catch: (error) => new RuntimeError({ message: String(error) }),
  });
}

export function formatGc(result: GcResult, options: CollectionOptions, json: boolean): string {
  const removed = result.items.filter((item) => item.removed).length;
  const cutoff = new Date(options.cutoffMs).toISOString();
  if (json) {
    return JSON.stringify({ dryRun: !options.apply, cutoff, removed, ...result }, null, 2);
  }
  const lines = [`${options.apply ? "Cleanup" : "Dry run"}: Biodome caches older than ${cutoff}`];
  for (const item of result.items) {
    const status = item.removed ? "Removed" : options.apply ? "Kept" : "Would remove";
    const size = item.bytes === undefined ? "" : `, ${(item.bytes / 1048576).toFixed(1)} MiB`;
    const label = item.tag ? `${item.tag} [${item.id}]` : item.id;
    lines.push(
      `${status} ${item.kind} ${label} (${new Date(item.timestampMs).toISOString()}${size})`,
    );
  }
  for (const warning of result.warnings) lines.push(`Warning: ${warning}`);
  for (const error of result.errors) lines.push(`Error: ${error}`);
  lines.push(`${result.items.length} candidates, ${removed} removed.`);
  if (!options.apply && result.items.length)
    lines.push("Repeat with --apply to delete eligible caches.");
  return lines.join("\n");
}
