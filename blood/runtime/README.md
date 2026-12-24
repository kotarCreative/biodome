# Blood microVM host runtime

Native Blood 0.0.19 implementation of the host-side Firecracker lifecycle for
Biodome. It is built into `blood/bin/biodome-host` and exposed through the
canonical `blood/bin/biodome vm` CLI.

## Build

```sh
make -C blood docker-host
```

This runs the pinned Blood 0.0.19 compiler in an isolated disposable
`biodome-blood-build:0.0.19` container and installs `blood/bin/biodome-host`.
The existing rooted CLI at `blood/bin/biodome` dispatches host commands to that
sibling binary; build it with `make -C blood docker-build` when needed. The
isolated build uses the pinned compiler from `BLOOD_HOME` (or the ignored
`.toolchain` directory); see `blood/BUILD.md`.

## Commands

Use the canonical CLI from the repository root:

```sh
blood/bin/biodome vm create NAME [--mem MiB] [--vcpu N]
blood/bin/biodome vm snapshot NAME [--out DIR]
blood/bin/biodome vm fork NAME --snapshot DIR
blood/bin/biodome vm rm NAME
blood/bin/biodome vm ls [--json]
```

Defaults match the Go runtime: 256 MiB and 2 vCPUs for `create`, and
`$MICROVM_HOME/sandboxes/NAME/snapshot` for `snapshot --out`.

`create`, `snapshot`, and `fork` print JSON. `rm` is silent and idempotent for
a missing sandbox. `ls --json` prints a JSON array of sandbox records.

## Layout and client contract

```text
$MICROVM_HOME/                        0700, owned by the current user
  sandboxes/                          0700
    NAME/                             0700
      vm.json                         metadata (pid, api, vsock, ...)
      api.sock                        Firecracker control socket
      vsock.sock                      guest agent vsock UDS (port 5000)
      serial.log
      firecracker.log
      snapshot/                       default snapshot output
        snapshot.vmstate
        snapshot.mem
  images/                            Go/TS-compatible baked images
    NAME/
      snapshot/                      mode 0700 or 0755 (no group/world write)
        snapshot.vmstate
        snapshot.mem
      image.json or identity.json    metadata: mem_mib, vcpus
    .locks/<sha256(NAME)>.lock       Go-compatible image lock
    .biodome-images-lock-<16hex>     biodome-images prepare lock
```

The guest agent/vsock client contract is the default path
`$MICROVM_HOME/sandboxes/NAME/vsock.sock` (also recorded as `vsock` in
`vm.json`). The socket is a Firecracker host-side vsock UDS: connect, send
`CONNECT 5000\n`, read `OK ...`, then exchange newline-delimited JSON with the
guest agent.

`vm.json` carries `name`, `pid`, `vsock`, `api`, `mem_mib`, `vcpus`, `image`,
`rootfs`, `snapshot`, `ready_ms`, `created_at`, and `ingress`. `ls --json`
emits the Go-compatible array fields `name`, `status`, `pid`, `mem_mib`,
`vcpus`, `ready_ms`, `image`, `created_at`, and `ingress`; ingress falls back
to `netd.json` when `vm.json` has an empty list. A fork from
`$MICROVM_HOME/images/NAME/snapshot` adopts `image=NAME` and image metadata
(`mem_mib`, `vcpus`) when available in `identity.json` or `image.json`.

`MICROVM_HOME` defaults to `$HOME/.local/state/microvm`. On a source
checkout, `MICROVM_ASSETS` defaults to `<repo>/blood/guest/bin`, which must
contain `rootfs-base.ext4` and `vmlinux-6.1.102` (the Blood guest). There is
no fallback to the legacy Go rootfs under
`<repo>/packages/core/runtime/microvm/assets`; missing default guest assets
fail `create` with guidance to run `npm run microvm:rootfs` from the repository
root. An explicit `MICROVM_ASSETS` override remains supported.
`MICROVM_FIRECRACKER` defaults to
`<repo>/packages/core/runtime/microvm/bin/firecracker`, where `<repo>` is
resolved from the installed helper binary at `blood/bin/biodome-host`.

## Safety checks

- Sandbox names must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`.
- `MICROVM_HOME`, `sandboxes`, sandbox directories, and snapshot output
  directories must be real directories owned by the current user with no
  group/world permissions (0700). Symlinks are refused.
- Paths must be absolute or resolve from the current directory without `..`
  and without NUL bytes. Unix socket paths are checked against the platform
  `UNIX_PATH_MAX`.
- `fork --snapshot` requires an owned regular non-empty
  `snapshot.vmstate` and `snapshot.mem`; symlinks are refused. Ordinary and
  template snapshots require a private 0700 directory; image snapshots under
  `$MICROVM_HOME/images/NAME/snapshot` may be owned 0755 directories (but not
  group/world writable).
- Before signaling a recorded PID, the runtime checks it is a live
  non-zombie process whose `/proc/PID/cmdline` is a Firecracker invocation
  carrying the sandbox's exact `--api-sock` and `--id NAME` arguments. A
  reused or foreign PID is never signaled; stale state is removed instead.
- Failed `create`/`fork` runs stop their own Firecracker process (using the
  same PID validation) and remove only their freshly-created sandbox tree.
- Managed template snapshots (`.../tpl-<32 lowercase or uppercase hex>/snapshot`)
  acquire a non-blocking shared advisory `flock` on the opened, validated
  template directory before reading snapshot artifacts. The open directory is
  revalidated by device/inode against the path after locking, and the shared
  lock is held through snapshot validation, Firecracker restore, final
  metadata write, or rollback cleanup. Missing, replaced, symlinked, or busy
  templates fail closed before Firecracker is spawned. A template cache
  pruner/helper must take an exclusive `flock` on the same template directory;
  non-managed snapshot directories keep the previous behavior.
- Image snapshots (`$MICROVM_HOME/images/NAME/snapshot`) additionally take
  non-blocking shared `flock`s on the validated image directory, the
  Go-compatible `.locks/<sha256(NAME)>.lock` file, and the
  `.biodome-images-lock-<sha256(image_dir)[:16]>` prepare lock, all held
  through restore/metadata success or rollback. Missing, replaced, or busy
  images fail closed before Firecracker is spawned.
- `rm` invokes a trusted sibling `biodome-network stop NAME` when that helper
  exists, before stopping Firecracker and removing `sandboxes/NAME`; a
  non-zero network stop fails cleanup and preserves state for retry. Missing
  helpers are a no-op. Offline sandboxes skip the stop command only when the
  private sandbox directory contains solely known host artifacts
  (`vm.json`, API/vsock sockets, logs, optional `snapshot/`), `vm.json` has no
  `network` field or non-empty ingress/egress, and all network markers
  (`network.json`, `netd*.json`, `forward-*`, egress sockets/logs, or any
  unknown entry) are absent. Missing state, malformed metadata, or any doubt
  still runs the stop command.

Firecracker is launched as an external detached process in its own session
with stdin `/dev/null`, stdout/stderr in `serial.log`, a cleared environment
containing only a fixed minimal `PATH`
(`/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`), and its API
configured through the Unix socket with boot source, read-only rootfs drive,
machine config, vsock, and `InstanceStart`. No ambient host environment
variables reach Firecracker, and the launcher never mutates its own process
environment. Snapshots pause the VM, write a Full snapshot, and stop the
source process. Forks start Firecracker and load the snapshot with a
per-fork `vsock_override`.

## Tests

Offline regression tests (Python standard library only, no KVM or real
Firecracker required) cover safety refusals and lifecycle-failure cleanup:

```sh
python3 blood/runtime/tests/test_host.py
```

The tests default to `blood/bin/biodome-host`; set `BLOOD_HOST_BIN` or pass a
path as the first argument to test another build.
