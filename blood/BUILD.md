# Building the Blood 0.0.19 native CLI

This directory contains self-contained build tooling for the experimental
native `biodome` CLI, pinned to **Blood 0.0.19**. Compiler binaries and build
outputs stay in ignored directories and are never committed.

## Native environment engine

The project uses the same pinned compiler for the CLI and each helper.
From `blood/`, run `make toolchain` and `make docker-image` once, then:

```sh
make docker-core
make test-core
```

`docker-core` includes the host runtime build below. It also builds the
environment engine, recipe renderer, image importer, sandbox runner,
forwarding, network and egress helpers, and the [TypeScript driver's
microvm executable](microvm/README.md) into
`bin/`. Keep the binaries together; the CLI resolves helpers relative to
itself. No npm installation is required for this build. `test-core` uses
Python 3.11+ for developer checks. It does not provision an application.

Building the guest filesystem is separate because it also requires Alpine
assets. See the live tests below before using a Firecracker target.

After preparing the [host and guest assets](#host-runtime), `make test-project`
exercises a disposable Node project on KVM. The test uses a short private
directory under `$HOME` for its snapshot, starts a persistent VM, checks
that an isolated action cannot change its state, and tests cache pruning
from another VM state directory. It requires local Docker and enough disk
space to import an image and create a 4 GiB snapshot.

### Air Sentry acceptance

From `blood/`, run `make test-air-sentry` with a sibling `air-sentry`
checkout, or `make test-air-sentry AIR_SENTRY_DIR=/path/to/air-sentry`.
This requires Docker Compose, the project lockfile, generated Convex bindings
and the QA scripts. Use a trusted source tree without credentials. The test
copies it to a temporary directory, skips common credential files, and
installs the [example configuration](examples/air-sentry/biodome.toml)
there. Image builds can download application dependencies and use Docker's
build cache.

The suite runs typechecking, unit tests and a browser smoke test, checks
the JSON report and both PNGs, and expects the negative action to return
17 while still collecting its report. It deletes the temporary checkout
and evidence after each test. To retain evidence, run the action directly
in a configured project as described in the [CLI guide](README.md).

### Comparing sequential and parallel Air Sentry runs

With the KVM assets below installed, run from `blood/`:

```sh
python3 tests/bench_air_sentry.py --stage-only
python3 tests/bench_air_sentry.py --native-parallel --trials 3 --output /tmp/air-sentry-bench.json
```

The [benchmark](examples/air-sentry/benchmark/README.md) creates a temporary
checkout, partitions the smoke script into three actions and prepares one
shared snapshot. It compares the unmodified smoke action with three parallel
forks. The measurements report preparation separately. Budget 2 vCPUs and
4 GiB per fork, plus space on disk for the image and snapshot. This measures
wall-clock latency at different concurrency levels, not CPU efficiency.

## Host runtime

After the toolchain and Docker image are ready, run these commands in `blood/`:

```sh
make docker-runtime
make test-runtime
```

This builds `bin/biodome`, `bin/biodome-host` and `bin/biodome-client`.
The tests use Python 3.11+ and run without KVM. The host and client communicate
with Firecracker and the guest through Unix sockets. See the
[host runtime notes](runtime/README.md) for asset and state directory rules.

The live test needs Linux with `/dev/kvm`, a Firecracker executable, a
compatible kernel and an agent-equipped guest filesystem. To run the Blood
agent, use the [verified asset bootstrap](ASSETS.md) from `blood/`:

```sh
runtime="$(cd ../packages/core/runtime/microvm && pwd)"
./scripts/microvm-assets.sh
make docker-guest
export MICROVM_ASSETS="$PWD/guest/bin"
export MICROVM_FIRECRACKER="$runtime/bin/firecracker"
make test-vm
```

The kernel, Alpine archive and Firecracker are external assets. These
commands reuse their local copies without invoking Go. The guest image
includes the matching glibc loader and libc from the build container.
This lifecycle test uses the Blood host and client. The guest agent
comes from the supplied `rootfs-base.ext4`. The test creates a private
state directory, snapshots a guest, restores two independent forks, checks
their contents and removes the VMs.

### Comparing local lifecycle latency

Run the lifecycle benchmark from `blood/` on the KVM worker:

```sh
runtime=../packages/core/runtime/microvm
python3 tests/bench_lifecycle.py --trials 30 \
  --blood bin/biodome --blood-assets guest/bin \
  --firecracker "$runtime/bin/firecracker"
```

To reproduce the historical comparison, add `--go /archive/bin/microvm`
and `--go-assets /archive/assets` from an independent archive.
Each stack uses a separate disposable home and its own guest filesystem.
Use copies of the same kernel in the two asset directories. The JSON report
includes one cold boot and snapshot per stack, then interleaved measurements
of fresh CLI processes restoring a VM, executing `/bin/true` and removing
the VM. The total is measured per cycle, so its median can differ from the
sum of the three component medians. These local timings exclude SSH, project
builds, workspace transfer and application startup.

After adding managed networking, a 20-trial Blood-only run on the local
Linux/KVM worker measured a 16.16 ms median and 58.16 ms p95 for the full
offline cycle. Median fork, exec and removal times were 11.25, 2.14 and
2.55 ms respectively. The host skips network teardown only when the VM
directory and metadata show that it has no managed networking. These
measurements exclude network-enabled VMs.

#### Historical comparison

On a Ryzen 7 5700G Linux host, 50 interleaved cycles per stack (256 MiB,
one vCPU, same kernel and Firecracker, tmpfs) produced these wall times:

| Operation | Blood median | Go median | Blood p95 | Go p95 |
| --- | ---: | ---: | ---: | ---: |
| Fork | 10.78 ms | 14.47 ms | 12.03 ms | 15.53 ms |
| Execute `/bin/true` | 2.01 ms | 3.36 ms | 2.14 ms | 3.52 ms |
| Remove | 2.35 ms | 7.33 ms | 44.09 ms | 43.43 ms |
| Full cycle | 15.47 ms | 25.50 ms | 56.30 ms | 62.18 ms |

The single cold boot plus snapshot was 425.58 ms for Blood and 426.53 ms
for Go. Both stacks finished with zero sandboxes. The largest outliers came
from teardown. Treat these results as a local baseline, not a latency guarantee.

## Expected layout

```text
blood/
  Makefile                 build, toolchain, test, and clean targets
  BUILD.md                 this guide
  .gitignore               ignores outputs, caches, and local compilers
  README.md                CLI behavior and examples
  package.blood            Blood package manifest (maintained with the sources)
  main.blood / core/       CLI, configuration and planning
  engine/ / render/        application lifecycle and Compose image generation
  images/ / sandbox/       image preparation and Firecracker actions
  runtime/ / client/       host lifecycle and vsock commands
  guest/                   guest agent and filesystem builder
  tests/acceptance.py      acceptance tests
  scripts/
    common.sh              shared pins, checks, and path handling
    fetch-compiler.sh      download/copy and verify the official release
    build-local.sh         local pinned-compiler build
    build-image.sh         build the dedicated local Docker build image
    docker-build.sh        isolated Docker build
  docker/
    Dockerfile             Ubuntu 24.04 + Clang 18 + libc6-dev build image
  .toolchain/blood-0.0.19/ ignored local compiler (blood + std-store)
  .blood/                  ignored compiler cache
  bin/biodome              ignored native binary output
```

The build defaults to the project in this directory (`blood/`). It reads the
entry point from `package.blood` if present; `BLOOD_ENTRY` overrides it.

## Compiler pin

The scripts pin the official x86-64 Linux release of Blood 0.0.19:

- Archive: `blood-0.0.19-linux-x86_64.tar.gz`
- Archive SHA-256: `1ed9c1a22f26a5de04901a0cd2ac4e5dc86fc74dc1151231d30cc01f88a1b9c8`
- Compiler binary SHA-256: `64eca06fd298496edcc7b99600f6f7dbee20939b64cfa46b2c255155e76c573d`

An extracted compiler directory must contain `blood` (the executable) and
`std-store/` side by side. Point `BLOOD_HOME` at an existing verified
extraction, or let `make toolchain` fetch it into the ignored
`.toolchain/blood-0.0.19` directory:

```sh
# Download from the official GitHub release URL and verify the pinned hashes.
make toolchain

# Or extract from an already downloaded official archive without network.
BLOOD_ARCHIVE=/absolute/path/to/blood-0.0.19-linux-x86_64.tar.gz make toolchain
```

`make toolchain` uses no vendor install script and makes no global changes.
If `.toolchain/` is used, `make build` and `make docker-build` find it without
setting `BLOOD_HOME`.

## Build with a local pinned compiler

```sh
BLOOD_HOME=/absolute/path/to/blood-0.0.19 make build
```

This runs the pinned compiler on the host, so the host needs Clang 16+ (or a
compatible `BLOOD_CC`) and the standard Linux native build prerequisites for
Blood. The output is `bin/biodome`. The compiler cache is written under
`.blood/` and is ignored.

Useful overrides:

| Variable | Default | Purpose |
|---|---|---|
| `BLOOD_HOME` | `.toolchain/blood-0.0.19` | Verified compiler directory containing `blood` and `std-store/` |
| `BLOOD_PROJECT_DIR` | `blood/` | Directory containing `package.blood` |
| `BLOOD_OUT` | `blood/bin/biodome` | Output binary path |
| `BLOOD_ENTRY` | manifest entry | Optional entry symbol or source path passed to `blood build` |
| `BLOOD_BUILD_FLAGS` | `--release` | Space-separated compiler build flags |
| `TMPDIR` | `/tmp` | Scratch directory for staging |

## Build inside isolated Docker

Build the dedicated local image once (network is needed only during this
image build, for Docker's base image and official Ubuntu apt sources):

```sh
make docker-image
```

This creates `biodome-blood-build:0.0.19` from `docker/Dockerfile`: Ubuntu
24.04 pinned by digest, with `clang-18`, `libc6-dev`, and `binutils` from the
official Ubuntu repositories. No vendor install script or host compiler is
used.

Then build the CLI offline in a disposable container:

```sh
BLOOD_HOME=/absolute/path/to/blood-0.0.19 make docker-build
```

`make docker-build` never executes the compiler on the host. It:

1. Verifies the pinned compiler binary by SHA-256 without running it.
2. Stages a disposable copy of the project in `$TMPDIR`.
3. Runs a single `--rm` container with `--pull=never --network none
   --read-only --cap-drop ALL --security-opt no-new-privileges`, as the
   current non-root UID/GID, with PID and memory limits.
4. Mounts the staged project read-write at `/work`, the pinned compiler
   read-only at `/opt/blood`, and provides only a tmpfs `/tmp`.
5. Copies `bin/biodome` from the staged build to `BLOOD_OUT` and removes the
   staging directory.

The default image is the local `biodome-blood-build:0.0.19` image. It must
already exist locally; no image pull is attempted during `make docker-build`.
Override `BLOOD_DOCKER_IMAGE` to use another locally cached image with the
required build tools. `BLOOD_DOCKER_MEMORY` defaults to `2g`.

If network is unavailable while setting up the image, use a locally cached
image containing Clang 16+ via `BLOOD_DOCKER_IMAGE`, or fall back to
`make build` with a local Clang 16+ toolchain. The earlier `swift:5.9-jammy`
image has Clang 13 and is not used by default: it can build a tiny smoke
program, but rejects LLVM IR that newer Clang versions accept.

## Smoke test without application sources

If `package.blood` or the application sources are not ready yet, build a
temporary minimal program through the same isolated path:

```sh
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cat >"$tmp/package.blood" <<'EOF'
Package {
    name: "version"
    entry: "version.main"
}
EOF
cat >"$tmp/version.blood" <<'EOF'
namespace version

pub fn main() -> u8 needs { std.sys.Stdio } fails { std.sys.IoError } {
    std.sys.Stdio.write_out("bench-cli 0.0.19\n")?
    0
}
EOF
BLOOD_HOME=/absolute/path/to/blood-0.0.19 \
  BLOOD_PROJECT_DIR="$tmp" \
  BLOOD_OUT="$tmp/biodome" \
  make docker-build
"$tmp/biodome"
```

## Tests and cleanup

```sh
make test
```

From `blood/`, this runs exactly:

```sh
python3 tests/acceptance.py bin/biodome
```

It requires both `bin/biodome` and `tests/acceptance.py`.

```sh
make clean      # remove bin/, .blood/, .build/
make distclean  # clean, then remove the ignored .toolchain/
```

Do not commit `bin/`, `.toolchain/`, `.blood/`, `.build/`, or any compiler
binary. The `.gitignore` in this directory covers those paths.
