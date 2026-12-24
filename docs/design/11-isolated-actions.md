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

## Real-application compatibility follow-up — 2026-10-24

Historical verification with the earlier Go microVM runtime; retained for the
record. The runtime has since been replaced by the native Blood implementation
under `blood/`, and the root `microvm:*` scripts now invoke Blood builds/tests.

Implemented and verified: imported dependencies and home contents seed private
writable state before snapshotting; image environment/working directory and
declared runtime/profile variables reach workloads. Resolved host references stay
out of argv, snapshots, manifests and generated files. Guests have writable browser
shared memory and offline localhost resolution. Startup fails closed on entrypoint
exit, missing ingress mappings and readiness expiry; failed starts attempt rollback
even outside the isolated action runner.

- `npm run check`: formatting, lint, types and 901 tests passed; build passed.
- Native Go race tests and the four-fork/port-release/rollback smoke passed.
- Default Docker/package integration: 11 passed; the credentialed AWS test and
  four separately verified opt-in microVM tests were skipped by default.
- `npm run microvm:test:integration`: four real-KVM tests passed, including a
  generated Node image, installed dependencies, private cache writes, image/runtime
  environment and host references, localhost, image working directory, supervised
  readiness, failed-hook startup and direct-driver rollback.
- Air Sentry revision `39564e67a1f3c6cde01aad7a37f9ebc16025858a`: two concurrent
  credential-free microVM smoke runs each passed TypeScript, 593 unit tests, 94
  Chromium layout checks and nonblank desktop/mobile screenshots. Each lifecycle
  took approximately 95 seconds on this host with 4 GiB/2 vCPU per VM; this is not
  a controlled performance benchmark. Run IDs: `ed10b923-8a60-4867-a0a4-54ae4711b3f5`
  and `a4b7278c-0975-42d0-861c-4670787f4ea0`.
- Air Sentry's negative control retained action exit code 17 and evidence. All
  seven returned artifacts were checked; all runs completed cleanup and released
  their ingress listeners. The original checkout was unchanged and hosted Convex
  was disabled. This qualifies auth/layout QA, not authenticated business flows
  or hostile PR safety.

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

Historical verification with the earlier Go microVM runtime (then under
`runtime/microvm/`); the runtime is now native Blood under `blood/`. The
`microvm:*` npm commands have since been re-pointed to Blood build/test targets.

- Biodome `npm run check`: formatting, lint, types, and 897 unit/contract tests passed.
- Biodome `npm run build`: passed.
- Biodome `npm run test:integration`: 11 passed; AWS live proof and the two
  opt-in microVM tests skipped by default.
- `npm run microvm:test:integration`: 2 passed against a fresh guest agent/rootfs
  and real KVM, using only the bundled binary/assets without path overrides.
- Package install test: passed; native source/build scripts are included and
  downloaded binaries/generated assets are excluded.
- Native runtime `npm run microvm:test` (then the Go module in `runtime/microvm/`):
  passed.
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

The native runtime, guest agent, helpers, tests, and build scripts are owned by
this Biodome repository under [`blood/`](../../blood/README.md) (see the
[microvm compatibility CLI](../../blood/microvm/README.md)); external Firecracker,
kernel, and Alpine assets and the historical Go-era prototype benchmarks remain
under `packages/core/runtime/microvm/` (see
[native setup](../../packages/core/runtime/microvm/README.md)). The TypeScript
driver resolves `blood/bin/microvm` in a source checkout without another
checkout or a `PATH` installation; installed npm packages require an absolute
`BIODOME_MICROVM_BIN`. Root npm scripts build and test the Blood runtime with
`make -C blood toolchain docker-image` once, then `npm run microvm:build`,
`npm run microvm:rootfs`, `npm run microvm:test`, `npm run microvm:smoke`, and
`npm run microvm:test:integration`. Downloaded binaries and generated VM assets
remain ignored local files, and the legacy Go source is no longer part of the
runtime.
