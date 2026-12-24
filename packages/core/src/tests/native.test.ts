import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_NATIVE_CONFIG_PATH,
  NativeBiodomeError,
  createNativeBiodome,
  type NativeResolveResult,
} from "../native.js";

const mockFixture = join(import.meta.dirname, "fixtures/native/mock-cli.mjs");

const resolvePayload: NativeResolveResult = {
  project: "air-sentry",
  target: "local",
  runtime: "docker-compose",
  profile: "qa",
  env: { VITE_CONVEX_URL: "http://127.0.0.1:3210" },
  recipes: { node: { source: "local:./recipes/node" } },
  processes: {
    web: {
      command: ["npm", "run", "dev"],
      port: 5173,
      health: "http://127.0.0.1:5173",
    },
  },
  action: "smoke",
  command: ["npm", "run", "smoke"],
  outputs: ["reports/smoke.json"],
  requires: ["web"],
  timeout: "120s",
  cleanup: "always",
  input: { headed: true },
};

interface Invocation {
  readonly argv: string[];
  readonly cwd: string;
  readonly captured: Record<string, string>;
}

let roots: string[] = [];

afterEach(() => {
  for (const root of roots) rmSync(root, { recursive: true, force: true });
  roots = [];
  delete process.env.MOCK_HOST_MARKER;
  delete process.env.MOCK_OVERRIDE;
  delete process.env.MOCK_CALL_MARKER;
});

function fixture() {
  const root = mkdtempSync(join(tmpdir(), "biodome-native-"));
  roots.push(root);
  const binaryPath = join(root, "biodome");
  const projectRoot = join(root, "project");
  const logPath = join(root, "invocations.jsonl");
  writeFileSync(binaryPath, readFileSync(mockFixture));
  chmodSync(binaryPath, 0o755);
  mkdirSync(projectRoot, { recursive: true });
  const readInvocations = (): Invocation[] =>
    readFileSync(logPath, "utf8")
      .trim()
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line) as Invocation);
  return { root, binaryPath, projectRoot, logPath, readInvocations };
}

describe("native Blood CLI adapter", () => {
  it("runs lifecycle, run and exec commands with validated argv and preserved output", async () => {
    const env = fixture();
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_CLI_LOG: env.logPath,
        MOCK_STDOUT: "command output\n",
        MOCK_STDERR: "first warning\n\nsecond warning\n",
        MOCK_EXIT_CODE: "7",
      },
    });

    const build = await native.build();
    expect(build).toEqual({
      exitCode: 7,
      signal: null,
      stdout: "command output\n",
      stderr: "first warning\n\nsecond warning\n",
      diagnostics: ["first warning", "second warning"],
    });

    await native.prepare({ target: "local", profile: "qa", file: "custom.toml" });
    await native.up({ target: "local" });
    await native.status({ profile: "qa" });
    await native.down();
    await native.run("smoke", { target: "local", profile: "qa", file: "custom.toml" });
    await native.exec(["sh", "-c", "echo $HOME; echo injected"], {
      target: "local",
      profile: "qa",
      file: "custom.toml",
    });

    const invocations = env.readInvocations();
    expect(invocations.map((entry) => entry.argv)).toEqual([
      ["build", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["prepare", "local", "--profile", "qa", "--file", "custom.toml"],
      ["up", "local", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["status", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["down", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["run", "smoke", "--target", "local", "--file", "custom.toml", "--profile", "qa"],
      [
        "exec",
        "--target",
        "local",
        "--file",
        "custom.toml",
        "--profile",
        "qa",
        "--",
        "sh",
        "-c",
        "echo $HOME; echo injected",
      ],
    ]);
    expect(invocations.every((entry) => entry.cwd === env.projectRoot)).toBe(true);
  });

  it("resolves typed input and parses the JSON result", async () => {
    const env = fixture();
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_CLI_LOG: env.logPath,
        MOCK_RESOLVE_STDOUT: JSON.stringify(resolvePayload),
        MOCK_RESOLVE_STDERR: "resolve diagnostic\n",
      },
    });

    const result = await native.resolve({
      file: "examples/biodome.toml",
      target: "local",
      profile: "qa",
      action: "smoke",
    });
    expect(result).toEqual(resolvePayload);
    expect(native.configPath).toBe(DEFAULT_NATIVE_CONFIG_PATH);
    expect(env.readInvocations().map((entry) => entry.argv)).toEqual([
      [
        "resolve",
        "examples/biodome.toml",
        "--target",
        "local",
        "--profile",
        "qa",
        "--action",
        "smoke",
      ],
    ]);

    const metadata = await createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_RESOLVE_STDOUT: JSON.stringify({
          ...resolvePayload,
          intent: "verify the QA smoke flow",
          secrets: ["API_TOKEN", "DB_PASSWORD"],
          result: "reports/smoke.json",
        }),
      },
    }).resolve({ target: "local", action: "smoke" });
    expect(metadata.intent).toBe("verify the QA smoke flow");
    expect(metadata.secrets).toEqual(["API_TOKEN", "DB_PASSWORD"]);
    expect(metadata.result).toBe("reports/smoke.json");

    for (const secrets of [
      "API_TOKEN",
      ["API_TOKEN", 1],
      [""],
      ["BAD=NAME"],
      ["BAD\nNAME"],
      ["BAD\0NAME"],
    ]) {
      const malformed = createNativeBiodome({
        binaryPath: env.binaryPath,
        projectRoot: env.projectRoot,
        env: {
          MOCK_RESOLVE_STDOUT: JSON.stringify({ ...resolvePayload, secrets }),
        },
      });
      await expect(malformed.resolve()).rejects.toThrow(/malformed result.*secrets/);
    }

    const defaults = await createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_CLI_LOG: env.logPath,
        MOCK_RESOLVE_STDOUT: JSON.stringify(resolvePayload),
      },
    }).resolve();
    expect(defaults).toEqual(resolvePayload);
    expect(env.readInvocations()[1]?.argv).toEqual(["resolve", DEFAULT_NATIVE_CONFIG_PATH]);
  });

  it("preserves exit, stdout, stderr and diagnostics when resolve fails", async () => {
    const env = fixture();
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_RESOLVE_EXIT_CODE: "3",
        MOCK_RESOLVE_STDOUT: "partial output",
        MOCK_RESOLVE_STDERR: "broken config\n",
      },
    });

    const error = await native.resolve().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(NativeBiodomeError);
    const failure = error as NativeBiodomeError;
    expect(failure.exitCode).toBe(3);
    expect(failure.stdout).toBe("partial output");
    expect(failure.stderr).toBe("broken config\n");
    expect(failure.diagnostics).toEqual(["broken config"]);
  });

  it("rejects malformed resolve JSON", async () => {
    const env = fixture();
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: { MOCK_RESOLVE_STDOUT: "{not-json" },
    });
    await expect(native.resolve()).rejects.toBeInstanceOf(NativeBiodomeError);

    const malformed = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: { MOCK_RESOLVE_STDOUT: JSON.stringify({ project: "only-project" }) },
    });
    await expect(malformed.resolve()).rejects.toThrow(/malformed result/);
  });

  it("inherits the host environment and supports configured and per-call overrides", async () => {
    const env = fixture();
    process.env.MOCK_HOST_MARKER = "from-host";
    process.env.MOCK_OVERRIDE = "host-value";
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_CLI_LOG: env.logPath,
        MOCK_OVERRIDE: "configured-value",
      },
    });

    await native.status();
    await native.up({
      env: {
        MOCK_OVERRIDE: "call-value",
        MOCK_CALL_MARKER: "only-this-call",
      },
    });
    await native.down();

    const invocations = env.readInvocations();
    expect(invocations[0]?.captured).toEqual({
      MOCK_HOST_MARKER: "from-host",
      MOCK_OVERRIDE: "configured-value",
    });
    expect(invocations[1]?.captured).toEqual({
      MOCK_HOST_MARKER: "from-host",
      MOCK_OVERRIDE: "call-value",
      MOCK_CALL_MARKER: "only-this-call",
    });
    expect(invocations[2]?.captured).toEqual({
      MOCK_HOST_MARKER: "from-host",
      MOCK_OVERRIDE: "configured-value",
    });
  });

  it("passes shell metacharacters literally without interpolation", async () => {
    const env = fixture();
    const marker = join(env.root, "injected");
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: { MOCK_CLI_LOG: env.logPath },
    });

    await native.exec(["printf", "%s", `$(touch ${marker})`], {
      target: `local; touch ${marker}`,
    });

    expect(env.readInvocations()[0]?.argv).toEqual([
      "exec",
      "--target",
      `local; touch ${marker}`,
      "--file",
      DEFAULT_NATIVE_CONFIG_PATH,
      "--",
      "printf",
      "%s",
      `$(touch ${marker})`,
    ]);
    expect(() => readFileSync(marker)).toThrow();
  });

  it("builds expected Firecracker lifecycle and exec commands with profile selection", async () => {
    const env = fixture();
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: { MOCK_CLI_LOG: env.logPath, MOCK_STDOUT: "ok\n" },
    });

    await native.up({ target: "sandbox", profile: "qa" });
    await native.status({ target: "sandbox", profile: "qa" });
    await native.down({ target: "sandbox", profile: "qa" });
    await native.exec(["id", "-u"], { target: "sandbox", profile: "qa" });

    expect(env.readInvocations().map((entry) => entry.argv)).toEqual([
      ["up", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["status", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["down", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      [
        "exec",
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "qa",
        "--",
        "id",
        "-u",
      ],
    ]);
  });

  it("wraps cache list and prune commands with untouched JSON output and safe dry-run defaults", async () => {
    const env = fixture();
    const cacheJson = ' {"templates":[{"id":"future-field","bytes":123}],"unknown":true}\n';
    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
      env: {
        MOCK_CLI_LOG: env.logPath,
        MOCK_STDOUT: cacheJson,
        MOCK_STDERR: "cache diagnostic\n",
        MOCK_EXIT_CODE: "6",
      },
    });

    const listed = await native.listTemplates();
    expect(listed).toEqual({
      exitCode: 6,
      signal: null,
      stdout: cacheJson,
      stderr: "cache diagnostic\n",
      diagnostics: ["cache diagnostic"],
    });

    const dryRun = await native.pruneTemplates({ olderThanHours: 24 });
    expect(dryRun.stdout).toBe(cacheJson);
    expect(dryRun.exitCode).toBe(6);
    expect(dryRun.diagnostics).toEqual(["cache diagnostic"]);

    const applied = await native.pruneTemplates({ olderThanHours: 48, apply: true });
    expect(applied.stdout).toBe(cacheJson);
    const explicitDryRun = await native.pruneTemplates({ olderThanHours: 12, apply: false });
    expect(explicitDryRun.stdout).toBe(cacheJson);
    await native.pruneTemplates({ olderThanHours: 0 });
    await native.pruneTemplates({ olderThanHours: 1.5, apply: true });
    await native.pruneTemplates({ olderThanHours: 0.25 });
    await native.pruneTemplates({ olderThanHours: 1e-7 });
    await native.pruneTemplates({ olderThanHours: 1e21 });

    expect(env.readInvocations().map((entry) => entry.argv)).toEqual([
      ["cache", "ls", "--json"],
      ["cache", "prune", "--older-than", "24", "--json"],
      ["cache", "prune", "--older-than", "48", "--apply", "--json"],
      ["cache", "prune", "--older-than", "12", "--json"],
      ["cache", "prune", "--older-than", "0", "--json"],
      ["cache", "prune", "--older-than", "1.5", "--apply", "--json"],
      ["cache", "prune", "--older-than", "0.25", "--json"],
      ["cache", "prune", "--older-than", "0.0000001", "--json"],
      ["cache", "prune", "--older-than", `1${"0".repeat(21)}`, "--json"],
    ]);

    await expect(native.pruneTemplates({ olderThanHours: -1 })).rejects.toThrow(
      /non-negative finite number/,
    );
    await expect(native.pruneTemplates({ olderThanHours: -0.5 })).rejects.toThrow(
      /non-negative finite number/,
    );
    await expect(native.pruneTemplates({ olderThanHours: Number.NaN })).rejects.toThrow(
      /non-negative finite number/,
    );
    await expect(
      native.pruneTemplates({ olderThanHours: Number.POSITIVE_INFINITY }),
    ).rejects.toThrow(/non-negative finite number/);
    await expect(
      native.pruneTemplates({ olderThanHours: Number.NEGATIVE_INFINITY }),
    ).rejects.toThrow(/non-negative finite number/);
    await expect(
      native.pruneTemplates({ olderThanHours: "24" as unknown as number }),
    ).rejects.toThrow(/non-negative finite number/);
    await expect(
      native.pruneTemplates({ olderThanHours: 24, apply: "yes" as unknown as boolean }),
    ).rejects.toThrow(/boolean/);
    await expect(
      native.pruneTemplates(null as unknown as { olderThanHours: number }),
    ).rejects.toThrow(/must be an object/);
    expect(env.readInvocations().length).toBe(9);
  });

  it("validates trusted paths and rejects option injection", async () => {
    const env = fixture();
    expect(() =>
      createNativeBiodome({ binaryPath: "bin/biodome", projectRoot: env.projectRoot }),
    ).toThrow(/absolute path/);
    expect(() =>
      createNativeBiodome({ binaryPath: env.binaryPath, projectRoot: "./project" }),
    ).toThrow(/absolute path/);
    expect(() =>
      createNativeBiodome({ binaryPath: `${env.binaryPath}\0x`, projectRoot: env.projectRoot }),
    ).toThrow(/control characters/);

    const native = createNativeBiodome({
      binaryPath: env.binaryPath,
      projectRoot: env.projectRoot,
    });
    await expect(native.resolve({ target: "--profile" })).rejects.toThrow(/must not start with/);
    await expect(native.resolve({ profile: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.resolve({ action: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.resolve({ file: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.build({ target: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.build({ profile: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.build({ file: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.run("", {})).rejects.toThrow(/non-empty string/);
    await expect(native.run("-x")).rejects.toThrow(/must not start with/);
    await expect(native.run("bad\naction")).rejects.toThrow(/control characters/);
    await expect(native.exec([])).rejects.toThrow(/non-empty array/);
    await expect(native.exec([""])).rejects.toThrow(/non-empty string/);
    await expect(native.exec(["echo", 3 as unknown as string])).rejects.toThrow(/only strings/);
    await expect(native.exec(["echo", "bad\0arg"])).rejects.toThrow(/NUL/);
  });
});
