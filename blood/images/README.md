# Native Blood 0.0.19 Docker image template preparation

`blood/bin/biodome-images` is a native Blood helper that turns an already-local
trusted Docker image into a bootable ext4 rootfs plus a warm Firecracker
snapshot template. It does not pull Docker images, invoke a shell, or use a
Go/Python/Node engine.

## Build

```sh
make -C blood docker-images
```

The helper expects the existing Blood guest assets and the sibling host binary
in their usual checkout locations:

- `blood/bin/biodome-host` — trusted sibling lifecycle host (regular, executable,
  owned by the current user)
- `blood/guest/bin/guest-agent` — native Blood guest agent
- `blood/guest/sbx-init.sh` — guest PID 1 init script
- `blood/guest/bin/rootfs-base.ext4` — source of the embedded glibc loader and
  libc (with fallback to local `biodome-blood-build:0.0.19`)
- `blood/guest/bin/vmlinux-6.1.102` — guest kernel
- `packages/core/runtime/microvm/bin/firecracker` — Firecracker binary, or
  `MICROVM_FIRECRACKER` if set

## Usage

```sh
blood/bin/biodome-images prepare IMAGE_REF TEMPLATE_DIR [--mem N] [--vcpu N]
```

- `IMAGE_REF` must resolve through `docker image inspect` to a local image. No
  `docker pull` is attempted. The immutable image ID is resolved first and all
  later Docker operations use that digest.
- `--mem` defaults to `2048` MiB (max `1048576`); `--vcpu` defaults to `2` (max
  `255`).

### Template key

```sh
blood/bin/biodome-images key IMAGE_REF --mem N --vcpu N
```

`key` computes the exact same full template identity as `prepare` (Docker
immutable ID, resources, guest agent, init, loader/libc, kernel, and
Firecracker hashes) without creating or modifying any template. It accepts a
local image reference or an immutable `sha256:<64hex>` ID, performs only local
`docker image inspect`, and never pulls. On success it prints exactly one line:

```text
<first 32 lowercase hex characters of identity_sha256>
```

The sandbox worker can use this as the `tpl-<key>` directory component so an
agent/init/kernel/Firecracker or image change selects a fresh template instead
of conflicting with an old one. Same identity gives the same key across tags
pointing to the same immutable image ID; changing any hashed component or
`--mem`/`--vcpu` changes the key. `key` requires the same asset layout as
`prepare` but does not require `biodome-host`, does not touch the template
cache, and cleans its temporary work directory.

## Template layout

```text
TEMPLATE_DIR/                   0700 when created by the helper
  rootfs.ext4                   preserved ext4 backing image (0644)
  assets/
    rootfs-base.ext4            hardlink to ../rootfs.ext4 (snapshot's drive path)
    vmlinux-6.1.102             copy of the boot kernel
  snapshot/
    snapshot.vmstate            Firecracker Full snapshot
    snapshot.mem                guest RAM snapshot
  identity.json                 checksummed identity + artifact sizes
```

The staging tree is removed after `mkfs.ext4`. The temporary Docker container
is removed on both success and failure. The temporary source sandbox is created
in a private `MICROVM_HOME` under an absolute short `TMPDIR` when set, otherwise
`/tmp` (unique `.bi.blood-tmp-*` directory), snapshotted into
`TEMPLATE_DIR/snapshot`, and removed with `biodome-host rm`. The work directory
is removed before the helper exits; existing temporary files are never scanned
or deleted. Template lock coordination uses a stable sibling lock file in
`TEMPLATE_DIR`'s parent (`.biodome-images-lock-<hash>`), independent of
`TMPDIR`.

The helper embeds a dedicated agent-only glibc pair under
`/opt/biodome/agent/` (`ld-linux-x86-64.so.2`, `libc.so.6`, `guest-agent`) and
does not modify the imported image's `/lib`, `/lib64`, `/usr/lib`, or other
system loader/libc files. `sbx-init.sh` invokes that isolated loader with
`--library-path /opt/biodome/agent` when present; the existing Alpine rootfs
fallback (`/usr/local/bin/guest-agent` with its own loader) remains unchanged.

It also embeds `/usr/local/bin/guest-agent`, `/sbx-init`, Docker environment in
`/etc/sbx/environment.json`, a quoted `/etc/sbx/entrypoint.sh`, and the runtime
identity in `/etc/sbx/runtime-user` (resolved to numeric `uid:gid` when the
image's `/etc/passwd` allows it). Existing `/workspace`, `/home`, and `/root`
trees are moved under `/etc/sbx/seed/` and replaced by empty mountpoints, as
required by `sbx-init.sh`; empty `/tmp`, `/run`, `/var/tmp`, and `/var/log`
mountpoints are created too.

## Identity, reuse, and refusal rules

`identity.json` checksums the Docker image digest, `--mem`, `--vcpu`, guest
agent, init script, loader, libc, kernel, and Firecracker binary, and carries a
self-checksum (`identity_sha256`) plus artifact sizes. A valid template with a
matching identity and matching artifact sizes is reused without rebuilding.
Complete templates with a different identity are refused and left untouched.
A directory carrying the helper's `.partial` marker, or a matching-identity
template with missing/truncated artifacts, is treated as owned partial state
and rebuilt under an advisory lock. An unknown non-empty directory or a
complete template with a missing/corrupt marker is refused and left untouched.
The helper never follows a symlinked `TEMPLATE_DIR` and never chowns/chmods
paths outside the template and its own temporary work directory.

## Forking the prepared template

Use the trusted sibling host with a fresh private `MICROVM_HOME`:

```sh
home="$(mktemp -d "${TMPDIR:-/tmp}/fork-home.XXXXXX")"
chmod 700 "$home"
MICROVM_HOME="$home" \
MICROVM_FIRECRACKER=/absolute/path/to/firecracker \
  blood/bin/biodome-host fork NAME --snapshot TEMPLATE_DIR/snapshot
```

`MICROVM_ASSETS` is not needed for `fork`: the snapshot's vmstate references
`TEMPLATE_DIR/assets/rootfs-base.ext4` and `TEMPLATE_DIR/assets/vmlinux-6.1.102`
by absolute path, so keep those files and `rootfs.ext4` in place. Do not move or
rename `TEMPLATE_DIR` after preparation. The vmstate also records the disposable
source sandbox's vsock path, but `biodome-host fork` loads it with a fresh
`vsock_override`, so deleted source state is expected. Stop all forks with
`biodome-host rm NAME` before deleting a template. The client helper
(`blood/bin/biodome-client exec|push|pull ...`) or `blood/bin/biodome vm ...`
can drive the forked VM in the same `MICROVM_HOME`.

## Template cache inspection and pruning

The sandbox worker stores genuine templates at
`$TMPDIR/biodome-sandbox-<euid>/tpl-<32hex>` (falling back to `/tmp` when
`TMPDIR` is not an acceptable absolute path, matching `biodome-sandbox`).
`biodome-images cache` only inspects that private cache directory and skips
anything that fails validation:

```sh
blood/bin/biodome-images cache ls [--json]
blood/bin/biodome-images cache prune --older-than HOURS [--apply] [--json]
```

`cache ls` reports validated templates with `name`, `path`, `size_bytes`
(unique regular files; hardlinked `assets/rootfs-base.ext4` is not double
counted), `age_seconds`, `in_use`, `reason`, `digest`, `mem_mib`, `vcpus`, and
`identity_sha256`. `age_seconds` is based on the **newest** mtime among the
template directory, validated core artifacts, and plan config metadata (an old
copied kernel or artifact never makes a newer template look stale). Pruning uses
a strict comparison, so a template exactly at the threshold is retained
(conservative tie). `age_seconds` and `--older-than HOURS` accept fractional
hours; `--older-than 0` treats every validated free template with positive age
as eligible (threshold is zero nanoseconds). Omitting `--older-than` is
refused.

Validation requires a private owned template directory, exact allowed entries,
owned regular artifacts with safe modes, a verified `identity.json`, matching
snapshot/rootfs sizes, a hardlinked `assets/rootfs-base.ext4` (same device and
inode as `rootfs.ext4`), and no symlinks or unknown files. Genuine sandbox
`.biodome-sandbox-config-<32hex>.json` metadata is accepted only when its
private mode, filename config key, plan fields, `image_id`, `mem_mib`, and
`vcpus` match the template identity; arbitrary metadata-named files are
skipped.

`cache prune` is a dry run unless `--apply` is passed. Deletion requires an
exclusive nonblocking `flock` on the template directory plus the sibling
`.biodome-images-lock-<sha256(template)[:16]>` prepare lock, revalidates the
template under those locks, and scans live same-user processes' `/proc/PID/fd`,
`/proc/PID/maps`, and cwd references by template path and rootfs/snapshot
device+inode. Firecracker references to `snapshot.mem` or the hardlinked rootfs
(or uncertain references from a Firecracker-like process) prevent deletion.
Host forks hold a shared template-directory lock; the lock file beside the
template is deliberately persistent for prepare/prune coordination and is not
an inventory candidate. Only explicitly validated regular files and empty
directories are removed, never `rm -rf` of unknown entries or symlink targets.

## Opt-in live test

A small live test builds a disposable fixture from a locally present Docker
base image (prefers `node:22-slim`, falls back to `node:22-bookworm-slim`,
`node:20-slim`, `debian:bookworm-slim`, `ubuntu:24.04`, `alpine:latest`;
override with `BIODOME_IMAGES_TEST_IMAGE`), prepares twice to check reuse,
verifies the image's own glibc loader/libc were not overwritten when present,
checks `biodome-images key` against the prepared identity prefix by tag and
immutable digest, forks with the Blood host, and execs in the guest:

```sh
BIODOME_IMAGES_LIVE=1 python3 blood/images/tests/smoke.py
# or: python3 blood/images/tests/smoke.py --live
```

Without `BIODOME_IMAGES_LIVE=1` or `--live` it exits 0 as a skipped opt-in test.

## Cache regression tests

```sh
python3 blood/tests/cache.py
# optional binary override: BIODOME_IMAGES_BIN=/path/to/biodome-images
```

The tests use only an isolated temporary `TMPDIR` and synthetic validated
templates; they cover dry-run, stale/fresh, newest-mtime age (old single
artifact with new template), missing `--older-than` refusal, `--older-than 0`
behavior, metadata acceptance/rejection, symlinks/unknown contents, shared
template locks, the prepare image lock, snapshot.mem references, external
hardlink rootfs inode references, and `key` stability/asset-change behavior
in a private staged copy.

## Limits

- Linux x86-64 with `/dev/kvm`, Docker, `mkfs.ext4`, and a local trusted Docker
  image; no network pull, no privilege escalation, no host installs.
- Tar entry names/link targets must be valid UTF-8; GNU base-256 numeric fields
  are unsupported; hardlinks are materialized as regular file copies.
- Host-side staging is unprivileged, so image file ownership is the host user's
  UID; guest init restores `/home/*` ownership and numeric runtime-user and
  `/workspace` ownership. Preloaded workspace file contents keep the host UID.
- The generated `/etc/sbx/entrypoint.sh` is not started by `sbx-init.sh`; as in
  the Blood runtime contract, the caller starts it after workspace upload.
- Snapshot/vmstate backing paths are absolute and specific to `TEMPLATE_DIR`;
  snapshots are full-memory snapshots and consume disk equal to guest RAM.
