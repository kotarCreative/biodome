# Plan 11: Disposable parallel actions

Status: in progress. Priority: P1.

## Objective

An external agent can run several bounded actions against one checkout using
independent microVMs, retrieve each result and its evidence, and release resources.
Persistent development sessions and feature-writing are not part of this phase.

## First slice

- Add `biodome run <target> <action> --isolated` for the microVM provider.
- Require an explicit prior `biodome build <target>`. Runs consume that immutable
  manifest without rendering, rebuilding, or touching the target's running state.
- Allocate a unique sandbox and output/state directory per run; use ephemeral
  host ports unless the caller deliberately pins one.
- Always attempt cleanup, including partial startup and Effect interruption.
  Keep failed cleanup state for diagnosis/retry; collect failure evidence before stop.
- Fix the runtime's network-process leak and create-failure rollback.
- Test concurrent runs, command failure/timeout, startup failure, and interruption.

Implemented and verified for this slice. The opt-in live integration fixture
executes concurrent check/HTTP-QA commands, failure and timeout negative controls,
real artifact retrieval, and teardown on Firecracker. It uses bare Alpine and
bypasses Docker conversion only; it is not the browser-QA acceptance proof.

Existing non-isolated actions and persistent `up`/`exec` workflows keep their
current behavior. `--isolated` overrides the action's cleanup policy to `always`.

## Remaining milestone work

- Immutable source capture: current upload copies the checkout, not a Git-pinned
  archive. Use a dedicated checkout kept unchanged during concurrent runs for now.
- Cross-process admission limits/queueing and abandoned-run recovery after SIGKILL.
- Bounded guest output and live microVM output streaming.
- Agent-facing cancellation/status by run ID and durable cancellation outcomes.
- Trusted host configuration separated from untrusted PR code and restricted secrets.
- Live parallel PR-check and browser-QA acceptance fixtures, including negative controls.

Do not claim the full milestone or hostile-PR safety from this first slice.

## First-slice verification — 2026-10-24

- Biodome `npm run check`: formatting, lint, types, and 897 unit/contract tests passed.
- Biodome `npm run build`: passed.
- Biodome `npm run test:integration`: 11 passed; AWS live proof and the two
  opt-in microVM tests skipped by default.
- `npm run microvm:test:integration`: 2 passed against a fresh guest agent/rootfs
  and real KVM, using only the bundled binary/assets without path overrides.
- Package install test: passed; native source/build scripts are included and
  downloaded binaries/generated assets are excluded.
- Native runtime `npm run microvm:test` (Go module in `runtime/microvm/`): passed.
- Native runtime `npm run microvm:smoke`:
  four concurrent forks, listener release, and failed-create rollback passed.

Primary implementation: `src/core/isolated-action.ts`, `src/core/task-runner.ts`,
CLI/workflow option wiring, run-scoped state support and microVM stop error
propagation. Runtime fixes cover VM/network ownership records, idempotent removal,
failed-create rollback, workspace-root ownership and process-group timeout cleanup.
Tests cover concurrency, evidence, cleanup failure, partial startup, interruption,
provider preflight, and real microVM execution. Remaining acceptance work is listed
above; this is not a complete milestone report.

## Repository ownership

All implementation, guest code, native tests and benchmarks are owned by this
Biodome repository under `runtime/microvm/`; the TypeScript driver resolves the
local binary without another checkout or a `PATH` installation. Root npm scripts
build and test the native runtime. Go source and scripts ship with the package;
downloaded binaries and generated VM assets remain ignored local files.
