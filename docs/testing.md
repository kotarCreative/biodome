# Test Ownership

Run npm scripts from the repository root. Test paths below are relative to
`packages/core/`. Focused unit tests own implementation details and provider-specific behavior. Contract suites under `src/tests/contracts/` own shared observable boundaries and must be invoked by each built-in implementation.

- `lib/driver.ts`: runtime driver identity, capabilities, and public operation surface.
- `lib/plan.ts`: canonical plan encode/decode compatibility and secret references.
- `lib/mcp-http.ts`: listener health, authentication, and tool authorization over HTTP.
- `lib/volume-adapter.ts`: adapter list/read/write/stat/pagination/close semantics using a deterministic fake. Provider pagination remains in the provider tests.
- `src/tests/package/package.test.ts`: packed consumer import, bin, exports, and publish allowlist.
- `src/tests/integration/local-task-execution.test.ts`: generated named-target files execute in Docker.

The local execution fixture also owns regression coverage for base-image/host UID
collisions, non-root action execution, writable workspace/cache/home, restarting
an npm-managed server without orphaning its child, and command-only startup
readiness. These are runtime contracts, not application-specific exceptions.

Integration files run sequentially because CLI fixtures and package-consumer
checks rebuild the workspace `dist/` trees. Running those files concurrently can
cause imports to see partially written builds; unit tests remain parallel.

Shutdown regressions assert that Docker stops both supervised and command-only
environments in under five seconds with its default ten-second stop timeout
unchanged, a normal exit code, and cleared readiness. A delayed application
SIGTERM handler must finish writing its shutdown marker before exit. Shell tests
also cover SIGINT and preserving startup failures while reaping managed children.

Startup contracts keep readiness independent of background monitor cadence:
health-monitor programs use `startsecs=0` because their scripts already sleep the
declared start period, and Compose uses a one-second `start_interval` while
starting. The steady-state probe interval still follows the declared process
health checks, so this does not add continuous per-second probing forever.
`start_interval` requires Docker Engine 25 or newer; older engines ignore or
reject the field, so keep the declared `interval` as the compatible fallback.

## Local microVM qualification

See [local sandbox performance](sandbox-performance.md) for baseline timings
and the difference between guest readiness and application readiness.
The [JavaScript runtime comparison](javascript-runtimes.md) covers CLI startup
and plan execution on Node, Bun and Deno.

Prepare the native Blood 0.0.19 toolchain, runtime, and guest assets from the
repository root:

```bash
make -C blood toolchain docker-image   # once: pinned compiler and build image
npm run microvm:build                  # make -C blood docker-core
npm run microvm:rootfs                 # assets + make -C blood docker-guest
```

Then run:

```bash
npm run microvm:test               # make -C blood test-core (no KVM)
npm run microvm:smoke              # blood/tests/compat_live.py --live
npm run microvm:test:integration   # all three opt-in integration suites
```

`npm run microvm:smoke` requires Linux/KVM, Docker, `mkfs.ext4`, prepared guest
assets, and a locally available Node 20 image (`node:20-slim`,
`node:20-bookworm-slim`, or `node:20`; pass `--image` for another local image).
It never pulls images and creates its own short, private `MICROVM_HOME`/`TMPDIR`
separate from any existing state or legacy Go runtime directory.

The opt-in integration command sets `BIODOME_MICROVM_INTEGRATION=1` and runs all
three suites: `src/tests/integration/microvm-isolated.test.ts`,
`src/tests/integration/microvm-application.test.ts`, and
`src/tests/integration/prepared-environment.test.ts`. It requires Linux/KVM,
Docker, Firecracker, locally available base images, and the guest kernel/rootfs
build prerequisites documented in the [native setup](../packages/core/runtime/microvm/README.md).
Use a clean, private, short `MICROVM_HOME` separate from Go legacy state, and
rebuild images/templates after rebuilding the Blood runtime or guest assets.
The Alpine fixture owns concurrent execution, evidence, command failure, timeout
and teardown. `src/tests/integration/microvm-application.test.ts` also builds and
imports a real Node application image: it verifies installed dependencies, private
writable caches/home/shared memory, image/runtime environment, offline localhost
resolution, image working directory, supervised readiness, concurrent mutations,
and failed-hook rollback. Its imported images/snapshots use a disposable disk-backed
directory under the user's cache instead of RAM-backed `/tmp`.
