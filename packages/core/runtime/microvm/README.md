# Biodome microVM runtime

A local Firecracker microVM runtime for parallel agent actions. Each sandbox is
a real VM with its own kernel, memory, and copy-on-write state; a warm snapshot
forks in milliseconds.

The runtime is now implemented natively in Blood (0.0.19) under
[`blood/`](../../../../blood/README.md). The earlier Go host CLI, guest agent,
tests, and build scripts are legacy and have been replaced; no Go toolchain is
required. The Blood compatibility CLI at `blood/bin/microvm` implements the
commands used by the TypeScript driver, while the guest agent and
rootfs builder live under [`blood/guest/`](../../../../blood/guest/README.md).

This directory (`packages/core/runtime/microvm/`) keeps the runtime's external
Firecracker, kernel, and Alpine assets plus the historical prototype
benchmarks. It no longer contains active runtime source and must not be built
with Go.

## Source layout

```text
blood/microvm/                 native CLI and compatibility contracts -> README.md
blood/runtime/                 Firecracker host lifecycle (create/snapshot/fork/ls/rm)
blood/client/                  vsock client (exec/probe/ping/ready/push/pull)
blood/images/                  local Docker image -> Firecracker template importer
blood/network/                 network policy orchestration and state
blood/forward/                 per-ingress-rule loopback forwarding helper
blood/egress/                  egress allowlist proxy and DNS/audit helper
blood/guest/                   native Blood guest agent and rootfs builder
blood/scripts/                 pinned build and external asset scripts
packages/core/runtime/microvm/assets/  Alpine 3.24.3, Linux 6.1.102 (ignored)
packages/core/runtime/microvm/bin/     Firecracker 1.17.0 (ignored)
packages/core/runtime/microvm/bench/   historical prototype results
```

See the focused notes for the [microvm CLI](../../../../blood/microvm/README.md),
[host runtime](../../../../blood/runtime/README.md), [image helper](../../../../blood/images/README.md),
[guest agent](../../../../blood/guest/README.md), [build guide](../../../../blood/BUILD.md),
and [pinned asset details](../../../../blood/ASSETS.md).

## Quick start

Requirements: Linux x86-64 with `/dev/kvm`, Docker, Make, Python 3.11+, Bash,
`tar`, `mkfs.ext4`, `sha256sum` or `shasum`, and `curl` when assets must be
downloaded. No Go toolchain is used.

From the repository root, prepare the pinned Blood 0.0.19 compiler and local
build image once, then build the runtime and guest assets:

```bash
make -C blood toolchain docker-image   # once; needs network for image build
npm run microvm:build                  # make -C blood docker-core
npm run microvm:rootfs                 # assets + make -C blood docker-guest
```

- `make -C blood toolchain` downloads and checksum-verifies the pinned Blood
  compiler into ignored `blood/.toolchain/blood-0.0.19` (or use `BLOOD_HOME` /
  `BLOOD_ARCHIVE`). `make -C blood docker-image` builds the local
  `biodome-blood-build:0.0.19` image. Both are prerequisites for the isolated
  Docker builds.
- `npm run microvm:build` runs `make -C blood docker-core`, producing the native
  `blood/bin/microvm` compatibility CLI and all trusted sibling helpers
  (`biodome`, `biodome-host`, `biodome-client`, `biodome-images`,
  `biodome-network`, `biodome-forward`, `biodome-egress`, `biodome-sandbox`,
  and related engine/render binaries). Keep the binaries together: helpers are
  resolved beside the executable, never from `PATH`.
- `npm run microvm:rootfs` runs `blood/scripts/microvm-assets.sh` and
  `make -C blood docker-guest`. The asset script fetches, verifies, and reuses
  the pinned Firecracker 1.17.0, Linux 6.1.102 kernel, and Alpine 3.24.3
  minirootfs under the ignored `packages/core/runtime/microvm/{bin,assets}`
  locations and stages the kernel into `blood/guest/bin/`. The guest build then
  compiles the Blood guest agent and builds `blood/guest/bin/rootfs-base.ext4`
  with the matching glibc loader/libc from `biodome-blood-build:0.0.19`. For
  offline assets, see [`blood/ASSETS.md`](../../../../blood/ASSETS.md)
  (`blood/scripts/microvm-assets.sh --offline` or local `ALPINE_TGZ`,
  `KERNEL_FILE`, `FIRECRACKER_ARCHIVE` sources).
- Guest filesystem and runtime changes are not picked up by existing snapshots.
  Rebuild the guest rootfs (`npm run microvm:rootfs`) and then rebuild target
  images/templates whenever the guest agent, init, loader/libc, kernel, or
  Firecracker changes.

### Tests

```bash
npm run microvm:test               # make -C blood test-core (no KVM)
npm run microvm:smoke              # blood/tests/compat_live.py --live
npm run microvm:test:integration   # all three opt-in KVM integration suites
```

- `npm run microvm:test` runs the Blood planner, CLI, runtime, helper, and cache
  checks via `make -C blood test-core`. It needs Python 3.11+ but no KVM.
- `npm run microvm:smoke` runs the opt-in compatibility live test. It requires
  `/dev/kvm`, Docker, `mkfs.ext4`, the prepared guest assets, and a locally
  available Node 20 image (`node:20-slim`, `node:20-bookworm-slim`, or
  `node:20`; override with `--image`). No Docker pull is attempted. It creates
  one short, private (0700) state directory under `$HOME` or `/tmp/opencode`
  and never touches the default `MICROVM_HOME`, existing sandboxes, assets, or
  checkout files. It covers image import, create/list/remove, dynamic ingress
  ports, push/pull/exec, readiness and HTTP probes, concurrent clone isolation,
  failed-policy rollback, blocked vs. allowed egress, and host-secret handling.
- `npm run microvm:test:integration` sets `BIODOME_MICROVM_INTEGRATION=1` and
  runs all three opt-in integration suites from `packages/core`:
  `microvm-isolated.test.ts`, `microvm-application.test.ts`, and
  `prepared-environment.test.ts`. It requires Linux/KVM, Docker, Firecracker,
  local application base images, and prepared guest assets; imported images and
  snapshots use a disposable disk-backed state directory.

### Locally available Docker images

The native image helper never pulls images. `microvm image import --docker REF`
resolves `REF` with local `docker image inspect` and fails if it is not present;
all later operations use the immutable `sha256:` digest. The same applies to
Biodome targets built with the microVM driver and to the live smoke and
integration tests: make the required images available locally first (for
example `docker image load` or a prior pull). `biodome-blood-build:0.0.19` must
also exist locally for the isolated Blood/guest builds, and
`blood/guest/scripts/build-rootfs.sh` reads glibc from it with `docker cp`
without executing containers from that image.

## MICROVM_HOME and rebuilding images

Use a clean, private, short `MICROVM_HOME` directory owned by your user with
mode `0700`. `MICROVM_HOME` defaults to `$HOME/.local/state/microvm`; examples
below use a fresh disposable directory. Short paths matter because Firecracker
creates Unix sockets under the sandbox directory, and each full-memory snapshot
consumes disk equal to guest RAM. Choose disk-backed storage with enough space
for imported Docker layers, the unpacked rootfs, the ext4 image, and snapshot
memory files.

Keep Blood state separate from any legacy Go runtime state. Do not point the
Blood tools at an existing Go `MICROVM_HOME` or reuse Go-era images/templates:
some metadata names and JSON fields are compatible for tooling, but snapshots
and templates from the two implementations can conflict or carry incompatible
assets. Start from a fresh directory after switching runtimes.

Also rebuild images, snapshots, and prepared templates after rebuilding the
Blood runtime, guest agent/rootfs, kernel, or Firecracker binary. Image
identity includes the immutable Docker image ID, memory/vCPU settings, guest
agent, init, glibc loader/libc, kernel, and Firecracker hashes. Matching
complete templates are reused, while a conflicting complete template is
refused and left untouched; partial owned templates can be rebuilt under the
lock. `agent-hash` exposes the guest-asset hash part of that key. Use a new
image name or remove the old image after its guests have stopped, and keep
template paths fixed while forks exist because snapshots reference them by
absolute path.

```bash
MICROVM_HOME="$(mktemp -d)" || exit 1
chmod 700 "$MICROVM_HOME"
export MICROVM_HOME
```

Snapshots can contain credentials, command history, and application data.
Treat them as sensitive and remove them after all forks stop.

## CLI usage

Low-level examples run from the repository root and use the native Blood CLI:

```bash
blood/bin/microvm create demo
blood/bin/microvm exec demo -- uname -a
blood/bin/microvm snapshot demo --out "$MICROVM_HOME/demo-snapshot"
blood/bin/microvm fork clone1 --snapshot "$MICROVM_HOME/demo-snapshot"
blood/bin/microvm rm clone1
blood/bin/microvm rm demo
```

`blood/bin/biodome vm ...` exposes the same host commands through the Blood CLI.
Use a Docker image instead of the bare Alpine rootfs:

```bash
blood/bin/microvm image import --docker node:20-slim --name node --mem 1024
blood/bin/microvm create app --image node
blood/bin/microvm exec app -- node -v
```

The image must already exist locally; `blood/bin/microvm` delegates resolution,
ext4 creation, snapshot baking, identity checks, and reuse to
`blood/bin/biodome-images` and does not call Docker itself.

Move a workspace in and out without a shared mount:

```bash
blood/bin/microvm push app ./my-repo --dest /workspace --chown node
blood/bin/microvm pull app results/report.json ./out
```

`push` accepts repeatable `--exclude PATTERN` options to omit local paths from
the upload (the option takes a separate value, not `--exclude=PATTERN`). No
exclusion is applied unless at least one `--exclude` is given:

```bash
blood/bin/microvm push app ./my-repo --dest /workspace --chown node \
  --exclude node_modules --exclude .git --exclude '**/coverage'
```

Exclusion semantics:

- Patterns are relative, `/`-separated paths from the pushed directory. A
  pattern without `/` matches that basename at any depth, so `node_modules`
  prunes root and nested `node_modules` directories and `.git` prunes `.git`
  directories at any depth. A pattern containing `/` is matched from the push
  root (for example `packages/app/dist`).
- `*`, `?`, and `[...]` match within one path segment; a `**` segment matches
  zero or more path segments (`packages/*/dist`, `packages/**/dist`). A trailing
  `/` restricts a pattern to directories. Leading `./` is normalized away.
- A matched directory is pruned before the upload walker reads its contents, so
  excluded trees are never archived or uploaded. Matched files and symlinks are
  omitted; symlinks are not followed. Exclusions only control what is uploaded:
  they do not delete files that already exist in the guest workspace (such as
  image-seeded dependencies) unless a later upload overwrites them.
- Empty patterns, absolute paths (`/...`), any `..` component, `.` (which would
  exclude the whole root), and malformed glob patterns are rejected. Patterns
  cannot escape the local push directory.

Image imports retain Docker's environment and working directory. Image-borne
workspace dependencies and user homes are seeded into private writable memory
before the warm snapshot is baked; uploads merge into that workspace rather than
hiding installed dependencies. `/dev/shm` is private and writable for browsers.
These paths consume guest RAM, so size the VM for both dependencies and the task.

Declared Biodome runtime/profile variables reach the entrypoint, hooks, and
action commands. Host references are resolved only when starting or executing,
after the base image snapshot has been created. The workload can read these
values, and later snapshots can capture them. Only pass secrets to trusted
code. The native CLI can pass a value without putting it in argv:

```bash
blood/bin/microvm exec app --env-from-host TOKEN=MY_TEST_TOKEN -- node check.mjs
blood/bin/microvm probe app --port 3000
```

Biodome waits for generated application health checks and requested guest TCP
readiness before returning from startup. Entrypoint failures and readiness
timeouts fail startup instead of reporting a usable environment.

Other `microvm` contracts and routing are documented in
[`blood/microvm/README.md`](../../../../blood/microvm/README.md). Note that
`microvm` itself does not call Docker; image import, host lifecycle, guest RPC,
and network listeners are delegated to trusted sibling Blood helpers.

## Networking

`network: { egress, ingress }` is a per-sandbox policy; an empty list means that
direction is off.

```json
{
  "egress": ["registry.npmjs.org:443", "github.com:443"],
  "ingress": [{ "port": 3000, "hostPort": 3000 }]
}
```

```bash
blood/bin/microvm rm app
blood/bin/microvm create app --image node --network policy.json
blood/bin/microvm ports app          # 127.0.0.1:3000 -> guest:3000
blood/bin/microvm policy app         # resolved egress + ingress
tail -f "$MICROVM_HOME/sandboxes/app/egress.jsonl"
```

Egress and ingress are orchestrated by `blood/bin/biodome-network`, which
validates the policy before creating a sandbox, then starts detached
`biodome-forward` processes for ingress rules and `biodome-egress` for egress.
The guest gets HTTP CONNECT, SOCKS5, and DNS shims on loopback, all carried
over virtio-vsock. The host resolves names, enforces the allowlist, logs
decisions, and always blocks cloud metadata. Private ranges require an
explicit IP/CIDR rule. `["*"]` means every public destination. Ingress
forwards a host TCP port to a guest port over the same vsock channel; it binds
loopback by default. Compatibility records (`netd.json` and
`netd-process.json`) remain in the sandbox directory for tooling that reads
them, but the internal `netd` subcommand is not implemented by the Blood CLI.

No NIC, no tap, no root. UDP beyond DNS is not supported.

## Biodome integration

Add a target:

```js
// .biodome/targets/local.mjs
export default function local(ctx) {
  ctx.useRuntime("microvm", { memoryMiB: 1024, cpus: 2 });
}
```

`biodome build` builds the dev image and bakes a microVM snapshot; `biodome up`
forks it, uploads the project into `/workspace`, and starts the image entrypoint;
`biodome exec` runs as the non-root runtime identity. See
[`docs/design/10-microvm-runtime.md`](../../../../docs/design/10-microvm-runtime.md).

### Binary resolution

The driver resolves `blood/bin/microvm` from a Biodome source checkout and does
not search `PATH` or depend on the caller's working directory. In an installed
npm package there is no Blood source tree, so you must set
`BIODOME_MICROVM_BIN` to an **absolute** path to a trusted, built `microvm`
executable (relative, empty, or control-character values are rejected). Keep
the trusted Blood sibling helpers next to that executable; it invokes them
directly. `MICROVM_ASSETS` and `MICROVM_FIRECRACKER` remain explicit asset
overrides.

The Blood host runtime defaults `MICROVM_ASSETS` to `blood/guest/bin`
and `MICROVM_FIRECRACKER` to
`packages/core/runtime/microvm/bin/firecracker` in a source checkout. Set them
explicitly when installing binaries elsewhere.

For disposable parallel actions, build the target once and use Biodome's explicit
isolated mode. Runs fork the prepared image without sharing the target's live VM:

```bash
biodome build local
biodome run local review --isolated --json
biodome run local e2e --isolated --json
```

The run commands can execute concurrently. Each receives private state and
artifacts, and always attempts cleanup. Use an unchanged checkout and ephemeral
host ports; source capture, admission limits, and abandoned-run recovery are
still follow-up work. Bootstrap the Blood runtime and guest assets from the
repository root with:

```bash
make -C blood toolchain docker-image   # once
npm run microvm:build
npm run microvm:rootfs
```

Rebuild the runtime, guest rootfs, and fresh images/templates after runtime or
guest-agent changes. Prefer disk-backed `TMPDIR`/`MICROVM_HOME` paths that are
short and private; the sandbox worker stores templates under
`$TMPDIR/biodome-sandbox-<uid>/` and image import expects a short parent (at
most 20 characters in the live compatibility test). See
[`docs/api.md`](../../../../docs/api.md) for `prepareEnvironment` repeated-trial
usage and [`docs/actions.md`](../../../../docs/actions.md) for workspace
exclusions.

## Design

- **Isolation** — one microVM per action: own kernel, own memory, own workspace.
  The root filesystem is a shared read-only ext4 image.
- **Fast start** — bake one snapshot per image, then fork it. Idle clones keep
  untouched pages shared copy-on-write.
- **Control plane** — Firecracker REST API over a per-VM unix socket, driven by
  the native Blood host helper.
- **Data plane** — JSON over virtio-vsock, per-VM unix socket
  (`vsock_override` on restore keeps clones from colliding).
- **No root** — runs as your user with Firecracker's default seccomp.

## Historical benchmark

[`bench/RESULTS.md`](bench/RESULTS.md) is retained in place as **historical
prototype results from 2026-10-24** measured with the earlier Go implementation.
Its figures (436 ms cold boot, 12 ms fork, 48 concurrent forks in 120 ms,
~12 MiB PSS per idle clone, 0.5 ms exec RPC) and its caveats describe that
Go-era prototype, not the current Blood runtime; its reproduction commands
reference the removed Go rootfs/benchmark scripts and do not work with the
Blood build. Do not treat those numbers as guarantees or current Blood
measurements. For a current local Blood lifecycle baseline and comparison
methodology, see [comparing local lifecycle latency](../../../../blood/BUILD.md#comparing-local-lifecycle-latency),
and re-measure on your host.

## Limitations

- **Blood compatibility CLI gaps:** `shell` is not implemented (use
  `microvm exec NAME -- sh`; interactive TTY multiplexing is intentionally
  absent). Go-only diagnostics `stat`, `bench-exec`, and the internal `netd`
  subcommand are not implemented. Network listeners are owned by
  `biodome-network`/`biodome-forward`/`biodome-egress`.
- **Platform and guest dependencies:** Linux x86-64 with `/dev/kvm`, Firecracker,
  and the pinned compatible kernel are required. The Blood guest agent is
  dynamically linked against glibc, so the disposable rootfs must include its
  matching loader/libc (built by `make -C blood docker-guest`); rebuild
  `rootfs-base.ext4` whenever `guest-agent` changes. Guest protocol limits are
  documented in [`blood/guest/README.md`](../../../../blood/guest/README.md)
  (for example, one client connection at a time and mainly loopback/vsock
  networking inside the guest).
- **Local images only:** image import and tests never pull Docker images; only
  locally available images work. Docker image imports do not modify the
  imported image's system loader/libc; the agent-only glibc pair is embedded
  separately.
- **Snapshots and disk:** snapshots are full-memory files that consume disk equal
  to guest RAM and reference templates/assets by absolute path. Keep paths in
  place while forks exist, stop all forks before removing a template, and never
  snapshot credentials or untrusted secrets. State validation refuses symlinks,
  wrong ownership, and group/world-accessible directories.
- **Networking:** no NIC, no tap, no root; UDP beyond DNS is not supported, there
  is no TLS termination, host ports are not stable across restarts, and there is
  no durable per-sandbox disk. Egress/ingress are proxied over vsock and audited
  in `egress.jsonl`.
- **No long-lived daemon API:** the CLI pays process-startup cost per call.
- **Experimental native engine:** the Blood CLI is experimental and pinned to
  Blood 0.0.19; see [`blood/README.md`](../../../../blood/README.md) and
  [`blood/BUILD.md`](../../../../blood/BUILD.md) for its own limits and build
  requirements.
