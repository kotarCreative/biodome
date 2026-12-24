# Firecracker microVM prerequisites

`blood/scripts/microvm-assets.sh` fetches, verifies, and reuses the external
prerequisites for the Blood microVM runtime and its guest tests.

By default it writes only to the existing ignored locations:

- `packages/core/runtime/microvm/assets/`
- `packages/core/runtime/microvm/bin/`
- `blood/guest/bin/` (kernel copy only)

## Pinned versions and sources

The [asset bootstrap](scripts/microvm-assets.sh) pins Firecracker 1.17.0,
Linux 6.1.102 and the Alpine 3.24.3 minirootfs.
- `blood/guest/scripts/build-rootfs.sh`: defaults `ALPINE_TGZ` to
  `${MICROVM_DOWNLOAD_DIR:-packages/core/runtime/microvm/assets}/alpine-minirootfs-3.24.3-x86_64.tar.gz`.
- `blood/BUILD.md`: stages `vmlinux-6.1.102` into `blood/guest/bin/` and uses
  `packages/core/runtime/microvm/bin/firecracker`.

| Asset | Pin | Installed path | SHA-256 | Upstream source |
| --- | --- | --- | --- | --- |
| Alpine minirootfs | 3.24.3, x86_64, 3,704,080 bytes | `packages/core/runtime/microvm/assets/alpine-minirootfs-3.24.3-x86_64.tar.gz` | `f8e1cafba9b1b283b5d30d06f9885c8d2bc161ffe9083ade8e2e157813a53407` | `https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-minirootfs-3.24.3-x86_64.tar.gz` (upstream checksum: same URL plus `.sha256`) |
| Firecracker release archive | 1.17.0, x86_64, 7,464,385 bytes | temporary only | `06094a1108ae9e82aa4c23a775aa92758f53f1175d422270d9d6162cb9ade558` | `https://github.com/firecracker-microvm/firecracker/releases/download/v1.17.0/firecracker-v1.17.0-x86_64.tgz` (upstream checksum: same URL plus `.sha256.txt`) |
| Firecracker binary | 1.17.0, extracted from `release-v1.17.0-x86_64/firecracker-v1.17.0-x86_64` | `packages/core/runtime/microvm/bin/firecracker` | `99ad0f5cd0514a88aad0e9ae8cfdb3cc3b4ab9d190e1194602406c786b5de7a5` | same Firecracker 1.17.0 release archive above |
| Guest kernel | Linux 6.1.102, Firecracker CI v1.11, 40,774,472 bytes | `packages/core/runtime/microvm/assets/vmlinux-6.1.102` and staged to `blood/guest/bin/vmlinux-6.1.102` | `cf42303c29e8c4a02798f357ba056c5567baf074aaed4eec78c997fb9df08cf9` | `https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.11/x86_64/vmlinux-6.1.102` (kernel config: same URL plus `.config`) |

Notes on the checksum pins:

- No tracked `.sha256` files exist in this repository. The pins above were
  computed from the existing ignored local assets and cross-checked against
  upstream where a checksum is published.
- The Alpine pin matches both the local asset and Alpine's published
  `alpine-minirootfs-3.24.3-x86_64.tar.gz.sha256`. The script uses the
  `v3.24` release path because `latest-stable` no longer serves 3.24.3.
- The Firecracker archive checksum matches the published
  `firecracker-v1.17.0-x86_64.tgz.sha256.txt`; extracting the pinned member
  reproduces the local binary's SHA-256.
- The kernel has no upstream `.sha256` sidecar. The local kernel was verified
  byte-for-byte against the Firecracker CI v1.11 object; its embedded build
  string (`Wed Oct 30 19:37:10 UTC 2024`) matches the v1.11 artifact date.

The table shows default destinations. `MICROVM_DOWNLOAD_DIR` relocates the
Alpine and kernel assets for bootstrap; `MICROVM_FIRECRACKER` relocates the
Firecracker binary.

The script does not manage build outputs such as `bin/microvm`,
`assets/guest-agent`, `assets/rootfs-base.ext4`, `guest/bin/guest-agent`, or
`guest/bin/rootfs-base.ext4`; those come from the existing build/rootfs steps
(or the root `npm run microvm:rootfs` workflow below).

## Usage

Run from the repository root:

```sh
# From the repository root: reuse verified assets and build the guest
# agent + rootfs offline (asset bootstrap followed by make docker-guest).
MICROVM_OFFLINE=1 npm run microvm:rootfs

# Fetch missing assets, verify everything, and stage the guest kernel.
blood/scripts/microvm-assets.sh

# Offline run: no network access; reuse verified files already in place.
blood/scripts/microvm-assets.sh --offline

# Offline run with local archives/files instead of pre-populated destinations.
ALPINE_TGZ=/path/to/alpine-minirootfs-3.24.3-x86_64.tar.gz \
KERNEL_FILE=/path/to/vmlinux-6.1.102 \
FIRECRACKER_ARCHIVE=/path/to/firecracker-v1.17.0-x86_64.tgz \
  blood/scripts/microvm-assets.sh --offline
```

The asset script itself requires Bash, `tar`, and `sha256sum` or `shasum`;
`curl` is required only when an online download is needed. No Go toolchain,
Docker, sudo, or global installation is involved in asset setup. The root
`npm run microvm:rootfs` command also runs `make -C blood docker-guest`, which
needs the cached `biodome-blood-build:0.0.19` Docker image and the pinned Blood
compiler via `BLOOD_HOME`. Temporary downloads and extraction live under
`$TMPDIR` (or `/tmp`) and are removed on exit.

### Mapping and overrides

| Variable | Default |
| --- | --- |
| `MICROVM_DOWNLOAD_DIR` | `<repo>/packages/core/runtime/microvm/assets` |
| `MICROVM_FIRECRACKER` | `<repo>/packages/core/runtime/microvm/bin/firecracker` |
| `MICROVM_GUEST_BIN` | `<repo>/blood/guest/bin` |
| `MICROVM_OFFLINE` | `0` (`--offline` sets it to `1`) |
| `ALPINE_TGZ` | local Alpine tarball source, otherwise download/present asset |
| `KERNEL_FILE` | local kernel source, otherwise download/present asset |
| `FIRECRACKER_ARCHIVE` | local Firecracker archive source, otherwise download/present asset |

`MICROVM_DOWNLOAD_DIR` is the bootstrap asset directory used by both
`blood/scripts/microvm-assets.sh` (Alpine and kernel) and
`blood/guest/scripts/build-rootfs.sh` (Alpine). It replaces the old bootstrap
use of `MICROVM_ASSETS`: `MICROVM_ASSETS` is for runtime/test guest assets
(typically `blood/guest/bin` with the agent, rootfs and kernel) and is not
consulted by asset bootstrap.

The script verifies the Firecracker archive before extracting only the
`release-v1.17.0-x86_64/firecracker-v1.17.0-x86_64` member, verifies the
extracted binary again, and installs it as `bin/firecracker` with mode `0755`.
Alpine and kernel assets are installed with mode `0644`. The verified kernel is
copied to `blood/guest/bin/vmlinux-6.1.102` when missing.

## Reuse and safety rules

- Existing destination files are never overwritten or deleted. Each existing
  path is checked first; it must be a regular, non-symlinked file whose SHA-256
  matches the pin, and then it is reused as-is.
- Unknown, corrupted, symlinked, or non-regular destination files cause the
  script to fail before any download or install.
- Local sources supplied via `ALPINE_TGZ`, `KERNEL_FILE`, or
  `FIRECRACKER_ARCHIVE` are checksum-verified before anything is installed.
- Missing files are written to a temporary file in the destination directory
  and moved into place with no-clobber semantics. Existing assets are never
  modified.
- `--offline` / `MICROVM_OFFLINE=1` never invokes `curl`; it fails with a
  clear message when a required asset is missing and no local source is
  supplied.

By default, all three destinations are ignored by the repository's existing
Git rules (`packages/core/runtime/microvm/.gitignore` ignores `bin/` and
`assets/`; `blood/.gitignore` ignores `*/bin/`).

## Downstream use

After the script completes, the existing build and test commands can consume
the assets without Go:

```sh
# Native Blood guest rootfs uses Alpine from MICROVM_DOWNLOAD_DIR (default
# packages/core/runtime/microvm/assets).
make -C blood docker-guest

# Live VM tests use runtime guest assets through MICROVM_ASSETS (not the
# bootstrap download directory) and the Firecracker binary.
runtime="$PWD/packages/core/runtime/microvm"
export MICROVM_ASSETS="$PWD/blood/guest/bin"
export MICROVM_FIRECRACKER="$runtime/bin/firecracker"
make -C blood test-vm
```

From the repository root, `npm run microvm:rootfs` combines verified asset
setup with `make -C blood docker-guest`. It reads bootstrap assets through
`MICROVM_DOWNLOAD_DIR` and `MICROVM_FIRECRACKER`; set `MICROVM_OFFLINE=1` to
require local assets. It does not use `MICROVM_ASSETS` for bootstrap.
