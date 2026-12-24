# JavaScript runtime comparison

Existing built `packages/cli/dist/cli/index.js` and `packages/core/dist`; no rebuild. Fresh-process timings include runtime startup and module loading. Bun/Deno came from official npm-packaged binaries used privately; no global install. Real isolated-action measurements: [local sandbox performance](sandbox-performance.md#javascript-runtime-comparison).

## Runtimes

| Runtime | Version                                      | Invocation                              |
| ------- | -------------------------------------------- | --------------------------------------- |
| Node    | v26.15.0                                     | `node <script> ...`                     |
| Bun     | 1.5.0 (`1.5.0+9749a871a`)                    | `bun <script> ...`                      |
| Deno    | 2.9.9, V8 15.8.62.23-rusty, TypeScript 6.0.3 | `deno run --allow-read --allow-env ...` |

Deno used a private `DENO_DIR` and `DENO_NO_UPDATE_CHECK=1`; Bun defaults; Node compile cache unset unless noted.

## Fresh-process startup

Medians of 15 new processes after 3 warmups (warm OS page cache): `--help` from repo root, `--no-events profiles` from `examples/environment-profiles`, Import Core loads `@kotarcreative/biodome-core` in a fresh process.

| Operation                                   |     Node |      Bun |     Deno |
| ------------------------------------------- | -------: | -------: | -------: |
| CLI `--help`                                | 209.9 ms |  99.5 ms | 190.1 ms |
| CLI `--no-events profiles`                  | 221.4 ms | 101.4 ms | 137.9 ms |
| Import Core (`@kotarcreative/biodome-core`) | 194.6 ms |  84.2 ms | 115.2 ms |

Node `--help` had one 332 ms outlier (p95 254.2); other ranges were tight (Node profiles 219.1–224.8, import 190.6–205.7; Bun 97.4–101.9, 99.8–106.0, 82.8–86.5; Deno 185.3–193.2, 135.5–155.0, 114.0–116.5 ms). Bare startup was about 23.1/1.1/15.7 ms (Node/Bun/Deno). Cold empty `DENO_DIR` first use was 227.4/241.3/209.6 ms and populated about 4 MB of cache.

## Node compile cache

Medians: default no cache env (10 runs after 2 warmups); empty = 5 fresh directories, one run each; populated = one directory after 2 warmups (10 runs).

| Operation                  |  Default | Empty cache, first use | Populated cache |
| -------------------------- | -------: | ---------------------: | --------------: |
| CLI `--help`               | 211.0 ms |               231.0 ms |        173.0 ms |
| CLI `--no-events profiles` | 221.7 ms |               242.1 ms |        183.4 ms |
| Import Core                | 194.6 ms |               212.0 ms |        158.8 ms |

First use added 18–21 ms; populated cache saved 36–38 ms per process (about 1.73 MB CLI / 1.60 MB Core cache).

## Repeated in-process work

Five processes/runtime: 30 warmups + 200 calls to tiny dry-run `buildPlan(root, { dryRun: true })` (scratch project with only `.biodome/config.json` = `{"project":{"name":"tiny"}}`), or 20 warmups + 100 calls to `taskPlanWorkflow(root, "local", "e2e")` on `examples/environment-actions`. Values are pooled per-call medians.

| Workload                                   |     Node |      Bun |     Deno |
| ------------------------------------------ | -------: | -------: | -------: |
| Tiny dry-run `buildPlan`                   | 0.138 ms | 0.070 ms | 0.135 ms |
| Local example `taskPlanWorkflow` (dry run) | 0.445 ms | 0.318 ms | 0.444 ms |

Per-process medians were tight: tiny plan within 0.004 ms; workflow Node 0.435–0.546, Bun 0.314–0.334, Deno 0.439–0.453 ms.

## Correctness and failures

All three matched byte-for-byte (stdout, empty stderr, exit 0) for `--help`, `--no-events profiles`, `config validate` (both examples), `target validate local`, `plan local e2e --json` with/without `--input`/`--intent`/`--output`, and profile plans for `local` and `mock-errors`. Semantics matched: process `web` + `results/e2e.json`; overrides applied; `local` used `frontend`/`local-api` (8080, `ready`); `mock-errors` used `error-api`/`frontend` (8081, `unavailable`). Unknown action and invalid config exited 1 with the same final errors. Deno without flags failed before `--help` with `NotCapable: Requires read access ... --allow-read`; all Deno runs used `--allow-read --allow-env`. Only built-package loading, validation, and planning were tested; no containers or actions ran.

## Portable commands

From repo root; substitute `bun` or `deno run --allow-read --allow-env` for `node` for other runtimes.

```bash
CLI="$PWD/packages/cli/dist/cli/index.js"
node "$CLI" --help
bun "$CLI" --help
deno run --allow-read --allow-env "$CLI" --help
node --input-type=module -e 'await import("@kotarcreative/biodome-core")'
bun -e 'await import("@kotarcreative/biodome-core")'
deno eval --allow-read --allow-env 'await import("@kotarcreative/biodome-core")'
cache=$(mktemp -d); NODE_COMPILE_CACHE="$cache" node "$CLI" --help
(cd examples/environment-profiles && node "$CLI" --no-events profiles)
(cd examples/environment-profiles && node "$CLI" --no-events plan local qa --profile local --json)
(cd examples/environment-actions && node "$CLI" --no-events config validate)
(cd examples/environment-actions && node "$CLI" --no-events target validate local)
(cd examples/environment-actions && node "$CLI" --no-events plan local e2e --json)
(cd examples/environment-actions && node "$CLI" --no-events plan local e2e --json \
  --input '{"expected":"changed"}' --intent 'Measure this branch' --output results/override.json)
(cd examples/environment-actions && deno run "$CLI" --help) # fails: missing --allow-read
```
