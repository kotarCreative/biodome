# Firecracker sandbox prototype — results

Measured 2026-10-24 on this machine.

These are the initial prototype measurements. The networking, file-transfer and
egress-policy caveats below describe that benchmark revision, not the current
runtime; those features have since been implemented (see `README.md`).

## Environment

|                 |                                                                  |
| --------------- | ---------------------------------------------------------------- |
| CPU             | AMD, 16 logical cores, SVM (nested paging), `/dev/kvm` available |
| RAM             | 27.9 GiB (≈ 10 GiB free during tests)                            |
| Disk            | 464 GiB ext4 (LVM), 134 GiB free                                 |
| Host kernel     | 7.2.5-3-omarchy (Arch/Omarchy)                                   |
| VMM             | Firecracker v1.17.0 (unprivileged, default seccomp on)           |
| Guest kernel    | 6.1.102 (Firecracker CI build, virtio built in)                  |
| Guest rootfs    | Alpine 3.24.3, ext4, read-only, shared by all clones             |
| Control plane   | virtio-vsock over a per-VM unix socket, `CONNECT <port>`         |
| Sandbox default | 2 vCPU, 256 MiB, workspace on tmpfs                              |

## How it was measured

- **Cold boot** — spawn `firecracker`, configure via API, `InstanceStart`, then
  time until the guest agent answers an exec RPC. 5 samples.
- **Snapshot** — boot a sandbox, write a prepared workspace, `PATCH /vm Paused`,
  then `PUT /snapshot/create` (full snapshot: vmstate + memory file).
- **Fork restore** — new `firecracker` process, `PUT /snapshot/load` with
  `vsock_override` (unique control socket per clone), `resume_vm: true`, time
  until the agent answers.
- **Fan-out** — N forks launched concurrently from one snapshot; wall time for
  all N to be ready.
- **Isolation** — every clone writes a unique token to `/workspace`, then all
  clones read back their own token _and_ the inherited prepared state.
- **Exec latency** — 200 round-trips over a persistent vsock connection.
- **Memory** — `Pss` from `/proc/<pid>/smaps_rollup` per firecracker process.

## Results

| Metric                                   | Result                                       |
| ---------------------------------------- | -------------------------------------------- |
| Cold boot → agent ready                  | **436 ms** (p50)                             |
| Snapshot, 256 MiB VM                     | **96 ms**                                    |
| Snapshot, 1 GiB VM with 400 MiB resident | **337 ms**                                   |
| Fork restore → agent ready               | **12 ms** (p50, n=24)                        |
| Fork fan-out, 24 concurrent              | **57–182 ms** total (2–7 ms per sandbox)     |
| Fork fan-out, 48 concurrent              | **120 ms** total                             |
| Exec RPC round-trip                      | **492 µs** p50, 605 µs p95 (noop)            |
| Exec RPC with a write+read               | **766 µs** p50, 994 µs p95                   |
| 24 parallel CPU workloads                | **1.30 s** (300k shell loop iterations each) |
| 48 parallel execs                        | **38 ms** total                              |
| Memory, idle clone                       | **~12 MiB PSS** (256 MiB configured)         |
| Memory, 48 idle clones                   | **144 MiB PSS** total                        |
| Isolation failures                       | **0 / 24**                                   |

### Baselines

| Metric                                      | Result      |
| ------------------------------------------- | ----------- |
| `docker run --rm alpine true`               | **~300 ms** |
| `docker exec` (CLI, includes process spawn) | **~34 ms**  |
| microVM cold boot                           | 436 ms      |
| microVM fork                                | **12 ms**   |

A cold microVM is roughly the same cost as a `docker run` on this machine
(Docker's client/daemon path dominates). A forked microVM is ~25× cheaper than
either, with VM-level isolation instead of namespace isolation.

## What the memory numbers mean

Firecracker restores by mapping the snapshot's memory file, so forks start
lazily: an idle 256 MiB clone costs ~12 MiB of real memory, and pages shared
read-only stay shared across clones.

Writes are copy-on-write at the host page level, so isolated mutable state is
what costs RAM:

| Scenario                                    | Private memory                   |
| ------------------------------------------- | -------------------------------- |
| 5 clones, 400 MiB of read-only shared state | ~80 MiB each (shared page cache) |
| 5 clones, each mutating 400 MiB             | ~2.1 GiB total (~420 MiB each)   |

Snapshots are not free on disk: the memory file is the full configured guest
RAM (1 GiB VM → 1 GiB file), written at ~3 GB/s here.

## Honest caveats

- **Fork latency is lazy.** 12 ms is time-to-first-instruction, not
  time-to-warm-cache. First touch of a cold page costs a fault; reading 400 MiB
  of resident state took ~39 ms per clone (page-cache warm).
- **No guest networking yet.** Firecracker only emulates virtio-net over a tap
  device. Outbound networking needs a tap + NAT (root) or a rootless
  netns + `passt` setup. Not implemented in this prototype.
- **Workspace is ephemeral.** The root disk is read-only and shared; `/workspace`
  is tmpfs inside guest RAM. Great for isolated parallel actions, but writes are
  lost when the sandbox dies and count against guest RAM.
- **No durable per-sandbox disk.** A persistent writable disk per fork needs
  either per-clone image copies plus a mount-namespace bind (snapshot load has no
  drive-path override) or a network filesystem.
- **No host↔guest file transfer yet**, so agents can't read a host repo directly.
  The natural fix is tar-over-vsock in the guest agent.
- **Not hardened for production.** No jailer/chroot, no cgroup limits on the
  firecracker processes, no egress policy, no snapshot encryption or TTL reaper.

## Where this fits

| Option                         | Fork             | Networking            | Shared FS         | Notes                             |
| ------------------------------ | ---------------- | --------------------- | ----------------- | --------------------------------- |
| Firecracker (this)             | ~12 ms           | tap only              | none (block only) | Most control, most plumbing       |
| Cloud Hypervisor               | snapshot/restore | tap / vhost-user      | virtiofs          | Better for workspace-heavy agents |
| libkrun (microsandbox, krunvm) | snapshot/fork    | TSI (no tap, no root) | virtiofs          | Fastest path to a product         |
| Docker container               | n/a              | bridge                | bind mount        | ~300 ms, namespace isolation only |

For an agent sandbox manager, the Firecracker model is: **one baked snapshot per
image + fork per action + TTL reaper**. That gives 12 ms isolated starts and
~12 MiB idle cost. If host-workspace sharing and networking matter more than
control, libkrun/microsandbox gets you there with much less code.

## Reproduce

```bash
./bench/build-rootfs.sh     # alpine + agent -> assets/rootfs-base.ext4
./bench/run.sh              # full benchmark, results in bench/last-run.log
```

Requires: `/dev/kvm`, Go, `mkfs.ext4`, ~2 GiB free RAM per 8 concurrent
sandboxes with dirty pages.
