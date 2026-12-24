SHELL := /bin/bash
.DEFAULT_GOAL := help
GUEST_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
BLOOD_HOME ?= $(abspath $(GUEST_DIR)/../.toolchain/blood-0.0.19)

.PHONY: help build rootfs smoke environment exec-events ingress test clean
help:
	@printf '%s\n' \
	  'Native Blood 0.0.19 guest agent' \
	  '  make build       Isolated Docker build -> bin/guest-agent' \
	  '  make rootfs      Disposable Alpine+glibc rootfs -> bin/rootfs-base.ext4' \
	  '  make smoke       Firecracker end-to-end protocol/network test' \
	  '  make environment Verify image environment loading' \
	  '  make exec-events Focused event-driven exec/exit regression tests' \
	  '  make ingress     Focused ingress concurrency/half-close/disconnect tests' \
	  '  make test        smoke + environment + exec-events + ingress' \
	  '  make clean       Remove bin/ and .blood/' \
	  'Set BLOOD_HOME to the pinned compiler directory.'
build:
	BLOOD_HOME="$(BLOOD_HOME)" "$(GUEST_DIR)/scripts/build.sh"
rootfs:
	BLOOD_HOME="$(BLOOD_HOME)" "$(GUEST_DIR)/scripts/build-rootfs.sh"
smoke:
	python3 "$(GUEST_DIR)/tests/smoke.py"
environment:
	python3 "$(GUEST_DIR)/tests/environment.py"
exec-events:
	python3 "$(GUEST_DIR)/tests/exec_events.py"
ingress:
	python3 "$(GUEST_DIR)/tests/ingress.py"
test: smoke environment exec-events ingress
clean:
	rm -rf "$(GUEST_DIR)/bin" "$(GUEST_DIR)/.blood"
