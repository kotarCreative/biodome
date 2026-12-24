import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_NATIVE_CONFIG_PATH,
  NativeBiodomeError,
  createNativeBiodome,
  type NativeEnvironment,
} from "../native.js";

const mockFixture = join(import.meta.dirname, "fixtures/native/mock-cli.mjs");

interface Invocation {
  readonly argv: string[];
  readonly cwd: string;
  readonly captured: Record<string, string>;
}

let roots: string[] = [];

afterEach(() => {
  for (const root of roots) rmSync(root, { recursive: true, force: true });
  roots = [];
  delete process.env.BIODOME_TEMPLATE;
  delete process.env.NATIVE_SDK_SECRET_ONE;
  delete process.env.NATIVE_SDK_SECRET_TWO;
});

interface Fixture {
  readonly root: string;
  readonly logPath: string;
  readonly controlPath: string;
  readonly projectRoot: string;
  readonly templatePath: string;
  readonly snapshotPath: string;
  readonly binaryPath: string;
  setControl(value: Record<string, unknown>): void;
  invocations(): Invocation[];
}

function fixture(): Fixture {
  const root = mkdtempSync(join(tmpdir(), "biodome-native-template-"));
  roots.push(root);
  const binaryPath = join(root, "biodome");
  const projectRoot = join(root, "project");
  const templatePath = join(root, "templates", "template");
  const snapshotPath = join(templatePath, "snapshot");
  const logPath = join(root, "invocations.jsonl");
  const controlPath = join(root, "control.json");
  writeFileSync(binaryPath, readFileSync(mockFixture));
  chmodSync(binaryPath, 0o755);
  mkdirSync(projectRoot, { recursive: true });
  mkdirSync(snapshotPath, { recursive: true });
  writeFileSync(join(snapshotPath, "snapshot.vmstate"), "vmstate");
  writeFileSync(join(snapshotPath, "snapshot.mem"), "memory");
  const setControl = (value: Record<string, unknown>) => {
    writeFileSync(controlPath, JSON.stringify(value));
  };
  setControl({ preparePath: templatePath });
  const invocations = (): Invocation[] => {
    if (!existsSync(logPath)) return [];
    return readFileSync(logPath, "utf8")
      .trim()
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line) as Invocation);
  };
  return {
    root,
    logPath,
    controlPath,
    projectRoot,
    templatePath,
    snapshotPath,
    binaryPath,
    setControl,
    invocations,
  };
}

function createAdapter(f: Fixture, env: Record<string, string | undefined> = {}) {
  return createNativeBiodome({
    binaryPath: f.binaryPath,
    projectRoot: f.projectRoot,
    env: {
      MOCK_CLI_LOG: f.logPath,
      MOCK_CONTROL_FILE: f.controlPath,
      ...env,
    },
  });
}

async function templateFor(f: Fixture, env: Record<string, string | undefined> = {}) {
  const native = createAdapter(f, env);
  return native.prepareTemplate({ target: "sandbox", profile: "qa" });
}

describe("native Blood template and environment adapter", () => {
  it("prepares an immutable pinned template while keeping prepare unchanged", async () => {
    const f = fixture();
    f.setControl({
      preparePath: f.templatePath,
      preparePrefix: "building image\n",
      prepareStderr: "prepare diagnostic\n",
      prepareExitCode: 0,
    });
    const native = createAdapter(f, { MOCK_STDOUT: "prepare result\n" });
    const result = await native.prepare({ target: "sandbox", profile: "qa" });
    expect(result.exitCode).toBe(0);
    expect(result.stdout).toContain(`BIODOME_TEMPLATE=${f.templatePath}`);
    expect(result.stderr).toBe("prepare diagnostic\n");

    const template = await native.prepareTemplate({ target: "sandbox", profile: "qa" });
    expect(template.target).toBe("sandbox");
    expect(template.profile).toBe("qa");
    expect(template.projectRoot).toBe(f.projectRoot);
    expect(template.rootDir).toBe(f.projectRoot);
    expect(template.file).toBe(DEFAULT_NATIVE_CONFIG_PATH);
    expect(template.templatePath).toBe(f.templatePath);
    expect(template.snapshotPath).toBe(f.snapshotPath);
    expect(Object.isFrozen(template)).toBe(true);
    expect(Reflect.set(template as object, "target", "mutated")).toBe(false);
    expect(template.target).toBe("sandbox");

    expect(f.invocations().map((entry) => entry.argv)).toEqual([
      ["prepare", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      ["prepare", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
    ]);
    expect(f.invocations().every((entry) => entry.cwd === f.projectRoot)).toBe(true);
  });

  it("resolves and pins the effective profile when prepareTemplate omits profile", async () => {
    const f = fixture();
    const resolved = {
      project: "air-sentry",
      target: "sandbox",
      runtime: "firecracker",
      profile: "effective-qa",
      env: {},
      recipes: {},
      processes: {},
      action: "",
      command: [],
      outputs: [],
      requires: [],
      timeout: "10m",
      cleanup: "always",
      input: {},
    };
    const native = createAdapter(f, { MOCK_RESOLVE_STDOUT: JSON.stringify(resolved) });
    const template = await native.prepareTemplate({ target: "sandbox" });
    expect(template.target).toBe("sandbox");
    expect(template.profile).toBe("effective-qa");
    expect(Object.isFrozen(template)).toBe(true);

    await template.run("smoke");
    await template.parallel(["typecheck", "test"], { jobs: 8 });
    const environment = await template.fork();
    expect(environment.profile).toBe("effective-qa");
    await environment.destroy();

    expect(f.invocations().map((entry) => entry.argv)).toEqual([
      ["resolve", DEFAULT_NATIVE_CONFIG_PATH, "--target", "sandbox"],
      ["prepare", "sandbox", "--profile", "effective-qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      [
        "run",
        "smoke",
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "effective-qa",
      ],
      [
        "parallel",
        "typecheck",
        "test",
        "--target",
        "sandbox",
        "--profile",
        "effective-qa",
        "--jobs",
        "8",
      ],
      ["vm", "fork", environment.name, "--snapshot", f.snapshotPath],
      ["vm", "rm", environment.name],
    ]);
    for (const entry of f
      .invocations()
      .filter((item) => item.argv[0] === "run" || item.argv[0] === "parallel")) {
      expect(entry.captured.BIODOME_TEMPLATE).toBe(f.templatePath);
    }

    const emptyProfile = createAdapter(f, {
      MOCK_RESOLVE_STDOUT: JSON.stringify({ ...resolved, profile: "" }),
    });
    await expect(emptyProfile.prepareTemplate({ target: "sandbox" })).rejects.toThrow(
      /resolved profile must be a non-empty string/,
    );
  });

  it("rejects failed, malformed, relative, missing, and symlinked template paths", async () => {
    const f = fixture();
    const native = createAdapter(f);

    f.setControl({ prepareExitCode: 2, prepareStderr: "prepare exploded\n" });
    const failed = await native
      .prepareTemplate({ target: "sandbox", profile: "qa" })
      .catch((error: unknown) => error);
    expect(failed).toBeInstanceOf(NativeBiodomeError);
    expect((failed as NativeBiodomeError).exitCode).toBe(2);
    expect((failed as NativeBiodomeError).diagnostics).toEqual(["prepare exploded"]);

    f.setControl({ prepareStdout: "not a template marker\n" });
    await expect(native.prepareTemplate({ target: "sandbox", profile: "qa" })).rejects.toThrow(
      /BIODOME_TEMPLATE/,
    );

    f.setControl({ prepareStdout: "BIODOME_TEMPLATE=relative/path\n" });
    await expect(native.prepareTemplate({ target: "sandbox", profile: "qa" })).rejects.toThrow(
      /must be absolute/,
    );

    f.setControl({ preparePath: join(f.root, "missing-template") });
    await expect(native.prepareTemplate({ target: "sandbox", profile: "qa" })).rejects.toThrow(
      /not accessible/,
    );

    const link = join(f.root, "template-link");
    symlinkSync(f.templatePath, link);
    f.setControl({ preparePath: link });
    await expect(native.prepareTemplate({ target: "sandbox", profile: "qa" })).rejects.toThrow(
      /real directory/,
    );

    f.setControl({ preparePath: f.templatePath });
    const missingSnapshot = join(f.root, "empty-template");
    mkdirSync(missingSnapshot);
    f.setControl({ preparePath: missingSnapshot });
    await expect(native.prepareTemplate({ target: "sandbox", profile: "qa" })).rejects.toThrow(
      /snapshot is not accessible/,
    );

    await expect(native.prepareTemplate({ target: "-x" })).rejects.toThrow(/must not start with/);
    await expect(native.prepareTemplate({ target: "sandbox", profile: "-x" })).rejects.toThrow(
      /must not start with/,
    );
    await expect(native.prepareTemplate({ target: "sandbox", file: "-x" })).rejects.toThrow(
      /must not start with/,
    );
    expect(f.invocations().length).toBe(6);
  });

  it("propagates pinned target, profile, file, and template env to run and parallel", async () => {
    const f = fixture();
    const native = createAdapter(f, {
      MOCK_STDOUT: "command output\n",
      MOCK_STDERR: "warning one\n\nwarning two\n",
      MOCK_EXIT_CODE: "5",
      BIODOME_TEMPLATE: "/configured/wrong-template",
    });
    process.env.BIODOME_TEMPLATE = "/host/wrong-template";
    const input = { target: "sandbox", profile: "qa" };
    const template = await native.prepareTemplate(input);
    input.target = "mutated";
    input.profile = "mutated";

    const runResult = await template.run("smoke");
    expect(runResult.exitCode).toBe(5);
    expect(runResult.stdout).toBe("command output\n");
    expect(runResult.stderr).toBe("warning one\n\nwarning two\n");
    expect(runResult.diagnostics).toEqual(["warning one", "warning two"]);

    const parallelResult = await template.parallel(["typecheck", "test"], { jobs: 3 });
    expect(parallelResult.exitCode).toBe(5);
    expect(parallelResult.stdout).toBe("command output\n");

    f.setControl({ preparePath: f.templatePath });
    const customTemplate = await native.prepareTemplate({
      target: "sandbox",
      profile: "qa",
      file: "custom.toml",
    });
    await customTemplate.parallel(["lint"], { jobs: 1 });
    await customTemplate.run("smoke");

    const invocations = f.invocations();
    expect(invocations.map((entry) => entry.argv)).toEqual([
      ["prepare", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      [
        "run",
        "smoke",
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "qa",
      ],
      ["parallel", "typecheck", "test", "--target", "sandbox", "--profile", "qa", "--jobs", "3"],
      ["prepare", "sandbox", "--profile", "qa", "--file", "custom.toml"],
      [
        "parallel",
        "lint",
        "--target",
        "sandbox",
        "--file",
        "custom.toml",
        "--profile",
        "qa",
        "--jobs",
        "1",
      ],
      ["run", "smoke", "--target", "sandbox", "--file", "custom.toml", "--profile", "qa"],
    ]);
    for (const entry of invocations.filter(
      (item) => item.argv[0] === "run" || item.argv[0] === "parallel",
    )) {
      expect(entry.captured.BIODOME_TEMPLATE).toBe(f.templatePath);
      expect(entry.cwd).toBe(f.projectRoot);
    }
  });

  it("passes per-invocation secret env without argv leakage and pins BIODOME_TEMPLATE", async () => {
    const f = fixture();
    delete process.env.NATIVE_SDK_SECRET_ONE;
    delete process.env.NATIVE_SDK_SECRET_TWO;
    const adapter = createAdapter(f, {
      MOCK_CAPTURE_ENV: "NATIVE_SDK_SECRET_ONE,NATIVE_SDK_SECRET_TWO",
      MOCK_STDOUT: "ok\n",
    });
    const template = await adapter.prepareTemplate({ target: "sandbox", profile: "qa" });

    await template.run("smoke", {
      env: {
        NATIVE_SDK_SECRET_ONE: "secret-value-one",
        BIODOME_TEMPLATE: "/attacker/template",
      },
    });
    await template.run("smoke");
    await template.parallel(["typecheck", "test"], {
      jobs: 2,
      env: {
        NATIVE_SDK_SECRET_TWO: "secret-value-two",
        NATIVE_SDK_SECRET_ONE: undefined,
        BIODOME_TEMPLATE: "/attacker/parallel",
      },
    });
    await template.parallel(["lint"]);

    const calls = f.invocations();
    expect(calls.map((entry) => entry.argv)).toEqual([
      ["prepare", "sandbox", "--profile", "qa", "--file", DEFAULT_NATIVE_CONFIG_PATH],
      [
        "run",
        "smoke",
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "qa",
      ],
      [
        "run",
        "smoke",
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "qa",
      ],
      ["parallel", "typecheck", "test", "--target", "sandbox", "--profile", "qa", "--jobs", "2"],
      ["parallel", "lint", "--target", "sandbox", "--profile", "qa"],
    ]);

    expect(calls[0]?.captured.NATIVE_SDK_SECRET_ONE).toBeUndefined();
    expect(calls[0]?.captured.BIODOME_TEMPLATE).toBeUndefined();
    expect(calls[1]?.captured.NATIVE_SDK_SECRET_ONE).toBe("secret-value-one");
    expect(calls[1]?.captured.BIODOME_TEMPLATE).toBe(f.templatePath);
    expect(calls[2]?.captured.NATIVE_SDK_SECRET_ONE).toBeUndefined();
    expect(calls[2]?.captured.BIODOME_TEMPLATE).toBe(f.templatePath);
    expect(calls[3]?.captured.NATIVE_SDK_SECRET_ONE).toBeUndefined();
    expect(calls[3]?.captured.NATIVE_SDK_SECRET_TWO).toBe("secret-value-two");
    expect(calls[3]?.captured.BIODOME_TEMPLATE).toBe(f.templatePath);
    expect(calls[4]?.captured.NATIVE_SDK_SECRET_ONE).toBeUndefined();
    expect(calls[4]?.captured.NATIVE_SDK_SECRET_TWO).toBeUndefined();
    expect(calls[4]?.captured.BIODOME_TEMPLATE).toBe(f.templatePath);

    for (const entry of calls) {
      const argv = entry.argv.join("\n");
      expect(argv).not.toContain("secret-value-one");
      expect(argv).not.toContain("secret-value-two");
      expect(argv).not.toContain("/attacker/");
    }

    const beforeInvalid = f.invocations().length;
    await expect(template.run("smoke", null as unknown as never)).rejects.toThrow(
      /run options must be an object/,
    );
    await expect(
      template.run("smoke", { env: "bad" as unknown as Readonly<Record<string, string>> }),
    ).rejects.toThrow(/environment overrides must be an object/);
    await expect(
      template.run("smoke", {
        env: { NATIVE_SDK_SECRET_ONE: 5 as unknown as string },
      }),
    ).rejects.toThrow(/must be a string/);
    await expect(
      template.run("smoke", { env: { NATIVE_SDK_SECRET_ONE: "bad\0value" } }),
    ).rejects.toThrow(/NUL/);
    await expect(template.run("smoke", { env: { "BAD=KEY": "value" } })).rejects.toThrow(
      /environment variable names/,
    );
    await expect(template.parallel(["ok"], null as unknown as never)).rejects.toThrow(
      /parallel options must be an object/,
    );
    await expect(
      template.parallel(["ok"], {
        env: [] as unknown as Readonly<Record<string, string>>,
      }),
    ).rejects.toThrow(/environment overrides must be an object/);
    expect(f.invocations().length).toBe(beforeInvalid);
  });

  it("validates template commands and preserves shell metacharacters literally", async () => {
    const f = fixture();
    const template = await templateFor(f);
    const marker = join(f.root, "pwned");

    await template.run(`smoke; touch ${marker}`);
    await template.parallel([`$(touch ${marker})`, "`touch marker`"]);

    expect(
      f
        .invocations()
        .slice(1)
        .map((entry) => entry.argv),
    ).toEqual([
      [
        "run",
        `smoke; touch ${marker}`,
        "--target",
        "sandbox",
        "--file",
        DEFAULT_NATIVE_CONFIG_PATH,
        "--profile",
        "qa",
      ],
      [
        "parallel",
        `$(touch ${marker})`,
        "`touch marker`",
        "--target",
        "sandbox",
        "--profile",
        "qa",
      ],
    ]);
    expect(() => readFileSync(marker)).toThrow();

    await expect(template.run("")).rejects.toThrow(/non-empty string/);
    await expect(template.run("-action")).rejects.toThrow(/must not start with/);
    await expect(template.run("bad\naction")).rejects.toThrow(/control characters/);
    await expect(template.parallel([])).rejects.toThrow(/non-empty array/);
    await expect(template.parallel(["ok", "-bad"])).rejects.toThrow(/actions\[1\]/);
    await expect(template.parallel(["same", "same"])).rejects.toThrow(/distinct/);
    await expect(template.parallel(["ok"], { jobs: 0 })).rejects.toThrow(/positive integer/);
    await expect(template.parallel(["ok"], { jobs: 1.5 })).rejects.toThrow(/positive integer/);
    await expect(template.parallel(["ok"], { jobs: 9 })).rejects.toThrow(/between 1 and 8/);
    await expect(template.parallel(["ok"], { jobs: Number.MAX_SAFE_INTEGER + 1 })).rejects.toThrow(
      /positive integer/,
    );
  });

  it("forks, runs byte-safe vm operations, pushes and pulls, and destroys idempotently", async () => {
    const f = fixture();
    const stdoutBytes = Buffer.from([0, 1, 2, 255, 254, 65]);
    const stderrBytes = Buffer.from([0x80, 0x81, 66]);
    f.setControl({
      preparePath: f.templatePath,
      execStdoutBase64: stdoutBytes.toString("base64"),
      execStderrBase64: stderrBytes.toString("base64"),
      execExitCode: 3,
      vmStdout: '{"ok":true}\n',
    });
    const template = await templateFor(f);
    const environment = await template.fork();
    expect(environment.name).toMatch(/^fork-[0-9a-f]{24}$/);
    expect(environment.id).toBe(environment.name);
    expect(environment.deploymentId).toBe(environment.name);
    expect(environment.target).toBe("sandbox");
    expect(environment.profile).toBe("qa");
    expect(environment.templatePath).toBe(f.templatePath);
    expect(environment.snapshotPath).toBe(f.snapshotPath);
    expect(environment.owned).toBe(true);
    expect(Object.isFrozen(environment)).toBe(true);

    const marker = join(f.root, "pwned");
    const command = ["sh", "-c", `echo $(touch ${marker})`];
    const execResult = await environment.exec(command);
    expect(execResult.exitCode).toBe(3);
    expect(execResult.signal).toBeNull();
    expect(Buffer.from(execResult.stdout).equals(stdoutBytes)).toBe(true);
    expect(Buffer.from(execResult.stderr).equals(stderrBytes)).toBe(true);
    expect(execResult.diagnostics.length).toBe(1);
    expect(() => readFileSync(marker)).toThrow();

    const pushResult = await environment.push("/host/workspace", {
      dest: "/remote",
      chown: "biodome",
      exclude: [".git", "node_modules/.cache"],
    });
    expect(pushResult.exitCode).toBe(0);
    const pullResult = await environment.pull("/workspace/out", "local-out", {
      cwd: "/workspace",
    });
    expect(pullResult.exitCode).toBe(0);
    const defaultPush = await environment.push("workspace");
    expect(defaultPush.exitCode).toBe(0);
    const defaultPull = await environment.pull("/workspace/file", "local-file");
    expect(defaultPull.exitCode).toBe(0);

    const calls = f.invocations();
    expect(calls[1]?.argv).toEqual(["vm", "fork", environment.name, "--snapshot", f.snapshotPath]);
    expect(calls[2]?.argv).toEqual(["vm", "exec", environment.name, "--", ...command]);
    expect(calls[3]?.argv).toEqual([
      "vm",
      "push",
      environment.name,
      "/host/workspace",
      "--dest",
      "/remote",
      "--chown",
      "biodome",
      "--exclude",
      ".git",
      "--exclude",
      "node_modules/.cache",
    ]);
    expect(calls[4]?.argv).toEqual([
      "vm",
      "pull",
      environment.name,
      "/workspace/out",
      "local-out",
      "--cwd",
      "/workspace",
    ]);
    expect(calls[5]?.argv).toEqual(["vm", "push", environment.name, "workspace"]);
    expect(calls[6]?.argv).toEqual([
      "vm",
      "pull",
      environment.name,
      "/workspace/file",
      "local-file",
    ]);

    await expect(environment.exec([])).rejects.toThrow(/non-empty array/);
    await expect(environment.exec(["echo", "bad\0arg"])).rejects.toThrow(/NUL/);
    await expect(environment.push("-option")).rejects.toThrow(/must not start with/);
    await expect(environment.push("dir", { dest: "-option" })).rejects.toThrow(
      /must not start with/,
    );
    await expect(environment.push("dir", { chown: "-option" })).rejects.toThrow(
      /must not start with/,
    );
    await expect(environment.push("dir", { exclude: ["-option"] })).rejects.toThrow(
      /must not start with/,
    );
    await expect(environment.pull("-remote", "local")).rejects.toThrow(/must not start with/);
    await expect(environment.pull("remote", "-local")).rejects.toThrow(/must not start with/);
    await expect(environment.pull("remote", "local", { cwd: "-dir" })).rejects.toThrow(
      /must not start with/,
    );
    expect(f.invocations().length).toBe(7);

    const beforeDestroyCount = f.invocations().length;
    await environment.destroy();
    await environment.destroy();
    expect(
      f
        .invocations()
        .slice(beforeDestroyCount)
        .map((entry) => entry.argv),
    ).toEqual([["vm", "rm", environment.name]]);
    expect(existsSync(f.snapshotPath)).toBe(true);
    await expect(environment.exec(["true"])).rejects.toThrow(/has been destroyed/);
    await expect(environment.push("dir")).rejects.toThrow(/has been destroyed/);
    await expect(environment.pull("remote", "local")).rejects.toThrow(/has been destroyed/);

    const second = await template.fork();
    expect(second.name).not.toBe(environment.name);
    const beforeConcurrentDestroy = f.invocations().length;
    await Promise.all([second.destroy(), second.destroy()]);
    expect(
      f
        .invocations()
        .slice(beforeConcurrentDestroy)
        .map((entry) => entry.argv),
    ).toEqual([["vm", "rm", second.name]]);
    expect(existsSync(f.templatePath)).toBe(true);
    expect(existsSync(f.snapshotPath)).toBe(true);
    expect(f.invocations().some((entry) => entry.argv.includes(f.templatePath))).toBe(false);
  });

  it("cleans up withEnvironment forks and preserves callback and fork errors", async () => {
    const f = fixture();
    const template = await templateFor(f);

    const value = await template.withEnvironment(async (environment) => {
      const result = await environment.exec(["true"]);
      return `${environment.name}:${result.exitCode}`;
    });
    const successName = value.split(":")[0];
    expect(successName).toMatch(/^fork-/);
    expect(value.endsWith(":0")).toBe(true);
    expect(f.invocations().at(-1)?.argv).toEqual(["vm", "rm", successName]);

    const callbackFailure = new Error("callback exploded");
    await expect(
      template.withEnvironment(async () => {
        throw callbackFailure;
      }),
    ).rejects.toBe(callbackFailure);
    const failedName = f
      .invocations()
      .filter((entry) => entry.argv[0] === "vm" && entry.argv[1] === "fork")
      .at(-1)!.argv[2];
    expect(f.invocations().at(-1)?.argv).toEqual(["vm", "rm", failedName]);

    f.setControl({ preparePath: f.templatePath, failVmRm: true });
    let retained: NativeEnvironment | undefined;
    const combined = await template
      .withEnvironment(async (environment) => {
        retained = environment;
        throw callbackFailure;
      })
      .catch((error: unknown) => error);
    expect(combined).toBeInstanceOf(AggregateError);
    const aggregate = combined as AggregateError;
    expect(aggregate.cause).toBe(callbackFailure);
    expect(aggregate.message).toMatch(
      /Native environment callback failed \(callback exploded\) and cleanup failed \(native vm rm failed/,
    );
    expect(aggregate.errors[0]).toBe(callbackFailure);
    expect(aggregate.errors[1]).toBeInstanceOf(NativeBiodomeError);
    expect(retained).toBeDefined();
    await retained!.exec(["true"]);
    f.setControl({ preparePath: f.templatePath });
    await retained!.destroy();
    await retained!.destroy();

    f.setControl({ preparePath: f.templatePath, failVmRm: true });
    let retainedAfterSuccess: NativeEnvironment | undefined;
    await expect(
      template.withEnvironment(async (environment) => {
        retainedAfterSuccess = environment;
        return "ok";
      }),
    ).rejects.toThrow(/native vm rm failed/);
    f.setControl({ preparePath: f.templatePath });
    await retainedAfterSuccess!.destroy();

    f.setControl({ preparePath: f.templatePath, failVmFork: true });
    await expect(template.fork()).rejects.toThrow(/vm fork failed/);
    const forkFailureName = f
      .invocations()
      .filter((entry) => entry.argv[0] === "vm" && entry.argv[1] === "fork")
      .at(-1)!.argv[2];
    expect(f.invocations().at(-1)?.argv).toEqual(["vm", "rm", forkFailureName]);

    f.setControl({ preparePath: f.templatePath, failVmFork: true, failVmRm: true });
    const forkCombined = await template.fork().catch((error: unknown) => error);
    expect(forkCombined).toBeInstanceOf(AggregateError);
    expect((forkCombined as AggregateError).message).toMatch(
      /Native environment fork failed \(native vm fork failed.*cleanup failed \(native vm rm failed/,
    );
    expect((forkCombined as AggregateError).cause).toBeInstanceOf(NativeBiodomeError);

    f.setControl({ preparePath: f.templatePath });
    const recovered = await template.fork();
    await recovered.destroy();
    expect(existsSync(f.templatePath)).toBe(true);
    expect(existsSync(f.snapshotPath)).toBe(true);
  });

  it("supports concurrent forks and callbacks with unique isolated sandbox names", async () => {
    const f = fixture();
    const stdoutBytes = Buffer.from("ok");
    f.setControl({
      preparePath: f.templatePath,
      vmDelayMs: 25,
      execStdoutBase64: stdoutBytes.toString("base64"),
      execExitCode: 0,
    });
    const template = await templateFor(f);

    const results = await Promise.all(
      Array.from({ length: 4 }, (_, index) =>
        template.withEnvironment(async (environment) => {
          const result = await environment.exec(["echo", String(index)]);
          return {
            name: environment.name,
            stdout: Buffer.from(result.stdout).toString("utf8"),
          };
        }),
      ),
    );

    const names = results.map((result) => result.name);
    expect(new Set(names).size).toBe(4);
    expect(names.every((name) => /^fork-[0-9a-f]{24}$/.test(name))).toBe(true);
    expect(results.every((result) => result.stdout === "ok")).toBe(true);

    const calls = f.invocations();
    const forks = calls.filter((entry) => entry.argv[0] === "vm" && entry.argv[1] === "fork");
    const removes = calls.filter((entry) => entry.argv[0] === "vm" && entry.argv[1] === "rm");
    expect(forks).toHaveLength(4);
    expect(forks.map((entry) => entry.argv[2]).sort()).toEqual([...names].sort());
    expect(removes).toHaveLength(4);
    expect(removes.map((entry) => entry.argv[2]).sort()).toEqual([...names].sort());
    expect(forks.every((entry) => entry.argv[4] === f.snapshotPath)).toBe(true);
    expect(existsSync(f.snapshotPath)).toBe(true);
  });
});
