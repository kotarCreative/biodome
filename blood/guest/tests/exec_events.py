#!/usr/bin/env python3
"""Focused live-guest regression tests for event-driven exec/child exit."""
import sys
sys.dont_write_bytecode = True
import argparse
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402


def boot(rootfs: Path, kernel: Path, firecracker: Path):
    work_base = Path(os.environ.get("TMPDIR", "/tmp"))
    if Path("/tmp/opencode").is_dir():
        work_base = Path("/tmp/opencode")
    work_base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="blood-guest-exec-events-", dir=str(work_base)))
    vsock = stage / "vsock.sock"
    api = stage / "api.sock"
    serial = open(stage / "serial.log", "wb")
    fc = subprocess.Popen(
        [
            str(firecracker), "--api-sock", str(api), "--id", "exec-events",
            "--log-path", str(stage / "firecracker.log"), "--level", "Warning",
        ],
        stdout=serial, stderr=serial, start_new_session=True,
    )
    try:
        smoke.wait_file(api)
        smoke.api_call(api, "PUT", "/boot-source", {
            "kernel_image_path": str(kernel),
            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro init=/sbx-init",
        })
        smoke.api_call(api, "PUT", "/drives/rootfs", {
            "drive_id": "rootfs", "path_on_host": str(rootfs),
            "is_root_device": True, "is_read_only": True, "cache_type": "Unsafe",
        })
        smoke.api_call(api, "PUT", "/machine-config", {
            "vcpu_count": 1, "mem_size_mib": 256, "smt": False, "track_dirty_pages": True,
        })
        smoke.api_call(api, "PUT", "/vsock", {"guest_cid": 3, "uds_path": str(vsock)})
        smoke.api_call(api, "PUT", "/actions", {"action_type": "InstanceStart"})
        smoke.wait_file(vsock, timeout=10)
        guest = smoke.Guest(vsock)
        guest.wait_ready(timeout=12)
        return stage, fc, guest
    except Exception:
        fc.terminate()
        try:
            fc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            fc.kill(); fc.wait()
        shutil.rmtree(stage, ignore_errors=True)
        raise


def timed_exec(guest, *args, **kwargs):
    t0 = time.monotonic()
    out, err, code, error, resp = guest.exec(*args, **kwargs)
    return (time.monotonic() - t0) * 1000.0, out, err, code, error, resp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rootfs", default=str(ROOT / "bin/rootfs-base.ext4"))
    ap.add_argument("--kernel", default=str(REPO / "packages/core/runtime/microvm/assets/vmlinux-6.1.102"))
    ap.add_argument("--firecracker", default=str(REPO / "packages/core/runtime/microvm/bin/firecracker"))
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    rootfs = Path(args.rootfs).resolve()
    kernel = Path(args.kernel).resolve()
    firecracker = Path(args.firecracker).resolve()
    for p in (rootfs, kernel, firecracker):
        if not p.exists():
            raise SystemExit(f"missing asset: {p}")
    stage, fc, guest = boot(rootfs, kernel, firecracker)
    try:
        # Event-driven exit: fast true execs must not pay the old 20 ms poll slice.
        fast_durs = []
        for _ in range(5):
            ms, out, err, code, error, resp = timed_exec(guest, ["true"], timeout_ms=5000)
            assert (out, err, code, error) == (b"", b"", 0, ""), (out, err, code, error)
            fast_durs.append(resp["dur_ms"])
        assert max(fast_durs) <= 10, f"event-driven true exec too slow: {fast_durs}"
        print(f"ok: fast true exec dur_ms={fast_durs}")

        # Large interleaved stdout/stderr are fully drained and preserved.
        ms, out, err, code, error, resp = timed_exec(
            guest,
            ["sh", "-c", "dd if=/dev/zero bs=1024 count=128 2>/dev/null | base64; "
                         "dd if=/dev/zero bs=1024 count=96 2>/dev/null | base64 >&2"],
            timeout_ms=10000,
        )
        assert code == 0 and error == "", (code, error)
        assert len(base64.b64decode(out)) == 128 * 1024, len(base64.b64decode(out))
        assert len(base64.b64decode(err)) == 96 * 1024, len(base64.b64decode(err))
        assert base64.b64decode(out) == b"\0" * (128 * 1024)
        assert base64.b64decode(err) == b"\0" * (96 * 1024)
        print("ok: large stdout+stderr preserved")

        # EOF before child exit: must wait for actual exit, not finish at pipe EOF.
        ms, out, err, code, error, resp = timed_exec(
            guest, ["sh", "-c", "exec 1>&- 2>&-; sleep 0.25; exit 3"], timeout_ms=5000
        )
        assert (out, err, code, error) == (b"", b"", 3, ""), (out, err, code, error, ms)
        assert 200 <= ms < 1500 and resp["dur_ms"] >= 200, (ms, resp)
        print(f"ok: EOF before exit waited for child ({ms:.1f} ms)")

        # Both streams closed while idle: timeout still fires via pidfd/deadline.
        ms, out, err, code, error, resp = timed_exec(
            guest, ["sh", "-c", "exec 1>&- 2>&-; sleep 5"], timeout_ms=200
        )
        assert (out, err, code, error) == (b"", b"", 124, "timeout"), (out, err, code, error, ms)
        assert 150 <= ms < 1500, ms
        print(f"ok: closed-stream timeout ({ms:.1f} ms)")

        # Idle no-output job: bounded deadline, event-driven wake on exit/timeout.
        ms, out, err, code, error, resp = timed_exec(guest, ["sleep", "5"], timeout_ms=300)
        assert (out, err, code, error) == (b"", b"", 124, "timeout"), (out, err, code, error)
        assert 250 <= ms < 1500, ms
        print(f"ok: idle timeout ({ms:.1f} ms)")

        # Descendant holding pipes open after the direct child exits is bounded by WaitDelay.
        ms, out, err, code, error, resp = timed_exec(
            guest, ["sh", "-c", "(sleep 3; echo late) & echo early"], timeout_ms=5000
        )
        assert (out, err, code, error) == (b"early\n", b"", 0, ""), (out, err, code, error, ms)
        assert 850 <= ms < 2000, ms
        print(f"ok: WaitDelay bounded lingering descendant pipe ({ms:.1f} ms)")

        # Timeout kills the whole process group, including background descendants.
        ms, out, err, code, error, resp = timed_exec(
            guest, ["sh", "-c", "sleep 10 & echo $! > /tmp/ev-desc.pid; wait"], timeout_ms=250
        )
        assert (code, error) == (124, "timeout"), (code, error, ms)
        assert 200 <= ms < 1500, ms
        ms2, out, err, code, error, resp = timed_exec(
            guest,
            ["sh", "-c", "sleep 0.2; if kill -0 $(cat /tmp/ev-desc.pid) 2>/dev/null; "
                         "then printf alive; else printf dead; fi"],
            timeout_ms=5000,
        )
        assert (out, err, code, error) == (b"dead", b"", 0, ""), (out, err, code, error, ms2)
        print("ok: timeout killed process-group descendant")

        # Signal termination reports exit -1 without stray error text.
        ms, out, err, code, error, resp = timed_exec(guest, ["sh", "-c", "kill -9 $$"], timeout_ms=5000)
        assert (out, err, code, error) == (b"", b"", -1, ""), (out, err, code, error, ms)
        assert ms < 1000, ms

        # Trapped child signal preserves output and exit code.
        ms, out, err, code, error, resp = timed_exec(
            guest, ["sh", "-c", "trap 'printf caught; exit 42' TERM; kill -TERM $$; sleep 1"], timeout_ms=5000
        )
        assert (out, err, code, error) == (b"caught", b"", 42, ""), (out, err, code, error)

        # Startup failures still clean up promptly.
        ms, out, err, code, error, resp = timed_exec(guest, ["definitely-not-a-real-command"])
        assert code == -1 and "not found" in error.lower(), (code, error)
        ms, out, err, code, error, resp = timed_exec(guest, ["true"], cwd="/no/such/cwd")
        assert code == -1 and "chdir" in error, (code, error)

        # Repeated normal, timeout, EOF, and error execs must not leak descriptors.
        out, err, code, error, resp = guest.exec(["sh", "-c", "pidof guest-agent"])
        assert code == 0, (out, err, code, error)
        agent_pid = out.decode().split()[0]
        count_cmd = f"ls /proc/{agent_pid}/fd | wc -l"
        out, err, code, error, resp = guest.exec(["sh", "-c", count_cmd])
        assert code == 0, (out, err, code, error)
        before_fds = int(out.strip())
        for i in range(25):
            if i % 5 == 0:
                guest.exec(["sh", "-c", "exec 1>&- 2>&-; exit 0"], timeout_ms=2000)
            elif i % 5 == 1:
                guest.exec(["sleep", "1"], timeout_ms=25)
            elif i % 5 == 2:
                guest.exec(["definitely-not-a-real-command"])
            else:
                guest.exec(["true"], timeout_ms=2000)
        out, err, code, error, resp = guest.exec(["sh", "-c", count_cmd])
        assert code == 0, (out, err, code, error)
        after_fds = int(out.strip())
        assert after_fds == before_fds, f"guest-agent fd leak: before={before_fds} after={after_fds}"
        print(f"ok: no guest-agent fd leak ({before_fds} -> {after_fds})")

        print("ok: exec_events (event-driven exit, drains, EOF, timeout, descendants, signals, fd hygiene)")
    finally:
        guest.close()
        fc.terminate()
        try:
            fc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            fc.kill()
            fc.wait()
        if args.keep:
            print(f"kept stage {stage}", file=sys.stderr)
        else:
            shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    main()
