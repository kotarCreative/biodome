#!/usr/bin/env python3
"""Live KVM smoke test. Uses a private state directory, never the user's VMs."""

import argparse
import concurrent.futures
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import tempfile


@contextmanager
def state_directory():
    home = tempfile.mkdtemp(prefix="isolation-", dir="/tmp/opencode")
    try:
        yield home
    except BaseException:
        print(f"Preserved smoke-test state for diagnosis: {home}")
        raise
    else:
        shutil.rmtree(home)


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default=str(root / "bin/microvm"))
    args = parser.parse_args()
    with state_directory() as home:
        env = {
            **os.environ,
            "MICROVM_HOME": home,
            "MICROVM_ASSETS": str(root / "assets"),
            "MICROVM_FIRECRACKER": str(root / "bin/firecracker"),
        }
        names = ["seed", "network", "broken", *[f"run-{i}" for i in range(4)]]

        def cli(*argv, check=True):
            return subprocess.run(
                [args.binary, *argv], env=env, check=check,
                capture_output=True, text=True, timeout=30,
            )

        try:
            cli("create", "seed", "--mem", "256", "--vcpu", "1")
            cli("exec", "seed", "--", "sh", "-c", "echo prepared > /workspace/base")
            snapshot = str(Path(home) / "prepared")
            cli("snapshot", "seed", "--out", snapshot)

            def action(i):
                name = f"run-{i}"
                cli("fork", name, "--snapshot", snapshot)
                cli("exec", name, "--", "sh", "-c", f"echo token-{i} > /workspace/token")
                assert cli("exec", name, "--", "cat", "/workspace/token").stdout.strip() == f"token-{i}"
                assert cli("exec", name, "--", "cat", "/workspace/base").stdout.strip() == "prepared"

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(action, range(4)))
            print("PASS: four concurrent forks retain independent workspaces")

            policy = Path(home) / "network.json"
            policy.write_text(json.dumps({"ingress": [{"port": 8080}]}))
            created = json.loads(cli("create", "network", "--mem", "256", "--vcpu", "1", "--network", str(policy)).stdout)
            port = created["ingress"][0]["host_port"]
            cli("rm", "network")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", port))
            cli("rm", "network")
            print("PASS: removal releases network listener and is idempotent")

            policy.write_text(json.dumps({"ingress": [{"port": 0}]}))
            failed = cli("create", "broken", "--mem", "256", "--vcpu", "1", "--network", str(policy), check=False)
            assert failed.returncode != 0
            assert not (Path(home) / "broken").exists()
            print("PASS: failed network setup rolls back VM state")
        finally:
            for name in names:
                cli("rm", name, check=False)
            # Do not erase the sole recovery records if cleanup fails.
            remaining = [name for name in names if (Path(home) / name).exists()]
            if remaining:
                raise RuntimeError(f"Cleanup failed for {remaining}; inspect before rerunning")


if __name__ == "__main__":
    main()
