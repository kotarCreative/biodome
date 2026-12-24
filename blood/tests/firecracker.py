#!/usr/bin/env python3
"""Opt-in Firecracker lifecycle test for the compiled Blood CLI.

Run only against fresh guest assets and an explicit Firecracker binary:

    MICROVM_ASSETS=/path/to/new-assets \\
    MICROVM_FIRECRACKER=/path/to/firecracker \\
    python3 blood/tests/firecracker.py

MICROVM_ASSETS must point to a directory containing the new guest rootfs and
kernel. The test uses its own short, disposable MICROVM_HOME under
/tmp/opencode (or TMPDIR) and never touches the default runtime state.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parent.parent
BINARY = ROOT / "bin" / "biodome"


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise unittest.SkipTest(
            "opt-in test: set MICROVM_ASSETS (directory with the new guest "
            "rootfs and kernel) and MICROVM_FIRECRACKER"
        )
    return Path(value).expanduser().resolve()


class FirecrackerLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = required_env("MICROVM_ASSETS")
        cls.firecracker = required_env("MICROVM_FIRECRACKER")

        if not BINARY.is_file():
            raise AssertionError(f"compiled CLI not found: {BINARY}")
        if not os.access(BINARY, os.X_OK):
            raise AssertionError(f"compiled CLI is not executable: {BINARY}")
        if not cls.assets.is_dir():
            raise AssertionError(f"MICROVM_ASSETS is not a directory: {cls.assets}")
        if not any(cls.assets.iterdir()):
            raise AssertionError(f"MICROVM_ASSETS is empty: {cls.assets}")
        if not cls.firecracker.is_file():
            raise AssertionError(f"MICROVM_FIRECRACKER is not a file: {cls.firecracker}")
        if not os.access(cls.firecracker, os.X_OK):
            raise AssertionError(f"MICROVM_FIRECRACKER is not executable: {cls.firecracker}")

    @staticmethod
    def temp_parent():
        for candidate in ("/tmp/opencode", os.environ.get("TMPDIR"), tempfile.gettempdir()):
            if not candidate:
                continue
            path = Path(candidate)
            if path.is_dir() and os.access(path, os.W_OK):
                return str(path)
        raise AssertionError("no writable temporary directory for MICROVM_HOME")

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="bdvm-", dir=self.temp_parent()))
        self.attempted = []
        self.live = set()
        self.addCleanup(self.cleanup)

        self.env = os.environ.copy()
        self.env["MICROVM_HOME"] = str(self.home)
        self.env["MICROVM_ASSETS"] = str(self.assets)
        self.env["MICROVM_FIRECRACKER"] = str(self.firecracker)

    def run_cli(self, *args, timeout=120):
        return subprocess.run(
            [str(BINARY), "vm", *map(str, args)],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def cli(self, *args, timeout=120):
        result = self.run_cli(*args, timeout=timeout)
        self.assertEqual(
            result.returncode,
            0,
            f"biodome vm {' '.join(map(str, args))} exited {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result

    def exec_sh(self, name, script):
        return self.cli("exec", name, "--", "/bin/sh", "-c", script)

    def track(self, name):
        if name not in self.attempted:
            self.attempted.append(name)

    def create(self, name):
        self.track(name)
        self.cli("create", name, "--mem", "256", "--vcpu", "1")
        self.live.add(name)

    def fork(self, name, snapshot):
        self.track(name)
        self.cli("fork", name, "--snapshot", str(snapshot))
        self.live.add(name)

    def rm(self, name):
        result = self.cli("rm", name)
        self.live.discard(name)
        if name in self.attempted:
            self.attempted.remove(name)
        return result

    def cleanup(self):
        problems = []
        for name in reversed(list(self.attempted)):
            try:
                result = self.run_cli("rm", name, timeout=60)
            except Exception as exc:  # noqa: BLE001 - report every cleanup failure
                if name in self.live or (self.home / "sandboxes" / name).exists():
                    problems.append(f"{name}: {exc}")
                continue
            if result.returncode != 0:
                if name in self.live or (self.home / "sandboxes" / name).exists():
                    detail = result.stderr.strip() or result.stdout.strip()
                    problems.append(f"{name}: rm exited {result.returncode}: {detail}")
                continue
            self.live.discard(name)

        if problems:
            raise RuntimeError(
                f"microVM cleanup failed; state kept at {self.home}: " + "; ".join(problems)
            )
        shutil.rmtree(self.home)

    def test_vm_lifecycle(self):
        base = "base"
        self.create(base)
        self.cli("ping", base)

        output = self.exec_sh(base, "printf 'hello\\n'")
        self.assertEqual(output.stdout, "hello\n", f"unexpected command output: {output.stdout!r}")

        failed = self.run_cli(
            "exec",
            base,
            "--",
            "/bin/sh",
            "-c",
            "printf 'bad\\n'; printf 'boom\\n' >&2; exit 7",
        )
        self.assertEqual(failed.returncode, 7, "vm exec must preserve the guest exit code")
        self.assertIn("bad", failed.stdout)
        self.assertIn("boom", failed.stderr)

        self.exec_sh(
            base,
            "mkdir -p /workspace && "
            "printf 'baseline\\n' > /workspace/base && "
            "printf 'seed\\n' > /workspace/state",
        )

        snapshot = self.home / "snap"
        self.cli("snapshot", base, "--out", str(snapshot))
        self.assertTrue(snapshot.is_dir(), f"snapshot output missing: {snapshot}")
        for filename in ("snapshot.vmstate", "snapshot.mem"):
            self.assertGreater((snapshot / filename).stat().st_size, 0)

        first = "fa"
        second = "fb"
        self.fork(first, snapshot)
        self.fork(second, snapshot)

        for name in (first, second):
            restored = self.exec_sh(name, "cat /workspace/base; cat /workspace/state")
            self.assertEqual(restored.stdout, "baseline\nseed\n")

        self.exec_sh(
            first,
            "printf 'alpha\\n' > /workspace/state && "
            "printf 'only-fa\\n' > /workspace/only-fa && "
            "rm -f /workspace/base",
        )
        self.exec_sh(second, "printf 'beta\\n' > /workspace/state")

        self.assertEqual(self.exec_sh(first, "cat /workspace/state").stdout, "alpha\n")
        self.assertEqual(self.exec_sh(second, "cat /workspace/state").stdout, "beta\n")
        self.assertEqual(self.exec_sh(first, "cat /workspace/only-fa").stdout, "only-fa\n")
        self.assertEqual(
            self.exec_sh(second, "test ! -e /workspace/only-fa && printf 'missing\\n'").stdout,
            "missing\n",
        )
        self.assertEqual(
            self.exec_sh(first, "test ! -e /workspace/base && printf 'deleted\\n'").stdout,
            "deleted\n",
        )
        self.assertEqual(self.exec_sh(second, "cat /workspace/base").stdout, "baseline\n")

        for name in (first, second, base):
            self.rm(name)
        self.assertEqual(json.loads(self.cli("ls", "--json").stdout), [])

    def test_vm_client_round_trip(self):
        name = "client"
        self.create(name)
        self.cli("ping", name)

        env_cwd = self.cli(
            "exec",
            name,
            "--cwd",
            "/tmp",
            "--env",
            "VM_TEST_VALUE=from-env",
            "--",
            "/bin/sh",
            "-c",
            'printf "%s\\n%s\\n" "$(pwd)" "$VM_TEST_VALUE"',
        )
        self.assertEqual(env_cwd.stdout, "/tmp\nfrom-env\n")

        started = time.monotonic()
        timed_out = self.run_cli(
            "exec",
            name,
            "--timeout-ms",
            "250",
            "--",
            "/bin/sh",
            "-c",
            "sleep 5",
        )
        elapsed = time.monotonic() - started
        self.assertEqual(timed_out.returncode, 124, f"timeout stderr: {timed_out.stderr!r}")
        self.assertLess(elapsed, 5, f"timeout command took too long: {elapsed:.2f}s")
        self.assertEqual(self.exec_sh(name, "printf 'alive\\n'").stdout, "alive\n")

        push_src = self.home / "push-src"
        (push_src / "nested").mkdir(parents=True)
        (push_src / "keep.txt").write_text("keep\n", encoding="utf-8")
        (push_src / "nested" / "deep.txt").write_text("deep\n", encoding="utf-8")
        (push_src / "skip.log").write_text("skip\n", encoding="utf-8")
        self.cli(
            "push",
            name,
            str(push_src),
            "--dest",
            "/workspace/input",
            "--exclude",
            "*.log",
        )

        pushed = self.exec_sh(
            name,
            "cat /workspace/input/keep.txt && "
            "cat /workspace/input/nested/deep.txt && "
            "test ! -e /workspace/input/skip.log && printf 'excluded\\n'",
        )
        self.assertEqual(pushed.stdout, "keep\ndeep\nexcluded\n")

        self.exec_sh(
            name,
            "{ cat /workspace/input/keep.txt; printf 'artifact\\n'; } > /workspace/result.txt",
        )
        pull_dest = self.home / "pulled"
        self.cli("pull", name, "result.txt", str(pull_dest))
        self.assertEqual((pull_dest / "result.txt").read_text(encoding="utf-8"), "keep\nartifact\n")
        self.assertEqual(list(self.home.glob(".biodome-client-pull-*")), [])

        self.rm(name)
        self.assertEqual(json.loads(self.cli("ls", "--json").stdout), [])


if __name__ == "__main__":
    unittest.main()
