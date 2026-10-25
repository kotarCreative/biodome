#!/usr/bin/env bash
# End-to-end microVM sandbox benchmark: cold boot vs snapshot fork, concurrency,
# isolation, exec latency, memory density, plus a container baseline.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SBX="$ROOT/bin/microvm"
N="${N:-24}"
MEM="${MEM:-256}"
VCPU="${VCPU:-2}"
OUT="$ROOT/bench/results-$(date +%Y%m%d-%H%M%S).json"
export MICROVM_HOME="${MICROVM_HOME:-/tmp/sbx-bench}"

mkdir -p "$MICROVM_HOME"
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

clean() {
  for d in "$MICROVM_HOME"/*/; do
    [ -d "$d" ] || continue
    "$SBX" rm "$(basename "$d")" >/dev/null 2>&1 || true
  done
}
trap 'clean' EXIT
clean

jq_get() { jq -r "$1"; }

# ------------------------------------------------------------------ cold boot
say "cold boot (fresh kernel boot per sandbox)"
cold=()
for i in $(seq 1 5); do
  out=$("$SBX" create "cold$i" --mem "$MEM" --vcpu "$VCPU")
  ms=$(echo "$out" | jq_get .ready_ms)
  cold+=("$ms")
  echo "  boot $i: ${ms} ms"
  "$SBX" rm "cold$i" >/dev/null
done

# ------------------------------------------------------------------ snapshot
say "bake snapshot (boot + warm-up, then checkpoint)"
base=$("$SBX" create base --mem "$MEM" --vcpu "$VCPU")
echo "  base ready: $(echo "$base" | jq_get .ready_ms) ms"
"$SBX" exec base -- sh -c '
  mkdir -p /workspace/app
  echo "prepared-state" > /workspace/app/config.json
  seq 1 2000 > /workspace/app/data.txt
' >/dev/null
snap=$("$SBX" snapshot base --out "$MICROVM_HOME/snapshot")
snap_ms=$(echo "$snap" | jq_get .snapshot_ms)
echo "  snapshot (pause + write state+mem): ${snap_ms} ms"
"$SBX" rm base >/dev/null

# ------------------------------------------------------------------ fork seq
say "fork from snapshot, sequential (n=$N)"
forks=()
for i in $(seq 1 "$N"); do
  out=$("$SBX" fork "f$i" --snapshot "$MICROVM_HOME/snapshot")
  forks+=("$(echo "$out" | jq_get .ready_ms)")
done

# ------------------------------------------------------------------ fork par
say "fork from snapshot, concurrent (n=$N)"
t0=$(date +%s%N)
pids=()
for i in $(seq 1 "$N"); do
  ( "$SBX" fork "p$i" --snapshot "$MICROVM_HOME/snapshot" ) &
  pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
fanout_ms=$(( ($(date +%s%N) - t0) / 1000000 ))
echo "  fan-out wall time for $N sandboxes: ${fanout_ms} ms ($((fanout_ms / N)) ms/sandbox amortized)"

# ------------------------------------------------------------------ isolation
say "state isolation across $N forked sandboxes"
bad=0
for i in $(seq 1 "$N"); do
  "$SBX" exec "p$i" -- sh -c "echo token-$i > /workspace/own.txt" || bad=$((bad+1))
done
for i in $(seq 1 "$N"); do
  got=$("$SBX" exec "p$i" -- cat /workspace/own.txt)
  cfg=$("$SBX" exec "p$i" -- cat /workspace/app/config.json)
  [[ "$got" == "token-$i" && "$cfg" == "prepared-state" ]] || { echo "  MISMATCH vm $i: $got / $cfg"; bad=$((bad+1)); }
done
for i in 1 2 3; do
  other=$("$SBX" exec "p$i" -- sh -c 'ls /workspace | tr "\n" " "')
  echo "  p$i /workspace: $other"
done
echo "  isolation failures: $bad"

# ------------------------------------------------------------------ parallel work
say "parallel CPU workload in $N sandboxes"
t0=$(date +%s%N)
for i in $(seq 1 "$N"); do
  ( "$SBX" exec "p$i" -- sh -c 'i=0; while [ $i -lt 300000 ]; do i=$((i+1)); done; echo $i' >/dev/null ) &
done
wait
work_ms=$(( ($(date +%s%N) - t0) / 1000000 ))
echo "  all $N completed in ${work_ms} ms"

# ------------------------------------------------------------------ exec latency
say "exec RPC latency (single sandbox, 200 iterations)"
lat=$("$SBX" bench-exec p1 --n 200)
echo "  $lat"

# ------------------------------------------------------------------ memory
say "memory footprint ($N running sandboxes)"
stat=$("$SBX" stat)
echo "  total RSS: $(( $(echo "$stat" | jq_get .total_rss_kb) / 1024 )) MiB"
echo "  total PSS: $(( $(echo "$stat" | jq_get .total_pss_kb) / 1024 )) MiB"
echo "  per-VM PSS: $(( $(echo "$stat" | jq_get .total_pss_kb) / 1024 / N )) MiB (guest configured ${MEM} MiB)"

# ------------------------------------------------------------------ container
say "container baseline (docker)"
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  docker pull -q alpine:3.24 >/dev/null 2>&1 || true
  c=()
  for i in $(seq 1 5); do
    t0=$(date +%s%N)
    docker run --rm alpine:3.24 true >/dev/null
    c+=($(( ($(date +%s%N) - t0) / 1000000 )))
  done
  echo "  docker run --rm (cold process, warm image): ${c[*]} ms"
  docker run -d --name sbxc alpine:3.24 sleep 600 >/dev/null
  t0=$(date +%s%N)
  for i in $(seq 1 20); do docker exec sbxc true; done
  echo "  docker exec x20 (CLI overhead included): $(( ($(date +%s%N) - t0) / 20000000 )) ms/call"
  docker rm -f sbxc >/dev/null
else
  echo "  docker unavailable"
fi

# ------------------------------------------------------------------ summary
clean
p50() { printf '%s\n' "$@" | sort -n | awk '{a[NR]=$1} END{print a[int((NR+1)/2)]}'; }
echo
printf '%-42s %s\n' "cold boot (p50)"            "$(p50 "${cold[@]}") ms"
printf '%-42s %s\n' "snapshot (pause+checkpoint)" "$snap_ms ms"
printf '%-42s %s\n' "fork restore (p50)"          "$(p50 "${forks[@]}") ms"
printf '%-42s %s\n' "fork fan-out ($N concurrent)" "${fanout_ms} ms total"
printf '%-42s %s\n' "exec noop RPC (p50)"         "$(echo "$lat" | jq -r .noop_us.p50) us"
printf '%-42s %s\n' "parallel CPU work ($N VMs)"  "${work_ms} ms"
printf '%-42s %s\n' "isolated state"              "$((N - 0)) sandboxes, ${bad} failures"
