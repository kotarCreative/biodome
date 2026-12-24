# Local sandbox performance

These measurements describe one Linux host (Ryzen 7 5700G, 16 logical CPUs,
27 GiB RAM, Node 26.15.0). Use them to compare paths on this machine.
Recheck with a representative application before setting a performance budget.

The Firecracker, workspace-transfer, and image-import timings below were
recorded with the earlier Go `microvm` CLI (including the Go-only `bench-exec`
diagnostic). They are retained as historical local baselines, not Blood-specific
measurements; the Blood runtime keeps compatible file formats and commands
except where noted in [native setup](../packages/core/runtime/microvm/README.md),
and `bench-exec` is not implemented there. The Node startup and JavaScript
runtime comparisons do not depend on the microVM implementation.

## Native Firecracker

The native CLI used 2 vCPUs, 256 MiB of guest RAM and tmpfs for disposable
state. The guest had no network. Readiness means the guest agent could accept
commands. A database, application server or browser may need additional time.

| Operation                                    |           Observed time |
| -------------------------------------------- | ----------------------: |
| Boot to agent readiness (5 trials)           |              453–470 ms |
| Save snapshot of running guest (1 trial)     |                  149 ms |
| Restore to agent readiness (6 trials)        |                11–14 ms |
| Restore including native CLI launch          |                15–18 ms |
| Eight concurrent restores, whole batch       |                21–23 ms |
| `exec true` via native CLI on restored guest |                  7–8 ms |
| Remove restored guest and state              | 9 ms typical, 40 ms max |

For 200 calls through the historical Go-only `bench-exec` diagnostic, the
median no-op RPC took 510 µs (p95 667 µs). The median write took 788 µs (p95
1,046 µs). These exclude per-command CLI startup. `rm` destroys the guest; to
reset, restore a new guest from the same snapshot. The Blood compatibility CLI
does not implement `bench-exec`; loop `exec` calls if you need to re-sample.

To sample the Blood path from the repo root with [runtime assets](../packages/core/runtime/microvm/README.md)
already prepared, use a fresh, private, short `MICROVM_HOME` separate from any
legacy Go state and disposable names:

```bash
MICROVM_HOME="$(mktemp -d)" || exit 1
export MICROVM_HOME
vm=blood/bin/microvm
"$vm" create base --mem 256 --vcpu 2
"$vm" snapshot base --out "$MICROVM_HOME/snapshot"
"$vm" fork trial --snapshot "$MICROVM_HOME/snapshot"
"$vm" exec trial -- true
"$vm" rm trial
"$vm" rm base
```

Rebuild the Blood runtime and guest assets (`npm run microvm:build`,
`npm run microvm:rootfs`) and fresh images before measuring. Snapshotting stops
the source VM. Remove the disposable snapshot after all forks have stopped.
Never bake credentials or user-specific data into a shared snapshot.

## Node startup

Wall-clock medians for fresh processes, using the built workspaces. The
uncached and warm cases used ten runs after two warmups. First-use timings
used five separate empty directories for `NODE_COMPILE_CACHE`.

| Command                    | Default | Empty cache | Populated cache |
| -------------------------- | ------: | ----------: | --------------: |
| CLI `--help`               |  211 ms |      233 ms |          171 ms |
| CLI `--no-events profiles` |  223 ms |      243 ms |          183 ms |
| Import Core                |  193 ms |      212 ms |          159 ms |

Bare Node startup took 22 ms. Repeated dry-run `buildPlan` calls for a tiny
project in one process took 0.234 ms median (100 calls). For frequent
invocations, measure the complete workload in a single Node process before
optimizing plan construction. A private Node compile cache can help repeated
CLI calls, with a first-use cost of about 20 ms on this host.

## End-to-end isolated action

Five CLI calls and five in-process Core calls ran the same shell command
in fresh guests, collected a seven-byte artifact and removed each guest.
All ten returned the expected content. The prebuilt Alpine fixture used
one vCPU and 256 MiB of RAM. A disposable rootfs copy supplied the `biodome`
user; a prepared image manifest bypassed Docker import. These times exclude
building, networking and application readiness.

| Path                                               |      Wall time |
| -------------------------------------------------- | -------------: |
| `biodome run local tiny --isolated --json`         |  350 ms median |
| First Core call after Node and Core loaded         |         148 ms |
| Four subsequent isolated Core calls                | 99–106 ms each |
| Five Core calls including one Node process startup |   777 ms total |

The CLI spent a median 214 ms outside the run event. The action itself took
94 ms, including about 66 ms preparing the guest, 10 ms executing, 7 ms
collecting the artifact and 11 ms cleaning up. The in-process test used
`buildTaskPlanEffect`, driver availability checks and `orchestrateTask` with
`isolated: true` and file event logging. This differs from repeated `env.exec`
calls, which share a live target.

## JavaScript runtime comparison

In a separate run, each runtime launched the same built CLI for five
isolated actions in rotating order using the prepared Alpine fixture above.
All 15 runs returned `tiny-ok`, collected the seven-byte artifact and left no
sandboxes. Times are medians; each trial started a fresh JavaScript process.

| Runtime               | End-to-end wall time | Guest ready after restore |
| --------------------- | -------------------: | ------------------------: |
| Node 26.15.0          |             357.8 ms |                     13 ms |
| Bun 1.5.0             |             253.3 ms |                     14 ms |
| Deno 2.9.9 (`run -A`) |             323.4 ms |                     13 ms |

Bun saved about 105 ms per invocation on this workload. Teardown varied
between roughly 10 and 43 ms across runtimes. For repeated trials, the warm
Node process above still had lower latency. This comparison covers one
command on one host; it does not qualify Bun or Deno for all providers.
Deno ran with full permissions on a trusted fixture.

## Workspace transfer

Native `microvm push` measured on the same host (kernel 7.3.6-17-omarchy)
with 2 vCPUs, 256 MiB RAM, no network and a bare Alpine guest. Trials ran
sequentially with no warmup; each used a fresh fork from one snapshot, and
fork readiness (12–14 ms) is excluded. Timing is host wall time around the CLI
command, including CLI startup, tar/base64 JSON transfer over vsock, guest
decode and extraction into `/workspace/bm`. Payloads were synthetic flat
directories of 1 KiB files or one random file; all 15 trials succeeded and
matched the exact guest file set and every SHA-256 hash.

| Payload                 | Median of 3 trials |          Range |
| ----------------------- | -----------------: | -------------: |
| 1 file, 1 KiB           |             4.5 ms |     4.1–4.5 ms |
| 1,000 files, 1 KiB each |            88.7 ms |   87.4–90.7 ms |
| 5,000 files, 1 KiB each |           361.7 ms | 359.7–368.8 ms |
| 1 file, 10 MiB          |           238.9 ms | 238.7–240.0 ms |
| 1 file, 25 MiB          |           559.2 ms | 550.8–562.8 ms |

A second run compared an unfiltered push with
`--exclude node_modules --exclude .biodome-build` under the same guest
configuration and timing boundaries, using five fresh forks per mode in
alternating order. The synthetic tree contained 5,000 1 KiB files: 4,500 under
nested `node_modules/pkg-XX/node_modules/...` paths, 400 under `.biodome-build`
and 100 under `src`. Every trial matched the expected guest file list and all
100 source SHA-256 hashes; filtered pushes left only the 100 `src` files.

| Push mode                                         | Guest files | Median of 5 trials |          Range |
| ------------------------------------------------- | ----------: | -----------------: | -------------: |
| Unfiltered                                        |       5,000 |           394.3 ms | 385.7–399.9 ms |
| `--exclude node_modules --exclude .biodome-build` |         100 |            20.4 ms |   19.1–22.8 ms |

Exclusions reduced median push time by about 19 times (95% lower).

## Repeated image imports

Importing a local Alpine image into Firecracker took 1,695 ms on the first
run and 63 ms on the second (256 MiB, one vCPU). Truncating a cached artifact
triggered a 1,653 ms rebuild, followed by a 64 ms cache hit. These times
cover `microvm image import` only; Docker Compose build time is separate.

Reuse requires matching Docker image ID, memory, CPU count, agent and init
scripts, kernel, Firecracker binary and snapshot formats. The runtime checks
artifact sizes and serializes imports for the same name. If an existing name
refers to an incompatible or legacy image, use a new name or explicitly
retire the old image after its guests have stopped.

## What to optimize

- **Repeated isolated actions:** keep one Core caller alive and restore a fresh
  guest per trial. Measure from action submission through artifact collection
  and teardown. Reusing a live guest for separate trials would also reuse
  mutations from earlier trials.
- **Workspace transfer:** the [driver](../packages/core/src/runtime/microvm.ts)
  sends `workspacePath` or the whole project root on each start. The
  [Blood archive writer](../blood/guest/src/files.blood)
  walks every file. Start with a staged `workspacePath` containing just the
  intended inputs. Verify that generated runtime files are present and old
  results are absent. Benchmark the same checkout after accumulating 100 runs.
