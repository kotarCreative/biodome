import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  existsSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { collectMicrovm } from "../../gc/microvm.js";

const name = `biodome-${"a".repeat(32)}`;
const cutoffMs = Date.UTC(2022, 0, 1);
const old = new Date(cutoffMs - 60_000);

describe.skipIf(process.platform !== "linux")("managed microVM garbage collection", () => {
  let stateDir: string;
  let image: string;
  let log: string;
  beforeEach(() => {
    stateDir = mkdtempSync(join(tmpdir(), "biodome-gc-"));
    image = join(stateDir, "images", name);
    log = join(stateDir, "calls");
    const binary = join(stateDir, "microvm");
    // Model the native safety decision without touching any installed runtime.
    writeFileSync(
      binary,
      `#!/bin/sh
set -eu
cd "$MICROVM_HOME"
echo "$*" >> calls
case "$2" in
  check-unused)
    if test -f busy; then exit 1; fi
    if test -f race; then touch "images/$3/rootfs.ext4"; fi ;;
  rm)
    if test -f refuse; then exit 1; fi ;;
  *) exit 1 ;;
esac
`,
      { mode: 0o700 },
    );
    vi.stubEnv("BIODOME_MICROVM_BIN", binary);
    mkdirSync(join(image, "snapshot"), { recursive: true, mode: 0o700 });
    mkdirSync(join(image, "assets"), { mode: 0o700 });
    writeFileSync(join(image, "rootfs.ext4"), "root");
    linkSync(join(image, "rootfs.ext4"), join(image, "assets/rootfs-base.ext4"));
    writeFileSync(join(image, "identity.json"), "{}");
    for (const file of ["rootfs.ext4", "identity.json", "snapshot", "assets", ""]) {
      utimesSync(join(image, file), old, old);
    }
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    rmSync(stateDir, { recursive: true, force: true });
  });

  it("probes only generated names and counts hard-linked assets once", async () => {
    mkdirSync(join(stateDir, "images", "user-image"));
    vi.stubEnv("MICROVM_HOME", stateDir);
    const result = await collectMicrovm({ cutoffMs, apply: false });
    expect(result.items).toEqual([
      {
        id: name,
        kind: "microvm",
        removed: false,
        bytes: 6,
        timestampMs: old.getTime(),
      },
    ]);
    expect(readFileSync(log, "utf8")).toBe(`image check-unused ${name}\n`);
  });

  it("delegates removal to the same runtime and state directory", async () => {
    const result = await collectMicrovm({ stateDir, cutoffMs, apply: true });
    expect(result.items[0]?.removed).toBe(true);
    expect(readFileSync(log, "utf8")).toBe(`image check-unused ${name}\nimage rm ${name}\n`);
  });

  it.each(["busy", "race"])("keeps an image when the probe detects %s", async (flag) => {
    writeFileSync(join(stateDir, flag), "");
    const result = await collectMicrovm({ stateDir, cutoffMs, apply: true });
    expect(result.items).toHaveLength(0);
    expect(result.warnings).toHaveLength(1);
    expect(readFileSync(log, "utf8")).not.toContain("image rm");
  });

  it("reports a failed native removal", async () => {
    writeFileSync(join(stateDir, "refuse"), "");
    const result = await collectMicrovm({ stateDir, cutoffMs, apply: true });
    expect(result.items[0]?.removed).toBe(false);
    expect(result.errors).toHaveLength(1);
  });

  it("skips a recent snapshot, symlink and a manually named image", async () => {
    writeFileSync(join(image, "snapshot/snapshot.mem"), "new");
    symlinkSync(image, join(stateDir, "images", `biodome-${"b".repeat(32)}`));
    const result = await collectMicrovm({ stateDir, cutoffMs, apply: true });
    expect(result.items).toHaveLength(0);
    expect(existsSync(log)).toBe(false);
  });
});
