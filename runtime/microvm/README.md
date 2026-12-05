# Biodome microVM runtime

A local Firecracker microVM runtime for parallel agent actions. Each sandbox is
a real VM with its own kernel, memory, and copy-on-write state; a warm snapshot
forks in ~12 ms.

This is Biodome's bundled `microvm` runtime. The host CLI, guest agent, init,
tests and benchmark scripts are maintained here, in the same repository as the
TypeScript driver and action runner. It is a separate Go module, not a separate
project checkout.

```
cmd/microvm/       thin CLI: flags, JSON output, dispatch
cmd/guest-agent/   static agent inside the VM, JSON over virtio-vsock
internal/host/     config, paths, persisted state, process helpers
internal/fc/       Firecracker process and control API
internal/guest/    vsock client (exec, put/get, probe, configure)
internal/network/  egress policy and the per-sandbox netd process
internal/sandbox/  lifecycle, image import, networking orchestration
guest/sbx-init.sh  guest PID 1: tmpfs mounts, runtime user, agent startup
bench/             rootfs builder, benchmark suite, measured results
```

The CLI stays thin: parsing and JSON output only. Runtime behavior lives in
`internal/sandbox`, which composes the Firecracker, guest-agent, and network
packages. The dependency direction is one-way:
`cmd/microvm → sandbox → {fc, guest, network, host}`; the guest agent builds
independently and shares no host-side code.


## Quick start

From the Biodome repository root:

```bash
npm run microvm:build
npm run microvm:rootfs
npm run microvm:test
```

Linux with `/dev/kvm`, Go 1.26+, Python 3 (for the smoke test), `mkfs.ext4`,
`tar`, and `curl` are required. Provide Firecracker at
`runtime/microvm/bin/firecracker` and a compatible guest kernel at
`runtime/microvm/assets/vmlinux-6.1.102` (the measured versions are Firecracker
1.17.0 and Linux 6.1.102). Generated/downloaded `bin/` and `assets/` files are
local build dependencies, excluded from Git and npm packages. The Go source and
build scripts are included in the npm package; there is no automatic install hook.

The driver finds `runtime/microvm/bin/microvm` relative to the Biodome package,
not the project being checked. `BIODOME_MICROVM_BIN`, `MICROVM_ASSETS`, and
`MICROVM_FIRECRACKER` remain explicit overrides.

Low-level examples below run from `runtime/microvm/`:

```bash
./bin/microvm create demo
./bin/microvm exec demo -- uname -a
./bin/microvm snapshot demo
./bin/microvm fork clone1 --snapshot /tmp/microvm/demo/snapshot
```

Use a Docker image instead of the bare Alpine base:

```bash
./bin/microvm image import --docker node:22-alpine --name node --mem 1024
./bin/microvm create app --image node
./bin/microvm exec app -- node -v
```

Move a workspace in and out without a shared mount:

```bash
./bin/microvm push app ./my-repo --dest /workspace --chown node
./bin/microvm pull app results/report.json ./out
```

Image imports retain Docker's environment and working directory. Image-borne
workspace dependencies and user homes are seeded into private writable memory
before the warm snapshot is baked; uploads merge into that workspace rather than
hiding installed dependencies. `/dev/shm` is private and writable for browsers.
These paths consume guest RAM, so size the VM for both dependencies and the task.

Declared Biodome runtime/profile variables reach the entrypoint, hooks and action
commands. Host references are resolved only when starting/executing, never baked
into snapshots or written to generated files. The native CLI can pass a value
without putting it in argv:

```bash
./bin/microvm exec app --env-from-host TOKEN=MY_TEST_TOKEN -- node check.mjs
./bin/microvm probe app --port 3000
```

Biodome waits for generated application health checks and requested guest TCP
readiness before returning from startup. Entrypoint failures and readiness
timeouts fail startup instead of reporting a usable environment.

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
./bin/microvm create app --image node --network policy.json
./bin/microvm ports app          # 127.0.0.1:3000 -> guest:3000
./bin/microvm policy app         # resolved egress + ingress
tail -f $MICROVM_HOME/app/egress.jsonl
```

Egress runs through a per-sandbox `netd` process: the guest gets HTTP CONNECT,
SOCKS5, and DNS shims on loopback, all carried over virtio-vsock. The host
resolves names, enforces the allowlist, logs decisions, and always blocks cloud
metadata and private ranges unless an explicit IP/CIDR allows them. `["*"]`
means every public destination. Ingress forwards a host TCP port to a guest port
over the same vsock channel; it binds loopback by default.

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
[`docs/design/10-microvm-runtime.md`](../../docs/design/10-microvm-runtime.md).

Set `BIODOME_MICROVM_BIN` to override the bundled binary, and `MICROVM_HOME` to a
disk-backed directory for images and snapshots (each snapshot is guest-RAM sized).

For disposable parallel actions, build the target once and use Biodome's explicit
isolated mode. Runs fork the prepared image without sharing the target's live VM:

```bash
biodome build local
biodome run local review --isolated --json
biodome run local e2e --isolated --json
```

The run commands can execute concurrently. Each receives private state and
artifacts, and always attempts cleanup. Use an unchanged checkout and ephemeral
host ports; source capture, admission limits and abandoned-run recovery are still
follow-up work. Rebuild the runtime and guest assets before building fresh images
(from the Biodome root):

```bash
npm run microvm:build
npm run microvm:rootfs
```

`MICROVM_ASSETS` can select a separate asset directory for the rootfs builder as
well as the CLI (it must also contain the guest kernel). Run `npm run microvm:test`
for lifecycle and guest tests, and `npm run microvm:smoke` for the live
four-fork/port-release/failed-start smoke test. The live test uses a private state
directory under `/tmp/opencode`, not your existing sandboxes.

## Design

- **Isolation** — one microVM per action: own kernel, own memory, own workspace.
  The root filesystem is a shared read-only ext4 image.
- **Fast start** — bake one snapshot per image, then fork it. Idle clones cost
  ~12 MiB of real memory because untouched pages stay shared.
- **Control plane** — Firecracker REST API over a per-VM unix socket.
- **Data plane** — JSON over virtio-vsock, per-VM unix socket
  (`vsock_override` on restore keeps clones from colliding). ~0.5 ms RPC.
- **No root** — runs as your user with Firecracker's default seccomp.

## Measured

See `bench/RESULTS.md`. On this host: 436 ms cold boot, 12 ms fork, 48 concurrent
forks in 120 ms, ~12 MiB PSS per idle clone, 0.5 ms exec RPC.

## Not done yet

UDP egress beyond DNS, TLS termination, stable host ports across restarts,
durable per-sandbox disk, and a long-lived daemon API (the CLI pays
process-startup cost per call). The guest-agent/init hash and image-layout version
participate in Biodome's image identity so guest changes select a fresh image.
Rebuild the native runtime, guest assets and target image when updating from older
snapshots.
