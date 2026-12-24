# Native Blood guest agent (Blood 0.0.19)

Linux Firecracker guest agent implemented in Blood under `blood/guest/` only.
It is behaviorally compatible with the Go `cmd/guest-agent` wire protocol:
newline-delimited JSON over `AF_VSOCK` port 5000 (or the port in `argv[1]`),
base64 payloads, and the same `exec`, `put`, `get`, `configure`, and `probe`
operations. No Go code or Go build is used by the guest, and no C source glue
is added: libc is reached through the small `extern service` declarations in
`src/sys.blood` (only POSIX calls the agent needs).

## Layout

```text
blood/guest/
  package.blood          Blood manifest (entry guest.main, Ffi symbol allowlist)
  src/
    main.blood           image env, loopback, vsock listener, RPC loop
    sys.blood            libc ABI declarations and path/socket/io helpers
    json.blood           streaming request parser + JSON response writer
    b64.blood            standard padded base64 encode/decode
    tar.blood            USTAR/PAX/GNU tar writer and extractor
    files.blood          put (extract + chown tree) and get (pack)
    exec.blood           fork/exec, env, user drop, pipes, timeout, process group
    users.blood          /etc/passwd resolution ("user", "uid", "uid:gid")
    net.blood            probe, egress shims, ingress vsock forwards
    err.blood            Failure error type
  sbx-init.sh            guest PID 1 init copied into the disposable rootfs
  scripts/
    build.sh             isolated Blood 0.0.19 build in Docker
    build-rootfs.sh      disposable Alpine + glibc + agent ext4 rootfs
  tests/
    smoke.py             Firecracker end-to-end protocol/network test
    environment.py       proves /etc/sbx/environment.json is loaded verbatim
    exec_events.py       focused event-driven child-exit/drain/timeout/fd tests
    ingress.py           focused ingress concurrency/half-close/disconnect tests
  bin/                   ignored build outputs: guest-agent, rootfs-base.ext4
```

## Build (no host compiler)

`scripts/build.sh` uses the pinned Blood 0.0.19 compiler and the local
`biodome-blood-build:0.0.19` image (Ubuntu 24.04 + Clang 18 + libc6-dev). It
checks the compiler SHA-256 `64eca06f…ec573d`, stages an isolated temporary
copy of `blood/guest/`, runs one `--rm --pull=never --network none` container
with a read-only root, dropped capabilities and the compiler mounted read-only
at `/opt/blood`, then copies only the resulting binary out. The host compiler
is never executed and no active runtime assets or build scripts are modified.

```sh
BLOOD_HOME=/absolute/path/to/blood-0.0.19 blood/guest/scripts/build.sh
# output: blood/guest/bin/guest-agent
```

`BLOOD_HOME` defaults to `blood/.toolchain/blood-0.0.19`; the compiler binary is
checksum-verified before use. `BLOOD_DOCKER_IMAGE` and `BLOOD_OUT` override the
image and output path.

## Rootfs and guest libc

Blood 0.0.19 builds a dynamically linked PIE against glibc (`NEEDED libc.so.6`,
interpreter `/lib64/ld-linux-x86-64.so.2`, highest symbol version
`GLIBC_2.36` for `pidfd_open`); its `ld_flags` reject `-static`, and the build
image has glibc, not musl. The disposable rootfs therefore keeps Alpine's musl busybox intact
and adds the matching Ubuntu 24.04 glibc loader and libc from the same cached
build image:

- `/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2`
- `/lib/x86_64-linux-gnu/libc.so.6`
- `/lib64/ld-linux-x86-64.so.2 -> ../lib/x86_64-linux-gnu/ld-linux-x86-64.so.2`
- `/usr/bin/guest-agent` and `/usr/local/bin/guest-agent`
- `/sbx-init` from `blood/guest/sbx-init.sh`

Alpine 3.24 minirootfs already supplies busybox `sh`, `nc`, `wget`, `nslookup`,
`stat`, etc.; no musl binaries were replaced. `scripts/build-rootfs.sh` reads
the existing local minirootfs asset (never writes it), copies the glibc loader
and libc out of `biodome-blood-build:0.0.19` with `docker cp` (no execution of
the build image needed), creates the standard writable mount points and
`/etc/resolv.conf` -> `127.0.0.1`, and creates an ext4 image with `mkfs.ext4`.

```sh
blood/guest/scripts/build-rootfs.sh
# output: blood/guest/bin/rootfs-base.ext4 (512 MiB default, mode 0644)
```

Overrides: `ROOTFS_OUT`, `SIZE_MB`, `ALPINE_TGZ`, `AGENT_BIN`,
`BLOOD_DOCKER_IMAGE`, `MKFS`. If `IMAGE_ENV_JSON` is set, its value is written
verbatim to `/etc/sbx/environment.json` (used by `tests/environment.py`; the
default rootfs omits the file so the agent skips it, like the bare fixture).

## Wire protocol

Transport: guest listens with `bind(AF_VSOCK, VMADDR_CID_ANY, port)` and
accepts connections from Firecracker's host vsock proxy. Each request and each
response is one JSON object on one line (`\n` terminated). Request `id` is
echoed; unknown request fields are ignored; malformed JSON answers
`{"id":0,"exit":-1,"err":"bad request: …","dur_ms":0}`.

Request fields: `id`, `op` (`""`/`exec`, `put`, `get`, `configure`, `probe`),
`cmd` (argv array), `cwd`, `env` (string map), `user`, `timeout_ms`, `dest`,
`paths`, `tar` (base64), `uid`, `gid`, `chown`, `egress`, `ingress_ports`,
`port`.

Response fields (Go `omitempty` order): `id`, `stdout` (base64, omitted if
empty), `stderr` (base64, omitted if empty), `exit`, `err` (omitted if empty),
`dur_ms`, `tar` (base64, omitted if empty).

### Image environment and startup

At startup the agent reads `/etc/sbx/environment.json` (if present): a JSON
array of `KEY=VALUE` strings split at the first `=`, applied via `setenv`
(overwriting existing values) in order. Invalid JSON or an entry without `=` is
fatal (logged, exit 1); a missing file is ignored. It then brings `lo` up via
`SIOCGIFFLAGS`/`SIOCSIFFLAGS` ioctl (no `ip` dependency), binds the vsock port
(arg 1, default 5000), and logs readiness.

### `exec` (default op)

- Empty `cmd` -> `exit:-1, err:"empty cmd", dur_ms:0`.
- `cmd[0]` containing `/` is passed directly; otherwise searched in the
  agent's process `PATH` with `access(X_OK)`. Not found answers
  `exit:-1, err:"exec: \"<cmd>\": executable file not found in $PATH"`.
- Child: `setpgid(0,0)`, stdin `/dev/null`, stdout/stderr pipes,
  optional `chdir(cwd)`, optional credential drop (`setgroups([gid])`,
  `setgid`, `setuid`), then `execve` through `std.sys.ProcSys.execve`.
- Environment order (last value wins, like Go's dedup): default
  `PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`,
  `HOME=/root`, all current agent environment variables, egress proxy variables
  when egress is enabled, resolved user `HOME`, then request `env`.
- `user` accepts `"user"`, numeric `"uid"`, or `"uid:gid"` using `/etc/passwd`
  (unknown numeric uid falls back to uid=gid; unknown name fails `exit:-1` with
  `err`). Non-root non-empty `user` also sets default cwd to home if `cwd` was
  empty. Request `env` applied last overrides user home (tested).
- Child exit is event-driven on Linux: after `fork` the parent opens
  `pidfd_open(pid, 0)` and polls stdout, stderr, and the pidfd together with
  timeout bounded by the request deadline, the child-exit drain bound (1 s),
  and wait-delay bound. Poll wakes immediately on output, pipe EOF, or child
  exit instead of using a fixed periodic poll slice. `waitpid` with
  `EINTR`/`EAGAIN`-aware errno handling reaps the child; the pidfd is closed
  when the child is reaped and the process group is only signaled while the
  unreaped pid still owns it (no signaling after reaping / PID reuse). If
  `pidfd_open` fails (for example `ENOSYS` on an older kernel), the loop falls
  back to bounded 20 ms polling while the child is outstanding, so idle jobs
  sleep instead of spinning.
- Default timeout is 60 s; `timeout_ms > 0` overrides. On timeout the whole
  process group is sent `SIGKILL`, remaining pipes are drained up to a 1 s
  wait-delay bound, and the response is `exit:124, err:"timeout"` with captured
  output. Pipe EOF before exit keeps waiting for the actual child exit;
  descendants that keep pipes open after a normal child exit are bounded by
  the same 1 s wait-delay.
- Normal exit status is `WEXITSTATUS`; signal termination is `exit:-1` with no
  `err`; exec/chdir/credential setup failures arrive through a CLOEXEC error
  pipe as `exit:-1, err:"…"`.

### `put` / `get`

- `put`: base64 `tar` extracted into `dest` (default `/workspace`; `mkdir -p`).
  Entry `uid`/`gid` defaults to request `uid`/`gid`; if `chown` is non-empty it
  resolves with the same user parser and overrides them. Tar supports USTAR
  prefixes, PAX `path`/`linkpath` records, GNU longname/longlink, regular files,
  directories, symlinks, and hardlinks; paths are root-confined with
  `.`/`..` normalization. When `chown` is given, the entire `dest` tree
  (including seeded workspace contents) is recursively `lchown`ed. Errors
  answer `exit:-1` with a message.
- `get`: packs `paths` relative to `cwd` (default `/workspace`) into a USTAR
  tar with PAX long names/link paths, base64 in `tar`. Regular files, symlinks,
  directories, mode bits, and mtime are included. (Unlike the Go reference's
  `createTar` early return after the first path, this implementation loops all
  requested paths; single-path host calls are identical.)

### `configure` / `probe`

- `configure`: sets egress on/off and starts network shims. Egress starts three
  forked guest shim processes listening on loopback: HTTP proxy
  `127.0.0.1:3128`, SOCKS5 `127.0.0.1:1080`, DNS UDP `127.0.0.1:53`. They
  speak the host netd protocol over virtio-vsock to host CID 2: port 5001
  `CONNECT host:port\n` -> `OK\n` tunnel, port 5002 `uint16 BE len + DNS
  query` -> `uint16 BE len + response`. Egress enables `HTTP_PROXY`,
  `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and lowercase variants in later execs.
  `ingress_ports` starts a forked shim bound to that guest vsock port that
  forwards each host connection to `TCP 127.0.0.1:<port>`. New ingress vsock
  listeners and egress loopback listeners are bound in the agent before forking
  children, so a bind failure is returned as a `configure` error (`exit:-1`,
  `err:"… bind failed"`) instead of false readiness. Duplicate running ingress
  ports are tracked and remain a successful no-op.
- TCP ingress and egress shim listeners use a bounded concurrent accept loop
  (up to 64 workers per listener): one held keepalive connection does not block
  another, extra connections queue in the listener backlog while full, workers
  are forked with only their client fd, pidfds wake the parent for `waitpid`
  reaping (bounded 20 ms scan fallback if pidfd is unavailable), and worker
  fds/pidfds are closed on exit. Each listener/worker is isolated in its own
  process, so this reaping never touches the agent's port-5000 exec `waitpid`.
  Relays drain both directions, propagate EOF with `shutdown(SHUT_WR)` for
  robust half-close, write with `MSG_NOSIGNAL`, and network processes ignore
  `SIGPIPE` (exec children reset `SIGPIPE` to default before `execve`).
- `probe`: validates `1..65535`, performs a nonblocking loopback TCP connect to
  `127.0.0.1:port` with 1 s timeout, returns `exit:0` on success and `exit:1`
  otherwise (matching Go's readiness probe).

## Tests

Requires Linux `/dev/kvm`, the existing local `packages/core/runtime/microvm`
Firecracker/kernel assets (read-only), Docker, and a built agent/rootfs. Tests
create disposable VM state under `/tmp/opencode`, never touch active assets.

```sh
python3 blood/guest/tests/smoke.py
# boot, ready, exec/env/exit/stderr/missing cmd, timeout+descendants, user drop,
# put/get + chown + PAX/symlinks, probe, malformed/unknown-op errors,
# mock-netd HTTP proxy GET + CONNECT, SOCKS5, DNS, ingress forward.

python3 blood/guest/tests/environment.py
# builds a disposable rootfs with /etc/sbx/environment.json and verifies values
# (including a newline) reach exec verbatim.

python3 blood/guest/tests/exec_events.py
# live guest event-driven exit: fast true exec, large stdout+stderr drain,
# EOF-before-exit, closed-stream/idle timeout, WaitDelay descendant pipes,
# process-group descendant kill, signal exits, startup errors, fd leak check.

python3 blood/guest/tests/ingress.py
# live guest ingress: held keepalive does not block another connection,
# abrupt disconnect survival, repeated bursts, configure bind-failure error;
# plus host AF_VSOCK loopback tests for both half-close directions (Firecracker's
# host UDS mux closes the whole connection on a host write half-close).
```

## Limits and dependencies

- One command connection is served at a time. Each connection handles
  requests sequentially.
  TCP network shim listeners (ingress, HTTP proxy, SOCKS5) allow up to 64
  concurrent workers each; DNS UDP remains one query at a time per shim.
- The libc binding uses only Blood `extern service`; paths are NUL-terminated
  in a `std.bytes.Bytes` buffer and passed with `@ptr` (no C source files).
- `/etc/passwd` lookup is pure Blood (no NSS modules are packaged); no
  supplementary `/etc/group` lookup beyond `setgroups([gid])`.
- SOCKS5 supports IPv4 and domain ATYP; IPv6 ATYP replies failure. DNS shim is
  UDP only, one query at a time. HTTP proxy supports `CONNECT` tunnels and
  absolute-form HTTP requests rewritten to origin-form with simple header copy.
- Guest rootfs glibc must match the build image's glibc (or be compatible with
  symbol versions up to `GLIBC_2.36`); rebuild `rootfs-base.ext4` whenever
  `guest-agent` changes so the disk image contains the new binary.
- Linux `pidfd_open` is used when available; the bounded-poll fallback has up
  to 20 ms exit-detection latency for a child that closes both streams while
  still idle, but does not spin.
