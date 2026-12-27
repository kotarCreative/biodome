# Native Blood microvm compatibility CLI

`blood/bin/microvm` is the native Blood 0.0.19 compatibility executable for the
TypeScript microVM driver. It resolves trusted sibling Blood helpers next to itself and
spawns them directly with explicit argv arrays.

## Build

```sh
npm run microvm:build
npm run microvm:rootfs
npm run microvm:test
```

The build uses the pinned Blood 0.0.19 compiler and isolated Docker build path
described in [BUILD.md](../BUILD.md).

Use a new, short, private `MICROVM_HOME` when migrating. Rebuild your images
and prepared environments. Keep the old state until any previous VMs have
stopped and you have copied out the data you need. The npm package expects
an absolute `BIODOME_MICROVM_BIN` pointing at this checkout's `blood/bin/microvm`
when installed outside the repository.

## Network policy

`create --network FILE` accepts a JSON policy. For example:

```json
{
  "ingress": [{"port": 8080}],
  "egress": ["api.example.com:443"]
}
```

Omit `--network` for an offline VM. `ports NAME --json` reports the allocated
host port. Bind defaults to `127.0.0.1`; an explicit IPv4 `bind` can expose
the service to other machines. To check the application itself, use
`probe NAME --port 8080` after starting it.

Egress uses guest HTTP and SOCKS proxies. Programs must support those proxies.
DNS forwarding is limited to A and AAAA queries for permitted names. An IP
or CIDR rule covers literal addresses only. Hostname rules allow connections
only to public resolved addresses. Cloud metadata addresses remain blocked.
The host checks destinations and ports. It cannot restrict HTTP methods or
paths inside a TLS tunnel, or replace credentials. Any real token supplied
through `exec --env-from-host` is readable by guest code.

## Routing

| Command | Implementation |
| --- | --- |
| `create`, `snapshot`, `fork`, `ls`, `rm` | `biodome-host` (plus image/network orchestration for `create --image`) |
| `exec`, `probe`, `ping`, `ready`, `push`, `pull` | `biodome-client` |
| `ports`, `egress` | `biodome-network` |
| `image import` | `biodome-images prepare` |
| `image ls`, `image rm`, `image check-unused`, `policy`, `agent-hash`, `version`, `help` | this executable |
| `shell`, `stat`, `bench-exec`, `netd` | not implemented (see Limitations) |

All routed helpers receive the original arguments in order, inherit stdin,
stdout and stderr, and their exit status (including signals as `128+N`) is
preserved. Helpers are only looked up beside the running executable, never in
the current directory or `PATH`.

## Creation from a prepared image

`microvm create NAME --image IMAGE [--mem N] [--vcpu N] [--network POLICY]`

1. Validates the sandbox name (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`) and image
   name (one non-hidden path component).
2. Reads and parses the JSON policy locally, then always runs
   `biodome-network validate POLICY` before creating anything, including for
   policies with empty egress/ingress lists. Any validation failure aborts
   without forking. Empty policies still skip `biodome-network start`,
   matching the Go runtime's no-network behavior without bypassing policy
   validation.
3. Requires `$MICROVM_HOME/images/IMAGE` to be a real directory and forks with
   `biodome-host fork NAME --snapshot $MICROVM_HOME/images/IMAGE/snapshot`.
4. Updates the host metadata (`vm.json`) with `image`, `mem_mib`, and `vcpus`
   (defaults from the image `identity.json`, falling back to 2048 MiB / 2
   vCPU) and records the policy so `ls --json` reports the same shape as the
   Go CLI and `policy` works.
5. For a non-empty policy, runs `biodome-network start NAME POLICY`. If that
   fails, it removes the newly forked sandbox with `biodome-host rm NAME`
   before returning the failure.
6. Prints one compact JSON result:
   `{"name":...,"ready_ms":...,"pid":...,"image":...,"ingress":[...]}`.
   `image` is omitted for bare-rootfs creates; `ingress` is taken from a JSON
   array (or object with `ingress`) printed by the network start helper, from
   `netd.json`, or, when those are empty, from
   `biodome-network ports NAME --json`, and is `[]` otherwise.

Bare-rootfs `create NAME [--mem N] [--vcpu N] [--network POLICY]` uses the same
name/policy checks and calls `biodome-host create`, with the same rollback and
network start behavior.

## Image import, matching and reuse

`microvm image import --docker REF [--name NAME] [--mem N] [--vcpu N]`

- Defaults: `--name` is `REF` with `/`, `:`, and `@` replaced by `-`;
  `--mem` 2048 (max 1048576); `--vcpu` 2 (max 255).
- Creates private `$MICROVM_HOME/images` (0700) when missing and invokes
  `biodome-images prepare REF $MICROVM_HOME/images/NAME --mem N --vcpu N`.
- The image helper owns Docker resolution and identity matching: the resolved
  immutable `sha256:` digest, resources, guest agent, init, loader/libc,
  kernel, and Firecracker binary are part of the template identity. Repeating
  the same import reuses a matching complete template; a conflicting complete
  template is refused by `biodome-images` and left untouched.

`image ls` lists managed directories from `identity.json` (or Go-compatible
`image.json`), sorted by name, in the Go format
`%-28s %6d MiB  %s`.

`image rm NAME` is a fail-closed managed-image deletion:

- It requires a complete, checksum-verified `identity.json` matching the
  `biodome-images` identity format, plus owned regular `rootfs.ext4`,
  `snapshot/snapshot.vmstate`, and `snapshot/snapshot.mem` with matching sizes.
  Optional `assets/` entries are validated when present. Missing/invalid
  identity, unknown entries, wrong sizes, symlinks, and non-directories are
  refused.
- It opens the image directory without following symlinks, takes an exclusive
  nonblocking `flock` on the directory, then takes an exclusive nonblocking
  `flock` on the sibling prepare lock
  (`$MICROVM_HOME/images/.biodome-images-lock-<sha256(abs image dir)[:16]>`).
  It reverifies the directory and prepare-lock inodes after locking. Busy
  locks (from `biodome-images prepare` or `biodome-host fork`) fail closed.
- Under the locks it revalidates the identity and refuses removal when any
  sandbox `vm.json` references the image (by image name, snapshot, or rootfs
  path), when prepared or sandbox snapshots reference backing paths or share
  backing inodes, or when a same-user process has a backing file open or as
  its working directory. Uncertain metadata/process inspection is also
  refused.
- It removes only validated managed entries one by one rather than recursively
  deleting an arbitrary tree.

`image check-unused NAME` is the non-mutating eligibility probe for GC. It
requires the image to exist and passes the same managed-identity, active
process, sandbox, and prepared-snapshot checks as `image rm`. It takes the
exclusive directory lock and checks an existing prepare lock without creating
one; if no prepare lock file exists, the real `image rm` exclusive lock remains
the authoritative race check. It never deletes or creates files and exits
nonzero when the image is missing or unsafe.

## Other contracts

- `agent-hash` prints one 64-hex SHA-256 line and a newline. The stable digest
  covers the Blood runtime asset layout version, rootfs loader version, and
  the contents of `guest-agent`, `sbx-init.sh`, the guest kernel, the
  Firecracker binary, and the rootfs loader fixture when present. It resolves
  assets beside the binary (`MICROVM_ASSETS` and `MICROVM_FIRECRACKER`
  overrides are honored where applicable), so changes to any listed asset
  produce a new image cache key.
- `ports NAME [--json]` and `egress NAME` are passed through to
  `biodome-network` unchanged.
- `ls --json` is passed through to `biodome-host`, which emits the Go fields
  `name`, `status`, `pid`, `mem_mib`, `vcpus`, `ready_ms`, `image`,
  `created_at`, and `ingress`.
- `policy NAME` prints the stored network policy JSON (or `{}` when none).
- `rm NAME` is forwarded to `biodome-host`, which stops network listeners
  before removing the VM and its state.
- `version` prints `microvm 0.1.0`; `help`/`--help`/`-h` prints usage to stdout.
- Errors from this executable are printed as `error: MESSAGE` to stderr with
  exit status 1; helper failures preserve the helper's streams and exit code.

## Environment

- `MICROVM_HOME` defaults to `$HOME/.local/state/microvm`. Image import uses
  `$MICROVM_HOME/images/NAME`; host sandboxes live in
  `$MICROVM_HOME/sandboxes/NAME` (the Blood host layout).
- `MICROVM_ASSETS` overrides the asset directory for `agent-hash`; default is
  `<blood>/guest/bin`.
- `MICROVM_FIRECRACKER` overrides the Firecracker binary hashed by
  `agent-hash`; default is
  `<repo>/packages/core/runtime/microvm/bin/firecracker`.

## Limitations

- `shell` is not implemented; use `exec NAME -- sh` (interactive TTY
  multiplexing is intentionally absent; SSH is not required).
- Go-only diagnostics `stat` and `bench-exec` and the internal `netd`
  subcommand are not implemented. Network listeners are owned by
  `biodome-network`.
- `exec` options and `--env-from-host KEY=HOST_VAR` semantics are delegated to
  `biodome-client`; no option is rewritten here.
- Image import relies on `biodome-images` for Docker resolution, ext4 creation,
  snapshot baking, identity checks, and reuse. `microvm` does not call Docker
  itself.
- The executable requires Linux and the sibling Blood helper binaries. It does
  not modify Go sources or invoke Go tooling.
