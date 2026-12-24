#!/usr/bin/env bash
# Build a disposable bootable Alpine rootfs with the native Blood guest agent
# and the glibc runtime it links against. Reads (never modifies) the existing
# local Alpine minirootfs and uses the cached Blood build image for glibc.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
GUEST_DIR="$(cd "$SCRIPT_DIR/.." && pwd -P)"
REPO_ROOT="$(cd "$GUEST_DIR/../.." && pwd -P)"
ALPINE_TGZ="${ALPINE_TGZ:-${MICROVM_DOWNLOAD_DIR:-$REPO_ROOT/packages/core/runtime/microvm/assets}/alpine-minirootfs-3.24.3-x86_64.tar.gz}"
BLOOD_DOCKER_IMAGE="${BLOOD_DOCKER_IMAGE:-biodome-blood-build:0.0.19}"
AGENT_BIN="${AGENT_BIN:-$GUEST_DIR/bin/guest-agent}"
OUT="${ROOTFS_OUT:-$GUEST_DIR/bin/rootfs-base.ext4}"
SIZE_MB="${SIZE_MB:-512}"
MKFS="${MKFS:-mkfs.ext4}"

log() { printf '==> %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[[ -f "$ALPINE_TGZ" ]] || die "Alpine minirootfs not found: $ALPINE_TGZ (set ALPINE_TGZ)"
[[ -d "$(dirname "$AGENT_BIN")" ]] || mkdir -p "$(dirname "$AGENT_BIN")"
if [[ ! -x "$AGENT_BIN" ]]; then
  [[ -n "${BLOOD_HOME:-}" ]] || die "guest-agent not built; run scripts/build.sh or set BLOOD_HOME"
  BLOOD_HOME="$BLOOD_HOME" BLOOD_OUT="$AGENT_BIN" "$SCRIPT_DIR/build.sh"
fi
[[ -x "$AGENT_BIN" ]] || die "guest-agent binary not executable: $AGENT_BIN"
command -v docker >/dev/null 2>&1 || die "docker is required to read glibc from $BLOOD_DOCKER_IMAGE"
docker image inspect "$BLOOD_DOCKER_IMAGE" >/dev/null 2>&1 || \
  die "cached Docker image '$BLOOD_DOCKER_IMAGE' not found locally"
command -v "$MKFS" >/dev/null 2>&1 || die "$MKFS is required"

work_base="${TMPDIR:-/tmp}"
mkdir -p "$work_base"
stage="$(mktemp -d "$work_base/blood-guest-rootfs.XXXXXX")"
cid=""
cleanup() { [[ -z "$cid" ]] || docker rm -f "$cid" >/dev/null 2>&1 || true; rm -rf "$stage"; }
trap cleanup EXIT
mkdir -p "$stage/root"

log "Staging rootfs from $ALPINE_TGZ"
tar -xzf "$ALPINE_TGZ" -C "$stage/root" --no-same-owner

install -D -m0755 "$AGENT_BIN" "$stage/root/usr/bin/guest-agent"
install -D -m0755 "$AGENT_BIN" "$stage/root/usr/local/bin/guest-agent"
install -D -m0755 "$GUEST_DIR/sbx-init.sh" "$stage/root/sbx-init"
mkdir -p "$stage/root/workspace" "$stage/root/home" "$stage/root/root" \
  "$stage/root/tmp" "$stage/root/run" "$stage/root/var/tmp" "$stage/root/var/log" \
  "$stage/root/etc/sbx" "$stage/root/dev" "$stage/root/proc" "$stage/root/sys"

# Native Blood binaries link against glibc; copy the matching loader and libc
# from the same Ubuntu 24.04 image that built the agent (Alpine's musl stays
# untouched for busybox and image binaries).
log "Packaging glibc loader + libc from $BLOOD_DOCKER_IMAGE"
cid="$(docker create "$BLOOD_DOCKER_IMAGE")"
mkdir -p "$stage/root/lib/x86_64-linux-gnu" "$stage/root/lib64"
docker cp "$cid:/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2" "$stage/root/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"
docker cp "$cid:/lib/x86_64-linux-gnu/libc.so.6" "$stage/root/lib/x86_64-linux-gnu/libc.so.6"
docker rm -f "$cid" >/dev/null
cid=""
rm -rf "$stage/root/lib64"
mkdir -p "$stage/root/lib64"
ln -s ../lib/x86_64-linux-gnu/ld-linux-x86-64.so.2 "$stage/root/lib64/ld-linux-x86-64.so.2"
chmod 0755 "$stage/root/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2" "$stage/root/lib/x86_64-linux-gnu/libc.so.6"

if [[ -n "${IMAGE_ENV_JSON:-}" ]]; then
  printf '%s' "$IMAGE_ENV_JSON" > "$stage/root/etc/sbx/environment.json"
  chmod 0644 "$stage/root/etc/sbx/environment.json"
fi

printf 'nameserver 127.0.0.1\n' > "$stage/root/etc/resolv.conf"
printf '127.0.0.1 localhost sandbox\n::1 ip6-localhost ip6-loopback\n' > "$stage/root/etc/hosts"

log "Building ext4 rootfs ($SIZE_MB MiB)"
mkdir -p "$(dirname "$OUT")"
tmp_out="${OUT}.tmp.$$"
rm -f "$tmp_out"
"$MKFS" -q -F -L sbxroot -d "$stage/root" -E lazy_itable_init=0,lazy_journal_init=0 "$tmp_out" "${SIZE_MB}M"
chmod 0644 "$tmp_out"
mv -f "$tmp_out" "$OUT"
trap - EXIT
rm -rf "$stage"
log "Built $OUT"
