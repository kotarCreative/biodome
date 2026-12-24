import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Effect } from "effect";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { createPlan } from "../../core/plan.js";
import { NoOpEventStoreLive } from "../../core/events.js";
import { orchestrateTask } from "../../orchestration/orchestrator.js";
import { microvmBin, microvmDriver } from "../../runtime/microvm.js";
import { writeBuildManifest } from "../../runtime/build-manifest.js";

// Uses real Firecracker/KVM but no Docker daemon or external network. Prepare
// assets under packages/core/runtime/microvm/assets and build blood/bin/microvm.
describe.skipIf(process.env.BIODOME_MICROVM_INTEGRATION !== "1")(
  "live isolated microVM actions",
  () => {
    let home: string;
    let root: string;
    let previousHome: string | undefined;
    const binary = microvmBin();
    const cli = (...args: string[]) =>
      execFileSync(binary, args, { encoding: "utf8", timeout: 30_000 });

    beforeAll(() => {
      home = mkdtempSync("/tmp/opencode/mv-actions-");
      root = join(home, "project");
      mkdirSync(root);
      previousHome = process.env.MICROVM_HOME;
      process.env.MICROVM_HOME = join(home, "vms");
      writeFileSync(join(root, ".gitignore"), ".biodome-build/\n");
      writeFileSync(join(root, "index.html"), "fixture revision\n");
      execFileSync("git", ["init", "-q", root]);
      execFileSync("git", ["-C", root, "add", "."]);
      execFileSync("git", [
        "-C",
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "fixture",
      ]);
      cli("create", "seed", "--mem", "256", "--vcpu", "1");
      // Register a bare-Alpine baked-image fixture in the Blood image layout.
      // This bypasses only Docker conversion; fork, upload, workload identity,
      // networking, exec and pull are real.
      const imageDir = join(process.env.MICROVM_HOME, "images", "fixture");
      mkdirSync(imageDir, { recursive: true, mode: 0o700 });
      cli("snapshot", "seed", "--out", join(imageDir, "snapshot"));
      cli("rm", "seed");
      writeFileSync(
        join(imageDir, "image.json"),
        JSON.stringify({
          name: "fixture",
          docker_ref: "fixture",
          digest: `sha256:${"a".repeat(64)}`,
          mem_mib: 256,
          vcpus: 1,
        }),
      );
      writeBuildManifest(root, "local", {
        schemaVersion: 1,
        target: "local",
        driver: "microvm",
        deploymentId: "fixture-target",
        digest: `sha256:${"a".repeat(64)}`,
        contentId: "alpine-fixture",
        createdAt: new Date().toISOString(),
        provider: { image: "fixture" },
      });
    }, 30_000);

    afterAll(() => {
      try {
        if (home && existsSync(join(home, "vms"))) {
          const running = JSON.parse(cli("ls", "--json")) as Array<{ name: string }>;
          for (const vm of running) cli("rm", vm.name);
        }
      } finally {
        if (previousHome === undefined) delete process.env.MICROVM_HOME;
        else process.env.MICROVM_HOME = previousHome;
      }
      // If cleanup threw, keep the private directory/PID records for recovery.
      if (home) rmSync(home, { recursive: true, force: true });
    });

    function action(name: string, script: string, timeout = "5s", network = false) {
      const plan = createPlan("fixture");
      plan.runtime.identities = [
        { role: "runtime", user: "nobody", group: "nobody", uid: 65534, gid: 65534 },
      ];
      plan.deployment = {
        target: { name: "local", driver: "microvm", options: {} },
        deploymentId: "fixture-target",
        task: {
          name,
          command: ["sh", "-c", script],
          intent: `Check ${name}`,
          input: {},
          artifacts: ["results/report.txt"],
          timeout,
          cleanup: "always",
          ...(network ? { network: { ingress: [{ port: 8080 }] } } : {}),
        },
      };
      return orchestrateTask(root, plan, microvmDriver, { isolated: true }).pipe(
        Effect.provide(NoOpEventStoreLive(name)),
      );
    }

    it("runs checks and HTTP QA concurrently on one revision with independent evidence", async () => {
      const settled = await Promise.allSettled([
        Effect.runPromise(
          action(
            "review",
            'set -eu; mkdir results; echo review > token; sleep 0.2; test "$(cat token)" = review; cat index.html > results/report.txt',
          ),
        ),
        Effect.runPromise(
          action(
            "qa",
            'set -eu; mkdir results; echo qa > token; { printf "HTTP/1.0 200 OK\\r\\nContent-Length: 17\\r\\n\\r\\n"; cat index.html; } | nc -l -p 8080 >/dev/null & sleep 0.1; wget -qO results/report.txt http://127.0.0.1:8080/; wait; test "$(cat token)" = qa',
            "5s",
            true,
          ),
        ),
      ]);
      const results = settled.map((result) => {
        if (result.status === "rejected") throw result.reason;
        return result.value;
      });
      expect(results.every((result) => result.exitCode === 0 && !result.cleanupFailed)).toBe(true);
      expect(results[0].run.source?.revision).toBe(results[1].run.source?.revision);
      expect(results[0].run.source?.revision).toMatch(/^[a-f0-9]{40}$/);
      expect(new Set(results.map((result) => result.artifacts![0].localPath)).size).toBe(2);
      for (const result of results) {
        expect(readFileSync(result.artifacts![0].localPath, "utf8")).toBe("fixture revision\n");
        expect(result.run.cleanupStatus).toBe("completed");
      }
      expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
    }, 30_000);

    it("preserves negative-control and timeout evidence before removing the VMs", async () => {
      const results = await Promise.all([
        Effect.runPromise(
          Effect.result(
            action("negative", "mkdir results; echo failed-check > results/report.txt; exit 7"),
          ),
        ),
        Effect.runPromise(
          Effect.result(
            action(
              "timeout",
              "mkdir results; echo partial > results/report.txt; sleep 30 & wait",
              "1s",
            ),
          ),
        ),
      ]);
      for (const result of results) {
        expect(result._tag).toBe("Failure");
        if (result._tag !== "Failure") throw new Error("Expected negative control failure");
        expect(result.failure.artifacts).toHaveLength(1);
        expect(result.failure.cleanupFailed).toBe(false);
      }
      if (results[0]._tag === "Failure") expect(results[0].failure.exitCode).toBe(7);
      if (results[1]._tag === "Failure") expect(results[1].failure.timedOut).toBe(true);
      for (const [index, result] of results.entries()) {
        if (result._tag === "Failure")
          expect(readFileSync(result.failure.artifacts![0].localPath, "utf8")).toBe(
            index === 0 ? "failed-check\n" : "partial\n",
          );
      }
      expect(JSON.parse(cli("ls", "--json"))).toEqual([]);
    }, 30_000);
  },
);
