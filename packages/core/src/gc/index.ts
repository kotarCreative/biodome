import { collectDocker } from "./docker.js";
import { collectMicrovm } from "./microvm.js";
import type { GcOptions, GcResult } from "./types.js";

export interface CollectionOptions extends GcOptions {
  only?: "docker" | "microvm";
}

export async function collectGarbage(options: CollectionOptions): Promise<GcResult> {
  if (typeof options.apply !== "boolean") {
    throw new Error("Garbage collection requires an explicit boolean apply option");
  }
  if (options.only !== undefined && options.only !== "docker" && options.only !== "microvm") {
    throw new Error("Unknown garbage collection runtime");
  }
  if (
    !Number.isSafeInteger(options.cutoffMs) ||
    options.cutoffMs < 0 ||
    options.cutoffMs > Date.now()
  ) {
    throw new Error("Invalid garbage collection cutoff");
  }
  if (options.stateDir !== undefined && (options.only !== "microvm" || !options.stateDir.trim())) {
    throw new Error("A custom state directory requires microVM-only collection");
  }
  const result: GcResult = { items: [], warnings: [], errors: [] };
  for (const [name, collect] of Object.entries({
    docker: collectDocker,
    microvm: collectMicrovm,
  })) {
    if (options.only !== undefined && options.only !== name) continue;
    options.signal?.throwIfAborted();
    try {
      const report = await collect(options);
      result.items.push(...report.items);
      result.warnings.push(...report.warnings);
      result.errors.push(...report.errors);
    } catch (error) {
      options.signal?.throwIfAborted();
      result.errors.push(`${name}: ${String(error)}`);
    }
  }
  result.items.sort((a, b) => a.kind.localeCompare(b.kind) || a.id.localeCompare(b.id));
  return result;
}
