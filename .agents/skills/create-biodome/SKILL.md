---
name: create-biodome
description: Create, update, or troubleshoot a project's .biodome/ development environment using the Biodome npm CLI. Use when asked to set up a Biodome, onboard a repository, add local services or processes, or make a project's tests runnable as Biodome actions.
---

# Create a Biodome

Work in the target repository. Deliver a working configuration and the commands
to reproduce your checks. Keep the first setup small enough to verify.

## 1. Identify the project's actual workflow

- Read project instructions, onboarding docs, CI jobs, manifests, lockfiles,
  version pins, and existing container definitions. Use example env files for
  variable names. Never print secrets or copy credentials into configuration.
- Identify the workspace root, runtime versions, dependency manager, backing
  services, startup commands, ports, readiness checks, and a finite test command.
  For monorepos follow the workspace scripts used by CI.
- Inspect existing `.biodome/` files and imported helpers **before running the
  CLI**. JavaScript configuration executes on the host even during validation.
  For untrusted code, stick to static review until trust is established.
  If the project uses only `biodome.toml`, preserve its native Blood workflow;
  these instructions cover the npm CLI.
- Resolve choices from the repo. Ask only about consequential unknowns, such
  as which of several independent applications to bring up.

## 2. Scaffold once

Use the project's pinned `biodome` CLI when available. Otherwise use Node.js
22+ and substitute `npx @kotarcreative/biodome` for `biodome` below.
Check `--help` for the installed version.

In a new project run `biodome init` from the repository root. Use `init --bare`
when you need to supply the runtime declarations yourself. If `.biodome/`
already exists, edit it in place. Preserve existing targets and user changes.
Default to `local` (Docker Compose) for a new setup.

## 3. Adapt the generated files

Review `features/auto-detect.mjs` if generated. Edit existing declarations to avoid duplicate
languages, services, processes, and ports. The examples below assume Node 22,
npm, a web server on port 3000, and an `npm test` script. Replace or omit
each assumption according to the repository.

```js
// .biodome/features/web.mjs
export default function web(ctx) {
  ctx.addLanguage("node", { version: "22", packageManager: "npm" });
  ctx.addProcess({
    name: "web",
    command: ["npm", "run", "dev"],
    port: 3000,
    healthCheck: { type: "http", url: "http://localhost:3000/health" },
  });
}
```

- `addLanguage` derives installs from manifests. Avoid redundant install hooks.
  For example, a Python feature can declare `ctx.addLanguage("python", { version: "3.12" })`.
- Use `addProcess` for long-running servers only. Check that the process binds
  the expected interface and that the probe URL exists. Skip the server for a library.
- In `.biodome/services.mjs`, use `ctx.addService("redis")` or
  `ctx.addService("postgres", { databases: [{ name: "app" }] })` inside the
  default exported function when required. Match the app's connection settings.
  Reference PostgreSQL passwords in the service options with
  `users: [{ name: "app", password: { env: "DATABASE_PASSWORD" } }]`.
  Data is ephemeral by default. Keep migrations and seeds scoped to local data.
- Use `addHook` for required, repeatable lifecycle steps. Put on-demand checks
  in `.biodome/actions/`, one action per file. The filename supplies the name.

```js
// .biodome/actions/test.mjs
export default function test(ctx) {
  ctx.addAction({
    intent: "Run the project test suite once",
    command: ["npm", "test"],
    timeout: "10m",
    cleanup: "always",
  });
}
```

Use the project's non-watch test invocation. Declare outputs only for files
the command produces. For other options consult the matching version of the
[primitives](https://github.com/kotarCreative/biodome/blob/main/docs/primitives.md)
and [actions](https://github.com/kotarCreative/biodome/blob/main/docs/actions.md)
guides. Never edit `.biodome-build/` directly.

## 4. Verify and hand off

Substitute the actual target and action names. Skip action commands if there
is no action.

```sh
biodome config validate
biodome target validate local
biodome plan local test --json
biodome doctor local
```

Fix configuration errors and rerun the failed checks. If the installed CLI
lacks `doctor`, check Docker and Compose availability directly.

When local execution is appropriate, check `biodome status local` for an
existing deployment and `biodome ps local` for its processes.
On an unused local target run `biodome run local test` for the action, or
`biodome up local` for a server and verify its health. Use `biodome down local`
to clean up a target you started unless asked to leave it running. Avoid
disrupting existing sessions or deploying cloud targets during a smoke test.

If the user wants ongoing agent instructions, `biodome generate agents.md`
writes the root `AGENTS.md` unconditionally. Only run it when that file is
absent. Otherwise merge the verified commands into the existing instructions
by hand, preserving project rules.

Review the diff, including ignore files. Ensure the intended `.biodome/`
files can be tracked and `.biodome-build/` is ignored. Report changed files,
required variable names, exact start/test/stop commands, and which checks
passed or were blocked. Distinguish successful validation from a live run.
