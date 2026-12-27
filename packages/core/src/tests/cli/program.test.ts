import { Effect } from "effect";
import { describe, expect, it, vi } from "vitest";
import type { Command } from "commander";
import { createProgram } from "../../../../cli/src/cli/program.js";
import type { ProgramDependencies } from "../../../../cli/src/cli/program.js";
import type { SandboxError } from "../../core/errors.js";
import { RuntimeError } from "../../core/errors.js";
import { ProfileSelection } from "../../core/profiles.js";

function exitOverrides(command: Command): Command {
  command.exitOverride();
  for (const sub of command.commands) exitOverrides(sub);
  return command;
}

function testProgram(workflows: NonNullable<ProgramDependencies["workflows"]>) {
  const run = vi.fn(async (effect: Effect.Effect<void, SandboxError, never>) => {
    await Effect.runPromise(effect);
  });
  const program = createProgram({ rootDir: () => "/project", run, workflows });
  return { program, run };
}

describe("CLI program parsing", () => {
  it("previews cross-project GC by default without creating project events", async () => {
    const gc = vi.fn(() => Effect.succeed({ items: [], warnings: [], errors: [] }));
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const now = vi.spyOn(Date, "now").mockReturnValue(1_800_000_000_000);
    try {
      await testProgram({ gc }).program.parseAsync(["node", "biodome", "gc", "--json"]);
      expect(gc).toHaveBeenCalledWith(
        expect.objectContaining({
          apply: false,
          cutoffMs: Date.now() - 7 * 86_400_000,
        }),
      );
      expect(log).toHaveBeenCalledOnce();
      expect(JSON.parse(log.mock.calls[0][0])).toMatchObject({ dryRun: true, removed: 0 });
    } finally {
      now.mockRestore();
      log.mockRestore();
    }
  });

  it("limits custom state collection to microVM caches and reports partial failures", async () => {
    const gc = vi.fn(() =>
      Effect.succeed({
        items: [],
        warnings: [],
        errors: ["Unable to inspect state"],
      }),
    );
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    try {
      const { program } = testProgram({ gc });
      await expect(
        program.parseAsync([
          "node",
          "biodome",
          "gc",
          "--apply",
          "--older-than",
          "48h",
          "--state-dir",
          "/tmp/state",
        ]),
      ).rejects.toThrow("Garbage collection incomplete");
      expect(gc).toHaveBeenCalledWith(
        expect.objectContaining({
          apply: true,
          only: "microvm",
          stateDir: "/tmp/state",
        }),
      );
      expect(log).toHaveBeenCalledWith(expect.stringContaining("Unable to inspect state"));
    } finally {
      log.mockRestore();
    }
  });

  it.each([
    ["--dry-run", "--apply"],
    ["--older-than", "0d"],
    ["--older-than", "-1h"],
    ["--older-than", "7days"],
    ["--only", "all"],
    ["--profile", "qa"],
    ["--state-dir", "/tmp/state", "--only", "docker"],
  ])("rejects unsafe gc arguments %s %s before scanning", async (...args) => {
    const gc = vi.fn(() => Effect.succeed({ items: [], warnings: [], errors: [] }));
    const { program } = testProgram({ gc });
    await expect(
      exitOverrides(program).parseAsync(["node", "biodome", "gc", ...args]),
    ).rejects.toThrow();
    expect(gc).not.toHaveBeenCalled();
  });

  it("forwards complete executable names and argument arrays to exec", async () => {
    const exec = vi.fn(() => Effect.succeed({ message: "completed" }));
    const { program } = testProgram({ exec });
    await program.parseAsync([
      "node",
      "biodome",
      "--no-events",
      "exec",
      "local",
      "node",
      "-e",
      "console.log('literal argument')",
      "--help",
    ]);
    expect(exec).toHaveBeenCalledWith("/project", "local", [
      "node",
      "-e",
      "console.log('literal argument')",
      "--help",
    ]);
  });

  it("does not interpret guest version and profile flags as Biodome options", async () => {
    const exec = vi.fn(() => Effect.succeed({ message: "completed" }));
    const { program } = testProgram({ exec });
    await exitOverrides(program).parseAsync([
      "node",
      "biodome",
      "--no-events",
      "exec",
      "local",
      "tool",
      "--version",
      "--profile",
      "browser-profile",
    ]);
    expect(exec).toHaveBeenCalledWith("/project", "local", [
      "tool",
      "--version",
      "--profile",
      "browser-profile",
    ]);
  });

  it("supports global options after ordinary subcommands and an exec separator", async () => {
    const selected: (string | undefined)[] = [];
    const { program } = testProgram({
      build: () =>
        Effect.gen(function* () {
          const selection = yield* Effect.serviceOption(ProfileSelection);
          selected.push(selection._tag === "Some" ? selection.value.name : undefined);
          return { message: "built" };
        }),
    });
    await program.parseAsync([
      "node",
      "biodome",
      "build",
      "local",
      "--profile",
      "qa",
      "--no-events",
    ]);
    expect(selected).toEqual(["qa"]);
    const exec = vi.fn(() => Effect.succeed({ message: "completed" }));
    await testProgram({ exec }).program.parseAsync([
      "node",
      "biodome",
      "--no-events",
      "exec",
      "local",
      "--",
      "node",
      "--version",
    ]);
    expect(exec).toHaveBeenCalledWith("/project", "local", ["node", "--version"]);
  });
  it("passes build target arguments to the build workflow", async () => {
    const build = vi.fn(() => Effect.succeed({ message: "built" }));
    const { program, run } = testProgram({ build });
    await program.parseAsync(["node", "biodome", "--no-events", "build", "demo"]);
    expect(build).toHaveBeenCalledWith("/project", "demo");
    expect(run).toHaveBeenCalledOnce();
  });

  it("passes up options to the up workflow", async () => {
    const up = vi.fn(() => Effect.succeed({ message: "running", waiting: false }));
    const { program } = testProgram({ up });
    await program.parseAsync(["node", "biodome", "--no-events", "up", "demo", "--build"]);
    expect(up).toHaveBeenCalledWith("/project", "demo", { build: true });
  });

  it("passes parsed event query options to the events workflow", async () => {
    const events = vi.fn(() => Effect.succeed([]));
    const { program } = testProgram({ events });
    await program.parseAsync(["node", "biodome", "events", "--run", "run-1", "--limit", "50"]);
    expect(events).toHaveBeenCalledWith("/project", { runId: "run-1", limit: 50 });
  });

  it("rejects an out-of-range event limit with a clean error and exit code 1", async () => {
    const events = vi.fn(() => Effect.succeed([]));
    const { program, run } = testProgram({ events });
    await expect(
      exitOverrides(program).parseAsync(["node", "biodome", "events", "--limit", "0"]),
    ).rejects.toMatchObject({ exitCode: 1, message: /--limit must be an integer between 1 and/ });
    expect(events).not.toHaveBeenCalled();
    expect(run).not.toHaveBeenCalled();
  });

  it("passes action metadata through the CLI without interpreting the input", async () => {
    const taskPlan = vi.fn(() => Effect.fail(new RuntimeError({ message: "Stop after parsing" })));
    const { program } = testProgram({ taskPlan });
    await expect(
      program.parseAsync([
        "node",
        "biodome",
        "plan",
        "local",
        "qa",
        "--input",
        '{"route":"$(no-shell)"}',
        "--intent",
        "Check checkout",
        "--output",
        "qa/result.json",
      ]),
    ).rejects.toThrow();
    expect(taskPlan).toHaveBeenCalledWith("/project", "local", "qa", {
      input: { route: "$(no-shell)" },
      intent: "Check checkout",
      outputs: ["qa/result.json"],
    });
  });

  it("passes isolated execution through the run command", async () => {
    const runTask = vi.fn(() => Effect.fail(new RuntimeError({ message: "Stop after parsing" })));
    const { program } = testProgram({ runTask });
    await expect(
      program.parseAsync(["node", "biodome", "--no-events", "run", "local", "qa", "--isolated"]),
    ).rejects.toThrow();
    expect(runTask).toHaveBeenCalledWith(
      "/project",
      "local",
      "qa",
      expect.objectContaining({ isolated: true }),
    );
  });

  it.each(["[]", "null", "not-json"])(
    "rejects non-object action input %s before calling a workflow",
    async (input) => {
      const { program, run } = testProgram({});
      await expect(
        exitOverrides(program).parseAsync([
          "node",
          "biodome",
          "plan",
          "local",
          "qa",
          "--input",
          input,
        ]),
      ).rejects.toMatchObject({ exitCode: 1 });
      expect(run).not.toHaveBeenCalled();
    },
  );

  it("returns machine-readable evidence when a JSON action fails", async () => {
    const artifacts = [
      { path: "qa/result.json", sizeBytes: 12, localPath: "/evidence/run/qa/result.json" },
    ];
    const { program } = testProgram({
      runTask: () =>
        Effect.fail(
          new RuntimeError({
            message: "Assertion failed",
            exitCode: 7,
            artifacts,
            result: { verdict: "blocked" },
            timings: { prepareMs: 10, executeMs: 20, collectMs: 5, cleanupMs: 5, totalMs: 40 },
          }),
        ),
    });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    try {
      await expect(
        program.parseAsync(["node", "biodome", "--no-events", "run", "local", "qa", "--json"]),
      ).rejects.toThrow("Assertion failed");
      expect(log).toHaveBeenCalledOnce();
      const result = JSON.parse(String(log.mock.calls[0][0]));
      expect(result).toMatchObject({ exitCode: 7, error: "Assertion failed", artifacts });
      expect(result.result).toEqual({ verdict: "blocked" });
      expect(result.timings.totalMs).toBe(40);
      expect(result.runId).toEqual(expect.any(String));
    } finally {
      log.mockRestore();
    }
  });

  it.each([
    ["--no-events", "run", "local", "qa", "--stream"],
    ["run", "local", "qa", "--stream", "--json"],
  ])("rejects incompatible stream options %j", async (...args) => {
    const { program, run } = testProgram({});
    await expect(exitOverrides(program).parseAsync(["node", "biodome", ...args])).rejects.toThrow(
      "--stream requires event capture",
    );
    expect(run).not.toHaveBeenCalled();
  });

  it("returns machine-readable interruption JSON even before a run record exists", async () => {
    const controller = new AbortController();
    let ready!: () => void;
    const started = new Promise<void>((resolve) => {
      ready = resolve;
    });
    const program = createProgram({
      rootDir: () => "/nonexistent-biodome-interruption-test",
      run: (effect) => Effect.runPromise(effect, { signal: controller.signal }),
      workflows: { runTask: () => Effect.sync(ready).pipe(Effect.andThen(Effect.never)) },
    });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    try {
      const running = program
        .parseAsync(["node", "biodome", "--no-events", "run", "local", "qa", "--json"])
        .catch(() => undefined);
      await started;
      controller.abort();
      await running;
      expect(log).toHaveBeenCalledOnce();
      expect(JSON.parse(String(log.mock.calls[0][0]))).toMatchObject({
        interrupted: true,
        error: "Action interrupted",
        artifacts: [],
      });
    } finally {
      log.mockRestore();
    }
  });

  it("routes interactive shells without turning them into actions", async () => {
    const shell = vi.fn(() => Effect.succeed(undefined));
    const { program } = testProgram({ shell });
    await program.parseAsync(["node", "biodome", "--no-events", "shell", "local"]);
    expect(shell).toHaveBeenCalledWith("/project", "local");
  });

  it("routes down through a stubbed workflow", async () => {
    const down = vi.fn(() => Effect.succeed({ message: "stopped" }));
    const { program, run } = testProgram({ down });
    await program.parseAsync(["node", "biodome", "--no-events", "down", "demo"]);
    expect(down).toHaveBeenCalledWith("/project", "demo");
    expect(run).toHaveBeenCalledOnce();
  });

  it("routes ps through a stubbed workflow", async () => {
    const ps = vi.fn(() => Effect.succeed({ status: { state: "running" as const } }));
    const { program } = testProgram({ ps });
    await program.parseAsync(["node", "biodome", "--no-events", "ps", "demo"]);
    expect(ps).toHaveBeenCalledWith("/project", "demo");
  });

  it("routes restart through a stubbed workflow", async () => {
    const restart = vi.fn(() =>
      Effect.succeed({ message: 'Restart completed on target "demo"', skipped: [] }),
    );
    const { program } = testProgram({ restart });
    await program.parseAsync(["node", "biodome", "--no-events", "restart", "demo", "web"]);
    expect(restart).toHaveBeenCalledWith("/project", "demo", "web");
  });

  it("routes app list through a stubbed workflow", async () => {
    const appList = vi.fn(() => Effect.succeed("No applications declared\n"));
    const { program } = testProgram({ appList });
    await program.parseAsync(["node", "biodome", "app", "list"]);
    expect(appList).toHaveBeenCalledWith("/project");
  });

  it("routes config validate through a stubbed workflow", async () => {
    const configValidate = vi.fn(() => Effect.succeed({ message: "Configuration is valid" }));
    const { program } = testProgram({ configValidate });
    await program.parseAsync(["node", "biodome", "--no-events", "config", "validate"]);
    expect(configValidate).toHaveBeenCalledWith("/project");
  });

  it("defaults build, up, down, shell, logs, ps, status, and restart to local when target is omitted", async () => {
    const build = vi.fn(() => Effect.succeed({ message: "built" }));
    const up = vi.fn(() => Effect.succeed({ message: "running", waiting: false }));
    const down = vi.fn(() => Effect.succeed({ message: "stopped" }));
    const shell = vi.fn(() => Effect.succeed(undefined));
    const logs = vi.fn(() => Effect.succeed(undefined));
    const running = { state: "running" as const };
    const ps = vi.fn(() => Effect.succeed({ status: running }));
    const status = vi.fn(() => Effect.succeed({ status: running, hasProcessStatus: false }));
    const restart = vi.fn(() =>
      Effect.succeed({ message: 'Restart completed on target "local"', skipped: [] }),
    );
    const { program } = testProgram({ build, up, down, shell, logs, ps, status, restart });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    try {
      for (const args of [
        ["--no-events", "build"],
        ["--no-events", "up", "--build"],
        ["--no-events", "down"],
        ["--no-events", "shell"],
        ["--no-events", "logs"],
        ["--no-events", "ps"],
        ["--no-events", "status"],
        ["--no-events", "restart"],
      ]) {
        await program.parseAsync(["node", "biodome", ...args]);
      }

      expect(build).toHaveBeenCalledWith("/project", "local");
      expect(up).toHaveBeenCalledWith("/project", "local", { build: true });
      expect(down).toHaveBeenCalledWith("/project", "local");
      expect(shell).toHaveBeenCalledWith("/project", "local");
      expect(logs).toHaveBeenCalledWith("/project", "local", undefined);
      expect(ps).toHaveBeenCalledWith("/project", "local");
      expect(status).toHaveBeenCalledWith("/project", "local");
      expect(restart).toHaveBeenCalledWith("/project", "local", undefined);
      expect(log.mock.calls.flat().join("\n")).toContain('Target "local" status: running');
    } finally {
      log.mockRestore();
    }
  });

  it("preserves explicit targets and treats a single logs or restart argument as the target", async () => {
    const logs = vi.fn(() => Effect.succeed(undefined));
    const restart = vi.fn(() =>
      Effect.succeed({ message: 'Restart completed on target "demo"', skipped: [] }),
    );
    const { program } = testProgram({ logs, restart });
    await program.parseAsync(["node", "biodome", "--no-events", "logs", "web"]);
    expect(logs).toHaveBeenLastCalledWith("/project", "web", undefined);
    await program.parseAsync(["node", "biodome", "--no-events", "logs", "demo", "web"]);
    expect(logs).toHaveBeenLastCalledWith("/project", "demo", "web");
    await program.parseAsync(["node", "biodome", "--no-events", "restart", "web"]);
    expect(restart).toHaveBeenLastCalledWith("/project", "web", undefined);
    await program.parseAsync(["node", "biodome", "--no-events", "restart", "demo", "web"]);
    expect(restart).toHaveBeenLastCalledWith("/project", "demo", "web");
  });

  it("exposes optional targets with local defaults in lifecycle help while keeping exec and run explicit", () => {
    const { program } = testProgram({});
    for (const name of ["build", "up", "down", "shell", "ps", "status", "logs", "restart"]) {
      const command = program.commands.find((item) => item.name() === name);
      expect(command?.description()).toMatch(/default target: local/);
      expect(command?.helpInformation()).toContain("[target]");
      if (name === "logs" || name === "restart") {
        expect(command?.helpInformation()).toContain("[target] [process]");
      }
    }
    for (const name of ["exec", "run"]) {
      const command = program.commands.find((item) => item.name() === name);
      expect(command?.usage()).toContain("<target>");
      expect(command?.usage()).not.toContain("[target]");
    }
  });

  it("keeps exec and run requiring an explicit target", async () => {
    const exec = vi.fn(() => Effect.succeed({ message: "completed" }));
    const execProgram = testProgram({ exec }).program;
    await expect(
      exitOverrides(execProgram).parseAsync(["node", "biodome", "exec"]),
    ).rejects.toThrow(/missing required argument/);
    expect(exec).not.toHaveBeenCalled();

    const runTask = vi.fn(() => Effect.fail(new RuntimeError({ message: "unexpected" })));
    const runProgram = testProgram({ runTask }).program;
    await expect(exitOverrides(runProgram).parseAsync(["node", "biodome", "run"])).rejects.toThrow(
      /missing required argument/,
    );
    expect(runTask).not.toHaveBeenCalled();
  });

  it("exposes doctor help with the optional target, --json, and --fix flags", () => {
    const { program } = testProgram({});
    const doctor = program.commands.find((command) => command.name() === "doctor");
    expect(doctor?.description()).toMatch(/default target: local/);
    expect(doctor?.helpInformation()).toContain("biodome doctor");
    expect(doctor?.helpInformation()).toContain("[target]");
    expect(doctor?.helpInformation()).toContain("--json");
    expect(doctor?.helpInformation()).toContain("--fix");
    expect(doctor?.helpInformation()).toMatch(/interactively offer safe repairs/i);
  });

  it("routes doctor to the local target by default and prints a text report", async () => {
    const doctor = vi.fn(() =>
      Effect.succeed({
        ok: true,
        target: "local",
        driver: "docker-compose",
        checks: [
          { name: "config", status: "pass" as const, message: "Project configuration is valid." },
        ],
        summary: { pass: 1, fail: 0, warn: 0, skip: 0 },
      }),
    );
    const { program } = testProgram({ doctor });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const previousExitCode = process.exitCode;
    try {
      await program.parseAsync(["node", "biodome", "--no-events", "doctor"]);
      expect(doctor).toHaveBeenCalledWith("/project", "local");
      expect(String(log.mock.calls[0]?.[0])).toContain('Biodome doctor: target "local"');
      expect(String(log.mock.calls[0]?.[0])).toContain("Result: ready");
      expect(process.exitCode).toBe(0);
    } finally {
      process.exitCode = previousExitCode;
      log.mockRestore();
    }
  });

  it("prints doctor JSON and exits 1 when a check fails", async () => {
    const report = {
      ok: false,
      target: "staging",
      driver: "aws-ecs",
      checks: [
        {
          name: "environment",
          status: "fail" as const,
          message: "Missing required environment variables: ECS_ROLE.",
        },
      ],
      summary: { pass: 0, fail: 1, warn: 0, skip: 0 },
    };
    const doctor = vi.fn(() => Effect.succeed(report));
    const { program } = testProgram({ doctor });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const previousExitCode = process.exitCode;
    try {
      await program.parseAsync(["node", "biodome", "--no-events", "doctor", "staging", "--json"]);
      expect(doctor).toHaveBeenCalledWith("/project", "staging");
      expect(JSON.parse(String(log.mock.calls[0]?.[0]))).toEqual(report);
      expect(process.exitCode).toBe(1);
    } finally {
      process.exitCode = previousExitCode;
      log.mockRestore();
    }
  });

  it("forwards --fix to the doctor workflow", async () => {
    const doctor = vi.fn(() =>
      Effect.succeed({
        ok: true,
        target: "local",
        checks: [],
        summary: { pass: 0, fail: 0, warn: 0, skip: 0 },
      }),
    );
    const { program } = testProgram({ doctor });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const previousExitCode = process.exitCode;
    try {
      await program.parseAsync(["node", "biodome", "--no-events", "doctor", "local", "--fix"]);
      expect(doctor).toHaveBeenCalledWith("/project", "local", { fix: true });
      expect(doctor).toHaveBeenCalledOnce();
      expect(process.exitCode).toBe(0);
    } finally {
      process.exitCode = previousExitCode;
      log.mockRestore();
    }
  });

  it("disables doctor repair prompts for --fix --json", async () => {
    const doctor = vi.fn(() =>
      Effect.succeed({
        ok: true,
        target: "local",
        checks: [],
        summary: { pass: 0, fail: 0, warn: 0, skip: 0 },
      }),
    );
    const { program } = testProgram({ doctor });
    const log = vi.spyOn(console, "log").mockImplementation(() => {});
    const previousExitCode = process.exitCode;
    try {
      await program.parseAsync([
        "node",
        "biodome",
        "--no-events",
        "doctor",
        "local",
        "--fix",
        "--json",
      ]);
      expect(doctor).toHaveBeenCalledWith("/project", "local", {
        fix: true,
        interactive: false,
      });
      expect(JSON.parse(String(log.mock.calls[0]?.[0]))).toMatchObject({ ok: true });
      expect(process.exitCode).toBe(0);
    } finally {
      process.exitCode = previousExitCode;
      log.mockRestore();
    }
  });
});
