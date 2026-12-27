import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { Effect } from "effect";
import { afterEach, describe, expect, it, vi } from "vitest";
import { capabilitiesOf } from "../../../core/capabilities.js";
import { RuntimeError } from "../../../core/errors.js";
import type {
  AvailableDriver,
  RuntimeDriver,
  TargetValidatingDriver,
} from "../../../runtime/driver.js";
import {
  doctorWorkflow,
  formatDoctorReport,
  type DoctorDependencies,
  type DoctorReport,
  type ProbeResult,
} from "../../../../../cli/src/cli/workflows/doctor.js";

const roots: string[] = [];

afterEach(() => {
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

function tempRoot(): string {
  const root = mkdtempSync(join(tmpdir(), "biodome-doctor-"));
  roots.push(root);
  return root;
}

function writeBiodomeFiles(root: string, files: Record<string, string>): void {
  mkdirSync(join(root, ".biodome", "targets"), { recursive: true });
  writeFileSync(
    join(root, ".biodome", "config.json"),
    JSON.stringify({ project: { name: "doctor-test" } }),
  );
  writeFileSync(
    join(root, ".biodome", "targets", "local.mjs"),
    'export default function local(ctx) {\n  ctx.useRuntime("docker-compose");\n}\n',
  );
  for (const [relativePath, content] of Object.entries(files)) {
    const path = join(root, ".biodome", relativePath);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, content);
  }
}

function probe(overrides: Partial<ProbeResult> = {}): ProbeResult {
  return {
    exitCode: 0,
    stdout: "",
    stderr: "",
    notFound: false,
    timedOut: false,
    ...overrides,
  };
}

function makeDriver(
  id: string,
  overrides: Partial<RuntimeDriver & AvailableDriver & TargetValidatingDriver> = {},
) {
  const ensureAvailable = vi.fn(() => Effect.void);
  const driver = {
    id,
    capabilities: capabilitiesOf(
      "lifecycle.build",
      "lifecycle.start",
      "lifecycle.stop",
      "exec.inplace",
      "status.read",
    ),
    ensureAvailable,
    ...overrides,
  };
  return { driver, ensureAvailable };
}

function dependencies(
  driver: RuntimeDriver & AvailableDriver,
  overrides: Partial<DoctorDependencies> = {},
): DoctorDependencies {
  return {
    getDriver: vi.fn(() => Effect.succeed(driver)),
    runCommand: vi.fn(async () => probe({ stdout: "Docker version 27.0.0" })),
    checkPort: vi.fn(async () => "available" as const),
    env: {},
    ...overrides,
  };
}

async function runDoctor(rootDir: string, target: string, deps: DoctorDependencies) {
  return Effect.runPromise(doctorWorkflow(rootDir, target, deps));
}

function check(report: DoctorReport, name: string) {
  const found = report.checks.find((entry) => entry.name === name);
  if (!found) throw new Error(`Missing check ${name}`);
  return found;
}

describe("doctorWorkflow", () => {
  it("reports a healthy local target without writing build artifacts", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});
    const { driver, ensureAvailable } = makeDriver("docker-compose");
    const deps = dependencies(driver);
    const report = await runDoctor(root, "local", deps);

    expect(report.ok).toBe(true);
    expect(report.target).toBe("local");
    expect(report.driver).toBe("docker-compose");
    expect(report.summary).toEqual({ pass: 6, fail: 0, warn: 0, skip: 0 });
    expect(check(report, "config").status).toBe("pass");
    expect(check(report, "target").status).toBe("pass");
    expect(check(report, "provider").status).toBe("pass");
    expect(check(report, "environment").status).toBe("pass");
    expect(check(report, "runtime").message).toMatch(/Docker CLI, daemon, and Compose plugin/);
    expect(check(report, "ports").message).toMatch(/No host ports/);
    expect(ensureAvailable).toHaveBeenCalledOnce();
    expect(deps.runCommand).toHaveBeenCalledWith("docker", ["compose", "version"]);
    expect(existsSync(join(root, ".biodome-build"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
    expect(formatDoctorReport(report)).toContain("Result: ready");
  });

  it("defaults to the local target", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});
    const { driver } = makeDriver("docker-compose");
    const report = await Effect.runPromise(doctorWorkflow(root, undefined, dependencies(driver)));
    expect(report.target).toBe("local");
  });

  it("explains missing configuration with an actionable hint", async () => {
    const root = tempRoot();
    const { driver } = makeDriver("docker-compose");
    const report = await runDoctor(root, "local", dependencies(driver));

    expect(report.ok).toBe(false);
    expect(report.driver).toBeUndefined();
    const config = check(report, "config");
    expect(config.status).toBe("fail");
    expect(config.message).toMatch(/Missing biodome config file/);
    expect(config.hint).toMatch(/biodome init/);
    expect(check(report, "target").status).toBe("skip");
    expect(formatDoctorReport(report)).toContain("[FAIL] config:");
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
    expect(existsSync(join(root, ".biodome-build"))).toBe(false);
  });

  it("lists available targets when the requested target is missing", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});
    const { driver } = makeDriver("docker-compose");
    const report = await runDoctor(root, "staging", dependencies(driver));

    expect(report.ok).toBe(false);
    const target = check(report, "target");
    expect(target.status).toBe("fail");
    expect(target.message).toMatch(/Target "staging" not found/);
    expect(target.hint).toMatch(/Available targets: local/);
    expect(check(report, "provider").status).toBe("skip");
  });

  it("reports missing required environment names without exposing values", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
        ctx.addEnv("BIODOME_DOCTOR_TEST_OPTIONAL", {
          from: { env: "BIODOME_DOCTOR_TEST_OPTIONAL" },
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const missing = await runDoctor(root, "local", dependencies(driver, { env: {} }));

    expect(missing.ok).toBe(false);
    const environment = check(missing, "environment");
    expect(environment.status).toBe("fail");
    expect(environment.message).toContain("BIODOME_DOCTOR_TEST_REQUIRED");
    expect(environment.message).toContain("BIODOME_DOCTOR_TEST_OPTIONAL");
    expect(environment.hint).toMatch(/biodome config env local/);

    const provided = await runDoctor(
      root,
      "local",
      dependencies(driver, {
        env: {
          BIODOME_DOCTOR_TEST_REQUIRED: "SECRET_REQUIRED_VALUE",
          BIODOME_DOCTOR_TEST_OPTIONAL: "SECRET_OPTIONAL_VALUE",
        },
      }),
    );
    expect(provided.ok).toBe(true);
    expect(check(provided, "environment").status).toBe("pass");
    const serialized = JSON.stringify(provided);
    expect(serialized).not.toContain("SECRET_REQUIRED_VALUE");
    expect(serialized).not.toContain("SECRET_OPTIONAL_VALUE");
  });

  it("reads environment values from .biodome/.env and warns about missing optional names", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
        ctx.addEnv("BIODOME_DOCTOR_TEST_OPTIONAL", {
          from: { env: "BIODOME_DOCTOR_TEST_OPTIONAL" },
        });
      }\n`,
      ".env": "BIODOME_DOCTOR_TEST_REQUIRED=FROM_ENV_FILE_SECRET\n",
    });
    const { driver } = makeDriver("docker-compose");
    const report = await runDoctor(root, "local", dependencies(driver, { env: {} }));

    expect(report.ok).toBe(true);
    expect(check(report, "environment").status).toBe("warn");
    expect(check(report, "environment").message).toContain("BIODOME_DOCTOR_TEST_OPTIONAL");
    expect(JSON.stringify(report)).not.toContain("FROM_ENV_FILE_SECRET");
  });

  it("checks target option environment references", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "targets/cloud.mjs": `export default function cloud(ctx) {
        ctx.useRuntime("aws-ecs", {
          region: "us-east-1",
          cluster: "cluster",
          repository: "repo",
          executionRoleArn: { env: "BIODOME_DOCTOR_ECS_ROLE" },
          subnets: ["subnet-1"],
          securityGroups: ["sg-1"],
          workspace: { strategy: "upload" },
        });
      }\n`,
    });
    const { driver } = makeDriver("aws-ecs");
    const checkPort = vi.fn(async () => "available" as const);
    const report = await runDoctor(root, "cloud", dependencies(driver, { env: {}, checkPort }));

    expect(report.ok).toBe(false);
    expect(report.driver).toBe("aws-ecs");
    expect(check(report, "environment").message).toContain("BIODOME_DOCTOR_ECS_ROLE");
    expect(check(report, "runtime").status).toBe("pass");
    expect(check(report, "ports").status).toBe("skip");
    expect(check(report, "ports").message).toMatch(/apply only to the docker-compose/);
    expect(checkPort).not.toHaveBeenCalled();
  });

  it("uses provider target validation before runtime checks", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});
    const validateTarget = vi.fn(() =>
      Effect.fail(new RuntimeError({ message: "invalid aws-ecs target options" })),
    );
    const { driver, ensureAvailable } = makeDriver("aws-ecs", { validateTarget });
    const report = await runDoctor(root, "local", dependencies(driver, { env: {} }));

    expect(report.ok).toBe(false);
    expect(validateTarget).toHaveBeenCalledOnce();
    expect(check(report, "provider").status).toBe("fail");
    expect(check(report, "provider").message).toMatch(/invalid aws-ecs target options/);
    expect(check(report, "runtime").status).toBe("skip");
    expect(check(report, "ports").status).toBe("skip");
    expect(ensureAvailable).not.toHaveBeenCalled();
  });

  it("distinguishes a missing Docker CLI from an unreachable Docker daemon", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});

    const unavailable = makeDriver("docker-compose", {
      ensureAvailable: vi.fn(() =>
        Effect.fail(
          new RuntimeError({
            message: "Docker is not available or the daemon is not running.",
          }),
        ),
      ),
    });
    const missingCli = await runDoctor(
      root,
      "local",
      dependencies(unavailable.driver, {
        env: {},
        runCommand: vi.fn(async (command: string, args: readonly string[]) =>
          command === "docker" && args[0] === "--version"
            ? probe({ notFound: true })
            : probe({ stdout: "Docker version 27.0.0" }),
        ),
      }),
    );
    expect(missingCli.ok).toBe(false);
    expect(check(missingCli, "runtime").status).toBe("fail");
    expect(check(missingCli, "runtime").message).toMatch(/Docker CLI was not found on PATH/);
    expect(check(missingCli, "runtime").hint).toMatch(/PATH/);

    const daemonDown = await runDoctor(
      root,
      "local",
      dependencies(unavailable.driver, {
        env: {},
        runCommand: vi.fn(async (command: string, args: readonly string[]) => {
          if (command === "docker" && args[0] === "--version") {
            return probe({ stdout: "Docker version 27.0.0" });
          }
          if (command === "docker" && args[0] === "info") {
            return probe({
              exitCode: 1,
              stderr:
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
            });
          }
          return probe();
        }),
      }),
    );
    expect(daemonDown.ok).toBe(false);
    const runtime = check(daemonDown, "runtime");
    expect(runtime.status).toBe("fail");
    expect(runtime.message).toMatch(/Docker daemon is not reachable/);
    expect(runtime.message).toMatch(/Cannot connect to the Docker daemon/);
    expect(runtime.hint).toMatch(/docker info/);
    expect(runtime.hint).toMatch(/docker context show/);
  });

  it("fails when the Docker Compose plugin is missing", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {});
    const { driver } = makeDriver("docker-compose");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, {
        env: {},
        runCommand: vi.fn(async (_command: string, args: readonly string[]) =>
          args[0] === "compose" ? probe({ notFound: true }) : probe(),
        ),
      }),
    );

    expect(report.ok).toBe(false);
    expect(check(report, "runtime").status).toBe("fail");
    expect(check(report, "runtime").message).toMatch(/Docker Compose is not available/);
    expect(check(report, "runtime").hint).toMatch(/docker compose version/);
  });

  it("detects occupied host ports for published daemon ports", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/app.mjs": `export default function app(ctx) {
        ctx.addProcess({
          name: "web",
          command: ["node", "server.js"],
          ports: { web: 18765 },
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const checkPort = vi.fn(async (port: number, host: string) =>
      port === 18765 && host === "127.0.0.1" ? ("in-use" as const) : ("available" as const),
    );
    const report = await runDoctor(root, "local", dependencies(driver, { env: {}, checkPort }));

    expect(report.ok).toBe(false);
    const ports = check(report, "ports");
    expect(ports.status).toBe("fail");
    expect(ports.message).toContain("127.0.0.1:18765");
    expect(ports.message).toContain('process "web"');
    expect(ports.hint).toMatch(/biodome status local/);
    expect(ports.hint).toMatch(/biodome down local/);
    expect(checkPort).toHaveBeenCalledWith(18765, "127.0.0.1");
  });

  it("warns when host port availability cannot be verified", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/app.mjs": `export default function app(ctx) {
        ctx.addProcess({
          name: "web",
          command: ["node", "server.js"],
          port: 18766,
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, {
        env: {},
        checkPort: vi.fn(async () => "unverified" as const),
      }),
    );

    expect(report.ok).toBe(true);
    expect(check(report, "ports").status).toBe("warn");
    expect(check(report, "ports").message).toMatch(/Could not verify host ports/);
  });

  it("offers init only for a missing .biodome directory and rechecks after applying", async () => {
    const root = tempRoot();
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async (question: string) => {
      expect(question).toContain(".biodome/");
      expect(question).toContain(".gitignore");
      return true;
    });
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm }),
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(report.ok).toBe(true);
    expect(report.repairs).toEqual([
      {
        kind: "init",
        status: "applied",
        message: expect.stringContaining("Initialized .biodome config"),
      },
    ]);
    expect(existsSync(join(root, ".biodome", "config.json"))).toBe(true);
    expect(existsSync(join(root, ".biodome", "targets", "local.mjs"))).toBe(true);
    expect(readFileSync(join(root, ".gitignore"), "utf8")).toBe(".env\n.biodome-build/\n");
    expect(formatDoctorReport(report)).toContain("[APPLIED] init:");
  });

  it("writes nothing when init repair is declined", async () => {
    const root = tempRoot();
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => false);
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm }),
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(report.ok).toBe(false);
    expect(check(report, "config").status).toBe("fail");
    expect(report.repairs).toEqual([
      {
        kind: "init",
        status: "declined",
        message: "Initialization declined; no files were written.",
      },
    ]);
    expect(existsSync(join(root, ".biodome"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
    expect(existsSync(join(root, ".biodome-build"))).toBe(false);
  });

  it("does not overwrite a partial .biodome directory or prompt for init", async () => {
    const root = tempRoot();
    mkdirSync(join(root, ".biodome"), { recursive: true });
    writeFileSync(join(root, ".biodome", "keep.txt"), "user file\n");
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm }),
    );

    expect(confirm).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(report.repairs).toBeUndefined();
    expect(check(report, "config").hint).toMatch(/will not overwrite/);
    expect(readFileSync(join(root, ".biodome", "keep.txt"), "utf8")).toBe("user file\n");
    expect(existsSync(join(root, ".biodome", "config.json"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("offers environment repair for missing required values and preserves existing secrets", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
        ctx.addEnv("BIODOME_DOCTOR_TEST_OPTIONAL", {
          from: { env: "BIODOME_DOCTOR_TEST_OPTIONAL" },
        });
      }\n`,
      ".env": "EXISTING_SECRET=KEEP_EXISTING_VALUE\n",
    });
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async (question: string) => {
      expect(question).toContain(".biodome/.env");
      expect(question).toContain(".gitignore");
      expect(question).toContain("BIODOME_DOCTOR_TEST_REQUIRED");
      expect(question).not.toContain("BIODOME_DOCTOR_TEST_OPTIONAL");
      expect(question).not.toContain("KEEP_EXISTING_VALUE");
      return true;
    });
    const prompt = vi.fn(async (question: string) => {
      if (question.startsWith("BIODOME_DOCTOR_TEST_REQUIRED")) return "NEW_REQUIRED_SECRET";
      throw new Error(`Unexpected prompt: ${question}`);
    });
    const output = { write: () => {} } as unknown as NodeJS.WriteStream;
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, {
        fix: true,
        interactive: true,
        confirm,
        prompt,
        output,
        env: {},
      }),
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(prompt).toHaveBeenCalledOnce();
    expect(report.ok).toBe(true);
    expect(check(report, "environment").status).toBe("warn");
    expect(report.repairs).toEqual([
      {
        kind: "environment",
        status: "applied",
        message: expect.stringContaining(".biodome/.env"),
      },
    ]);
    const envContents = readFileSync(join(root, ".biodome", ".env"), "utf8");
    expect(envContents).toContain("BIODOME_DOCTOR_TEST_REQUIRED=NEW_REQUIRED_SECRET");
    expect(envContents).toContain("EXISTING_SECRET=KEEP_EXISTING_VALUE");
    expect(envContents).not.toContain("BIODOME_DOCTOR_TEST_OPTIONAL");
    expect(readFileSync(join(root, ".gitignore"), "utf8")).toBe(".env\n");
    const serialized = JSON.stringify(report);
    expect(serialized).not.toContain("NEW_REQUIRED_SECRET");
    expect(serialized).not.toContain("KEEP_EXISTING_VALUE");
    expect(formatDoctorReport(report)).toContain("[APPLIED] environment:");
  });

  it("writes nothing when environment repair is declined", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
      ".env": "KEEP=1\n",
    });
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => false);
    const prompt = vi.fn(async () => "SHOULD_NOT_BE_READ");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm, prompt, env: {} }),
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(prompt).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(check(report, "environment").status).toBe("fail");
    expect(report.repairs?.[0]?.status).toBe("declined");
    expect(readFileSync(join(root, ".biodome", ".env"), "utf8")).toBe("KEEP=1\n");
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("does not write empty values or touch .gitignore when env entries are left blank", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const prompt = vi.fn(async () => "");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm, prompt, env: {} }),
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(prompt).toHaveBeenCalledOnce();
    expect(report.ok).toBe(false);
    expect(report.repairs).toEqual([
      {
        kind: "environment",
        status: "skipped",
        message: "No values entered; .biodome/.env and .gitignore were not changed.",
      },
    ]);
    expect(existsSync(join(root, ".biodome", ".env"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("refuses to write .biodome/.env through a symbolic link", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
    });
    const secretPath = join(root, "secret.txt");
    writeFileSync(secretPath, "KEEP_SECRET=unchanged\n");
    symlinkSync("../secret.txt", join(root, ".biodome", ".env"));
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const prompt = vi.fn(async () => "NEW_SECRET");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm, prompt, env: {} }),
    );

    expect(confirm).not.toHaveBeenCalled();
    expect(prompt).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(report.repairs?.[0]).toMatchObject({
      kind: "environment",
      status: "skipped",
      message: expect.stringMatching(/symbolic link/),
    });
    expect(readFileSync(secretPath, "utf8")).toBe("KEEP_SECRET=unchanged\n");
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("refuses to update a .gitignore symbolic link before saving values", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
    });
    const targetPath = join(root, "shared-ignore.txt");
    writeFileSync(targetPath, "node_modules\n");
    symlinkSync("shared-ignore.txt", join(root, ".gitignore"));
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const prompt = vi.fn(async () => "NEW_SECRET");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, confirm, prompt, env: {} }),
    );

    expect(confirm).not.toHaveBeenCalled();
    expect(prompt).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(report.repairs?.[0]).toMatchObject({
      kind: "environment",
      status: "skipped",
      message: expect.stringMatching(/\.gitignore is a symbolic link/),
    });
    expect(readFileSync(targetPath, "utf8")).toBe("node_modules\n");
    expect(existsSync(join(root, ".biodome", ".env"))).toBe(false);
  });

  it("is diagnostic only for --fix when not interactive", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const prompt = vi.fn(async () => "NEW_SECRET");
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, {
        fix: true,
        interactive: false,
        confirm,
        prompt,
        env: {},
      }),
    );

    expect(confirm).not.toHaveBeenCalled();
    expect(prompt).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(report.repairs).toBeUndefined();
    expect(existsSync(join(root, ".biodome", ".env"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("is diagnostic only for --fix on a missing .biodome when not interactive", async () => {
    const root = tempRoot();
    const { driver } = makeDriver("docker-compose");
    const confirm = vi.fn(async () => true);
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: false, confirm }),
    );

    expect(confirm).not.toHaveBeenCalled();
    expect(report.ok).toBe(false);
    expect(report.repairs).toBeUndefined();
    expect(existsSync(join(root, ".biodome"))).toBe(false);
    expect(existsSync(join(root, ".gitignore"))).toBe(false);
  });

  it("uses prompt-based confirmation when no confirm callback is injected", async () => {
    const root = tempRoot();
    writeBiodomeFiles(root, {
      "features/env.mjs": `export default function env(ctx) {
        ctx.addEnv("BIODOME_DOCTOR_TEST_REQUIRED", {
          from: { env: "BIODOME_DOCTOR_TEST_REQUIRED" },
          required: true,
        });
      }\n`,
    });
    const { driver } = makeDriver("docker-compose");
    const questions: string[] = [];
    const prompt = vi.fn(async (question: string) => {
      questions.push(question);
      if (question.includes("[y/N]")) return "yes";
      return "PROMPT_CONFIRMED_SECRET";
    });
    const output = { write: () => {} } as unknown as NodeJS.WriteStream;
    const report = await runDoctor(
      root,
      "local",
      dependencies(driver, { fix: true, interactive: true, prompt, output, env: {} }),
    );

    expect(questions[0]).toContain("[y/N]");
    expect(questions[1]).toContain("BIODOME_DOCTOR_TEST_REQUIRED");
    expect(report.ok).toBe(true);
    expect(readFileSync(join(root, ".biodome", ".env"), "utf8")).toContain(
      "BIODOME_DOCTOR_TEST_REQUIRED=PROMPT_CONFIRMED_SECRET",
    );
  });
});
