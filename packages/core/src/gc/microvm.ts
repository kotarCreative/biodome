import { execFile } from "node:child_process";
import { lstat, readdir } from "node:fs/promises";
import { homedir } from "node:os";
import { join, parse, resolve } from "node:path";
import { promisify } from "node:util";
import { resolveMicrovmBin } from "../runtime/microvm.js";
import type { GcItem, GcOptions, GcResult } from "./types.js";

const execute = promisify(execFile);

async function ownedDirectory(path: string): Promise<boolean> {
  const stat = await lstat(path).catch((error: NodeJS.ErrnoException) => {
    if (error.code === "ENOENT") return undefined;
    throw error;
  });
  if (!stat) return false;
  if (!stat.isDirectory() || stat.uid !== process.geteuid?.() || (stat.mode & 0o022) !== 0) {
    throw new Error(`Unsafe microVM directory: ${path}`);
  }
  return true;
}

// Only measure the fixed cache layout. Blood owns identity validation, active
// reference checks, locking and deletion; don't duplicate that policy here.
async function measure(path: string) {
  const seen = new Set<string>();
  const fingerprint: string[] = [];
  let timestampMs = 0;
  let bytes = 0;
  for (const folder of ["", "snapshot", "assets"]) {
    const dir = join(path, folder);
    if (!(await ownedDirectory(dir))) {
      if (folder === "assets") continue;
      throw new Error(`Missing ${dir}`);
    }
    const entries = (await readdir(dir)).sort();
    for (const entry of ["", ...entries]) {
      if (!folder && (entry === "snapshot" || entry === "assets")) continue;
      const file = join(dir, entry);
      const stat = await lstat(file);
      if (entry && !stat.isFile()) throw new Error(`Unexpected entry: ${file}`);
      const key = `${stat.dev}:${stat.ino}`;
      fingerprint.push(`${folder}/${entry}:${key}:${stat.ctimeMs}:${stat.mtimeMs}:${stat.size}`);
      timestampMs = Math.max(timestampMs, stat.mtimeMs);
      if (entry && !seen.has(key)) bytes += stat.size;
      seen.add(key);
    }
  }
  return { timestampMs, bytes, fingerprint: JSON.stringify(fingerprint) };
}

export async function collectMicrovm(options: GcOptions): Promise<GcResult> {
  const result: GcResult = { items: [], warnings: [], errors: [] };
  const home = resolve(
    options.stateDir ?? (process.env.MICROVM_HOME || join(homedir(), ".local/state/microvm")),
  );
  if (home === parse(home).root) throw new Error("Refusing filesystem root as microVM home");
  const images = join(home, "images");
  if (!(await ownedDirectory(home)) || !(await ownedDirectory(images))) return result;
  const env = { ...process.env, MICROVM_HOME: home };
  for (const name of (await readdir(images)).sort()) {
    options.signal?.throwIfAborted();
    // Same namespace as microvmImageName(). Never collect manually named images.
    if (!/^biodome-[a-f0-9]{32}$/.test(name)) continue;
    const path = join(images, name);
    let measured;
    try {
      measured = await measure(path);
      if (measured.timestampMs >= options.cutoffMs) continue;
    } catch (error) {
      result.warnings.push(`Keeping ${name}: ${String(error)}`);
      continue;
    }
    const binary = resolveMicrovmBin();
    try {
      await execute(binary, ["image", "check-unused", name], { env, signal: options.signal });
      if ((await measure(path)).fingerprint !== measured.fingerprint) {
        result.warnings.push(`Keeping ${name}: changed during inspection`);
        continue;
      }
    } catch (error) {
      options.signal?.throwIfAborted();
      result.warnings.push(`Keeping ${name}: ${String(error)}`);
      continue;
    }
    const item: GcItem = {
      kind: "microvm",
      id: name,
      timestampMs: measured.timestampMs,
      bytes: measured.bytes,
      removed: false,
    };
    result.items.push(item);
    if (!options.apply) continue;
    options.signal?.throwIfAborted();
    try {
      // Once started, let the native operation finish under its locks.
      await execute(binary, ["image", "rm", name], { env });
      item.removed = true;
    } catch (error) {
      result.errors.push(`Failed to remove ${name}: ${String(error)}`);
    }
  }
  return result;
}
