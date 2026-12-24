# Plan 10: Local microVM runtime

Status: implemented. Priority: P1.

## Objective

Run a Biodome target on a local Firecracker microVM: hardware-isolated, with
per-sandbox copy-on-write state, so many actions can run in parallel without
sharing a kernel. This adds a `microvm` driver without changing the plan or
execution contracts.

## Why

`docker-compose` and `docker-sandbox` both share a host or VM kernel with the
workload. For parallel agent actions that is the wrong boundary: a container
escape in one action sees every other action. A microVM gives each action its
own kernel and memory while keeping starts in the tens of milliseconds by
forking a warm snapshot.

## Mapping

| Biodome operation  | microVM runtime                                                                                                |
| ------------------ | -------------------------------------------------------------------------------------------------------------- |
| `render`           | same generated Compose/Dockerfile as `docker-compose`                                                          |
| `build`            | `docker compose build`, then `microvm image import` (Docker export → ext4 → boot → snapshot)                   |
| `start`            | `microvm create --image` (fork), `microvm push` the project root into `/workspace`, start the image entrypoint |
| `exec`             | `microvm exec --user <runtime identity> --cwd /workspace` over virtio-vsock                                    |
| `stop`             | `microvm rm`                                                                                                   |
| `collectArtifacts` | `microvm pull`                                                                                                 |

The driver advertises `lifecycle.build`, `lifecycle.start`, `lifecycle.stop`,
`exec.inplace`, `status.read`, and `artifact.collect`. It does not implement
`logs.stream`, `restart`, `exec.pty`, or `volume.mount`.

## Workspace and state

- The project root is uploaded, not bind-mounted. Firecracker has no virtio-fs,
  so the driver declares the `upload` workspace strategy.
- `/workspace`, `/tmp`, `/var/log`, and the runtime user's home are tmpfs inside
  the guest. Each fork gets a private copy-on-write view of the snapshot, so
  writes are isolated and discarded with the sandbox.
- Imported dependencies and home contents seed those writable views before the
  snapshot is baked. Uploads merge with the image-borne workspace; `/dev/shm` is
  private writable tmpfs for browsers. Dependency data counts against guest RAM.
- The root filesystem is a shared read-only ext4 image baked from the dev image.
- Image environment and working directory are preserved. Declared runtime/profile
  variables are injected into entrypoint/hook/action execution; resolved host
  references stay out of argv, snapshots, manifests, and generated files.
- Startup waits for generated application health checks and requested guest TCP
  readiness. Entrypoint failure, missing port mappings, and readiness expiry fail
  startup instead of reporting a healthy VM.

## Networking

`network: { egress, ingress }` is the contract; an omitted or empty list means
that direction is off.

- **Egress** entries are `host`, `host:port`, `*.domain[:port]`, an IP, or a
  CIDR. `["*"]` allows every public destination. The guest gets HTTP CONNECT and
  SOCKS5 shims on loopback plus a DNS shim; all traffic crosses virtio-vsock to
  per-sandbox host helpers (`biodome-egress`, orchestrated by
  `biodome-network`), which resolve names, enforce the allowlist, and write an
  audit log. Cloud metadata, loopback, and private ranges are denied unless an
  explicit IP or CIDR allows them, and the resolved address is re-checked to
  prevent DNS rebinding.
- **Ingress** forwards a host TCP port to a guest port over vsock. It binds
  `127.0.0.1` by default, allocates an ephemeral host port unless `hostPort` is
  pinned, and can wait for the guest port to accept before `up` returns.
- `biodome-network` orchestrates detached helper processes: one
  `biodome-forward` per ingress rule and `biodome-egress` for egress. The
  short-lived `microvm` CLI never holds the listeners. `microvm ports` and
  `microvm policy` expose the resolved state, `egress.jsonl` records allow/deny
  decisions, and compatibility `netd.json`/`netd-process.json` records remain
  in the sandbox directory.

There is still no NIC, no tap, and no root: the guest only has loopback, and
both directions are proxied through vsock. UDP beyond DNS is not supported.

## Performance (historical Go-era baseline)

These figures were measured on the development host (16 cores, AMD SVM,
Firecracker 1.17, guest kernel 6.1.102, 1 GiB sandbox) with the earlier Go
runtime. They are retained as a historical baseline, not as Blood
measurements; re-measure on your host. See the
[Blood local lifecycle comparison](../../blood/BUILD.md#comparing-local-lifecycle-latency)
for newer native lifecycle numbers.

| Operation                                           | Time        |
| --------------------------------------------------- | ----------- |
| `image import` (first build, 219 MiB image)         | ~40 s       |
| fork from baked snapshot to agent-ready             | **12 ms**   |
| `biodome up` (fork + workspace upload + entrypoint) | **~580 ms** |
| raw exec RPC (vsock)                                | **~0.5 ms** |
| `biodome exec` (CLI, plan compile + orchestration)  | ~325 ms     |

The CLI path is dominated by Node startup and plan compilation, not the sandbox.
A long-lived caller should use the runtime's API instead of spawning the CLI per
action.

## Usage

```js
// .biodome/targets/local.mjs
export default function local(ctx) {
  ctx.useRuntime("microvm", { memoryMiB: 1024, cpus: 2 });
}
```

Requirements:

- Linux with `/dev/kvm`, Firecracker, and a compatible guest kernel. The native
  runtime and guest agent are implemented in Blood under
  [`blood/`](../../blood/README.md); external assets and historical benchmarks
  remain under `packages/core/runtime/microvm/` in this repo.
- From the repository root, run `make -C blood toolchain docker-image` once,
  then `npm run microvm:build` (Blood `docker-core`) and `npm run microvm:rootfs`
  (assets + Blood `docker-guest`). The driver resolves `blood/bin/microvm`
  automatically in a source checkout; installed npm packages require an
  absolute `BIODOME_MICROVM_BIN`. Locally available Docker images only—image
  import never pulls. See [native setup](../../packages/core/runtime/microvm/README.md)
  and the [microvm CLI notes](../../blood/microvm/README.md).
- `MICROVM_HOME` for images and sandboxes (defaults to
  `~/.local/state/microvm`). Use a clean, private (`0700`), short, disk-backed
  path separate from any legacy Go runtime state: each image snapshot is the
  size of guest RAM. Rebuild images/templates after rebuilding the Blood
  runtime or guest assets.

## Open items

- A long-lived runtime API so callers do not pay CLI startup per action.
- `logs.stream` / `restart` equivalents.
- TLS termination, UDP beyond DNS, stable host ports across restarts, and
  durable per-sandbox disk.
