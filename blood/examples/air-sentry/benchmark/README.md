# Air Sentry sequential vs parallel QA benchmark

## Measured results

These are wall times in seconds on one Linux host with 16 logical CPUs
and 27 GiB RAM. The sanitized source came from the same Air Sentry working
tree (base revision `80d5a5cb`, with local changes). Each Firecracker VM
had two vCPUs and 4096 MiB RAM.

| Warm QA workflow | Trial 1 | Trial 2 | Trial 3 | Median |
| --- | ---: | ---: | ---: | ---: |
| TypeScript + Go, `up` then `run` | 110.79 | 112.47 | 106.28 | 110.79 |
| Blood, sequential | 100.93 | 100.16 | 100.53 | 100.53 |
| Blood, three parallel forks | 56.37 | 57.83 | 60.00 | 57.83 |

The Blood benchmark alternated which mode ran first and excluded one
55.47 s preparation. The median wall time fell by 42.70 s (42.5%) when
running three forks. They can use six vCPUs and 12 GiB in aggregate.
The browser group took 57.83 s, unit tests 43.23 s and typechecking
19.57 s at the median. Browser checks determined the batch time.

The TypeScript/Go baseline ran separately on the same host. Each warm
cycle reused the imported image via `up`, uploaded the workspace, and ran
the action with cleanup. Repeating `run` alone attempted to reimport an
existing image. Blood used a snapshot with sources already present. These
differences matter when comparing end-to-end times. The comparison does
not isolate language overhead. Both stacks used cached Docker layers.

Every workflow passed the same eight checks, including 1,042 unit tests
and 94 layout cases. Desktop and mobile PNGs matched across all modes
byte for byte. The benchmark used the parallel runner before structured
action receipts were added; these timings exclude that later change.

## Method

`blood/tests/bench_air_sentry.py` stages a fresh disposable Air Sentry
checkout with `stage_project`, generates disjoint benchmark copies of the real
`.biodome/scripts/smoke.mjs` via `split_smoke.py`, and adds three actions to the
staged TOML:

- `bench-typecheck`: `TypeScript`
- `bench-unit`: `unit tests`
- `bench-browser`: all remaining checks, including both PNGs

The original sequential `smoke` action/script stays untouched. All actions use
the `qa` profile and original artifact paths (`.biodome-build/qa/report.json`,
`desktop.png`, `mobile.png`). The benchmark validates the staged TOML, split,
JS syntax, and resolved plans before running.

## Running

```sh
# Stages/validates fixtures and plans locally; no KVM:
python3 blood/tests/bench_air_sentry.py --stage-only

# Alternating sequential/parallel trials (requires KVM):
python3 blood/tests/bench_air_sentry.py --trials 3

# Native Blood parallel command instead of concurrent subprocesses:
python3 blood/tests/bench_air_sentry.py --trials 3 --native-parallel

# Explicit short disk-backed state parent under $HOME:
python3 blood/tests/bench_air_sentry.py --work-parent /home/dbuss --trials 3 --output result.json
```

`prepare` runs once after all scripts are staged. Its final stdout line must be
`BIODOME_TEMPLATE=/absolute/path`, and that path must be inside this run's fresh
private TMPDIR; any inherited `BIODOME_TEMPLATE` is stripped. The prepared
snapshot is reused for every trial. Default parallel mode launches three
concurrent `biodome run` subprocesses; `--native-parallel` invokes:

```sh
biodome parallel bench-typecheck bench-unit bench-browser \
  --target sandbox --profile qa --jobs 3
```

Each run also takes `--binary`, `--source`, `--keep`, `--timeout`, and
`--output`. `--work-parent` defaults to `$HOME`; the generated basename is kept
short so `TMPDIR` is at most 20 characters for `biodome-images`.

## Validation and teardown

Sequential and parallel runs must produce identical check names/statuses in the
original order and byte-identical desktop/mobile PNGs across each other and
trials. Timings include prepare, sequential/parallel wall time, paired speedup,
per-group script/process durations, and orchestration overhead.

The fresh work root uses a private `MICROVM_HOME` and TMPDIR. Teardown verifies
no VMs remain in the private sandbox state, records/removes the owned template
directories, refuses unsafe deletion, and removes only the freshly created work
root. The original checkout is never modified.
