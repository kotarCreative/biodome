#!/usr/bin/env bash
# Build the native Blood guest agent in the isolated local build image.
# The host compiler is never executed and the active Go runtime assets are
# never touched.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
GUEST_DIR="$(cd "$SCRIPT_DIR/.." && pwd -P)"
BLOOD_HOME="${BLOOD_HOME:-$GUEST_DIR/../.toolchain/blood-0.0.19}"
BLOOD_DOCKER_IMAGE="${BLOOD_DOCKER_IMAGE:-biodome-blood-build:0.0.19}"
BLOOD_OUT="${BLOOD_OUT:-$GUEST_DIR/bin/guest-agent}"
BLOOD_BIN_SHA256="64eca06fd298496edcc7b99600f6f7dbee20939b64cfa46b2c255155e76c573d"

log() { printf '==> %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[[ -d "$BLOOD_HOME" ]] || die "Blood compiler directory not found: $BLOOD_HOME (set BLOOD_HOME)"
BLOOD_HOME="$(cd "$BLOOD_HOME" && pwd -P)"
[[ -x "$BLOOD_HOME/blood" ]] || die "missing compiler binary: $BLOOD_HOME/blood"
[[ -d "$BLOOD_HOME/std-store" ]] || die "missing compiler std-store: $BLOOD_HOME/std-store"
actual="$(sha256sum "$BLOOD_HOME/blood" | awk '{print $1}')"
[[ "$actual" == "$BLOOD_BIN_SHA256" ]] || die "compiler checksum mismatch: expected $BLOOD_BIN_SHA256, got $actual"
command -v docker >/dev/null 2>&1 || die "docker is required"
docker image inspect "$BLOOD_DOCKER_IMAGE" >/dev/null 2>&1 || \
  die "cached Docker image '$BLOOD_DOCKER_IMAGE' not found locally; run blood/scripts/build-image.sh first"

out_dir="$(dirname "$BLOOD_OUT")"
mkdir -p "$out_dir"
BLOOD_OUT="$(cd "$out_dir" && pwd -P)/$(basename "$BLOOD_OUT")"

work_base="${TMPDIR:-/tmp}"
mkdir -p "$work_base"
stage="$(mktemp -d "$work_base/blood-guest-build.XXXXXX")"
tmp_out="${BLOOD_OUT}.tmp.$$"
cleanup() { rm -rf "$stage"; rm -f "$tmp_out"; }
trap cleanup EXIT

mkdir -p "$stage/project"
tar -C "$GUEST_DIR" \
  --exclude='./bin' \
  --exclude='./.blood' \
  --exclude='./.build' \
  --exclude='./.toolchain' \
  -cf - . | tar -C "$stage/project" -xf -

log "Building native Blood guest agent in isolated Docker container"
log "  image:    $BLOOD_DOCKER_IMAGE"
log "  compiler: $BLOOD_HOME (read-only mount)"
log "  project:  $GUEST_DIR (staged copy)"
log "  output:   $BLOOD_OUT"

docker run --rm \
  --pull=never \
  --network none \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" \
  --pids-limit 256 \
  --memory 2g \
  --mount "type=bind,src=$stage/project,dst=/work" \
  --mount "type=bind,src=$BLOOD_HOME,dst=/opt/blood,readonly" \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m \
  --workdir /work \
  --env HOME=/tmp \
  --env BLOOD_STD_STORE=/opt/blood/std-store \
  --entrypoint /opt/blood/blood \
  "$BLOOD_DOCKER_IMAGE" \
  build --release -o /work/bin/guest-agent

built="$stage/project/bin/guest-agent"
[[ -s "$built" ]] || die "container build did not produce $built"
cp "$built" "$tmp_out"
chmod 755 "$tmp_out"
mv -f "$tmp_out" "$BLOOD_OUT"
trap - EXIT
rm -rf "$stage"
log "Built $BLOOD_OUT"
