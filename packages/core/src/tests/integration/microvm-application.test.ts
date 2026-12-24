import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { Effect } from "effect";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { buildTaskPlanEffect } from "../../builder/index.js";
import { FileEventStoreLive, NoOpEventStoreLive } from "../../core/events.js";
import type { Plan } from "../../core/plan.js";
import { orchestrateTask } from "../../orchestration/orchestrator.js";
import {
  manifestFromBuildResult,
  readBuildManifest,
  writeBuildManifest,
} from "../../runtime/build-manifest.js";
import { runtimeLayout } from "../../runtime/layout.js";
import { microvmBin, microvmDriver } from "../../runtime/microvm.js";

// Unlike the Alpine-only fixture, this exercises the generated application image,
// dependency installation, Docker import, guest init, supervisor and readiness.
describe.skipIf(process.env.BIODOME_MICROVM_INTEGRATION !== "1")(
  "microVM application contract",
  () => {
    let root: string;
    let home: string;
    let plan: Plan;
    let previousHome: string | undefined;
    let previousReference: string | undefined;
    const cli = (...args: string[]) =>
      execFileSync(microvmBin(), args, { encoding: "utf8", timeout: 30_000 });
    function write(path: string, content: string) {
      const full = join(root, path);
      mkdirSync(dirname(full), { recursive: true });
      writeFileSync(full, content);
    }
    function deployment(candidate: Plan) {
      if (!candidate.deployment?.task) throw new Error("Fixture action was not loaded");
      return { ...candidate.deployment, task: candidate.deployment.task };
    }
    function events(runId: string) {
      return FileEventStoreLive({
        runId,
        path: join(home, `${runId}.jsonl`),
        onEvent: (event) => {
          const data = event.data;
          if (
            event.type === "runtime.output" &&
            data &&
            typeof data === "object" &&
            "stream" in data &&
            data.stream === "stderr" &&
            "text" in data
          )
            process.stderr.write(`${String(data.text)}\n`);
        },
      });
    }

    beforeAll(async () => {
      root = mkdtempSync("/tmp/opencode/mv-app-");
      // Imported images and RAM snapshots must not consume RAM-backed /tmp quotas.
      mkdirSync(join(homedir(), ".cache"), { recursive: true });
      home = mkdtempSync(join(homedir(), ".cache", "bd-mv-"));
      previousHome = process.env.MICROVM_HOME;
      previousReference = process.env.BIODOME_MICROVM_FIXTURE_SECRET;
      process.env.BIODOME_MICROVM_FIXTURE_SECRET = "fixture-reference-not-for-production";
      process.env.MICROVM_HOME = home;
      write(".gitignore", ".biodome-build/\nnode_modules/\n");
      write(".biodome/config.json", JSON.stringify({ project: { name: "app" } }));
      write(".biodome/services.mjs", "export default function services() {}\n");
      write(
        ".biodome/targets/vm.mjs",
        `export default ctx => ctx.useRuntime("microvm", { memoryMiB: 1024, cpus: 2, network: { ingress: [{ port: 8080, wait: true }] } });`,
      );
      write(
        ".biodome/features/app.mjs",
        `export default function app(ctx) {
      ctx.addLanguage("node", { version: "22" });
      ctx.addEnv("FIXTURE_RUNTIME", { value: "runtime-ready" });
      ctx.addEnv("FIXTURE_IMAGE", { value: "image-ready", scope: "build" });
      ctx.addEnv("FIXTURE_REFERENCE", { from: { env: "BIODOME_MICROVM_FIXTURE_SECRET" }, required: true });
      ctx.addProcess({ name: "web", command: ["node", "server.cjs"],
        healthCheck: { type: "http", url: "http://127.0.0.1:8080", interval: "1s", timeout: "1s" } });
      ctx.addHook({ name: "setup", startOn: "start.pre", command: ["node", "setup.cjs"] });
    }`,
      );
      write(
        ".biodome/actions/check.mjs",
        `export default ctx => ctx.addAction({ command: ["node", "check.cjs"], intent: "Check the application runtime contract", input: { token: "default" }, outputs: ["report.json"], cleanup: "always" });`,
      );
      write(
        "package.json",
        JSON.stringify({
          name: "fixture",
          version: "1.0.0",
          scripts: {
            postinstall: `node -e "const fs=require('fs');fs.mkdirSync('node_modules/fixture',{recursive:true});fs.writeFileSync('node_modules/fixture/index.js','module.exports=42')"`,
          },
        }),
      );
      write(
        "package-lock.json",
        JSON.stringify({
          name: "fixture",
          version: "1.0.0",
          lockfileVersion: 3,
          packages: { "": { name: "fixture", version: "1.0.0", hasInstallScript: true } },
        }),
      );
      write("setup.cjs", "if (process.env.FIXTURE_RUNTIME !== 'runtime-ready') process.exit(9);\n");
      write(
        "server.cjs",
        `require('node:http').createServer((req,res) => res.end(process.env.FIXTURE_RUNTIME)).listen(8080, '127.0.0.1');`,
      );
      write(
        "check.cjs",
        `const fs = require('node:fs'), assert = require('node:assert/strict');
      (async () => {
        assert.notEqual(process.getuid(), 0);
        assert.equal(require('fixture'), 42);
        assert.equal(process.env.FIXTURE_RUNTIME, 'runtime-ready');
        assert.equal(process.env.FIXTURE_IMAGE, 'image-ready');
        assert.equal(process.env.FIXTURE_REFERENCE, 'fixture-reference-not-for-production');
        for (const path of ['node_modules', process.env.HOME, '/dev/shm']) {
          const file = path + '/microvm-write-check'; fs.writeFileSync(file, 'writable'); fs.unlinkSync(file);
        }
        const token = JSON.parse(process.env.BIODOME_ACTION_INPUT).token;
        fs.writeFileSync('node_modules/token', token);
        await new Promise(resolve => setTimeout(resolve, 200));
        assert.equal(fs.readFileSync('node_modules/token', 'utf8'), token);
        assert.equal(await (await fetch('http://localhost:8080')).text(), 'runtime-ready');
        fs.writeFileSync('report.json', JSON.stringify({ token, dependency: require('fixture'), uid: process.getuid() }));
      })().catch(error => { console.error(error); process.exitCode = 1; });`,
      );
      plan = await Effect.runPromise(buildTaskPlanEffect(root, "vm", "check"));
      const target = deployment(plan).target;
      const input = {
        rootDir: root,
        outputDir: runtimeLayout(root, target.name).host.root,
        plan,
        target,
        deploymentId: deployment(plan).deploymentId,
      };
      await Effect.runPromise(microvmDriver.render(input));
      const built = await Effect.runPromise(
        microvmDriver.build(input).pipe(Effect.provide(NoOpEventStoreLive("build"))),
      );
      writeBuildManifest(
        root,
        target.name,
        manifestFromBuildResult({
          rootDir: root,
          targetName: target.name,
          driver: "microvm",
          deploymentId: input.deploymentId,
          buildResult: built,
          contentId: built.digest ?? input.deploymentId,
          provider: built.provider,
        }),
      );
    }, 180_000);

    afterAll(() => {
      try {
        if (home) {
          const sandboxes = JSON.parse(cli("ls", "--json")) as Array<{ name: string }>;
          for (const sandbox of sandboxes) cli("rm", sandbox.name);
        }
      } finally {
        if (previousHome === undefined) delete process.env.MICROVM_HOME;
        else process.env.MICROVM_HOME = previousHome;
        if (previousReference === undefined) delete process.env.BIODOME_MICROVM_FIXTURE_SECRET;
        else process.env.BIODOME_MICROVM_FIXTURE_SECRET = previousReference;
      }
      if (home) rmSync(home, { recursive: true, force: true });
      if (root) rmSync(root, { recursive: true, force: true });
    });

    it("preserves image dependencies, homes, image/runtime environment and application readiness across concurrent runs", async () => {
      const results = await Promise.all(
        ["first", "second"].map((token) => {
          const candidate = structuredClone(plan);
          deployment(candidate).task.input = { token };
          return Effect.runPromise(
            orchestrateTask(root, candidate, microvmDriver, { isolated: true }).pipe(
              Effect.provide(events(token)),
            ),
          );
        }),
      );
      expect(results.every((result) => result.exitCode === 0 && !result.cleanupFailed)).toBe(true);
      expect(
        results.map((result) => {
          const artifact = result.artifacts?.[0];
          if (!artifact) throw new Error("Missing fixture report");
          return JSON.parse(readFileSync(artifact.localPath, "utf8")).token;
        }),
      ).toEqual(["first", "second"]);
      expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
      for (const name of ["first", "second"]) {
        expect(readFileSync(join(home, `${name}.jsonl`), "utf8")).not.toContain(
          "fixture-reference-not-for-production",
        );
      }
      expect(
        readFileSync(runtimeLayout(root, deployment(plan).target.name).host.dockerfile, "utf8"),
      ).not.toContain("fixture-reference-not-for-production");
    }, 60_000);

    it("fails startup before running the action when an entrypoint hook fails, then removes the sandbox", async () => {
      const candidate = structuredClone(plan);
      write("setup.cjs", "process.exit(9);\n");
      const { target, deploymentId } = deployment(candidate);
      // Direct driver start (the persistent `up` path) must roll back too,
      // without relying on the isolated action runner's outer finalizer.
      await expect(
        Effect.runPromise(
          microvmDriver
            .start({
              rootDir: root,
              outputDir: runtimeLayout(root, target.name).host.root,
              plan: candidate,
              target,
              deploymentId,
              buildManifest: readBuildManifest(root, target.name, deploymentId, "microvm"),
            })
            .pipe(Effect.provide(events("failed-direct-start"))),
        ),
      ).rejects.toThrow(/entrypoint exited before application readiness/);
      expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
      await expect(
        Effect.runPromise(
          orchestrateTask(root, candidate, microvmDriver, { isolated: true }).pipe(
            Effect.provide(events("failed-start")),
          ),
        ),
      ).rejects.toThrow(/entrypoint exited before application readiness/);
      expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
    }, 60_000);
  },
);
