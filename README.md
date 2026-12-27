# Biodome

Biodome builds and runs development environments from a project's `.biodome/`
directory. Declare languages, services, applications, and hooks once. Developers
can open the environment from a terminal, and CI jobs or evaluation tools can
run the same project through a Node.js API.

Targets select Docker Compose, Docker Sandboxes, local Firecracker microVMs, or
AWS ECS. AWS ECS remains experimental until its credentialed live acceptance
workflow passes.

## Which package should I use?

| Package | Use it for | What it owns |
| --- | --- | --- |
| [`@kotarcreative/biodome`](packages/cli/) | Working in a terminal or shell script | The `biodome` command, argument parsing, prompts, and output formatting |
| [`@kotarcreative/biodome-core`](packages/core/) | Embedding Biodome in a Node.js tool, worker, or service | Configuration, plans, runtime drivers, environment lifecycle, command execution, and cleanup |

The CLI depends on Core. A product can import Core directly and work with
typed results without spawning the CLI or parsing terminal output. Existing
imports from `@kotarcreative/biodome`, its `/app` entry point, and
`/recipes/computer-use` still work. Use Core for new integrations.

The [native Blood runtime](blood/README.md) builds separately from the two
npm packages. It powers the Firecracker driver. You can use Docker Compose
without building any native binaries.

## Set up a project with a coding agent

Install the [create-biodome skill](.agents/skills/create-biodome/SKILL.md)
from the root of the project you want to configure:

```sh
npx skills add kotarCreative/biodome --skill create-biodome
```

Then ask your agent: “Create a Biodome for this repo. Use our CI commands,
include the services we need, and verify that the tests run locally.”
You can also give the agent the linked `SKILL.md` directly.

## CLI quick start

```bash
npx @kotarcreative/biodome init
npx @kotarcreative/biodome doctor
npx @kotarcreative/biodome build
npx @kotarcreative/biodome up
npx @kotarcreative/biodome info
npx @kotarcreative/biodome shell
npx @kotarcreative/biodome down
```

To preview unused caches across local projects, run `biodome gc`. Review the
list before running `biodome gc --apply`. See [garbage collection](docs/gc.md)
for eligibility rules and runtime filters.

## Building tools with Core

Install Core with Node.js 22 or newer:

```bash
npm install @kotarcreative/biodome-core
```

For example, a verification worker can run the project's tests and return
their output. This example assumes a stopped `local` target with Node.js,
installed dependencies, and a `test` script.

```js
import { withEnvironment } from "@kotarcreative/biodome-core";

const result = await withEnvironment({ project: process.cwd(), target: "local" }, (env) =>
  env.exec(["npm", "test"], { timeoutMs: 120_000 }),
);
console.log(result.stdout);
```

`withEnvironment` builds and starts the target, then cleans up even if the
callback throws. A timeout or nonzero exit rejects the promise. The caller
decides whether to retry, fail a check, or report a score.

### Choosing an environment lifecycle

| Use case | Core API | Example workflow |
| --- | --- | --- |
| **Dev** | `createEnvironment` | Keep a web server and database running across edits. Run commands through the handle and call `destroy()` when the session ends. |
| **Verify** | `withEnvironment` | Run a test suite for a branch and publish the result to CI. Use a separate checkout or target for each concurrent job. |
| **Evals** | `prepareEnvironment` | Prepare one starting workspace, give each candidate an independent VM fork, and score its output in the evaluation runner. |
| **Experiments** | `buildTargetPlan`, `prepareEnvironment` | Inspect each setup, then compare repeated trials from the same snapshot. Prepare a new template when the starting files or profile change. |

For example, an evaluation runner can test two candidates against the same
starting files. Here `sandbox` is an offline `microvm` target that includes
the evaluation script and its dependencies.

```js
import { prepareEnvironment } from "@kotarcreative/biodome-core";

const template = await prepareEnvironment({ project: process.cwd(), target: "sandbox" });
try {
  for (const candidate of ["baseline", "revision"]) {
    const result = await template.withEnvironment((guest) =>
      guest.exec(["node", "scripts/evaluate.mjs", candidate]),
    );
    console.log(candidate, result.stdout);
  }
} finally {
  await template.destroy();
}
```

Each callback gets a fresh fork. Writes from `baseline` are invisible to
`revision`. Every fork can read the files captured during preparation, so
exclude credentials from the workspace. See the [Core API](docs/api.md)
for lifecycle constraints and [profiles](docs/profiles.md) for named setups.

## Optional Firecracker runtime

On a Linux x86-64 worker with KVM and Docker, build the Blood host tools
and guest from the repository root:

```bash
make -C blood toolchain docker-image
npm run microvm:build
npm run microvm:rootfs
```

Source checkouts discover `blood/bin/microvm` automatically. For an installed
npm package, set `BIODOME_MICROVM_BIN` to the executable's absolute path and
keep its sibling helpers together. See [runtime setup](packages/core/runtime/microvm/README.md)
for prerequisites, networking, and migration from Go. The experimental
[native CLI](blood/README.md) also supports TOML projects through
`@kotarcreative/biodome-core/native`.

## Commands

`doctor`, `build`, `up`, `down`, `shell`, `logs`, `ps`, `status`, and `restart`
default to `local`. If your target has a different
name, pass it explicitly (for example, `biodome up dev`). For `logs` and
`restart`, a single argument always names the target. Use `biodome logs local web`
to see just the `web` process.

- `biodome init [--bare]` — create a `.biodome/` directory with language auto-detection and a default `local` target; `--bare` creates a minimal scaffold.
- `biodome doctor [target] [--fix] [--json]` — [check prerequisites](docs/index.md#troubleshooting) before building or starting an environment. Use `--fix` in a terminal for guided repairs.
- `biodome build [target]` — render and build a target.
- `biodome up [target]` — start a target.
- `biodome down [target]` — stop a target.
- `biodome exec <target> <command...>` — run a command as the non-root workload user, returning its output and failing on nonzero exit. Place Biodome options before the target; flags after it belong to the guest command (for example, `biodome --profile qa exec local node --version`). Use `biodome help exec` for command help.
- `biodome shell [target]` — open an interactive shell in a running Compose environment.
- `biodome plan <target> <action> [--json]` — inspect an action and preflight provider requirements without starting anything.
- `biodome profiles [--json]` — list named setups; use `--profile <name>` on environment and action commands.
- `biodome run <target> <action> [--input <json>] [--intent <text>] [--output <paths...>] [--json]` — run an ordinary command hook and collect its outputs.
- `biodome info` — show services, ports, and connection strings.
- `biodome app list` — list implicit applications declared in `.biodome/apps/`.
- `biodome app inspect <name> [--json]` — show an app's expanded primitives and provenance.
- `biodome app validate` — validate implicit apps, references, features, and the final plan.
- `biodome app add <package> --yes` / `app remove <package>` — manage trusted npm app recipes in `.biodome/package.json`.
- `biodome config validate` — validate `.biodome/`, feature/service module exports, and the computed plan (including port conflicts) without building.
- `biodome config env [target]` — interactively collect environment variables required by targets and save them to `.biodome/.env`.
- `biodome target validate <target>` — validate a named target configuration without building or deploying.
- `biodome generate agents.md` — create `AGENTS.md` for AI context.
- `biodome logs [target] [process]` — show logs from a managed process when the target supports log access.
- `biodome ps [target]` — show the target status.
- `biodome status [target]` — report target health and, when supported, managed-process status.
- `biodome restart [target] [process]` — restart a managed process or all daemons when supported by the target.
- `biodome events [--run <runId>] [--limit <n>]` — show a bounded set of captured structured events from previous runs.

Every lifecycle command captures a structured event stream by default. Target-scoped commands write to `.biodome-build/targets/<target>/logs/events-<runId>.jsonl`; target-less commands write to `.biodome-build/logs/events-<runId>.jsonl`. Pass `--no-events` to disable. Event files rotate before exceeding 10 MB and retain the newest 100 files per log directory. `biodome events` returns up to 100 valid events by default (at most 1,000); malformed JSONL lines are reported with their filename and line number while other events remain available.

## Documentation

- [Overview](docs/index.md)
- [File layout](docs/file-layout.md)
- [Applications and recipes](docs/apps.md)
- [Computer-use recipe](docs/recipes/computer-use.md)
- [Deploying to AWS ECS](docs/aws-ecs.md)
- [Primitives](docs/primitives.md)
- [Processes and hooks](docs/processes.md)
- [API reference](docs/api.md)
- [Examples](docs/examples.md)
- [Actions, branch QA, performance tests, and interactive sessions](docs/actions.md)
- [Named setup profiles for experiment loops](docs/profiles.md)

## Defining an action

```javascript
// .biodome/actions/e2e.mjs
export default function e2e(ctx) {
  ctx.addAction({
    command: ["node", "scripts/e2e.mjs"],
    intent: "Verify the checkout journey on this branch",
    input: { viewport: "desktop" },
    outputs: ["results/e2e.json"],
    cleanup: "always",
  });
}
```

The command reads `BIODOME_ACTION_INPUT` as JSON and writes the declared files.
Declare `result: "results/result.json"` to return a run-scoped JSON result inline
with `run --json`, alongside lifecycle timings and collected evidence.
The calling agent owns its prompts, models, and decisions. See the
[migration guide](docs/actions.md#migrating-from-embedded-agent-tasks) for the
removed harness-based APIs.

## Development

Run these commands from the repository root. The root is a private npm
workspace. The build compiles `packages/core` before `packages/cli`.

```bash
npm install
npm run typecheck
npm run test:run
npm run build
```

Run the local CLI with `npm run dev -- --help`. For a release, pack the
workspaces individually:

```bash
npm pack -w @kotarcreative/biodome-core
npm pack -w @kotarcreative/biodome
```

The CLI depends on an exact Core version. Release Core first and keep the
dependency in `packages/cli/package.json` aligned with it.
