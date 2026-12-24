import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import { MCP_RUNTIME_FILES } from "../../runtime/artifacts.js";

const repositoryRoot = resolve(import.meta.dirname, "../../../../..");
const tempDir = mkdtempSync(join(tmpdir(), "biodome-package-"));

afterAll(() => rmSync(tempDir, { recursive: true, force: true }));

interface PackedTarball {
  readonly name: string;
  readonly filename: string;
  readonly files: ReadonlyArray<{ path: string }>;
}

interface PackageExports {
  readonly exports: Record<string, { import: string; types: string }>;
  readonly main: string;
  readonly types: string;
}

interface CliPackageJson extends PackageExports {
  readonly bin: { biodome: string };
}

const PUBLIC_EXPORTS = [
  "ProfileSchema",
  "buildActionPlan",
  "buildActionPlanEffect",
  "buildPlan",
  "buildPlanEffect",
  "buildTargetPlan",
  "buildTargetPlanEffect",
  "buildTaskPlan",
  "buildTaskPlanEffect",
  "createEnvironment",
  "listProfiles",
  "prepareEnvironment",
  "validateConfig",
  "validateConfigEffect",
  "validateFeatures",
  "validateFeaturesEffect",
  "validatePlan",
  "withEnvironment",
];

function packWorkspace(workspace: "core" | "cli", destination: string): PackedTarball {
  const packed = JSON.parse(
    execFileSync("npm", ["pack", "--json", "--pack-destination", destination], {
      cwd: join(repositoryRoot, "packages", workspace),
      encoding: "utf8",
    }),
  ) as PackedTarball[] | Record<string, PackedTarball>;
  const result = Array.isArray(packed) ? packed[0] : Object.values(packed)[0];
  if (!result) throw new Error(`npm pack returned no ${workspace} tarball`);
  return result;
}

function moduleExports(projectDir: string, specifier: string): string[] {
  const output = execFileSync(
    "node",
    [
      "--input-type=module",
      "-e",
      `import(${JSON.stringify(specifier)}).then((module) => console.log(Object.keys(module).sort().join(",")))`,
    ],
    { cwd: projectDir, encoding: "utf8" },
  ).trim();
  return output ? output.split(",") : [];
}

describe("published packages", () => {
  it("installs both packed workspaces and exposes only their documented public APIs", () => {
    const packageDir = join(tempDir, "packages");
    const projectDir = join(tempDir, "consumer");
    const coreInstalledDir = join(projectDir, "node_modules", "@kotarcreative", "biodome-core");
    const cliInstalledDir = join(projectDir, "node_modules", "@kotarcreative", "biodome");
    mkdirSync(packageDir, { recursive: true });

    const corePack = packWorkspace("core", packageDir);
    const cliPack = packWorkspace("cli", packageDir);
    expect(corePack.name).toBe("@kotarcreative/biodome-core");
    expect(cliPack.name).toBe("@kotarcreative/biodome");

    const coreFiles = corePack.files.map((file) => file.path);
    const cliFiles = cliPack.files.map((file) => file.path);

    // Keep the existing JS budget. The old Go microVM runtime source is no
    // longer shipped; the Blood-compatible runtime binary and external
    // Firecracker/kernel assets live in the source checkout, not this package.
    // The CLI stays a small wrapper around Core.
    const runtimeFiles = coreFiles.filter((file) => file.startsWith("runtime/microvm/"));
    expect(coreFiles.length).toBeLessThan(260);
    expect(cliFiles.length).toBeLessThan(64);
    expect(runtimeFiles).toEqual([]);
    expect(coreFiles.filter((file) => file.endsWith(".go"))).toEqual([]);
    expect(coreFiles).toEqual(
      expect.arrayContaining(MCP_RUNTIME_FILES.map((file) => `dist/${file}`)),
    );

    const isCoreFile = (file: string) =>
      file === "package.json" ||
      file === "README.md" ||
      file === "LICENSE" ||
      file.startsWith("dist/");
    expect(coreFiles.filter((file) => !isCoreFile(file))).toEqual([]);
    expect(coreFiles).not.toContain("dist/cli/index.js");

    const isCliFile = (file: string) =>
      file === "package.json" ||
      file === "README.md" ||
      file === "LICENSE" ||
      file.startsWith("dist/");
    expect(cliFiles.filter((file) => !isCliFile(file))).toEqual([]);
    expect(cliFiles).toEqual(expect.arrayContaining(["dist/index.js", "dist/cli/index.js"]));

    mkdirSync(projectDir);
    writeFileSync(join(projectDir, "package.json"), '{"type":"module"}\n');
    execFileSync(
      "npm",
      [
        "install",
        "--ignore-scripts",
        "--package-lock=false",
        join(packageDir, corePack.filename),
        join(packageDir, cliPack.filename),
      ],
      { cwd: projectDir, stdio: "pipe" },
    );

    const installedCore = JSON.parse(
      readFileSync(join(coreInstalledDir, "package.json"), "utf8"),
    ) as PackageExports;
    const installedCli = JSON.parse(
      readFileSync(join(cliInstalledDir, "package.json"), "utf8"),
    ) as CliPackageJson;
    expect(Object.keys(installedCore.exports).sort()).toEqual([
      ".",
      "./app",
      "./native",
      "./operations",
      "./recipes/computer-use",
    ]);
    expect(Object.keys(installedCli.exports).sort()).toEqual([
      ".",
      "./app",
      "./recipes/computer-use",
    ]);

    for (const path of [
      installedCore.main,
      installedCore.types,
      ...Object.values(installedCore.exports).flatMap((entry) => [entry.import, entry.types]),
    ]) {
      expect(existsSync(join(coreInstalledDir, path))).toBe(true);
    }
    for (const path of [
      installedCli.main,
      installedCli.types,
      installedCli.bin.biodome,
      ...Object.values(installedCli.exports).flatMap((entry) => [entry.import, entry.types]),
    ]) {
      expect(existsSync(join(cliInstalledDir, path))).toBe(true);
    }

    expect(moduleExports(projectDir, "@kotarcreative/biodome-core")).toEqual(PUBLIC_EXPORTS);
    expect(moduleExports(projectDir, "@kotarcreative/biodome-core/app")).toContain(
      "defineAppRecipe",
    );
    expect(moduleExports(projectDir, "@kotarcreative/biodome-core/recipes/computer-use")).toEqual([
      "COMPUTER_USE_ARTIFACTS",
      "computerUse",
    ]);
    expect(moduleExports(projectDir, "@kotarcreative/biodome-core/native")).toEqual([
      "DEFAULT_NATIVE_CONFIG_PATH",
      "NativeBiodomeError",
      "createNativeBiodome",
    ]);
    expect(moduleExports(projectDir, "@kotarcreative/biodome-core/operations")).toEqual(
      expect.arrayContaining([
        "EventStore",
        "PlanError",
        "RuntimeError",
        "compileExecutionPlan",
        "getDriver",
        "orchestrateTask",
        "readDotenv",
        "buildWorkflow",
      ]),
    );

    const lifecycleExports = JSON.parse(
      execFileSync(
        "node",
        [
          "--input-type=module",
          "-e",
          'const [core, cli] = await Promise.all([import("@kotarcreative/biodome-core"), import("@kotarcreative/biodome")]); console.log(JSON.stringify({ core: [typeof core.createEnvironment, typeof core.withEnvironment, typeof core.prepareEnvironment], cli: [typeof cli.createEnvironment, typeof cli.withEnvironment, typeof cli.prepareEnvironment] }))',
        ],
        { cwd: projectDir, encoding: "utf8" },
      ),
    ) as { core: [string, string, string]; cli: [string, string, string] };
    expect(lifecycleExports).toEqual({
      core: ["function", "function", "function"],
      cli: ["function", "function", "function"],
    });

    // Existing CLI consumers keep the same library, app and recipe entry points
    // plus the executable.
    expect(moduleExports(projectDir, "@kotarcreative/biodome")).toEqual(PUBLIC_EXPORTS);
    expect(moduleExports(projectDir, "@kotarcreative/biodome/app")).toContain("defineAppRecipe");
    expect(moduleExports(projectDir, "@kotarcreative/biodome/recipes/computer-use")).toEqual([
      "COMPUTER_USE_ARTIFACTS",
      "computerUse",
    ]);

    execFileSync(join(cliInstalledDir, installedCli.bin.biodome), ["--help"], {
      cwd: projectDir,
      stdio: "pipe",
    });
  }, 180_000);
});
