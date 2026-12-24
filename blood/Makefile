SHELL := /bin/bash
.DEFAULT_GOAL := build

BLOOD_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
BLOOD_VERSION := 0.0.19
BLOOD_HOME ?= $(BLOOD_DIR)/.toolchain/blood-$(BLOOD_VERSION)
BLOOD_PROJECT_DIR ?= $(BLOOD_DIR)
BLOOD_OUT ?= $(BLOOD_DIR)/bin/biodome
BLOOD_ENTRY ?=
BLOOD_BUILD_FLAGS ?= --release
BLOOD_DOCKER_IMAGE ?= biodome-blood-build:0.0.19
BLOOD_DOCKER_MEMORY ?= 2g
BLOOD_ARCHIVE ?=

export BLOOD_DIR BLOOD_HOME BLOOD_PROJECT_DIR BLOOD_OUT BLOOD_ENTRY
export BLOOD_BUILD_FLAGS BLOOD_DOCKER_IMAGE BLOOD_DOCKER_MEMORY BLOOD_ARCHIVE

.PHONY: help build docker-build docker-image toolchain test clean distclean docker-host docker-client docker-runtime docker-guest test-runtime test-vm
.PHONY: docker-core docker-engine docker-render docker-images docker-sandbox docker-forward docker-microvm docker-network docker-egress test-core test-air-sentry test-images test-project test-secrets

help:
	@printf '%s\n' \
	  'Blood 0.0.19 native CLI build' \
	  '' \
	  'Targets:' \
	  '  make build         Build bin/biodome with the pinned local compiler (host execution)' \
	  '  make docker-image  Build the local Clang 18 build image (network during image build only)' \
	  '  make docker-build  Build bin/biodome in an isolated Docker container (no host compiler)' \
	  '  make docker-core   Build the full CLI, environment engine and runtime helpers' \
	  '  make docker-runtime  Build the CLI and Firecracker host and client binaries' \
	  '  make docker-guest    Build the Blood agent and its bootable Alpine filesystem' \
	  '  make toolchain     Download/verify official Blood 0.0.19 into .toolchain/ (ignored)' \
	  '  make test          Run the planner and VM dispatch tests' \
	  '  make test-runtime  Run the CLI and runtime checks without KVM' \
	  '  make test-core     Check the environment planner and runtime without a live VM' \
	  '  make test-air-sentry  Run QA on a disposable copy of the sibling checkout' \
	  '  make test-images   Import a local Docker fixture and test a real KVM fork' \
	  '  make test-project  Verify persistent project and cache behavior on KVM' \
	  '  make test-secrets  Verify action-only environment injection in Compose' \
	  '  make test-vm       Run the KVM lifecycle test with explicit guest assets and Firecracker' \
	  '  make clean         Remove bin/, .blood/, .build/' \
	  '  make distclean     clean plus remove the ignored .toolchain/' \
	  '' \
	  'Variables: BLOOD_HOME, BLOOD_PROJECT_DIR, BLOOD_OUT, BLOOD_ENTRY,' \
	  '           BLOOD_BUILD_FLAGS, BLOOD_DOCKER_IMAGE, BLOOD_DOCKER_MEMORY,' \
	  '           BLOOD_ARCHIVE, TMPDIR'

build:
	./scripts/build-local.sh

docker-image:
	./scripts/build-image.sh

docker-build:
	./scripts/docker-build.sh

docker-host:
	BLOOD_PROJECT_DIR=runtime BLOOD_OUT=bin/biodome-host ./scripts/docker-build.sh

docker-client:
	BLOOD_PROJECT_DIR=client BLOOD_OUT=bin/biodome-client ./scripts/docker-build.sh

docker-runtime: docker-build docker-host docker-client

docker-engine docker-render docker-images docker-sandbox docker-forward docker-network docker-egress: docker-%:
	BLOOD_PROJECT_DIR=$* BLOOD_OUT=bin/biodome-$* ./scripts/docker-build.sh

docker-microvm:
	BLOOD_PROJECT_DIR=microvm BLOOD_OUT=bin/microvm ./scripts/docker-build.sh

docker-core: docker-runtime docker-engine docker-render docker-images docker-sandbox docker-forward docker-network docker-egress docker-microvm

docker-guest:
	BLOOD_OUT="$(BLOOD_DIR)/guest/bin/guest-agent" ./guest/scripts/build.sh
	./guest/scripts/build-rootfs.sh

toolchain:
	./scripts/fetch-compiler.sh

test:
	cd "$(BLOOD_DIR)" && python3 tests/acceptance.py bin/biodome
	cd "$(BLOOD_DIR)" && python3 tests/dispatch.py bin/biodome
	cd "$(BLOOD_DIR)" && python3 tests/session.py bin/biodome
	cd "$(BLOOD_DIR)" && python3 tests/ssh.py bin/biodome

test-runtime: test
	python3 client/tests/test_client.py bin/biodome-client
	python3 runtime/tests/test_host.py

test-core: test-runtime
	python3 tests/port.py bin/biodome
	python3 tests/action_plan.py bin/biodome
	python3 tests/services.py bin/biodome
	python3 tests/secrets_plan.py bin/biodome
	python3 forward/tests/test_forward.py bin/biodome-forward
	python3 network/tests/offline.py bin/biodome-network
	python3 egress/tests/test_egress.py bin/biodome-egress
	python3 tests/compat.py bin/microvm
	python3 tests/render.py bin/biodome
	python3 tests/render_services.py bin/biodome
	python3 tests/engine.py bin/biodome
	python3 tests/parallel.py bin/biodome
	python3 tests/results.py bin/biodome-engine
	python3 tests/cache.py
	python3 tests/persistent.py

test-air-sentry:
	python3 tests/air_sentry.py --run bin/biodome

test-images:
	python3 images/tests/smoke.py --live

test-project:
	python3 tests/live_project.py bin/biodome --live

test-secrets:
	python3 tests/live_secrets.py bin/biodome --live

test-vm:
	@test -n "$$MICROVM_ASSETS" && test -n "$$MICROVM_FIRECRACKER" || \
	  { echo 'Set MICROVM_ASSETS and MICROVM_FIRECRACKER first' >&2; exit 1; }
	python3 tests/firecracker.py

clean:
	$(MAKE) -C guest clean
	rm -rf "$(BLOOD_DIR)/bin" "$(BLOOD_DIR)/.blood" "$(BLOOD_DIR)/.build"

distclean: clean
	rm -rf "$(BLOOD_DIR)/.toolchain"
