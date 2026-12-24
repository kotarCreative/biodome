import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { prepareEnvironment, type Environment, type PreparedEnvironment } from "../../index.js";
import { microvmBin } from "../../runtime/microvm.js";

// Opt-in live coverage: real Docker build, Firecracker/KVM snapshot restore,
// workspace push with exclusions, concurrent fork mutations, and teardown.
// Requires BIODOME_MICROVM_INTEGRATION=1 and the microVM runtime/assets.
describe.skipIf(process.env.BIODOME_MICROVM_INTEGRATION !== "1")(
  "live prepared Firecracker environments",
  () => {
    const projectName = "prepared-live-fixture";
    const targetName = "local";
    let root = "";
    let home = "";
    let previousHome: string | undefined;
    let stagingImage = "";

    const cli = (...args: string[]) =>
      execFileSync(microvmBin(), args, { encoding: "utf8", timeout: 30_000 });

    function write(path: string, content: string) {
      const full = join(root, path);
      mkdirSync(dirname(full), { recursive: true });
      writeFileSync(full, content);
    }

    function deploymentId() {
      const slug = `${projectName}-${targetName}`.replace(/[^a-zA-Z0-9_-]/g, "-").toLowerCase();
      const hash = createHash("sha256")
        .update(`${slug}\0${resolve(root)}`)
        .digest("hex")
        .slice(0, 8);
      return `${slug.slice(0, 48)}-${hash}`;
    }

    beforeAll(() => {
      mkdirSync("/tmp/opencode", { recursive: true });
      root = mkdtempSync("/tmp/opencode/prepared-live-");
      // Disk-backed host state for imported images and RAM-sized snapshots.
      mkdirSync(join(homedir(), ".cache"), { recursive: true });
      home = mkdtempSync(join(homedir(), ".cache", "bd-prepared-"));
      previousHome = process.env.MICROVM_HOME;
      process.env.MICROVM_HOME = home;
      stagingImage = `${projectName}-dev:${deploymentId()}-build`;

      write(".biodome/config.json", JSON.stringify({ project: { name: projectName } }));
      write(
        ".biodome/targets/local.mjs",
        `export default (ctx) => ctx.useRuntime("microvm", {
  memoryMiB: 512,
  cpus: 1,
  workspaceExclude: ["excluded", "*.tmp"],
});
`,
      );
      write(
        ".biodome/features/dev.mjs",
        `export default function dev(ctx) {
  ctx.addLanguage("node", { version: "20" });
  ctx.addEnv("PREPARED_MARKER", { value: "prepared-ok" });
}
`,
      );
      write("input.txt", "staged-v1\n");
      // Both ignored by the generated .dockerignore / outside the Dockerfile
      // COPY path, so excluding them from the push cannot affect image builds.
      write("excluded/from-host.log", "must-not-be-staged\n");
      write("local-only.tmp", "must-not-be-staged-tmp\n");
    });

    afterAll(() => {
      try {
        if (home && existsSync(home)) {
          const sandboxes = JSON.parse(cli("ls", "--json")) as Array<{ name: string }>;
          for (const sandbox of sandboxes) cli("rm", sandbox.name);
        }
      } finally {
        if (previousHome === undefined) delete process.env.MICROVM_HOME;
        else process.env.MICROVM_HOME = previousHome;
        if (stagingImage) {
          try {
            execFileSync("docker", ["image", "rm", "-f", stagingImage], { stdio: "ignore" });
          } catch {
            // The build may have failed before creating the staging tag.
          }
        }
        if (home) rmSync(home, { recursive: true, force: true });
        if (root) rmSync(root, { recursive: true, force: true });
      }
    });

    it("prepares repeatedly, forks independent concurrent guests, enforces exclusions and cleans up", async () => {
      const timings: Record<string, number> = {};
      const timed = async <T>(key: string, fn: () => Promise<T>): Promise<T> => {
        const start = Date.now();
        try {
          return await fn();
        } finally {
          timings[key] = Date.now() - start;
        }
      };

      const templates: PreparedEnvironment[] = [];
      const forks: Environment[] = [];
      try {
        const template = await timed("prepareFirstMs", () =>
          prepareEnvironment({ project: root, target: targetName }),
        );
        templates.push(template);
        expect(template.driver).toBe("microvm");
        expect(existsSync(join(template.snapshotPath, "snapshot.vmstate"))).toBe(true);
        expect(existsSync(join(template.snapshotPath, "snapshot.mem"))).toBe(true);

        const repeated = await timed("prepareRepeatMs", () =>
          prepareEnvironment({ project: root, target: targetName }),
        );
        templates.push(repeated);
        expect(repeated.snapshotPath).not.toBe(template.snapshotPath);
        expect(existsSync(join(repeated.snapshotPath, "snapshot.vmstate"))).toBe(true);
        expect(existsSync(join(repeated.snapshotPath, "snapshot.mem"))).toBe(true);

        const first = await timed("forkFirstMs", () => template.fork());
        forks.push(first);
        const second = await timed("forkSecondMs", () => template.fork());
        forks.push(second);
        expect(first.deploymentId).not.toBe(second.deploymentId);
        expect(first.deploymentId).toMatch(/^fork-[0-9a-f]{24}$/);

        const marker = await first.exec([
          "sh",
          "-c",
          'test "$(cat input.txt)" = staged-v1 && test ! -e excluded && test ! -e excluded/from-host.log && test ! -e local-only.tmp && test "$(pwd)" = /workspace && test "$(id -un)" = biodome && test "$(id -u)" != 0 && test "$PREPARED_MARKER" = prepared-ok',
        ]);
        expect(marker.exitCode).toBe(0);
        const secondMarker = await second.exec([
          "sh",
          "-c",
          'test "$(cat input.txt)" = staged-v1 && test ! -e excluded && test ! -e local-only.tmp',
        ]);
        expect(secondMarker.exitCode).toBe(0);

        const concurrentStart = Date.now();
        const [a, b] = await Promise.all([template.fork(), template.fork()]);
        timings.forkConcurrentPairMs = Date.now() - concurrentStart;
        forks.push(a, b);
        expect(a.deploymentId).not.toBe(b.deploymentId);
        await Promise.all([
          a.exec(["sh", "-c", 'echo A > mutation.txt; sleep 0.3; test "$(cat mutation.txt)" = A']),
          b.exec(["sh", "-c", 'echo B > mutation.txt; sleep 0.3; test "$(cat mutation.txt)" = B']),
        ]);
        const [aValue, bValue] = await Promise.all([
          a.exec(["sh", "-c", "cat mutation.txt"]),
          b.exec(["sh", "-c", "cat mutation.txt"]),
        ]);
        expect(aValue.stdout).toBe("A\n");
        expect(bValue.stdout).toBe("B\n");

        const fresh = await template.fork();
        forks.push(fresh);
        const freshCheck = await fresh.exec([
          "sh",
          "-c",
          'test ! -e mutation.txt && test ! -e excluded && test "$(cat input.txt)" = staged-v1',
        ]);
        expect(freshCheck.exitCode).toBe(0);

        const repeatedFork = await repeated.fork();
        forks.push(repeatedFork);
        const repeatedCheck = await repeatedFork.exec([
          "sh",
          "-c",
          'test "$(cat input.txt)" = staged-v1 && test ! -e excluded && test "$PREPARED_MARKER" = prepared-ok',
        ]);
        expect(repeatedCheck.exitCode).toBe(0);

        const snapshotPaths = templates.map((item) => item.snapshotPath);
        await Promise.all(forks.splice(0).map((item) => item.destroy()));
        await Promise.all(templates.splice(0).map((item) => item.destroy()));
        for (const snapshotPath of snapshotPaths) expect(existsSync(snapshotPath)).toBe(false);
        expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
        const preparedRoot = join(home, "prepared");
        expect(existsSync(preparedRoot) ? readdirSync(preparedRoot) : []).toEqual([]);

        console.log(JSON.stringify({ preparedEnvironmentTimingsMs: timings }));
      } finally {
        await Promise.allSettled(forks.map((item) => item.destroy()));
        await Promise.allSettled(templates.map((item) => item.destroy()));
      }
    }, 180_000);
  },
);
