import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { prepareEnvironment } from "../index.js";

const fakeMicrovm = `#!/usr/bin/env node
const fs = require("node:fs");
const path = require("node:path");
const args = process.argv.slice(2);
const log = process.env.FAKE_MICROVM_LOG;
if (log) fs.appendFileSync(log, JSON.stringify(args) + "\\n");
const envLog = process.env.FAKE_MICROVM_ENV_LOG;
if (envLog) {
  const captured = {};
  for (const key of ["BIODOME_MICROVM_ENV_TOKEN", "BIODOME_MICROVM_ENV_LITERAL"]) {
    captured[key] = process.env[key];
  }
  fs.appendFileSync(envLog, JSON.stringify({ args, env: captured }) + "\\n");
}
const home = process.env.MICROVM_HOME || path.join(process.env.FAKE_ROOT || "/tmp", "microvm");
const state = path.join(home, "fake-state");
fs.mkdirSync(state, { recursive: true });
const cmd = args[0];
const flag = (name) => {
  const index = args.indexOf(name);
  return index >= 0 ? args[index + 1] : undefined;
};
const marker = (name) => path.join(state, name);
const exists = (name) => fs.existsSync(marker(name));
const fail = (message) => {
  process.stderr.write(message + "\\n");
  process.exit(1);
};
if (cmd === "version") process.exit(0);
if (cmd === "agent-hash") {
  process.stdout.write("1234567890abcdef\\n");
  process.exit(0);
}
if (cmd === "ls") {
  const entries = fs.existsSync(state) ? fs.readdirSync(state).filter((name) => !name.startsWith(".")) : [];
  process.stdout.write(JSON.stringify(entries.map((name) => ({ name, status: "running" }))) + "\\n");
  process.exit(0);
}
if (cmd === "image") {
  if (args[1] === "import" && process.env.FAKE_FAIL_IMAGE_IMPORT) fail("image import failed");
  process.exit(0);
}
if (cmd === "create") {
  const name = args[1];
  if (exists(name)) fail("sandbox already exists");
  if (process.env.FAKE_FAIL_CREATE) fail("create failed");
  fs.writeFileSync(marker(name), JSON.stringify({ image: flag("--image") }));
  process.stdout.write(JSON.stringify({ name, ready_ms: 1, pid: 1 }) + "\\n");
  process.exit(0);
}
if (cmd === "push") {
  const name = args[1];
  if (!exists(name)) fail("no sandbox " + name);
  if (process.env.FAKE_FAIL_PUSH) fail("push failed");
  process.exit(0);
}
if (cmd === "snapshot") {
  const name = args[1];
  const out = flag("--out");
  if (!exists(name)) fail("no sandbox " + name);
  if (process.env.FAKE_FAIL_SNAPSHOT) {
    if (out) {
      fs.mkdirSync(out, { recursive: true });
      fs.writeFileSync(path.join(out, "snapshot.mem"), "partial");
    }
    fail("snapshot failed");
  }
  if (!out) fail("missing --out");
  fs.mkdirSync(out, { recursive: true });
  fs.writeFileSync(path.join(out, "snapshot.vmstate"), "vmstate");
  fs.writeFileSync(path.join(out, "snapshot.mem"), "memory");
  process.stdout.write(JSON.stringify({ name, snapshot: out, snapshot_ms: 1 }) + "\\n");
  process.exit(0);
}
if (cmd === "fork") {
  const name = args[1];
  const snap = flag("--snapshot");
  if (exists(name)) fail("sandbox already exists");
  if (!snap || !fs.existsSync(path.join(snap, "snapshot.mem"))) fail("missing snapshot");
  if (process.env.FAKE_FAIL_FORK_PARTIAL) {
    fs.writeFileSync(marker(name), JSON.stringify({ partial: true }));
    fail("fork failed after partial state");
  }
  if (process.env.FAKE_FAIL_FORK) fail("fork failed");
  fs.writeFileSync(marker(name), JSON.stringify({ snapshot: snap }));
  process.stdout.write(JSON.stringify({ name, ready_ms: 1, pid: 1 }) + "\\n");
  process.exit(0);
}
if (cmd === "exec") {
  const name = args[1];
  if (!exists(name)) fail("no sandbox " + name);
  const dash = args.indexOf("--");
  const command = dash >= 0 ? args.slice(dash + 1) : [];
  const joined = command.join(" ");
  if (joined.includes("/etc/sbx/entrypoint.sh")) {
    if (process.env.FAKE_FAIL_ENTRYPOINT) fail("entrypoint failed");
    process.exit(0);
  }
  if (joined.includes("/healthchecks/all.sh")) {
    if (process.env.FAKE_FAIL_HEALTHCHECK) process.exit(1);
    process.exit(0);
  }
  if (process.env.FAKE_FAIL_EXEC) fail("exec failed");
  process.stdout.write("exec:" + joined + "\\n");
  process.exit(0);
}
if (cmd === "ports") {
  process.stdout.write("[]\\n");
  process.exit(0);
}
if (cmd === "rm") {
  const name = args[1];
  if (process.env.FAKE_FAIL_RM) fail("rm failed");
  if (process.env.FAKE_FAIL_RM_FOR && name && process.env.FAKE_FAIL_RM_FOR === name) {
    fail("rm failed for " + name);
  }
  fs.rmSync(marker(name), { force: true });
  process.exit(0);
}
process.exit(0);
`;

const fakeDocker = `#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
if (process.env.FAKE_DOCKER_LOG) fs.appendFileSync(process.env.FAKE_DOCKER_LOG, JSON.stringify(args) + "\\n");
if (args[0] === "compose") process.exit(0);
if (args[0] === "image" && args[1] === "inspect") {
  process.stdout.write("sha256:${"a".repeat(64)}\\n");
  process.exit(0);
}
process.exit(0);
`;

const ENV_KEYS = [
  "BIODOME_MICROVM_BIN",
  "MICROVM_HOME",
  "PATH",
  "FAKE_MICROVM_LOG",
  "FAKE_MICROVM_ENV_LOG",
  "FAKE_DOCKER_LOG",
  "FAKE_HOST_TOKEN",
  "FAKE_FAIL_CREATE",
  "FAKE_FAIL_PUSH",
  "FAKE_FAIL_SNAPSHOT",
  "FAKE_FAIL_FORK",
  "FAKE_FAIL_FORK_PARTIAL",
  "FAKE_FAIL_ENTRYPOINT",
  "FAKE_FAIL_HEALTHCHECK",
  "FAKE_FAIL_EXEC",
  "FAKE_FAIL_RM",
  "FAKE_FAIL_RM_FOR",
  "FAKE_FAIL_IMAGE_IMPORT",
] as const;

type FakeRuntime = {
  readonly microvmLog: string;
  readonly microvmEnvLog: string;
  readonly dockerLog: string;
  readonly runtimeHome: string;
};

function writeFile(root: string, path: string, content: string) {
  const target = join(root, path);
  mkdirSync(dirname(target), { recursive: true });
  writeFileSync(target, content);
}

function readCalls(path: string): string[][] {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as string[]);
}

function readEnvCalls(path: string): Array<{ args: string[]; env: Record<string, string> }> {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as { args: string[]; env: Record<string, string> });
}

function fakeStateNames(runtime: FakeRuntime): string[] {
  const state = join(runtime.runtimeHome, "fake-state");
  return existsSync(state) ? readdirSync(state) : [];
}

describe("prepared Firecracker environments", () => {
  const roots: string[] = [];
  const savedEnv = new Map<string, string | undefined>();

  const setEnv = (key: string, value: string | undefined) => {
    if (!savedEnv.has(key)) savedEnv.set(key, process.env[key]);
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  };

  const tempDir = (prefix: string) => {
    const dir = mkdtempSync(join(tmpdir(), prefix));
    roots.push(dir);
    return dir;
  };

  const installFakeRuntime = (): FakeRuntime => {
    const bin = tempDir("biodome-prepared-bin-");
    const microvm = join(bin, "microvm");
    const docker = join(bin, "docker");
    writeFileSync(microvm, fakeMicrovm);
    writeFileSync(docker, fakeDocker);
    chmodSync(microvm, 0o755);
    chmodSync(docker, 0o755);
    const runtimeHome = tempDir("biodome-prepared-home-");
    const logDir = tempDir("biodome-prepared-logs-");
    const microvmLog = join(logDir, "microvm.log");
    const microvmEnvLog = join(logDir, "microvm-env.log");
    const dockerLog = join(logDir, "docker.log");
    setEnv("PATH", `${bin}:${process.env.PATH ?? ""}`);
    setEnv("BIODOME_MICROVM_BIN", microvm);
    setEnv("MICROVM_HOME", runtimeHome);
    setEnv("FAKE_MICROVM_LOG", microvmLog);
    setEnv("FAKE_MICROVM_ENV_LOG", microvmEnvLog);
    setEnv("FAKE_DOCKER_LOG", dockerLog);
    for (const key of ENV_KEYS) {
      if (key.startsWith("FAKE_FAIL_") || key === "FAKE_HOST_TOKEN") setEnv(key, undefined);
    }
    return { microvmLog, microvmEnvLog, dockerLog, runtimeHome };
  };

  const createProject = (
    options: {
      driver?: string;
      targetOptions?: Record<string, unknown>;
      withEnv?: boolean;
    } = {},
  ) => {
    const root = tempDir("biodome-prepared-project-");
    writeFile(
      root,
      ".biodome/config.json",
      JSON.stringify({ project: { name: "prepared-project" } }),
    );
    writeFile(
      root,
      ".biodome/targets/local.mjs",
      `export default ctx => ctx.useRuntime(${JSON.stringify(options.driver ?? "microvm")}, ${JSON.stringify(options.targetOptions ?? { memoryMiB: 256, cpus: 1, workspaceExclude: [".git"] })});`,
    );
    if (options.withEnv) {
      writeFile(
        root,
        ".biodome/features/env.mjs",
        `export default function env(ctx) {
  ctx.addEnv("LITERAL", { value: "literal-value" });
  ctx.addEnv("TOKEN", { from: { env: "FAKE_HOST_TOKEN" }, required: true });
}
`,
      );
    }
    writeFile(root, "src/index.txt", "prepared workspace\n");
    return root;
  };

  afterEach(() => {
    for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
    for (const [key, value] of savedEnv) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    savedEnv.clear();
  });

  it("rejects non-microvm drivers, network policies, unknown options, and unsafe snapshot storage", async () => {
    const runtime = installFakeRuntime();

    const composeProject = createProject({ driver: "docker-compose", targetOptions: {} });
    await expect(prepareEnvironment({ project: composeProject, target: "local" })).rejects.toThrow(
      /only the Firecracker microvm driver/,
    );

    const networkProject = createProject({
      targetOptions: { memoryMiB: 256, cpus: 1, network: { egress: ["registry.npmjs.org:443"] } },
    });
    await expect(prepareEnvironment({ project: networkProject, target: "local" })).rejects.toThrow(
      /network egress\/ingress.*cannot restore netd/,
    );

    const unknownProject = createProject({
      targetOptions: { memoryMiB: 256, cpus: 1, snapshot: true },
    });
    await expect(prepareEnvironment({ project: unknownProject, target: "local" })).rejects.toThrow(
      /unsupported option\(s\): snapshot/,
    );

    const unsafeProject = createProject();
    setEnv("MICROVM_HOME", join(unsafeProject, ".microvm-state"));
    await expect(prepareEnvironment({ project: unsafeProject, target: "local" })).rejects.toThrow(
      /outside the staged workspace/,
    );

    expect(readCalls(runtime.microvmLog)).toEqual([]);
  });

  it("prepares once with staged workspace exclusions and forks independent environments with preserved identity and env", async () => {
    const runtime = installFakeRuntime();
    setEnv("FAKE_HOST_TOKEN", "host-secret-value");
    const project = createProject({ withEnv: true });

    const template = await prepareEnvironment({ project, target: "local" });
    expect(template).toMatchObject({
      project,
      rootDir: project,
      target: "local",
      scopedTarget: "local",
      driver: "microvm",
      image: expect.stringMatching(/^biodome-/),
    });
    expect(template.id).toMatch(/^[0-9a-f]{32}$/);
    expect(existsSync(join(template.snapshotPath, "snapshot.vmstate"))).toBe(true);
    expect(existsSync(join(template.snapshotPath, "snapshot.mem"))).toBe(true);
    expect(template.snapshotPath.startsWith(join(runtime.runtimeHome, "prepared"))).toBe(true);
    expect(Object.isFrozen(template.plan)).toBe(true);
    expect(Object.isFrozen(template.plan.runtime)).toBe(true);

    const prepareCalls = readCalls(runtime.microvmLog);
    const createCall = prepareCalls.find((args) => args[0] === "create");
    expect(createCall).toEqual([
      "create",
      expect.stringMatching(/^prep-[0-9a-f]{24}$/),
      "--image",
      template.image,
    ]);
    expect(createCall).not.toContain("--network");
    const sourceName = createCall![1];
    const pushCalls = prepareCalls.filter((args) => args[0] === "push");
    expect(pushCalls).toEqual([
      [
        "push",
        sourceName,
        project,
        "--dest",
        "/workspace",
        "--chown",
        "biodome",
        "--exclude",
        ".git",
      ],
    ]);
    expect(prepareCalls).toContainEqual(["snapshot", sourceName, "--out", template.snapshotPath]);
    expect(prepareCalls).toContainEqual(["rm", sourceName]);
    expect(fakeStateNames(runtime)).toEqual([]);

    const beforeForkCalls = readCalls(runtime.microvmLog).length;
    const first = await template.fork();
    const second = await template.fork();
    expect(first.deploymentId).not.toBe(second.deploymentId);
    expect(first.deploymentId).not.toBe(sourceName);
    expect(first.deploymentId).toMatch(/^fork-[0-9a-f]{24}$/);
    expect(second.deploymentId).toMatch(/^fork-[0-9a-f]{24}$/);
    expect(first.plan).toBe(template.plan);
    expect(first.owned).toBe(true);
    expect(first.scopedTarget).toBe("local");

    const forkCalls = readCalls(runtime.microvmLog).slice(beforeForkCalls);
    expect(forkCalls.filter((args) => args[0] === "fork")).toEqual([
      ["fork", first.deploymentId, "--snapshot", template.snapshotPath],
      ["fork", second.deploymentId, "--snapshot", template.snapshotPath],
    ]);
    expect(forkCalls.filter((args) => args[0] === "push")).toEqual([]);
    for (const forkName of [first.deploymentId, second.deploymentId]) {
      const entrypoint = forkCalls.find(
        (args) =>
          args[0] === "exec" &&
          args[1] === forkName &&
          args.join(" ").includes("/etc/sbx/entrypoint.sh"),
      );
      expect(entrypoint).toBeDefined();
      expect(entrypoint).toEqual(
        expect.arrayContaining([
          "--env-from-host",
          "LITERAL=BIODOME_MICROVM_ENV_LITERAL",
          "--env-from-host",
          "TOKEN=BIODOME_MICROVM_ENV_TOKEN",
        ]),
      );
      expect(entrypoint!.join(" ")).not.toContain("host-secret-value");
      const envCall = readEnvCalls(runtime.microvmEnvLog).find(
        (call) =>
          call.args[0] === "exec" &&
          call.args[1] === forkName &&
          call.args.join(" ").includes("/etc/sbx/entrypoint.sh"),
      );
      expect(envCall?.env).toEqual({
        BIODOME_MICROVM_ENV_TOKEN: "host-secret-value",
        BIODOME_MICROVM_ENV_LITERAL: "literal-value",
      });
    }

    const result = await first.exec(["node", "-e", "console.log('hi')"], { timeoutMs: 5000 });
    expect(result.stdout).toContain("exec:node -e console.log('hi')");
    const execCall = readCalls(runtime.microvmLog).at(-1)!;
    expect(execCall).toContain(first.deploymentId);
    expect(execCall).toContain("--user");
    expect(execCall[execCall.indexOf("--user") + 1]).toBe("biodome");
    expect(execCall[execCall.indexOf("--cwd") + 1]).toBe("/workspace");
    expect(execCall).toContain("HOME=/home/biodome");
    expect(execCall).toEqual(
      expect.arrayContaining([
        "--env-from-host",
        "LITERAL=BIODOME_MICROVM_ENV_LITERAL",
        "--env-from-host",
        "TOKEN=BIODOME_MICROVM_ENV_TOKEN",
      ]),
    );
    expect(execCall).toContain("--timeout-ms");
    expect(execCall).not.toContain("host-secret-value");
    const execEnvCall = readEnvCalls(runtime.microvmEnvLog)
      .filter((call) => call.args[0] === "exec" && call.args[1] === first.deploymentId)
      .at(-1);
    expect(execEnvCall?.env).toEqual({
      BIODOME_MICROVM_ENV_TOKEN: "host-secret-value",
      BIODOME_MICROVM_ENV_LITERAL: "literal-value",
    });

    await first.destroy();
    await expect(first.exec(["true"])).rejects.toThrow(/has been destroyed/);
    const stillSecond = await second.exec(["echo", "independent"]);
    expect(stillSecond.stdout).toContain("exec:echo independent");
    await expect(first.destroy()).resolves.toBeUndefined();

    const callbackOutput = await template.withEnvironment(async (environment) => {
      expect(environment.deploymentId).not.toBe(second.deploymentId);
      return (await environment.exec(["pwd"])).stdout;
    });
    expect(callbackOutput).toContain("exec:pwd");
    const callbackForkName = readCalls(runtime.microvmLog)
      .filter((args) => args[0] === "fork")
      .at(-1)![1];
    expect(readCalls(runtime.microvmLog).at(-1)).toEqual(["rm", callbackForkName]);

    await template.destroy();
    expect(existsSync(template.snapshotPath)).toBe(false);
    expect(fakeStateNames(runtime)).toEqual([]);
    expect(readCalls(runtime.microvmLog)).toContainEqual(["rm", second.deploymentId]);
    await template.destroy();
    await expect(template.fork()).rejects.toThrow(/has been destroyed/);
    await expect(template.withEnvironment(async () => undefined)).rejects.toThrow(
      /has been destroyed/,
    );
  });

  it("cleans partial forks and prepare failures, and reports cleanup failures", async () => {
    const runtime = installFakeRuntime();
    const project = createProject();

    setEnv("FAKE_FAIL_PUSH", "1");
    await expect(prepareEnvironment({ project, target: "local" })).rejects.toThrow(
      /exited with code/,
    );
    expect(fakeStateNames(runtime)).toEqual([]);
    expect(readCalls(runtime.microvmLog).filter((args) => args[0] === "snapshot").length).toBe(0);

    setEnv("FAKE_FAIL_PUSH", undefined);
    setEnv("FAKE_FAIL_SNAPSHOT", "1");
    await expect(prepareEnvironment({ project, target: "local" })).rejects.toThrow(
      /exited with code/,
    );
    expect(fakeStateNames(runtime)).toEqual([]);
    expect(
      readCalls(runtime.microvmLog)
        .filter((args) => args[0] === "snapshot")
        .some((args) => args.includes("--out")),
    ).toBe(true);

    setEnv("FAKE_FAIL_SNAPSHOT", undefined);
    const template = await prepareEnvironment({ project, target: "local" });
    setEnv("FAKE_FAIL_FORK_PARTIAL", "1");
    await expect(template.fork()).rejects.toThrow(/exited with code/);
    expect(fakeStateNames(runtime)).toEqual([]);
    setEnv("FAKE_FAIL_FORK_PARTIAL", undefined);

    setEnv("FAKE_FAIL_ENTRYPOINT", "1");
    await expect(template.fork()).rejects.toThrow(/exited with code/);
    expect(fakeStateNames(runtime)).toEqual([]);
    setEnv("FAKE_FAIL_ENTRYPOINT", undefined);

    const fork = await template.fork();
    setEnv("FAKE_FAIL_RM_FOR", fork.deploymentId);
    await expect(template.destroy()).rejects.toThrow(/destroy failed.*exited with code/);
    expect(existsSync(template.snapshotPath)).toBe(true);
    expect(fakeStateNames(runtime)).toContain(fork.deploymentId);
    await expect(fork.exec(["true"])).resolves.toMatchObject({ exitCode: 0 });
    setEnv("FAKE_FAIL_RM_FOR", undefined);
    await template.destroy();
    expect(existsSync(template.snapshotPath)).toBe(false);
    expect(fakeStateNames(runtime)).toEqual([]);
  });

  it("preserves callback errors and reports callback plus cleanup failures", async () => {
    const runtime = installFakeRuntime();
    setEnv("FAKE_HOST_TOKEN", "host-secret-value");
    const project = createProject({ withEnv: true });
    const template = await prepareEnvironment({ project, target: "local" });

    const failure = new Error("callback exploded");
    await expect(
      template.withEnvironment(async () => {
        throw failure;
      }),
    ).rejects.toBe(failure);
    expect(fakeStateNames(runtime)).toEqual([]);

    await expect(
      template.withEnvironment(async (environment) => {
        setEnv("FAKE_FAIL_RM_FOR", environment.deploymentId);
        throw new Error("callback failed again");
      }),
    ).rejects.toMatchObject({
      message: expect.stringMatching(/Prepared environment callback failed.*cleanup failed/),
    });
    setEnv("FAKE_FAIL_RM_FOR", undefined);
    await template.destroy();
    expect(existsSync(template.snapshotPath)).toBe(false);
  });

  it("rejects missing required host environment references before creating a fork", async () => {
    const runtime = installFakeRuntime();
    const project = createProject({ withEnv: true });
    const template = await prepareEnvironment({ project, target: "local" });
    const before = readCalls(runtime.microvmLog).length;
    await expect(template.fork()).rejects.toThrow(/FAKE_HOST_TOKEN.*required/);
    expect(
      readCalls(runtime.microvmLog)
        .slice(before)
        .filter((args) => args[0] === "fork"),
    ).toEqual([]);
    expect(fakeStateNames(runtime)).toEqual([]);
    await template.destroy();
  });
});
