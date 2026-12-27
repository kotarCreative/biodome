# Garbage collection

Run `biodome gc` from any directory to preview eligible caches across local
projects. The default minimum age is seven days. No project configuration
or `.biodome/.env` is loaded. The command does not write a project event log.

```sh
biodome gc
biodome gc --only docker --older-than 30d --dry-run
biodome gc --only docker --older-than 30d --apply
biodome gc --only microvm --older-than 48h --json
```

Use positive whole hours (`24h`) or days (`7d`). Review the preview, then
repeat the same command with `--apply` in place of `--dry-run`. Each invocation
scans again, so the candidate list can change. Run cleanup between builds.
After cleanup, `biodome up --build` can recreate missing build outputs.

`--only docker` and `--only microvm` restrict the scan to one runtime.
`--state-dir <path>` selects a custom microVM state directory and excludes
Docker. `--profile` is rejected because collection spans projects and profiles.

The command does not stop environments, prune Docker's shared builder cache,
or remove source checkouts, project reports, or service databases.

## Docker Compose

The scan uses the local Docker daemon. Biodome labels new Compose builds and
managed `node_modules` volumes as rebuildable. Older unlabeled resources are
left alone. It skips shared images, external volumes, and resources referenced
by a container, including a stopped container. It repeats the checks before
removal and never forces removal.

Docker age is measured from creation. Docker does not provide a reliable last
use time for these resources. For example, an image built a month ago may be
eligible immediately after `biodome down`, even if you used it today. A build
manifest in a stopped checkout does not reserve its image.

## MicroVM images

The scanner looks under `$MICROVM_HOME/images` (default
`~/.local/state/microvm/images`). For a separate worker, pass its state
directory, for example `biodome gc --state-dir /path/to/worker-state`.
It considers only generated names of the form `biodome-<32 hex digits>`.
The newest modification time among the image directory and its artifacts
sets the age. A linked root filesystem is counted once per image.

The Blood `microvm` binary must support `image check-unused`. For a packaged
installation, set `BIODOME_MICROVM_BIN` to its absolute path. An unavailable
probe, an unsafe layout, or a live reference prevents collection. On apply,
the native `image rm` operation checks ownership, locks and references again.
Manually named images, legacy layouts, prepared snapshots, and sandbox state
are preserved. The native [template cache](../blood/README.md#inspecting-and-pruning-templates)
has its own `cache prune` command.

## Reading the report

`--json` prints `dryRun`, the UTC `cutoff`, a `removed` count, `items`,
`warnings` and `errors`. Each candidate includes a resource `kind`, `id`,
`timestampMs` (Unix milliseconds), and `removed` flag. `bytes` is optional.
Shared layers, sparse files and filesystem compression can make the actual
change in free disk space different from the displayed sizes.

Errors produce a nonzero exit status. A partial failure does not roll back
earlier removals. Review the report before retrying.
