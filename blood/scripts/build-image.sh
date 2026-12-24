#!/usr/bin/env bash
# Build the dedicated local Blood build image. Network access is used only
# here, during image construction; compiler runs always use --network none.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
# shellcheck source=scripts/common.sh
source "$SCRIPT_DIR/common.sh"

blood_init_paths

command -v docker >/dev/null 2>&1 || die "docker is required to build the image"
dockerfile="$BLOOD_DIR/docker/Dockerfile"
[[ -f "$dockerfile" ]] || die "Dockerfile not found: $dockerfile"

image="$BLOOD_DOCKER_IMAGE"
log "Building Blood $BLOOD_VERSION build image: $image"
log "  Dockerfile: $dockerfile"
log "  Context:    $(dirname "$dockerfile")"
log "Network is used only for apt during this image build; compiler builds stay offline."

docker build \
  --tag "$image" \
  --file "$dockerfile" \
  "$(dirname "$dockerfile")"

clang_version="$(docker run --rm \
  --pull=never \
  --network none \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --entrypoint /usr/bin/clang-18 \
  "$image" --version | head -n 1)"
log "Built $image with $clang_version"
