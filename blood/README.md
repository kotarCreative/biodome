# Biodome in Blood

This experimental native CLI reads a declarative project file and manages
environments. It also exposes low-level Firecracker commands. It runs
alongside the TypeScript workspaces. The TypeScript `microvm` driver uses
the [Blood microvm executable](microvm/README.md) and the same guest agent.

## Try it

From this directory on x86-64 Linux with Docker, Make and Python 3.11+,
use the [isolated build](BUILD.md) and run the local binary explicitly:

```sh
make toolchain
make docker-image
make docker-core
make test-core
bin/biodome validate examples/air-sentry/biodome.toml
bin/biodome plan examples/air-sentry/biodome.toml smoke
bin/biodome plan examples/air-sentry/biodome.toml smoke --target sandbox
bin/biodome resolve examples/air-sentry/biodome.toml --action smoke
```

The [Air Sentry example](examples/air-sentry/biodome.toml) describes a Vite
frontend. The smoke action selects the QA profile, so its plan should set
`VITE_CONVEX_URL` to `http://127.0.0.1:3210`. Switching the target from
`local` to `sandbox` changes the runtime from Docker Compose to Firecracker
while keeping the command, profile and evidence paths the same.

## From configuration to an action

`validate` checks the project. `plan` shows a compact action summary.
`resolve` includes the recipe declarations, processes, action inputs and
outputs selected for the environment. All three commands are read-only.

In an application checkout, use `.biodome/biodome.toml` as the entry point.
The example above is a configuration fixture: it refers to files that live
in Air Sentry. Running the action requires a checkout with the application
sources, lockfile, generated Convex bindings and QA scripts.

```sh
# From a configured application checkout with the native CLI on PATH:
biodome build local --profile qa
biodome up local --profile qa
biodome status local --profile qa
biodome exec --target local --profile qa -- id
biodome down local --profile qa

# An action owns its own environment and collects the declared evidence.
biodome run smoke --target local
```

For Compose, `run` builds a separate project, waits for service health,
executes the action, copies its declared outputs and tears down the project.
Look under `.biodome-build/targets/<target-key>/artifacts/<run-id>/` for
files at their original workspace-relative paths. Collection also runs
after a nonzero exit. A timed-out command returns 124; missing evidence or
failed cleanup makes an otherwise successful run fail. The planner can
describe other cleanup policies, but execution requires `cleanup = "always"`.

### Development databases

The [services example](examples/services/.biodome/biodome.toml) uses two
in-environment services and a web process. From `blood/`:

```sh
cd examples/services
../../bin/biodome run check --target local
../../bin/biodome run check --target sandbox
```

The second command requires the Firecracker setup below. The web process
writes a row to PostgreSQL and copies its value into Redis at startup.
The action checks the HTTP response and writes a structured result.

```toml
[services.postgres]
user = "app"
database = "example"

[services.redis]
port = 6380
```

PostgreSQL defaults to user and database `postgres` on port 5432.
Redis defaults to 6379. Applications receive `PGHOST`, `PGPORT`, `PGUSER`,
`PGDATABASE`, `DATABASE_URL` and `REDIS_URL` for the corresponding services.
Both services listen on environment loopback only. They run under the same
unprivileged account as the application. PostgreSQL trusts local connections;
use this setup only for disposable data within a trusted development workload.
Stopping the environment discards the data.

### Direct action secrets (trusted workloads only)

Declare the **names** of required environment variables on the action that
uses them. Supply their values through the worker's environment or a secret
manager when invoking `run`.

```toml
[actions.integration]
command = ["npm", "run", "integration"]
secrets = ["QA_API_TOKEN"]
```

`resolve` shows the requested names without reading their values. Direct
injection is disabled by default. For a trusted workload only, authorize the
exact names in `BIODOME_ALLOW_DIRECT_SECRETS` on the worker, scoped to the
invocation. For example, with a short-lived test token already in the worker
environment:

```sh
BIODOME_ALLOW_DIRECT_SECRETS=QA_API_TOKEN biodome run integration --target sandbox
```

The allowlist is comma-separated and has no wildcard. Execution requires
nonempty values. **The action can read the real credential.** This is not a
credential proxy. Do not authorize this for untrusted agents or repositories.
Keep values out of `[profiles.*.env]`,
command arguments, action input and the build context: those can appear
in plans, images and other generated files.

Review the configuration and the action code before supplying credentials.
An action can print, store or transmit any value it receives. Its output,
result and collected files are not automatically redacted. Use short-lived,
least-privilege credentials, and avoid exposing unrelated credentials in
the worker environment.

The allowlist applies to project actions. Low-level VM commands grant
direct worker access: `biodome vm exec NAME --env-from-host QA_API_TOKEN -- COMMAND`
reads the value from the machine running `biodome-client` without this gate.
With `vm --ssh`, that is the remote worker. The SSH client does not send
your local environment. Manual `vm snapshot` captures VM memory; do not
snapshot a VM that has handled credentials. Project templates are prepared
before action secrets are supplied. Keep secrets out of Docker image `ENV`
as well, since the importer preserves image configuration.

### Structured action results

An action can declare a short description, JSON inputs and a file for its
machine-readable result. The planner includes the result path in `outputs`.
Use either `input` or the `baseUrl` shorthand in an action.

```toml
[actions.grade]
command = ["node", "scripts/grade.mjs"]
intent = "Check the candidate against the QA fixture"
input = "{\"suite\":\"qa\"}"
result = "qa/result.json"
```

The script creates the parent directory and writes a JSON document to
`BIODOME_ACTION_RESULT`, an absolute guest path. For example:

```js
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

const path = process.env.BIODOME_ACTION_RESULT;
mkdirSync(dirname(path), { recursive: true });
writeFileSync(path, JSON.stringify({
  runId: process.env.BIODOME_RUN_ID,
  result: { passed: true },
}));
```

After collection and cleanup the engine writes
`.biodome-build/targets/<target-key>/receipts/<run-id>.json`. The receipt
records the exit code, duration, artifact directory and output metadata.
Configured results must be at most 64 KiB, contain the current run ID and
have an object-valued `result`. A missing or invalid document records
`resultError` and fails an otherwise successful action. A nonzero action
exit code is preserved.

### Running actions in Firecracker

After [building the guest and staging its kernel](BUILD.md#host-runtime),
set `TMPDIR` and `MICROVM_HOME` to separate short, private directories
(mode 0700). Use a disk-backed `TMPDIR` of at most 20 characters to avoid
falling back to `/tmp` during image import. Allow space for Docker layers,
an unpacked filesystem, an ext4 image and a 4 GiB memory snapshot per template.

```sh
biodome prepare sandbox --profile qa
biodome run smoke --target sandbox
```

By default `run` works without a separate `prepare`. It rebuilds through Docker's
layer cache, checks the image ID and validates the template before forking.
This picks up source changes. The sandbox uses two vCPUs and 4096 MiB of
RAM. It starts the processes listed in `requires` and collects evidence under
`.biodome-build/targets/<target-key>/runs/<run-id>/artifacts/`.

### Keeping a Firecracker environment running

Use the same project directory, target, profile and `MICROVM_HOME` across
calls. For example, from the [services project](examples/services/):

```sh
biodome up sandbox --profile qa
biodome status sandbox --profile qa
biodome exec --target sandbox --profile qa -- redis-cli -p 6380 GET answer
biodome exec --target sandbox --profile qa -- psql -At -c 'SELECT id FROM example'
biodome down sandbox --profile qa
```

`up` reuses a healthy VM and its writable state. `status` returns JSON.
`exec` runs inside `/workspace` as the unprivileged `biodome` user.
Guest loopback ports are accessible from inside the VM. For a fresh copy
of the source, run `down` before `up` and omit `BIODOME_TEMPLATE`.
`down` discards guest changes, so copy out any evidence first. The
`run` command always uses a separate disposable fork, even when a
persistent VM is running.

### Reaching a guest web server

After `up`, run this in a second terminal on the worker:

```sh
biodome forward web --target sandbox --profile qa --port 8182
```

For the services example, open `http://127.0.0.1:8182/` on the worker.
The foreground relay maps the selected application process to the worker's
IPv4 loopback interface. Omit `--port` to use the process's guest port.
Choose a host port from 1024 through 65535. The relay rejects built-in
database services and reserved guest ports 5000–5002. Other local users
on a shared worker may be able to reach a loopback listener.

Stop forwarding with Ctrl+C to keep the VM running, or use `down` to stop
the VM as well. Starting an action does not open a listener. Forwarding
does not provide outbound network access or substitute credentials.

### Reusing a snapshot for independent checks

```sh
biodome parallel typecheck test --target sandbox --profile qa --jobs 2
```

Use independent actions that can start from the same source tree. Each
action gets a separate writable VM and evidence directory. A file written
by one action is unavailable to its siblings. `--jobs` limits simultaneous
VMs: three jobs can use six vCPUs and 12 GiB of guest memory. Limit jobs
on smaller workers. The example's `smoke` action already runs typechecking
and unit tests, so adding it to this command would repeat those checks.

Supply both `--target` and `--profile`. The default job count is the number
of actions, capped at eight. The final stdout line contains JSON with a
`results` array in the order you specified, including each action's
`exitCode` and `durationMs`. The CLI waits for every action and returns
the first failure in that order.

For repeated runs against a fixed checkout, `prepare` prints a final
`BIODOME_TEMPLATE=/absolute/path` line. Pass that value only to commands
that should deliberately reuse the frozen source and dependencies:

```sh
BIODOME_TEMPLATE=/absolute/path biodome run smoke --target sandbox --profile qa
```

Use the same project, target and profile. Omit the variable after editing
source files to pick up changes. Treat snapshots as trusted executable
content and keep their parent directory private.

### Inspecting and pruning templates

Removing a fork keeps its template under `$TMPDIR/biodome-sandbox-<uid>/`.
Use the same worker account and `TMPDIR` as the original `prepare`:

```sh
biodome cache ls --json
biodome cache prune --older-than 168
# After reviewing the preview, apply the same age threshold:
biodome cache prune --older-than 168 --apply
```

The age threshold is in hours. Zero includes every eligible template.
Pruning skips locked templates and ones with live backing-file references.
An idle SDK handle alone does not keep a snapshot in use. After pruning,
call `prepare` again before using a removed template. Docker images and
build caches are managed separately. See the [cache rules](images/README.md).

To run the application acceptance suite against KVM, use
`AIR_SENTRY_TARGET=sandbox make -C blood test-air-sentry` from the repository
root with the same worker settings.

The engine builds and executes project code. Use a trusted checkout and a
disposable worker account. Keep credentials out of the build context and
configuration. Setting the QA Convex URL to loopback does not restrict
network traffic at the provider level.

### Calling Core from TypeScript

The experimental `@kotarcreative/biodome-core/native` export wraps a
separately built CLI. Supply absolute paths to a trusted installation and
project checkout. The client launches one process per operation.

```ts
import { createNativeBiodome } from "@kotarcreative/biodome-core/native";

const project = createNativeBiodome({
  binaryPath: "/opt/biodome/bin/biodome",
  projectRoot: "/work/air-sentry",
});
const plan = await project.resolve({ action: "smoke", target: "local" });
const result = await project.run(plan.action, { target: plan.target });
if (result.exitCode !== 0) {
  console.error(result.stderr);
  process.exitCode = result.exitCode ?? 1;
}
```

`resolve` throws on failure. Check `exitCode` on execution results and use
`stdout` and `stderr` for text diagnostics. Keep binary evidence in declared
output files. This adapter does not install or download binaries.

For a Linux KVM worker, keep a template handle across operations:

```ts
const template = await project.prepareTemplate({ target: "sandbox", profile: "qa" });
const checks = await template.parallel(["typecheck", "test"], { jobs: 2 });
if (checks.exitCode !== 0) throw new Error(checks.stderr || checks.stdout);

await template.withEnvironment(async (vm) => {
  const version = await vm.exec(["node", "--version"]);
  if (version.exitCode !== 0) throw new Error(version.stderr.toString());
  console.log(version.stdout.toString().trim());
});
```

`template.run()` and `template.parallel()` apply the action configuration.
`vm.exec()` is a low-level guest command and returns bytes. `withEnvironment`
removes its fork even if the callback throws. A manual `template.fork()`
must be paired with `await vm.destroy()` in a `finally` block. Neither
operation removes the shared template.

## Configuration scope

The [configuration parser](core/config.blood) and [planner](core/planner.blood)
implement a subset of TOML. Use the example as the
schema: named target, process, recipe and action tables, profile environment
tables, quoted string values, integer ports and string arrays. Use a command
array even for commands without arguments. Recipe sources are declarations;
the planner does not fetch their contents.

The renderer supports `biodome/node@20`, `biodome/node@22` and
`biodome/node@24` with an npm lockfile and optionally
`biodome/computer-use@1` for Chromium. It builds a single `workspace`
service that runs as `biodome` (UID 1000). Source files are copied into
the image at build time. Rebuild after editing them. Interactive environments
publish declared ports on loopback; action runs publish no host ports.
Compose project names separate the generated image tags.

Planning is read-only. It does not load JavaScript configuration, read
`.env.local`, install recipes, start a VM, or run the command. References to
Air Sentry scripts describe paths in that checkout. They are not needed here
to inspect the plan. Profile values appear in JSON output; use test values
and keep secrets out of the file.

## Firecracker

`bin/biodome vm` locates its helpers next to the executable. The Blood
host controls the Firecracker process through its Unix API socket. The
Blood client sends commands over vsock to the agent inside the guest.
This interface takes explicit VM names and arguments. It does not execute
the planner's JSON or automatically apply a project's configuration.

| Command group | Component |
| --- | --- |
| `create`, `snapshot`, `fork`, `ls`, `rm` | `bin/biodome-host` |
| `ping`, `ready`, `probe`, `exec`, `push`, `pull` | `bin/biodome-client` |

Use a private, short `MICROVM_HOME` separate from any Go runtime state.
Use only trusted guest images and test inputs. A snapshot can contain
credentials, command history and application data. Keep the backing disk
and snapshot available until all forks have stopped.

After [building the host and guest](BUILD.md#host-runtime) and exporting
`MICROVM_ASSETS` and `MICROVM_FIRECRACKER`, try a disposable guest from `blood/`:

```sh
MICROVM_HOME="$(mktemp -d)" || exit 1
export MICROVM_HOME
bin/biodome vm create base --mem 256 --vcpu 1
bin/biodome vm exec base -- sh -c 'echo prepared > /workspace/state'
bin/biodome vm snapshot base --out "$MICROVM_HOME/snapshot"
bin/biodome vm fork trial --snapshot "$MICROVM_HOME/snapshot"
bin/biodome vm exec trial -- cat /workspace/state
bin/biodome vm rm trial
bin/biodome vm rm base
bin/biodome vm ls --json
```

Snapshotting stops the source. After confirming the VM list is empty, remove
the disposable directory printed by `echo "$MICROVM_HOME"` to release the
snapshot files. `make test-vm` runs a similar check with automatic cleanup.

The [image helper](images/README.md) prepares a local Docker image as a
Firecracker template. Keep the template at its original absolute path while
using its snapshot. The TypeScript driver and `bin/microvm create --network`
support host-enforced proxy allowlists. TOML sandbox actions stay offline.
Use `bin/biodome vm probe NAME --port 8080` to check a guest TCP service.
Guest command requests on a single VM are serialized. The
[guest notes](guest/README.md) describe the agent protocol and its limits.

### Remote execution over SSH

The Blood CLI uses the system OpenSSH client. Firecracker runs on a Linux
worker with KVM. The remote client needs only `biodome` and `ssh`; the worker
needs the host and client helpers as well. Python is used for developer tests
and benchmarking only. The current native build targets Linux x86-64.

Configure a trusted SSH alias such as `biodome-worker` with its user, port,
identity and verified host key. Give `--ssh` the alias alone. Each invocation
below opens an SSH session. Guest arguments travel as JSON on standard input.

```sh
bin/biodome vm --ssh biodome-worker create demo --mem 256 --vcpu 1
bin/biodome vm --ssh biodome-worker exec demo -- uname -a
bin/biodome vm --ssh biodome-worker rm demo
```

Configure the worker's noninteractive SSH environment so `biodome` is on
`PATH`, the sibling binaries are installed beside it and `MICROVM_ASSETS`,
`MICROVM_FIRECRACKER` and `MICROVM_HOME` point to worker-local paths.
Use a dedicated trusted account with a private state directory. The protocol
grants the privileges of the CLI, including access to worker files. Guest
networking and the SSH management connection are independent.

For multiple operations, `bin/biodome vm --ssh biodome-worker session`
keeps one connection open until EOF. Send one JSON object per line:

```jsonl
{"argv":["create","trial","--mem","256","--vcpu","1"]}
{"argv":["exec","trial","--","true"]}
{"argv":["rm","trial"]}
{"argv":["ls","--json"]}
```

Each response has an integer `exit` and base64-encoded `stdout` and `stderr`.
Use `bin/biodome vm session` for the same protocol on a local worker. Clients
without a native Blood build, including macOS and Windows, can access the
protocol with `ssh -T biodome-worker biodome vm session` using OpenSSH alone.

Each request still incurs a round trip, so use a nearby worker for
latency-sensitive workloads.
`push` and `pull` refer to paths on the worker. Stage inputs there first.
Closing the session does not destroy named VMs; explicitly remove them
even when a command fails. On a lost connection, check `vm ls --json` on
the worker before deciding whether to repeat an operation.

A session reuses the transport. Each `exec` starts a separate guest process;
working directory and environment overrides apply to that command only.
The client returns stdout and stderr as separate byte strings after exit.
There is no interactive terminal, live output streaming or concurrent
execution within one session.
