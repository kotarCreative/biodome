#!/usr/bin/env bash
# Builds the base rootfs (Alpine + guest-agent + init) as a raw ext4 image.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ASSETS="${MICROVM_ASSETS:-$ROOT/assets}"
ALPINE_VER="${ALPINE_VER:-3.24.3}"
ALPINE_TGZ="$ASSETS/alpine-minirootfs-$ALPINE_VER-x86_64.tar.gz"
OUT="$ASSETS/rootfs-base.ext4"
SIZE_MB="${SIZE_MB:-1024}"

mkdir -p "$ASSETS"

if [[ ! -f "$ALPINE_TGZ" ]]; then
  curl -fsSL -o "$ALPINE_TGZ" \
    "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/alpine-minirootfs-$ALPINE_VER-x86_64.tar.gz"
fi

echo "==> building guest-agent"
(cd "$ROOT" && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -trimpath -ldflags='-s -w' -o "$ASSETS/guest-agent" ./cmd/guest-agent)

echo "==> staging rootfs"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
tar xzf "$ALPINE_TGZ" -C "$STAGE"
install -D -m0755 "$ASSETS/guest-agent" "$STAGE/usr/bin/guest-agent"
mkdir -p "$STAGE/workspace" "$STAGE/home" "$STAGE/root" "$STAGE/tmp" "$STAGE/run"

install -m0755 "$ROOT/guest/sbx-init.sh" "$STAGE/sbx-init"
mkdir -p "$STAGE/usr/local/bin"
install -m0755 "$ASSETS/guest-agent" "$STAGE/usr/local/bin/guest-agent"
printf 'nameserver 127.0.0.1\n' > "$STAGE/etc/resolv.conf"


echo "==> mkfs.ext4 ($SIZE_MB MiB)"
rm -f "$OUT"
mkfs.ext4 -q -F -L sbxroot -d "$STAGE" -E lazy_itable_init=0,lazy_journal_init=0 "$OUT" "${SIZE_MB}M"
chmod 0644 "$OUT"
ls -lh "$OUT"
