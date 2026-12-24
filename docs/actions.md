# Environment actions

Biodome creates environments from small files. An action is an on-demand command
hook in that environment, not an agent workflow. Your agent stays outside and
chooses what to invoke; Biodome does not install agents, select models, or manage
prompts and conversations.

Use [profiles](profiles.md) to run the same action against different named setups
without editing its checks or target infrastructure.

## Declare an action

One file in `.biodome/actions/` declares one action. The filename is its name.

```javascript
// .biodome/actions/e2e.mjs
export default function e2e(ctx) {
  ctx.addAction({
    command: ["node", "scripts/e2e.mjs"],
    intent: "Check the branch's checkout journey against the running application",
    input: { journey: "checkout", viewport: "desktop" },
    outputs: ["results/e2e.json", "results/checkout.png"],
    timeout: "10m",
    cleanup: "always",
  });
}
```

## Network policy

Actions declare outbound and inbound networking independently. Omitting a list
means that direction is off.

```javascript
ctx.addAction({
  command: ["npm", "test"],
  intent: "Run the suite against the candidate branch",
  network: {
    egress: ["registry.npmjs.org:443", "*.githubusercontent.com:443"],
    ingress: [{ port: 3000, wait: true }],
  },
});
```

- `egress` entries are `host`, `host:port`, `*.domain[:port]`, or CIDR. `["*"]`
  allows every public destination. Cloud metadata and private ranges stay
  blocked unless an explicit IP or CIDR allows them.
- `ingress` forwards a host TCP port into the guest. It binds loopback by
  default; `hostPort` pins the host port and `wait` blocks startup until the
  guest port accepts. Use `bind: "0.0.0.0"` deliberately.
- Target options can declare a baseline `network`; task entries are added, never
  removed.
- `biodome plan <target> <action> --json` shows the resolved policy before
  anything starts. Unsupported combinations fail preflight for the provider.

The local microVM runtime proxies egress over vsock and enforces the allowlist
on the host, so the guest never gets a raw route. Docker Compose and ECS cannot
disable networking or enforce destination lists; they reject policies they
cannot honor.

The command receives these environment variables:

| Variable                 | Value                                                  |
| ------------------------ | ------------------------------------------------------ |
| `BIODOME_ACTION_NAME`    | The action filename without its extension              |
| `BIODOME_ACTION_INTENT`  | Why the action is running                              |
| `BIODOME_ACTION_INPUT`   | JSON object with invocation input                      |
| `BIODOME_ACTION_OUTPUTS` | JSON array of expected workspace-relative output paths |

For example, `scripts/e2e.mjs` can read
`JSON.parse(process.env.BIODOME_ACTION_INPUT)`. The script owns input semantics
and writes the declared files. Biodome passes metadata as argv/environment data;
it never substitutes input into shell source. Scripts must preserve that boundary
and must not `eval` untrusted input.

`command` and a nonblank `intent` are required. Input defaults to `{}`, outputs to
`[]`, timeout to `20m`, and cleanup to `never`. JSON input is limited to 64 KiB;
intent is limited to 16 KiB. Outputs are explicit relative paths, not globs.

```bash
biodome plan local e2e --json
biodome run local e2e --input '{"journey":"guest-checkout"}' \
  --intent "Verify the regression fix" --json
```

`--input` shallow-merges into defaults. `--intent` replaces the declared intent.
`--output results/e2e.json results/checkout.png` replaces the output list; the
command must honor the new paths. Planning validates the action and target without
starting resources. Running normally builds and starts the environment if necessary, or
reuses a running target. Required services/processes and provider compatibility
are checked before execution.

Declared files are collected under
`.biodome-build/targets/<target>/artifacts/<runId>/`. Successful runs require all
declared files. Failed and timed-out commands attempt every file independently,
before cleanup, preserving available evidence and the original command failure.
Write evidence incrementally: a terminated script cannot run its finalizer. Clear
or replace old workspace outputs at the start of each invocation to avoid stale
evidence. Per-run destination directories prevent later collections overwriting
earlier evidence; they do not prove when a source file was created.

`--json` returns bounded stdout/stderr, artifact paths, timing, and the run record
on success. On failure it returns a JSON error with run ID, log path, command exit
code (when available), and collected artifacts, alongside a nonzero CLI exit.
`cleanupFailed` is separate from the QA outcome: callers must inspect it even when
the checks pass. `never` preserves the environment; `always` cleans up on success
and failure; `on-success` preserves failed environments.

Input, intent, command arguments, and output contents are not secrets. They may
appear in explicit plan output or generated configuration; `--json` command output
can contain sensitive application data. Use `addEnv()` references for credentials,
test accounts, and appropriate retention controls for results.

## Structured results without a workflow wrapper

Declare `result` when a caller needs a machine-readable answer from an ordinary
command, rather than just its exit status and artifact filenames:

```javascript
// .biodome/actions/validate.mjs
export default function validate(ctx) {
  ctx.addAction({
    command: ["node", "scripts/validate.mjs"],
    intent: "Investigate the supplied bug report against this branch",
    input: { report: "" },
    result: "qa/result.json",
    outputs: ["qa/before.png", "qa/after.png"],
    timeout: "2m",
    cleanup: "always",
  });
}
```

The project owns `scripts/validate.mjs`: it may run deterministic checks, invoke
an agent, or drive a browser. Biodome does not interpret reports, choose models,
or supply a reasoning loop. The result contract also works for performance
measurements, build summaries, and other command results.

The command receives `BIODOME_RUN_ID`, `BIODOME_WORKSPACE` (`/workspace`), and
`BIODOME_ACTION_RESULT` (the **absolute** guest filename of the declared result).
Write a JSON document with the current run ID and a result object:

```javascript
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

// After performing the actual checks and writing the declared screenshots:
const resultPath = process.env.BIODOME_ACTION_RESULT;
mkdirSync(dirname(resultPath), { recursive: true });
writeFileSync(
  resultPath,
  JSON.stringify({
    runId: process.env.BIODOME_RUN_ID,
    result: {
      verdict: "reproduced",
      expected: "Password recovery",
      observed: "Account creation",
      evidence: ["qa/before.png", "qa/after.png"],
    },
  }),
);
```

`ActionResultDocument` is exported as a TypeScript type from the package root.
The result object is application-owned JSON; Biodome assigns no meaning to its
keys or verdict. For example, successfully reproducing a bug can be a successful
validation command with exit code 0. An installation failure should not be
reported as a reproduced application bug.

```bash
biodome run local validate --input '{"report":"Forgot password opens signup"}' --json
```

The JSON response includes the command's object directly under `result`, alongside
the existing `exitCode`, `artifacts`, `run`, and `cleanupFailed`. The durable run
record and `action.result` event also include it. Result contents never override
execution status, lifecycle fields, cleanup status, or artifact requirements.

The result file is automatically a required output, even with a CLI `--output`
override, and is collected only once if also listed in `outputs`. It must be a
regular UTF-8 JSON file of at most 64 KiB with at most 64 nesting levels. Invalid,
missing, or stale-run results fail an otherwise successful command. Biodome reads
the collected per-run copy, rejects symlinks, and requires `runId` to match the
invocation. This catches a previous invocation's report; it is not an attestation
that a child report is true or that its referenced screenshots are fresh.

On command failure or timeout, a valid partial result is still returned after
best-effort collection. A malformed partial result adds `resultError` without
hiding the original command failure. Missing required evidence still fails the
run even when a valid result says `reproduced`. Write files incrementally and
clear old evidence before each invocation; an incomplete run's JSON is not proof
of a completed investigation. Result contents can contain sensitive data and are
returned to the caller and persisted in artifacts/run records.

### Lifecycle timings

Action responses, failure JSON, run records, and `action.result` events include
`timings`: `prepareMs`, `executeMs`, `collectMs`, `cleanupMs`, and `totalMs`.
Preparation includes deployment checks/build/start; execution includes follow-up
validation commands. `durationMs` now equals `totalMs`, **including cleanup**.
These are executor-wide timings: they exclude CLI configuration/preflight and
any external controller activity outside this action. They do not measure model
usage or costs. Commands may put their own measurements inside `result`.

### Interruption and cleanup

The CLI handles SIGINT/SIGTERM by interrupting its Effect and waiting for
finalizers. Actions attempt available evidence before teardown. `cleanup: "always"`
and isolated actions attempt cleanup; `never` and `on-success` preserve the
environment on interruption. Interrupted action records retain the distinct
`outcome: "interrupted"`, available result/artifacts, timings, and cleanup status.
`run --json` returns an interrupted response; the CLI exits 130 for SIGINT or 143
for SIGTERM. `--stream` records an interrupted `action.result` and `run.failed`.

This is best effort, not a watchdog: SIGKILL, host failure, or interruption before
a provider has persisted deployment state can still require manual recovery.
No background reaper is installed. Inspect the run/state and, for a persistent
target, use `biodome down <target>` with the same profile. A failed cleanup keeps
provider state for recovery and remains separate from the action's result.

## Disposable parallel actions (microVM)

Build the environment once, then let your external agent launch independent runs:

```bash
biodome build local
biodome run local review --isolated --json
biodome run local e2e --isolated --json
```

The two `run` commands can execute concurrently from the same checkout. Each gets
its own VM, workspace, network listeners, state, and artifact directory under
`.biodome-build/targets/<target>/runs/`. They consume the prebuilt image without
rebuilding or reusing/stopping a persistent `biodome up` environment.

`--isolated` currently requires the `microvm` provider and a successful prior
`build`. It overrides the action's cleanup policy to `always`. Evidence is collected
before teardown on command failure or timeout; cleanup failures are reported
separately and retain the run's state file. In-process cancellation/interruption
also attempts teardown, but SIGKILL or host failure still needs manual recovery.

The native runtime is implemented in Blood under [`blood/`](../blood/microvm/README.md)
(compatibility CLI at `blood/bin/microvm`), with external assets and historical
prototype benchmarks in `packages/core/runtime/microvm/`. From the Biodome root,
run `make -C blood toolchain docker-image` once, then `npm run microvm:build` and
`npm run microvm:rootfs` before building fresh images after a runtime or
guest-agent update; see [native setup](../packages/core/runtime/microvm/README.md).
The driver resolves `blood/bin/microvm` automatically in a source checkout;
installed npm packages require an absolute `BIODOME_MICROVM_BIN`. Use a clean,
private, short `MICROVM_HOME` separate from legacy Go state, and rebuild
images/templates after runtime or guest-asset changes. Docker images must be
available locally; image import never pulls. Prefer allocated host ports over pinned `hostPort` values when running
concurrently. There is not yet an admission queue or memory budget for fan-out.

The microVM driver uploads the current checkout by default. To reduce transfer
time, set `workspacePath` to a staged input directory or opt into
`workspaceExclude` in your target. Rebuild the native CLI with
`npm run microvm:build` before using exclusions.

```js
export default (ctx) =>
  ctx.useRuntime("microvm", {
    workspaceExclude: [".git", ".biodome-build", "node_modules"],
  });
```

Names like `node_modules` match at any depth. Paths containing `/` match
relative to the upload root. Use `**` for multiple path segments and a
trailing `/` for directories only. See the [native push options](../packages/core/runtime/microvm/README.md)
for details. Rebuild the guest rootfs and images to pick up the guest-side
ownership optimization.

Only omit dependencies if the image already provides them. Exclusions apply
to the workspace upload only: they do not remove files baked into the image
or control what Docker receives at build time. Keep the checkout unchanged
during the runs, or use a dedicated checkout of the desired revision.
Host-side configuration remains trusted JavaScript: do not load arbitrary PR
configuration or expose production credentials. Browser-QA acceptance and stronger
untrusted-PR boundaries remain follow-up work.

## Live event log for external agents

```bash
biodome run local e2e --stream > run.jsonl
# The first run.started record contains the run ID, before environment setup.
biodome events --run <runId> --after 0 --limit 1000 --json
```

`--stream` writes persisted events as JSON Lines to stdout, routing ordinary
provider progress to stderr. It requires event capture and cannot be combined
with `--json`. An external controller can consume it while the command runs;
Biodome does not start an agent or manage its reasoning.

Events have `runId`, monotonic per-run `sequence`, `timestamp`, `type`, `scope`, and
`data`. The log covers plan loading, Git HEAD and dirty-worktree metadata,
environment build/start, local provider output, action phases, stdout/stderr,
reported checks, artifacts, diagnostic log snapshots, cleanup, and final results.
`environment.ready` includes the selected image reference/digest when available.
`runtime.heartbeat` every five seconds indicates a live operation, **not progress**.
`action.result` records the QA exit and evidence; `run.completed` / `run.failed`
close the CLI operation. A failed assertion is never a completed runtime command.

Cursor pages return `events`, `nextSequence`, `hasMore`, `complete`, `outcome`,
`firstAvailableSequence`, `gap`, and parse diagnostics. Persist `nextSequence` and
poll again; keep draining while `hasMore` is true even if `complete` is true.
An empty page without a terminal record is not proof of completion. A retention
`gap` means the history is incomplete. Abrupt process termination can leave no
terminal event; there is no background daemon or automatic recovery.

### Optional script reports

Scripts can emit a single bounded JSON object after the literal prefix
`BIODOME_EVENT ` on a stdout or stderr line:

```javascript
console.log(
  "BIODOME_EVENT " +
    JSON.stringify({
      type: "check",
      name: "guest checkout",
      status: "passed",
      message: "Order confirmation displayed",
    }),
);
```

Allowed types are `progress`, `check`, and `artifact`. `message` is required
(maximum 4096 characters); optional `name` is limited to 256 characters, `status`
is `passed`, `failed`, `blocked`, or `skipped`, and `path` must be a safe relative
artifact path (maximum 1024 characters). Invalid reports remain ordinary logs and
produce `action.report.invalid`. Reports are untrusted child claims, marked
`reported: true`: they cannot forge lifecycle events, collect undeclared files,
or override the process exit code. Agents should inspect actual evidence too.

### Bounds and provider differences

- Output is UTF-8 framed, with 8192-character text frames and a 1 MiB retained limit per
  stream per instrumented operation; `runtime.output.truncated` makes drops explicit.
  Lines without a newline can be delayed until a frame fills or the process ends.
- Existing event-log retention is bounded: 10 MiB segments, five rotated segments,
  and a directory retention cap of 100 event files. Archive evidence externally
  if durable audit retention is required. Artifact files have no automatic expiry.
- Docker Compose captures startup container output and finite supervised-process
  log snapshots before cleanup. Managed application logs are not a continuous
  timeline; `biodome logs` remains the interactive follower.
- Docker Sandbox captures CLI/action output and finite process-log snapshots.
  ECS jobs currently return CloudWatch output after completion, not live output;
  remote failure evidence depends on the provider successfully uploading it.
- Known host credential values and common credential patterns are redacted from
  output events on a best-effort basis. This is not a DLP boundary: arbitrary guest
  secrets, raw terminal output, returned stdout/stderr, and artifacts can still be
  sensitive. Do not print credentials or use production accounts for QA.

See [public-repository QA trials](../examples/public-repo-qa/README.md) for a
controller that consumes live events, polls cursors, and verifies negative controls.

## Lifecycle hooks use the same contract

Existing hooks remain ordinary commands. They may optionally declare the same
input, output, and intent metadata:

```javascript
// .biodome/features/seed.mjs
export default function seed(ctx) {
  ctx.addHook({
    name: "seed-test-data",
    startOn: "start.pre",
    command: ["node", "scripts/seed.mjs"],
    intent: "Prepare throwaway accounts for QA",
    input: { fixture: "checkout" },
    outputs: ["results/seed.json"],
  });
}
```

The hook gets its own `BIODOME_ACTION_*` values, scoped to that command. Lifecycle
hook outputs describe expected files; they are not independently collected.
Include those paths in a named action's outputs if they should be returned.

## Performance testing

```javascript
// .biodome/actions/performance.mjs
export default function performance(ctx) {
  ctx.addAction({
    command: ["node", "scripts/performance.mjs"],
    intent: "Measure latency and throughput for the candidate branch",
    input: { durationSeconds: 30, concurrency: 5 },
    outputs: ["results/performance.json"],
    timeout: "5m",
    cleanup: "always",
  });
}
```

The project owns the performance tool and pass/fail thresholds. Compare branches
with the same target sizing, fixtures, and load; Biodome does not make a noisy
shared machine a controlled benchmark environment.

## Work on a branch without changing your checkout

Use Git worktrees rather than letting Biodome switch branches underneath you:

```bash
git worktree add --detach ../app-qa feature/checkout
cd ../app-qa
npx @kotarcreative/biodome run local e2e --json
```

Commit `.biodome/` to the branch before creating the worktree. Uncommitted files,
ignored `.biodome/.env`, and installed recipe dependencies are not copied; prepare
those in the new checkout as needed. Targets are scoped to the checkout path, so
two worktrees do not share container identities or cleanup ownership. Fixed host
ports can still conflict: stop the other environment or choose distinct ports.
Simultaneous actions against the same target in one checkout are not isolated
unless they use the microVM `--isolated` mode described above.

For an interactive session from that branch:

```bash
npx @kotarcreative/biodome up local --build
npx @kotarcreative/biodome shell local
# Exit the shell; the environment stays running.
npx @kotarcreative/biodome down local
```

`shell` currently supports Docker Compose, inherits terminal I/O, and runs as the
runtime user. Other providers reject it explicitly. An external agent can also
use `exec`, `logs`, `status`, and optional authenticated MCP access.

## Migrating from embedded agent tasks

- Remove `addOpencodeHarness`, `addPiHarness`, `addCodexHarness`,
  `addClaudeHarness`, and `addLlmProvider` declarations.
- Move `.biodome/tasks/<name>.mjs` to `.biodome/actions/<name>.mjs`.
- Replace `addTask({ harness, prompt, artifacts })` with
  `addAction({ command, intent, input, outputs })`.
- Keep languages, services, apps, processes, environment variables, and lifecycle
  hooks. Browser tooling remains available through `computerUse()`; its
  `manualQaTask()` agent-prompt helper was removed.
- Execution plans now use version 2. The package exposes `buildActionPlan()` and
  `ActionSpec`; older internal task/run terminology does not imply an embedded
  agent.

Deployment IDs now include the checkout path. Stop environments built by the old
version before upgrading; old deployment state is intentionally not silently
adopted by the new identity scheme.

Configuration and recipe modules are trusted host-side JavaScript. Neither a
worktree nor the word "sandbox" makes untrusted configuration safe to execute.
