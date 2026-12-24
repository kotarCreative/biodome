#!/usr/bin/env python3
"""Firecracker lifecycle benchmark for the Blood CLI, with optional Go comparison.

By default this benchmarks Blood only. Each measured stack gets its own private,
disposable MICROVM_HOME under the same temporary filesystem, using 256 MiB and
1 vCPU. One cold base is created and snapshotted per stack; warmup and measured
cycles interleave fork + exec /bin/true + rm. When both --go and --go-assets
are supplied, the native Go CLI is included in the paired historical comparison.
The default is 15 measured warm cycles.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parent.parent.parent


def percentile(ordered, p):
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * p
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def stats(values):
    ordered = sorted(float(v) for v in values)
    return {
        "median_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(percentile(ordered, 0.95), 2),
    }


def temp_parent():
    for candidate in ("/tmp/opencode", os.environ.get("TMPDIR"), tempfile.gettempdir()):
        if candidate:
            path = Path(candidate)
            if path.is_dir() and os.access(path, os.W_OK):
                return path
    raise RuntimeError("no writable temporary directory")


class Stack:
    def __init__(self, label, prefix, home, assets, firecracker):
        self.label = label
        self.prefix = prefix
        self.home = home
        self.home.mkdir(mode=0o700)
        self.active = set()
        self.env = os.environ.copy()
        self.env["MICROVM_HOME"] = str(home)
        self.env["MICROVM_ASSETS"] = str(assets)
        self.env["MICROVM_FIRECRACKER"] = str(firecracker)

    def command(self, *args):
        return [*self.prefix, *map(str, args)]

    def run_raw(self, *args, timeout=120):
        t0 = time.perf_counter()
        result = subprocess.run(
            self.command(*args),
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result, (time.perf_counter() - t0) * 1000.0

    def run_ok(self, *args):
        result, elapsed_ms = self.run_raw(*args)
        if result.returncode != 0:
            command = " ".join(map(str, args))
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(f"{self.label}: {command} exited {result.returncode}: {detail}")
        return elapsed_ms

    def rm(self, name):
        elapsed_ms = self.run_ok("rm", name)
        self.active.discard(name)
        return elapsed_ms

    def cleanup(self):
        problems = []
        for name in sorted(self.active):
            try:
                result, _ = self.run_raw("rm", name, timeout=60)
                if result.returncode == 0:
                    self.active.discard(name)
                else:
                    detail = result.stderr.strip() or result.stdout.strip()
                    problems.append(f"{self.label}: rm {name} exited {result.returncode}: {detail}")
            except Exception as exc:  # noqa: BLE001 - report every cleanup failure
                problems.append(f"{self.label}: rm {name} raised {exc}")

        remaining = None
        try:
            result, _ = self.run_raw("ls", "--json", timeout=60)
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip()
                problems.append(f"{self.label}: ls --json exited {result.returncode}: {detail}")
            else:
                entries = json.loads(result.stdout)
                if not isinstance(entries, list):
                    problems.append(f"{self.label}: ls --json returned non-list")
                else:
                    remaining = len(entries)
                    if entries:
                        problems.append(f"{self.label}: cleanup left {remaining} sandbox(es)")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{self.label}: ls --json raised {exc}")
        return problems, remaining


def check_snapshot(path):
    for filename in ("snapshot.vmstate", "snapshot.mem"):
        file_path = path / filename
        if not file_path.is_file() or file_path.stat().st_size <= 0:
            raise RuntimeError(f"snapshot artifact missing or empty: {file_path}")


def cold_base(stack):
    stack.active.add("base")
    t0 = time.perf_counter()
    create_ms = stack.run_ok("create", "base", "--mem", "256", "--vcpu", "1")
    snapshot = stack.home / "base-snapshot"
    snapshot_ms = stack.run_ok("snapshot", "base", "--out", str(snapshot))
    combined_ms = (time.perf_counter() - t0) * 1000.0
    check_snapshot(snapshot)
    stack.rm("base")
    return snapshot, {
        "create_ms": round(create_ms, 2),
        "snapshot_ms": round(snapshot_ms, 2),
        "combined_ms": round(combined_ms, 2),
    }


def warm_cycle(stack, snapshot, name):
    stack.active.add(name)
    t0 = time.perf_counter()
    fork_ms = stack.run_ok("fork", name, "--snapshot", str(snapshot))
    exec_ms = stack.run_ok("exec", name, "--", "/bin/true")
    rm_ms = stack.run_ok("rm", name)
    total_ms = (time.perf_counter() - t0) * 1000.0
    stack.active.discard(name)
    return {
        "fork_ms": fork_ms,
        "exec_ms": exec_ms,
        "rm_ms": rm_ms,
        "total_ms": total_ms,
    }


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blood", required=True, help="path to blood/bin/biodome")
    parser.add_argument("--blood-assets", required=True, help="Blood guest asset directory")
    parser.add_argument("--go", help="optional path to native Go microvm binary (requires --go-assets)")
    parser.add_argument("--go-assets", help="optional Go guest asset directory (requires --go)")
    parser.add_argument("--firecracker", required=True, help="Firecracker binary")
    parser.add_argument("--trials", type=int, default=15, help="warm cycles (minimum 10)")
    args = parser.parse_args()
    if args.trials < 10:
        parser.error("--trials must be at least 10")
    if bool(args.go) != bool(args.go_assets):
        parser.error("--go and --go-assets must be supplied together")

    verify = [
        ("--blood", args.blood, False),
        ("--blood-assets", args.blood_assets, True),
        ("--firecracker", args.firecracker, False),
    ]
    if args.go is not None:
        verify.extend(
            [
                ("--go", args.go, False),
                ("--go-assets", args.go_assets, True),
            ]
        )
    for label, raw, want_dir in verify:
        path = Path(raw).expanduser().resolve()
        if want_dir:
            if not path.is_dir():
                parser.error(f"{label} is not a directory: {path}")
        elif not path.is_file() or not os.access(path, os.X_OK):
            parser.error(f"{label} is not an executable file: {path}")
        setattr(args, label[2:].replace("-", "_"), path)
    return args, parser


def main():
    args, parser = parse_args()
    parent = temp_parent()
    temp_root = Path(tempfile.mkdtemp(prefix="bdb-", dir=parent))
    labels = ["blood", "go"] if args.go is not None else ["blood"]
    stacks = {
        "blood": Stack(
            "blood",
            [str(args.blood), "vm"],
            temp_root / "blood",
            args.blood_assets,
            args.firecracker,
        )
    }
    if args.go is not None:
        stacks["go"] = Stack(
            "go",
            [str(args.go)],
            temp_root / "go",
            args.go_assets,
            args.firecracker,
        )
    cleanup_problems = []
    cleanup_remaining = {}
    output = None

    try:
        snapshots = {}
        cold = {}
        for label in labels:
            snapshots[label], cold[label] = cold_base(stacks[label])

        for label in labels:
            warm_cycle(stacks[label], snapshots[label], "warmup")

        samples = {label: [] for label in labels}
        for i in range(args.trials):
            order = labels if i % 2 == 0 else list(reversed(labels))
            for label in order:
                samples[label].append(warm_cycle(stacks[label], snapshots[label], f"w{i}"))

        warm = {}
        for label in labels:
            warm[label] = {
                metric: stats(row[metric] for row in samples[label])
                for metric in ("fork_ms", "exec_ms", "rm_ms", "total_ms")
            }

        output = {
            "config": {
                "mem_mib": 256,
                "vcpus": 1,
                "trials": args.trials,
                "warmup_cycles": 1,
            },
            "cold": cold,
            "warm": warm,
        }
    finally:
        for label in labels:
            problems, remaining = stacks[label].cleanup()
            cleanup_problems.extend(problems)
            cleanup_remaining[label] = remaining
        if cleanup_problems:
            print(
                f"cleanup failed; preserved {temp_root}: " + "; ".join(cleanup_problems),
                file=sys.stderr,
            )
        else:
            shutil.rmtree(temp_root)

    if cleanup_problems:
        raise RuntimeError("cleanup verification failed: " + "; ".join(cleanup_problems))
    output["cleanup"] = {
        "verified": all(value == 0 for value in cleanup_remaining.values()),
        "remaining": cleanup_remaining,
    }
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
