# Biodome

Biodome creates development environments from small JavaScript files inside `.biodome/`. Declare languages, services, packages, tools, processes, and hooks; Biodome derives the image and startup configuration. External agents can invoke ordinary command actions with explicit intent, JSON input, and output files. Biodome does not install agents or manage their workflows.

## Why code-based configuration?

- **Familiarity:** JavaScript is the most widely known authoring language.
- **Flexibility:** You can use conditionals, read files, run shell commands, and construct configs dynamically.
- **Composability:** Each file is a feature. You can combine them, group them, or share them between projects.
- **Extensibility:** If a built-in primitive does not cover your case, you can drop in a custom process or hook.

## Quick start

```bash
npx @kotarcreative/biodome init
npx @kotarcreative/biodome doctor
npx @kotarcreative/biodome build
npx @kotarcreative/biodome up
```

`init` auto-detects languages from project files (`package.json`, `bun.lockb`, `requirements.txt`, `composer.json`, `go.mod`, etc.) and generates a starter `.biodome/features/auto-detect.mjs` feature. To skip this and create a minimal scaffold, pass `--bare`.

The quick start uses the `local` target created by `init`. Once it's running,
use `biodome status` to check health, `biodome shell` to open a Compose shell,
and `biodome down` to stop it. To work with another target, name it explicitly
in each command, for example `biodome up dev` and `biodome status dev`.

## Reclaim disk space

Run `biodome gc --dry-run` from any directory to preview old local caches.
See [garbage collection](gc.md) for runtime filters and deletion safeguards.

## Troubleshooting

From the root of a trusted checkout, run `biodome doctor` before your first
build or when startup fails. It loads the project's JavaScript configuration
without building images or starting services.

```bash
biodome doctor               # check the local target
biodome doctor --fix         # review and approve repairs
biodome doctor staging       # check a named target
biodome doctor local --json  # machine-readable report
```

`doctor` checks configuration, target compatibility, environment variables,
and runtime availability. For Docker Compose it also checks the Docker CLI,
daemon, Compose plugin, and published ports on `127.0.0.1`. Other providers
skip the port check. AWS ECS checks may contact AWS using your credentials.

The command exits `1` if any check fails and `0` otherwise. Warnings and
skipped checks don't fail the command. With `--json`, inspect `ok` for the
overall result and `checks` for individual messages and suggested fixes.

### Guided repairs

Run `biodome doctor --fix` in an interactive terminal. If `.biodome/` is
missing, first check that you're in the right directory before approving
initialization. If required environment variables are missing, you can
supply their values for `.biodome/.env`. Keep that file out of version control.

Doctor reruns checks after repairs. Any remaining failures still produce
exit code `1`. JSON output and noninteractive runs are diagnostic only.

### Manual fixes

- **Missing configuration:** Check that you're in the directory containing
  `.biodome/`. Run `biodome init` if the project hasn't been configured yet.
- **Missing target:** Check the names in `.biodome/targets/`. For example,
  `dev.mjs` selects `biodome doctor dev`.
- **Missing environment variables:** Run `biodome config env local` for
  the local target, or export the listed variables in your shell.
- **Port in use:** Run `biodome status local` first. An already-running
  environment may own the port. If another application owns it, choose a
  different host port or stop that application before starting Biodome.
- **Docker connection failed:** Run `docker info` in the same terminal.
  If it fails, check `docker context show` and make sure the selected Docker
  engine is running and accessible to your user.

After fixing a problem, rerun `doctor`. For an environment that's already
running, use `biodome status local` to check service health.

## Concepts

- **Primitives:** The building blocks you add to a biodome. `process`, `hook`, `language`, `package`, `tool`, `service`.
- **Plan:** The intermediate representation of your environment. Each feature contributes to it.
- **Applications:** Implicit modules in `.biodome/apps/` that expand a local app or npm-distributed recipe into ordinary primitives.
- **Features:** JavaScript modules in `.biodome/features/` that export a default function receiving the biodome context and extend the base plan after applications.
- **Services:** Backing dependencies declared in `.biodome/services.mjs`. Built-in Postgres and Redis run ephemerally as supervised processes inside the dev container.
- **Targets:** Named runtime selections in `.biodome/targets/`. Local targets can use Docker Compose, Docker Sandboxes, or Firecracker microVMs (`microvm`) for hardware-isolated, copy-on-write sandboxes. See [Local microVM runtime](design/10-microvm-runtime.md).
- **Actions:** On-demand command hooks in `.biodome/actions/`, with input, intent, outputs, timeout, and cleanup policy. See [Environment actions](actions.md).
- **Profiles:** Named feature selections and environment overrides in `.biodome/profiles/`, selected with `--profile`. See [Environment profiles](profiles.md).

## MCP (Model Context Protocol)

Biodome can serve an MCP endpoint that exposes sandbox information, process logs, service health, and action tools to AI agents. Enable it by adding `"mcp": { "enabled": true }` to your `.biodome/config.json`. See [Processes and hooks](processes.md#built-in-mcp-server) for details.

```bash
biodome config validate  # confirm the config is valid
biodome up local         # starts the local target + MCP server
```

## Event capture

Every lifecycle command (`build`, `up`, `down`, `exec`, `restart`, `status`, `ps`, `logs`, `config validate`) captures a structured, append-only event log by default. Target-scoped commands write to `.biodome-build/targets/<target>/logs/events-<runId>.jsonl`; target-less commands write to `.biodome-build/logs/events-<runId>.jsonl`. Pass `--no-events` to disable. Events include every plan load, generated file, hook, and runtime operation with timing. Files rotate before exceeding 10 MB, and each log directory retains its newest 100 event files.

```bash
biodome build local
biodome --no-events build local
biodome events
biodome events --run <runId>
biodome events --limit 50
```

Queries return at most 100 events by default and accept up to 1,000 with `--limit`. Run-filtered queries address only the matching run files; unfiltered queries also read rotated segments of the newest files. If a historical JSONL line is malformed, the command reports its filename and line number while returning valid events from other lines.

## Documentation

- [File layout](file-layout.md)
- [Applications and app recipes](apps.md)
- [Computer-use recipe](recipes/computer-use.md)
- [Deploying to AWS ECS](aws-ecs.md)
- [Primitives](primitives.md)
- [Processes and hooks](processes.md)
- [API reference](api.md)
- [Examples](examples.md)
- [Environment actions and branch sessions](actions.md)
- [Named environment profiles](profiles.md)
- [Active design and implementation plans](design/README.md)
