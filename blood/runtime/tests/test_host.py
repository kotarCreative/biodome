#!/usr/bin/env python3
"""Offline regression tests for the Blood Firecracker host runtime.

These tests use only the Python standard library and never open /dev/kvm,
start a real Firecracker binary, or touch the default runtime home. Lifecycle
failures are exercised with small fake Firecracker API servers in a private
temporary directory.

Run after `make -C blood docker-host`:

    python3 blood/runtime/tests/test_host.py
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


BLOOD_DIR = Path(__file__).resolve().parents[2]
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    HOST_BINARY = Path(sys.argv[1]).resolve()
    del sys.argv[1]
else:
    HOST_BINARY = Path(
        os.environ.get("BLOOD_HOST_BIN", str(BLOOD_DIR / "bin" / "biodome-host"))
    ).resolve()
CANONICAL_CLI = BLOOD_DIR / "bin" / "biodome"

FAKE_SERVER_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import socket
import sys
import time


def arg_value(name):
    try:
        return sys.argv[sys.argv.index(name) + 1]
    except (ValueError, IndexError):
        return ""


config_path = os.path.splitext(os.path.abspath(__file__))[0] + ".json"
try:
    with open(config_path, encoding="utf-8") as handle:
        cfg = json.load(handle)
except (OSError, ValueError):
    cfg = {}

pidfile = cfg.get("pidfile")
if pidfile:
    with open(pidfile, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))

envlog = cfg.get("envlog")
if envlog:
    raw = [
        entry.decode("utf-8", "replace")
        for entry in open("/proc/self/environ", "rb").read().split(b"\x00")
        if entry
    ]
    raw_path = None
    for entry in raw:
        if entry.startswith("PATH="):
            raw_path = entry.split("=", 1)[1]
    with open(envlog, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "raw_keys": sorted(entry.split("=", 1)[0] for entry in raw),
                "raw_has_qa_test_token": any(
                    entry.startswith("QA_TEST_TOKEN=") for entry in raw
                ),
                "raw_path": raw_path,
                "keys": sorted(os.environ.keys()),
                "has_qa_test_token": "QA_TEST_TOKEN" in os.environ,
                "path": os.environ.get("PATH"),
            },
            handle,
        )

api = arg_value("--api-sock")
if not api:
    sys.exit(2)
try:
    os.unlink(api)
except FileNotFoundError:
    pass

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(api)
server.listen(8)
log = cfg.get("log")
mode = cfg.get("mode", "fail")
status = int(cfg.get("status", "500"))

while True:
    try:
        conn, _ = server.accept()
    except OSError:
        break
    try:
        conn.settimeout(2.0)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        if b"\r\n\r\n" not in data:
            continue
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        request_line = lines[0].decode("utf-8", "replace")
        length = 0
        for line in lines[1:]:
            if line.lower().startswith(b"content-length:"):
                try:
                    length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    length = 0
        while len(body) < length:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write(request_line + "\n")
        bodylog = cfg.get("bodylog")
        if bodylog:
            with open(bodylog, "a", encoding="utf-8") as handle:
                handle.write(request_line + "\n")
                handle.write(body.decode("utf-8", "replace") + "\n")
        delay_ms = int(cfg.get("delay_ms", "0") or "0")
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        if mode == "close":
            continue
        fail_path = cfg.get("fail_path", "")
        should_fail = status != 204 and (not fail_path or fail_path in request_line)
        if not should_fail or status == 204:
            response = (
                b"HTTP/1.1 204 \r\nServer: fake\r\nConnection: keep-alive\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
        else:
            payload = json.dumps(
                {"fault_message": "fake firecracker lifecycle failure"}
            ).encode("utf-8")
            response = (
                f"HTTP/1.1 {status} \r\nServer: fake\r\nConnection: keep-alive\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
            ).encode("utf-8") + payload
        try:
            conn.sendall(response)
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass
'''

SLEEPER_SCRIPT = r'''#!/usr/bin/env python3
import os
import sys
import time

pidfile = os.environ.get("FAKE_FC_PIDFILE")
if pidfile:
    with open(pidfile, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
time.sleep(60)
'''


FAKE_ENV_CONFIG = {
    "FAKE_FC_PIDFILE": "pidfile",
    "FAKE_FC_LOG": "log",
    "FAKE_FC_STATUS": "status",
    "FAKE_FC_MODE": "mode",
    "FAKE_FC_BODYLOG": "bodylog",
    "FAKE_FC_DELAY_MS": "delay_ms",
    "FAKE_FC_FAIL_PATH": "fail_path",
    "FAKE_FC_ENVLOG": "envlog",
}


def temp_parent():
    for candidate in ("/tmp/opencode", os.environ.get("TMPDIR"), tempfile.gettempdir()):
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_dir() and os.access(path, os.W_OK):
            return str(path)
    raise AssertionError("no writable temporary directory for tests")


def write_executable(path, source):
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


def pid_running(pid):
    """True for a live non-zombie process; zombies count as stopped."""
    try:
        stat_text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return False
    end = stat_text.rfind(")")
    if end == -1 or end + 2 >= len(stat_text):
        return False
    return stat_text[end + 2] not in ("Z", "X", "x")


class HostRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HOST_BINARY.is_file():
            raise AssertionError(
                f"host binary not found: {HOST_BINARY}; run `make -C blood docker-host`"
            )
        if not os.access(HOST_BINARY, os.X_OK):
            raise AssertionError(f"host binary is not executable: {HOST_BINARY}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bdhost-", dir=temp_parent()))
        self.addCleanup(self.cleanup_temp)
        self.procs = []
        self.pidfiles = []
        self.fake_counter = 0

        hostbin = self.tmp / "hostbin"
        hostbin.mkdir(mode=0o700)
        self.host = hostbin / "biodome-host"
        shutil.copy2(HOST_BINARY, self.host)
        self.host.chmod(0o755)

        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        os.chmod(self.home, 0o700)
        self.assets = self.tmp / "assets"
        self.assets.mkdir(mode=0o700)
        (self.assets / "vmlinux-6.1.102").write_bytes(b"fake kernel\n")
        (self.assets / "rootfs-base.ext4").write_bytes(b"fake rootfs\n")

        self.fake_fc = write_executable(self.tmp / "fake-firecracker", FAKE_SERVER_SCRIPT)
        self.fake_fc.with_suffix(".json").write_text("{}", encoding="utf-8")
        self.sleeper = write_executable(self.tmp / "fake-sleeper", SLEEPER_SCRIPT)

        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith("FAKE_FC_"):
                self.env.pop(key)
        self.env["MICROVM_HOME"] = str(self.home)
        self.env["MICROVM_ASSETS"] = str(self.assets)
        self.env["MICROVM_FIRECRACKER"] = str(self.fake_fc)

    def cleanup_temp(self):
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        for pidfile in self.pidfiles:
            if not pidfile.exists():
                continue
            try:
                pid = int(pidfile.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            if not pid_running(pid):
                continue
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            if str(self.tmp).encode() in cmdline:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def configured_fake_firecracker(self, config):
        self.fake_counter += 1
        script = self.tmp / f"fake-firecracker-{self.fake_counter}.py"
        write_executable(script, FAKE_SERVER_SCRIPT)
        script.with_suffix(".json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        return script

    def prepare_env(self, env=None):
        values = self.env.copy()
        if env:
            for key, value in env.items():
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = str(value)
        fake_config = {}
        for env_key, cfg_key in FAKE_ENV_CONFIG.items():
            if env_key in values:
                fake_config[cfg_key] = values.pop(env_key)
        if fake_config:
            values["MICROVM_FIRECRACKER"] = str(
                self.configured_fake_firecracker(fake_config)
            )
        return values

    def run_host(self, *args, env=None, timeout=15):
        values = self.prepare_env(env)
        return subprocess.run(
            [str(self.host), *map(str, args)],
            cwd=self.tmp,
            env=values,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def assert_refused(self, result, contains=None):
        self.assertNotEqual(
            result.returncode,
            0,
            f"expected failure, got 0\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        if contains is not None:
            self.assertIn(contains, result.stderr, result.stderr)

    def prepare_home(self):
        sandboxes = self.home / "sandboxes"
        if not sandboxes.exists():
            sandboxes.mkdir(mode=0o700)
        os.chmod(sandboxes, 0o700)
        return sandboxes

    def make_sandbox(self, name, pid=0, api=None, vsock=None):
        sandboxes = self.prepare_home()
        sandbox = sandboxes / name
        sandbox.mkdir(mode=0o700)
        os.chmod(sandbox, 0o700)
        if api is None:
            api = sandbox / "api.sock"
        if vsock is None:
            vsock = sandbox / "vsock.sock"
        meta = {
            "name": name,
            "pid": int(pid),
            "vsock": str(vsock),
            "api": str(api),
            "mem_mib": 128,
            "vcpus": 1,
            "image": "",
            "rootfs": "",
            "snapshot": "",
            "ready_ms": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "ingress": [],
        }
        (sandbox / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
        return sandbox, meta

    def spawn_sleeper(self, *args, pidfile=None):
        env = self.env.copy()
        if pidfile is not None:
            env["FAKE_FC_PIDFILE"] = str(pidfile)
            self.pidfiles.append(pidfile)
        proc = subprocess.Popen(
            [sys.executable, str(self.sleeper), *map(str, args)],
            cwd=self.tmp,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        return proc

    def wait_not_running(self, pid, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not pid_running(pid):
                return True
            time.sleep(0.02)
        return not pid_running(pid)

    def test_refuses_invalid_names_and_dotdot_paths(self):
        for name in ("bad/name", "-leading", ".hidden", "has space", "a" * 65, "semi;colon"):
            with self.subTest(name=name):
                result = self.run_host("create", name)
                self.assert_refused(result)
                self.assertFalse((self.home / "sandboxes" / name).exists())

        self.assert_refused(self.run_host("create"))
        self.assert_refused(self.run_host("rm", "bad/name"))

        parent = self.tmp / "dotdot"
        parent.mkdir()
        result = self.run_host(
            "create", "vm1", env={"MICROVM_HOME": str(parent / ".." / "home")}
        )
        self.assert_refused(result, "..")
        self.assertFalse((self.home / "sandboxes" / "vm1").exists())

    def test_refuses_non_private_or_symlinked_home(self):
        os.chmod(self.home, 0o755)
        result = self.run_host("create", "vm1")
        self.assert_refused(result, "0700")
        self.assertFalse((self.home / "sandboxes" / "vm1").exists())
        os.chmod(self.home, 0o700)

        real = self.tmp / "real-home"
        real.mkdir(mode=0o700)
        os.chmod(real, 0o700)
        link = self.tmp / "home-link"
        link.symlink_to(real, target_is_directory=True)
        result = self.run_host("create", "vm1", env={"MICROVM_HOME": link})
        self.assert_refused(result, "not a directory")
        self.assertFalse((real / "sandboxes").exists())

        file_home = self.tmp / "home-file"
        file_home.write_text("not a directory", encoding="utf-8")
        result = self.run_host("create", "vm1", env={"MICROVM_HOME": file_home})
        self.assert_refused(result, "not a directory")

    def test_refuses_existing_sandbox_directory_and_symlink(self):
        sandboxes = self.prepare_home()
        existing = sandboxes / "taken"
        existing.mkdir(mode=0o700)
        os.chmod(existing, 0o700)
        marker = existing / "marker"
        marker.write_text("keep", encoding="utf-8")
        result = self.run_host("create", "taken")
        self.assert_refused(result, "already exists")
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

        target = self.tmp / "target"
        target.mkdir(mode=0o700)
        target_marker = target / "target-marker"
        target_marker.write_text("untouched", encoding="utf-8")
        (sandboxes / "linked").symlink_to(target, target_is_directory=True)
        result = self.run_host("create", "linked")
        self.assert_refused(result, "already exists")
        self.assertEqual(target_marker.read_text(encoding="utf-8"), "untouched")
        self.assertTrue((sandboxes / "linked").is_symlink())

    def test_refuses_missing_or_invalid_assets_without_state(self):
        result = self.run_host(
            "create", "assets1",
            env={"MICROVM_FIRECRACKER": str(self.tmp / "missing-firecracker")},
        )
        self.assert_refused(result, "not found")
        self.assertFalse((self.home / "sandboxes" / "assets1").exists())

        empty_assets = self.tmp / "empty-assets"
        empty_assets.mkdir(mode=0o700)
        result = self.run_host("create", "assets2", env={"MICROVM_ASSETS": empty_assets})
        self.assert_refused(result, "guest kernel")
        self.assertFalse((self.home / "sandboxes" / "assets2").exists())

        noexec = self.tmp / "noexec-firecracker"
        noexec.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        noexec.chmod(0o644)
        result = self.run_host("create", "assets3", env={"MICROVM_FIRECRACKER": noexec})
        self.assert_refused(result, "not executable")
        self.assertFalse((self.home / "sandboxes" / "assets3").exists())

    def test_rm_skips_foreign_and_invalid_pids_and_removes_state(self):
        foreign = self.spawn_sleeper("--api-sock", "other", "--id", "other")
        time.sleep(0.05)
        sandbox, _ = self.make_sandbox("foreign", pid=foreign.pid)
        self.assertIsNone(foreign.poll())
        result = self.run_host("rm", "foreign")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(foreign.poll(), "rm must not kill a reused/foreign PID")
        self.assertFalse(sandbox.exists())

        zero, _ = self.make_sandbox("zero", pid=0)
        result = self.run_host("rm", "zero")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(zero.exists())

        one, _ = self.make_sandbox("initpid", pid=1)
        result = self.run_host("rm", "initpid")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(one.exists())
        self.assertTrue(pid_running(1))

        dead, _ = self.make_sandbox("deadpid", pid=2_000_000)
        result = self.run_host("rm", "deadpid")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(dead.exists())

    def test_rm_refuses_symlinked_or_malformed_state(self):
        sandboxes = self.prepare_home()
        outside = self.tmp / "outside-meta.json"
        outside.write_text("{}", encoding="utf-8")
        sandbox = sandboxes / "linked-meta"
        sandbox.mkdir(mode=0o700)
        os.chmod(sandbox, 0o700)
        (sandbox / "vm.json").symlink_to(outside)
        result = self.run_host("rm", "linked-meta")
        self.assert_refused(result, "regular file")
        self.assertEqual(outside.read_text(encoding="utf-8"), "{}")
        self.assertTrue(sandbox.is_dir())

        bad = sandboxes / "bad-meta"
        bad.mkdir(mode=0o700)
        os.chmod(bad, 0o700)
        (bad / "vm.json").write_text("not json", encoding="utf-8")
        result = self.run_host("rm", "bad-meta")
        self.assert_refused(result, "invalid sandbox metadata")
        self.assertTrue(bad.is_dir())

        target = self.tmp / "target-dir"
        target.mkdir(mode=0o700)
        target_marker = target / "marker"
        target_marker.write_text("keep", encoding="utf-8")
        (sandboxes / "link-dir").symlink_to(target, target_is_directory=True)
        result = self.run_host("rm", "link-dir")
        self.assert_refused(result, "not a directory")
        self.assertEqual(target_marker.read_text(encoding="utf-8"), "keep")

    def test_rm_kills_verified_own_process(self):
        name = "own"
        sandboxes = self.prepare_home()
        sandbox = sandboxes / name
        api = sandbox / "api.sock"
        pidfile = self.tmp / "own.pid"
        proc = self.spawn_sleeper("--api-sock", api, "--id", name, pidfile=pidfile)
        deadline = time.monotonic() + 2.0
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(pidfile.exists(), "fake owned process did not write pidfile")
        self.assertIsNone(proc.poll())
        self.make_sandbox(name, pid=proc.pid, api=api)

        result = self.run_host("rm", name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_not_running(proc.pid), "rm did not stop verified own process")
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.fail("fake owned process was not reaped after rm")
        self.assertFalse(sandbox.exists())

    def test_ls_json_skips_bad_entries_and_never_kills(self):
        foreign = self.spawn_sleeper("--api-sock", "foreign", "--id", "foreign")
        time.sleep(0.05)
        self.make_sandbox("alpha", pid=foreign.pid)
        self.make_sandbox("beta", pid=0)
        sandboxes = self.prepare_home()
        bad = sandboxes / "damaged"
        bad.mkdir(mode=0o700)
        os.chmod(bad, 0o700)
        (bad / "vm.json").write_text("broken", encoding="utf-8")
        (sandboxes / "plain-file").write_text("x", encoding="utf-8")
        (sandboxes / "link").symlink_to(bad, target_is_directory=True)

        result = self.run_host("ls", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual([row["name"] for row in rows], ["alpha", "beta"])
        for row in rows:
            self.assertEqual(row["status"], "stopped")
            self.assertIsInstance(row["pid"], int)
            self.assertEqual(row["ingress"], [])
        self.assertIsNone(foreign.poll(), "ls must never signal processes")

        missing_home = self.tmp / "no-such-home"
        result = self.run_host("ls", "--json", env={"MICROVM_HOME": missing_home})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertFalse(missing_home.exists())
        result = self.run_host("rm", "whatever", env={"MICROVM_HOME": missing_home})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(missing_home.exists())

    def test_create_lifecycle_failure_cleans_sandbox_and_process(self):
        pidfile = self.tmp / "create-fail.pid"
        self.pidfiles.append(pidfile)
        logfile = self.tmp / "create-fail.log"
        result = self.run_host(
            "create", "crash", "--mem", "128", "--vcpu", "1",
            env={
                "FAKE_FC_PIDFILE": pidfile,
                "FAKE_FC_LOG": logfile,
                "FAKE_FC_STATUS": "500",
            },
        )
        self.assert_refused(result, "boot-source setup failed")
        self.assertFalse((self.home / "sandboxes" / "crash").exists())
        self.assertTrue(logfile.exists())
        self.assertIn("PUT /boot-source", logfile.read_text(encoding="utf-8"))
        self.assertTrue(pidfile.exists())
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        self.assertTrue(self.wait_not_running(pid), "failed create left fake Firecracker running")

    def test_create_malformed_api_failure_cleans_sandbox(self):
        pidfile = self.tmp / "create-close.pid"
        self.pidfiles.append(pidfile)
        result = self.run_host(
            "create", "hangup", "--mem", "128", "--vcpu", "1",
            env={"FAKE_FC_PIDFILE": pidfile, "FAKE_FC_MODE": "close"},
        )
        self.assert_refused(result, "malformed Firecracker API response")
        self.assertFalse((self.home / "sandboxes" / "hangup").exists())
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        self.assertTrue(self.wait_not_running(pid), "failed create left fake Firecracker running")

    def test_fork_lifecycle_failure_cleans_sandbox_and_process(self):
        snap = self.tmp / "snapshot"
        snap.mkdir(mode=0o700)
        os.chmod(snap, 0o700)
        vmstate = snap / "snapshot.vmstate"
        mem = snap / "snapshot.mem"
        vmstate.write_bytes(b"fake-vmstate")
        mem.write_bytes(b"fake-memory")
        pidfile = self.tmp / "fork-fail.pid"
        self.pidfiles.append(pidfile)
        logfile = self.tmp / "fork-fail.log"
        result = self.run_host(
            "fork", "restorefail", "--snapshot", snap,
            env={
                "FAKE_FC_PIDFILE": pidfile,
                "FAKE_FC_LOG": logfile,
                "FAKE_FC_STATUS": "500",
            },
        )
        self.assert_refused(result, "snapshot restore failed")
        self.assertFalse((self.home / "sandboxes" / "restorefail").exists())
        self.assertTrue(logfile.exists())
        self.assertIn("PUT /snapshot/load", logfile.read_text(encoding="utf-8"))
        self.assertEqual(vmstate.read_bytes(), b"fake-vmstate")
        self.assertEqual(mem.read_bytes(), b"fake-memory")
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        self.assertTrue(self.wait_not_running(pid), "failed fork left fake Firecracker running")

    def make_managed_snapshot(self, tag):
        key = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:32]
        template = self.tmp / f"tpl-{key}"
        template.mkdir(mode=0o700)
        os.chmod(template, 0o700)
        snap = template / "snapshot"
        snap.mkdir(mode=0o700)
        os.chmod(snap, 0o700)
        (snap / "snapshot.vmstate").write_bytes(b"state")
        (snap / "snapshot.mem").write_bytes(b"memory")
        return template, snap

    def test_fork_refuses_existing_sandbox_before_spawning(self):
        snap = self.tmp / "snapshot-ok"
        snap.mkdir(mode=0o700)
        os.chmod(snap, 0o700)
        (snap / "snapshot.vmstate").write_bytes(b"state")
        (snap / "snapshot.mem").write_bytes(b"memory")
        sandboxes = self.prepare_home()
        existing = sandboxes / "taken"
        existing.mkdir(mode=0o700)
        os.chmod(existing, 0o700)
        marker = existing / "marker"
        marker.write_text("keep", encoding="utf-8")
        pidfile = self.tmp / "should-not-spawn.pid"
        self.pidfiles.append(pidfile)
        result = self.run_host(
            "fork", "taken", "--snapshot", snap,
            env={"FAKE_FC_PIDFILE": pidfile},
        )
        self.assert_refused(result, "already exists")
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
        self.assertFalse(pidfile.exists(), "fork spawned Firecracker before checking target")

    def test_existing_sandboxes_directory_is_validated_without_chmod(self):
        sandboxes = self.home / "sandboxes"
        sandboxes.mkdir(mode=0o755)
        os.chmod(sandboxes, 0o755)
        result = self.run_host("create", "vm1")
        self.assert_refused(result, "0700")
        self.assertEqual(sandboxes.stat().st_mode & 0o777, 0o755)
        self.assertFalse((sandboxes / "vm1").exists())

        # A symlinked sandboxes directory is refused without following it.
        sandboxes.rmdir()
        target = self.tmp / "real-sandboxes"
        target.mkdir(mode=0o700)
        os.chmod(target, 0o700)
        sandboxes.symlink_to(target, target_is_directory=True)
        result = self.run_host("create", "vm2")
        self.assert_refused(result, "not a directory")
        self.assertTrue(sandboxes.is_symlink())
        self.assertFalse((target / "vm2").exists())

    def test_concurrent_first_create_handles_home_and_sandboxes_eexist(self):
        fake_fc = self.configured_fake_firecracker({"status": "500"})
        gate = self.tmp / "race-gate"
        launcher = self.tmp / "race-launcher.py"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "gate = Path(sys.argv[1])\n"
            "target = sys.argv[2]\n"
            "args = sys.argv[3:]\n"
            "while not gate.exists():\n"
            "    time.sleep(0.0005)\n"
            "os.execv(target, [target, *args])\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        for round_no in range(3):
            with self.subTest(round=round_no):
                home = self.tmp / f"race-home-{round_no}"
                if round_no == 1:
                    home.mkdir(mode=0o700)
                    os.chmod(home, 0o700)
                gate.unlink(missing_ok=True)
                env = self.env.copy()
                env["MICROVM_HOME"] = str(home)
                env["MICROVM_ASSETS"] = str(self.assets)
                env["MICROVM_FIRECRACKER"] = str(fake_fc)
                workers = 12
                procs = []
                for i in range(workers):
                    name = f"r{round_no}n{i}"
                    proc = subprocess.Popen(
                        [
                            sys.executable,
                            str(launcher),
                            str(gate),
                            str(self.host),
                            "create",
                            name,
                            "--mem",
                            "128",
                            "--vcpu",
                            "1",
                        ],
                        cwd=self.tmp,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self.procs.append(proc)
                    procs.append((name, proc))
                time.sleep(0.2)
                gate.write_text("go", encoding="utf-8")
                for name, proc in procs:
                    stdout, stderr = proc.communicate(timeout=20)
                    self.assertNotEqual(proc.returncode, 0, stdout)
                    self.assertNotIn("cannot create MICROVM_HOME", stderr)
                    self.assertNotIn("cannot create sandboxes directory", stderr)
                    self.assertIn("boot-source setup failed", stderr)
                self.assertTrue(home.is_dir())
                self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                sandboxes = home / "sandboxes"
                self.assertTrue(sandboxes.is_dir())
                self.assertEqual(sandboxes.stat().st_mode & 0o777, 0o700)
                self.assertEqual(list(sandboxes.iterdir()), [])

    def test_managed_template_flock_busy_shared_and_nonmanaged(self):
        template, snap = self.make_managed_snapshot("busy")
        hold_fd = os.open(template, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(hold_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pidfile = self.tmp / "busy.pid"
            self.pidfiles.append(pidfile)
            result = self.run_host(
                "fork", "blocked", "--snapshot", snap,
                env={"FAKE_FC_PIDFILE": pidfile, "FAKE_FC_STATUS": "500"},
            )
            self.assert_refused(result, "busy")
            self.assertFalse((self.home / "sandboxes" / "blocked").exists())
            self.assertFalse(pidfile.exists(), "locked template must fail before spawning Firecracker")
        finally:
            fcntl.flock(hold_fd, fcntl.LOCK_UN)
            os.close(hold_fd)

        # A shared lock is compatible with the host's shared lock.
        shared_fd = os.open(template, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(shared_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            pidfile = self.tmp / "shared.pid"
            self.pidfiles.append(pidfile)
            result = self.run_host(
                "fork", "shared-ok", "--snapshot", snap,
                env={"FAKE_FC_PIDFILE": pidfile, "FAKE_FC_STATUS": "500"},
            )
            self.assert_refused(result, "snapshot restore failed")
            self.assertFalse((self.home / "sandboxes" / "shared-ok").exists())
            pid = int(pidfile.read_text(encoding="utf-8").strip())
            self.assertTrue(self.wait_not_running(pid))
        finally:
            fcntl.flock(shared_fd, fcntl.LOCK_UN)
            os.close(shared_fd)

        # Managed directory missing or replaced by a symlink fails closed.
        missing = self.tmp / ("tpl-" + "0" * 32)
        result = self.run_host("fork", "missing-tpl", "--snapshot", missing / "snapshot")
        self.assert_refused(result, "missing")
        self.assertFalse((self.home / "sandboxes" / "missing-tpl").exists())

        link = self.tmp / ("tpl-" + "1" * 32)
        link.symlink_to(template, target_is_directory=True)
        result = self.run_host("fork", "link-tpl", "--snapshot", link / "snapshot")
        self.assert_refused(result, "managed template directory")
        self.assertFalse((self.home / "sandboxes" / "link-tpl").exists())

        # Non-managed snapshots do not take the managed template lock.
        plain = self.tmp / "plain-snapshot-parent"
        plain.mkdir(mode=0o700)
        os.chmod(plain, 0o700)
        plain_snap = plain / "snapshot"
        plain_snap.mkdir(mode=0o700)
        os.chmod(plain_snap, 0o700)
        (plain_snap / "snapshot.vmstate").write_bytes(b"state")
        (plain_snap / "snapshot.mem").write_bytes(b"memory")
        plain_fd = os.open(plain, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(plain_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pidfile = self.tmp / "plain.pid"
            self.pidfiles.append(pidfile)
            result = self.run_host(
                "fork", "plain", "--snapshot", plain_snap,
                env={"FAKE_FC_PIDFILE": pidfile, "FAKE_FC_STATUS": "500"},
            )
            self.assert_refused(result, "snapshot restore failed")
            self.assertNotIn("busy", result.stderr)
            self.assertFalse((self.home / "sandboxes" / "plain").exists())
        finally:
            fcntl.flock(plain_fd, fcntl.LOCK_UN)
            os.close(plain_fd)

    def test_managed_template_shared_lock_held_through_restore_and_rollback(self):
        template, snap = self.make_managed_snapshot("held")
        pidfile = self.tmp / "held.pid"
        self.pidfiles.append(pidfile)
        bodylog = self.tmp / "held.body"
        env = self.prepare_env({
            "FAKE_FC_PIDFILE": pidfile,
            "FAKE_FC_BODYLOG": bodylog,
            "FAKE_FC_STATUS": "500",
            "FAKE_FC_DELAY_MS": "600",
        })
        proc = subprocess.Popen(
            [str(self.host), "fork", "held", "--snapshot", str(snap)],
            cwd=self.tmp,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if bodylog.exists() and "PUT /snapshot/load" in bodylog.read_text(encoding="utf-8"):
                break
            if proc.poll() is not None:
                self.fail("fork exited before snapshot load request was recorded")
            time.sleep(0.01)
        else:
            self.fail("timed out waiting for fork to reach snapshot restore")

        self.assertIsNone(proc.poll(), "fork should still be blocked in restore")
        probe_fd = os.open(template, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)

        stdout, stderr = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, stdout)
        self.assertIn("snapshot restore failed", stderr)
        self.assertFalse((self.home / "sandboxes" / "held").exists())
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        self.assertTrue(self.wait_not_running(pid))

        # The shared lock must be released after rollback completes.
        lock_fd = os.open(template, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

    def test_fork_snapshot_refusals(self):
        def assert_fork_refused(snapshot_path, contains=None):
            result = self.run_host("fork", "clone", "--snapshot", snapshot_path)
            self.assert_refused(result, contains)
            self.assertFalse((self.home / "sandboxes" / "clone").exists())

        assert_fork_refused(self.tmp / "missing-snap", "not found")

        open_dir = self.tmp / "open-snap"
        open_dir.mkdir()
        (open_dir / "snapshot.vmstate").write_bytes(b"state")
        (open_dir / "snapshot.mem").write_bytes(b"memory")
        os.chmod(open_dir, 0o755)
        assert_fork_refused(open_dir, "0700")
        os.chmod(open_dir, 0o700)

        real_dir = self.tmp / "real-snap"
        real_dir.mkdir(mode=0o700)
        os.chmod(real_dir, 0o700)
        (real_dir / "snapshot.vmstate").write_bytes(b"state")
        (real_dir / "snapshot.mem").write_bytes(b"memory")
        link_dir = self.tmp / "link-snap"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        assert_fork_refused(link_dir, "not a directory")

        empty_file = self.tmp / "empty-snap"
        empty_file.mkdir(mode=0o700)
        os.chmod(empty_file, 0o700)
        (empty_file / "snapshot.vmstate").write_bytes(b"")
        (empty_file / "snapshot.mem").write_bytes(b"memory")
        assert_fork_refused(empty_file, "empty")

        missing_mem = self.tmp / "missing-mem"
        missing_mem.mkdir(mode=0o700)
        os.chmod(missing_mem, 0o700)
        (missing_mem / "snapshot.vmstate").write_bytes(b"state")
        assert_fork_refused(missing_mem, "snapshot.mem")

        symlink_file = self.tmp / "symlink-file"
        symlink_file.mkdir(mode=0o700)
        os.chmod(symlink_file, 0o700)
        target_state = self.tmp / "target-state"
        target_state.write_bytes(b"state")
        (symlink_file / "snapshot.vmstate").symlink_to(target_state)
        (symlink_file / "snapshot.mem").write_bytes(b"memory")
        assert_fork_refused(symlink_file, "not a regular file")

    def test_snapshot_refusals_do_not_pause_or_kill(self):
        foreign = self.spawn_sleeper("--api-sock", "foreign", "--id", "foreign")
        time.sleep(0.05)
        sandbox, meta = self.make_sandbox("base", pid=foreign.pid)
        api = meta["api"]

        result = self.run_host("snapshot", "base", "--out", self.home)
        self.assert_refused(result, "unsafe snapshot output")
        self.assertIsNone(foreign.poll())
        self.assertEqual(list(self.home.glob("snapshot.*")), [])
        self.assertTrue(sandbox.is_dir())

        open_out = self.tmp / "snap-open"
        open_out.mkdir()
        os.chmod(open_out, 0o755)
        result = self.run_host("snapshot", "base", "--out", open_out)
        self.assert_refused(result, "0700")
        self.assertIsNone(foreign.poll())

        occupied = self.tmp / "snap-occupied"
        occupied.mkdir(mode=0o700)
        os.chmod(occupied, 0o700)
        kept = occupied / "snapshot.vmstate"
        kept.write_text("keep-state", encoding="utf-8")
        result = self.run_host("snapshot", "base", "--out", occupied)
        self.assert_refused(result, "already contains snapshot.vmstate")
        self.assertEqual(kept.read_text(encoding="utf-8"), "keep-state")
        self.assertIsNone(foreign.poll())

        occupied_mem = self.tmp / "snap-occupied-mem"
        occupied_mem.mkdir(mode=0o700)
        os.chmod(occupied_mem, 0o700)
        kept_mem = occupied_mem / "snapshot.mem"
        kept_mem.write_text("keep-mem", encoding="utf-8")
        result = self.run_host("snapshot", "base", "--out", occupied_mem)
        self.assert_refused(result, "already contains snapshot.mem")
        self.assertEqual(kept_mem.read_text(encoding="utf-8"), "keep-mem")
        self.assertIsNone(foreign.poll())

        missing_out = self.tmp / "missing-sandbox-out"
        result = self.run_host("snapshot", "nope", "--out", missing_out)
        self.assert_refused(result, "does not exist")
        self.assertFalse(missing_out.exists())

        default_out = sandbox / "snapshot"
        result = self.run_host("snapshot", "base")
        self.assert_refused(result, "not running")
        self.assertIsNone(foreign.poll(), "refused snapshot must not signal foreign PID")
        self.assertFalse((default_out / "snapshot.vmstate").exists())
        self.assertFalse((default_out / "snapshot.mem").exists())

    def test_refuses_socket_path_too_long_before_sandbox_creation(self):
        long_home = self.tmp
        for _ in range(3):
            long_home = long_home / ("d" * 40)
            long_home.mkdir(mode=0o700)
            os.chmod(long_home, 0o700)
        result = self.run_host(
            "create", "vm1", env={"MICROVM_HOME": long_home}
        )
        self.assert_refused(result, "too long for a Unix socket")
        self.assertFalse((long_home / "sandboxes" / "vm1").exists())

    def make_fake_repo(self, tag, guest_complete=True, fallback_assets=True):
        repo = self.tmp / f"repo-{tag}"
        (repo / "blood" / "bin").mkdir(parents=True)
        exe = repo / "blood" / "bin" / "biodome-host"
        shutil.copy2(HOST_BINARY, exe)
        exe.chmod(0o755)

        fc_dir = repo / "packages" / "core" / "runtime" / "microvm" / "bin"
        fc_dir.mkdir(parents=True)
        write_executable(fc_dir / "firecracker", FAKE_SERVER_SCRIPT)

        if fallback_assets:
            fallback = repo / "packages" / "core" / "runtime" / "microvm" / "assets"
            fallback.mkdir(parents=True)
            (fallback / "rootfs-base.ext4").write_bytes(b"go-rootfs")
            (fallback / "vmlinux-6.1.102").write_bytes(b"go-kernel")

        guest = repo / "blood" / "guest" / "bin"
        guest.mkdir(parents=True)
        (guest / "rootfs-base.ext4").write_bytes(b"blood-rootfs")
        if guest_complete:
            (guest / "vmlinux-6.1.102").write_bytes(b"blood-kernel")
        return repo, exe

    def run_asset_probe(self, tag, exe, extra_env=None):
        home = self.tmp / f"home-{tag}"
        home.mkdir(mode=0o700)
        os.chmod(home, 0o700)
        pidfile = self.tmp / f"{tag}.pid"
        self.pidfiles.append(pidfile)
        bodylog = self.tmp / f"{tag}.body"
        reqlog = self.tmp / f"{tag}.req"
        repo = Path(exe).parents[2]
        fc_script = repo / "packages" / "core" / "runtime" / "microvm" / "bin" / "firecracker"
        fc_script.with_suffix(".json").write_text(
            json.dumps({
                "pidfile": str(pidfile),
                "log": str(reqlog),
                "bodylog": str(bodylog),
                "status": "500",
                "fail_path": "/machine-config",
            }),
            encoding="utf-8",
        )
        env = self.env.copy()
        env["MICROVM_HOME"] = str(home)
        env.pop("MICROVM_ASSETS", None)
        env.pop("MICROVM_FIRECRACKER", None)
        for key in list(env):
            if key.startswith("FAKE_FC_"):
                env.pop(key)
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            [str(exe), "create", "probe", "--mem", "128", "--vcpu", "1"],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assert_refused(result, "machine configuration failed")
        self.assertFalse((home / "sandboxes" / "probe").exists())
        self.assertTrue(bodylog.exists(), "fake Firecracker did not record request bodies")
        return bodylog.read_text(encoding="utf-8")

    def test_default_assets_require_blood_guest_guidance_and_override(self):
        repo, exe = self.make_fake_repo("guest-ready")
        content = self.run_asset_probe("guest-ready", exe)
        self.assertIn(str(repo / "blood/guest/bin/vmlinux-6.1.102"), content)
        self.assertIn(str(repo / "blood/guest/bin/rootfs-base.ext4"), content)

        # Missing Blood guest assets must not fall back to the legacy Go rootfs
        # under packages/core/runtime/microvm/assets.
        repo_missing, exe_missing = self.make_fake_repo(
            "guest-missing", guest_complete=False
        )
        home = self.tmp / "home-guest-missing"
        home.mkdir(mode=0o700)
        os.chmod(home, 0o700)
        bodylog = self.tmp / "must-not-spawn.body"
        fc_script = repo_missing / "packages/core/runtime/microvm/bin/firecracker"
        fc_script.with_suffix(".json").write_text(
            json.dumps(
                {
                    "bodylog": str(bodylog),
                    "log": str(self.tmp / "must-not-spawn.req"),
                    "status": "500",
                }
            ),
            encoding="utf-8",
        )
        env = self.env.copy()
        env["MICROVM_HOME"] = str(home)
        env.pop("MICROVM_ASSETS", None)
        env.pop("MICROVM_FIRECRACKER", None)
        result = subprocess.run(
            [str(exe_missing), "create", "probe", "--mem", "128", "--vcpu", "1"],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assert_refused(result, "npm run microvm:rootfs")
        self.assertIn(str(repo_missing / "blood/guest/bin"), result.stderr)
        self.assertIn("MICROVM_ASSETS", result.stderr)
        self.assertFalse((home / "sandboxes" / "probe").exists())
        self.assertFalse(bodylog.exists(), "missing Blood guest fell back to legacy Go assets")

        # Explicit MICROVM_ASSETS override still works even when default Blood
        # guest assets are absent.
        repo_ov, exe_ov = self.make_fake_repo("override", guest_complete=False)
        custom = self.tmp / "custom-assets"
        custom.mkdir()
        (custom / "vmlinux-6.1.102").write_bytes(b"custom-kernel")
        (custom / "rootfs-base.ext4").write_bytes(b"custom-rootfs")
        content_ov = self.run_asset_probe(
            "override", exe_ov, {"MICROVM_ASSETS": str(custom)}
        )
        self.assertNotIn("blood/guest/bin", content_ov)
        self.assertIn(str(custom / "vmlinux-6.1.102"), content_ov)
        self.assertIn(str(custom / "rootfs-base.ext4"), content_ov)

        # ls/rm still operate on state when Blood guest assets are absent
        # (including no legacy Go asset directory in the checkout).
        repo_noassets, exe_noassets = self.make_fake_repo(
            "no-assets", guest_complete=False, fallback_assets=False
        )
        state_home = self.tmp / "home-no-assets"
        state_home.mkdir(mode=0o700)
        os.chmod(state_home, 0o700)
        sandboxes = state_home / "sandboxes"
        sandboxes.mkdir(mode=0o700)
        os.chmod(sandboxes, 0o700)
        sandbox = sandboxes / "state"
        sandbox.mkdir(mode=0o700)
        os.chmod(sandbox, 0o700)
        (sandbox / "vm.json").write_text(
            json.dumps(
                {
                    "name": "state",
                    "pid": 0,
                    "vsock": str(sandbox / "vsock.sock"),
                    "api": str(sandbox / "api.sock"),
                    "mem_mib": 256,
                    "vcpus": 1,
                    "image": "img",
                    "rootfs": "",
                    "snapshot": "/tmp/snapshot",
                    "ready_ms": 9,
                    "created_at": "2026-01-01T00:00:00Z",
                    "ingress": [],
                }
            ),
            encoding="utf-8",
        )
        env_noassets = self.env.copy()
        env_noassets["MICROVM_HOME"] = str(state_home)
        env_noassets.pop("MICROVM_ASSETS", None)
        env_noassets.pop("MICROVM_FIRECRACKER", None)
        ls_result = subprocess.run(
            [str(exe_noassets), "ls", "--json"],
            cwd=self.tmp,
            env=env_noassets,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(ls_result.returncode, 0, ls_result.stderr)
        rows = json.loads(ls_result.stdout)
        self.assertEqual([row["name"] for row in rows], ["state"])
        self.assertEqual(rows[0]["status"], "stopped")
        rm_result = subprocess.run(
            [str(exe_noassets), "rm", "state"],
            cwd=self.tmp,
            env=env_noassets,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(rm_result.returncode, 0, rm_result.stderr)
        self.assertFalse(sandbox.exists())
        ls_result = subprocess.run(
            [str(exe_noassets), "ls", "--json"],
            cwd=self.tmp,
            env=env_noassets,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(ls_result.returncode, 0, ls_result.stderr)
        self.assertEqual(json.loads(ls_result.stdout), [])

    def test_detached_firecracker_environment_is_cleared(self):
        plain = self.tmp / "env-snap-parent"
        plain.mkdir(mode=0o700)
        os.chmod(plain, 0o700)
        snap = plain / "snapshot"
        snap.mkdir(mode=0o700)
        os.chmod(snap, 0o700)
        (snap / "snapshot.vmstate").write_bytes(b"state")
        (snap / "snapshot.mem").write_bytes(b"memory")
        envlog = self.tmp / "fake-env.json"
        pidfile = self.tmp / "env.pid"
        self.pidfiles.append(pidfile)
        sentinel = "offline-QA-sentinel-9f3a7c1e"
        result = self.run_host(
            "fork", "envcheck", "--snapshot", snap,
            env={
                "QA_TEST_TOKEN": sentinel,
                "HOME": str(self.tmp),
                "PATH": "/ambient/path/should/not/leak",
                "FAKE_FC_PIDFILE": pidfile,
                "FAKE_FC_ENVLOG": envlog,
                "FAKE_FC_STATUS": "500",
            },
        )
        self.assert_refused(result, "snapshot restore failed")
        self.assertTrue(envlog.exists(), "fake Firecracker did not record its environment")
        observed_text = envlog.read_text(encoding="utf-8")
        observed = json.loads(observed_text)
        self.assertEqual(observed["raw_keys"], ["PATH"])
        self.assertFalse(observed["raw_has_qa_test_token"])
        self.assertEqual(
            observed["raw_path"],
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        )
        self.assertFalse(observed["has_qa_test_token"])
        self.assertNotIn("HOME", observed["keys"])
        self.assertNotIn(sentinel, observed_text)
        self.assertFalse((self.home / "sandboxes" / "envcheck").exists())

    def make_image_snapshot(self, name, mode=0o755, with_image_json=True):
        images = self.home / "images"
        if not images.exists():
            images.mkdir(mode=0o700)
            os.chmod(images, 0o700)
        image_dir = images / name
        image_dir.mkdir(mode=0o755)
        os.chmod(image_dir, 0o755)
        snap = image_dir / "snapshot"
        snap.mkdir(mode=mode)
        os.chmod(snap, mode)
        (snap / "snapshot.vmstate").write_bytes(b"state")
        os.chmod(snap / "snapshot.vmstate", 0o644)
        (snap / "snapshot.mem").write_bytes(b"memory")
        os.chmod(snap / "snapshot.mem", 0o644)
        if with_image_json:
            meta = {
                "name": name,
                "digest": "sha256:" + "a" * 64,
                "docker_ref": "fixture:latest",
                "mem_mib": 256,
                "vcpus": 1,
                "rootfs": str(image_dir / "rootfs.ext4"),
                "snapshot": str(snap),
            }
            (image_dir / "image.json").write_text(json.dumps(meta), encoding="utf-8")
            os.chmod(image_dir / "image.json", 0o644)
        return image_dir, snap

    def write_vm_meta(self, name, meta):
        sandbox, _ = self.make_sandbox(name)
        (sandbox / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
        return sandbox

    def test_image_snapshot_compat_metadata_locks_and_ls_ingress(self):
        image_name = "fixture-image"
        image_dir, snap = self.make_image_snapshot(image_name, mode=0o755)
        bodylog = self.tmp / "image-fork.body"
        pidfile = self.tmp / "image-fork.pid"
        self.pidfiles.append(pidfile)
        env = self.prepare_env({
            "FAKE_FC_PIDFILE": pidfile,
            "FAKE_FC_BODYLOG": bodylog,
            "FAKE_FC_STATUS": "500",
            "FAKE_FC_DELAY_MS": "500",
        })
        proc = subprocess.Popen(
            [str(self.host), "fork", "imgclone", "--snapshot", str(snap)],
            cwd=self.tmp,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        meta_path = self.home / "sandboxes" / "imgclone" / "vm.json"
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not meta_path.exists():
            if proc.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(meta_path.exists(), "host did not publish initial image sandbox metadata")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["image"], image_name)
        self.assertEqual(meta["mem_mib"], 256)
        self.assertEqual(meta["vcpus"], 1)
        self.assertEqual(meta["snapshot"], str(snap.resolve()))
        self.assertEqual(meta["rootfs"], "")
        stdout, stderr = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, stdout)
        self.assertIn("snapshot restore failed", stderr)
        self.assertFalse((self.home / "sandboxes" / "imgclone").exists())

        # All compatibility locks must fail closed while held exclusively.
        lock_cases = []
        lock_cases.append((image_dir, "image directory lock"))
        go_lock_dir = self.home / "images" / ".locks"
        go_lock_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(go_lock_dir, 0o700)
        go_lock = go_lock_dir / (hashlib.sha256(image_name.encode()).hexdigest() + ".lock")
        go_lock.write_text("", encoding="utf-8")
        lock_cases.append((go_lock, "go image lock"))
        prep_lock = self.home / "images" / (
            ".biodome-images-lock-"
            + hashlib.sha256(str(image_dir).encode()).hexdigest()[:16]
        )
        prep_lock.write_text("", encoding="utf-8")
        lock_cases.append((prep_lock, "image prepare lock"))
        for lock_path, label in lock_cases:
            with self.subTest(lock=label):
                fd = os.open(lock_path, os.O_RDONLY | (os.O_DIRECTORY if lock_path.is_dir() else 0))
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    busy_pidfile = self.tmp / f"busy-{label.replace(' ', '-')}.pid"
                    self.pidfiles.append(busy_pidfile)
                    result = self.run_host(
                        "fork", "imgbusy", "--snapshot", snap,
                        env={"FAKE_FC_PIDFILE": busy_pidfile, "FAKE_FC_STATUS": "500"},
                    )
                    self.assert_refused(result, "busy")
                    self.assertFalse((self.home / "sandboxes" / "imgbusy").exists())
                    self.assertFalse(busy_pidfile.exists())
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

        # ls carries metadata and resolved ingress from vm.json / netd.json.
        self.write_vm_meta("adapter", {
            "name": "adapter",
            "pid": 0,
            "vsock": "/tmp/v",
            "api": "/tmp/a",
            "mem_mib": 256,
            "vcpus": 1,
            "image": "fixture-image",
            "ready_ms": 12,
            "created_at": "2026-01-01T00:00:00Z",
        })
        self.write_vm_meta("metaing", {
            "name": "metaing",
            "pid": 0,
            "vsock": "/tmp/v",
            "api": "/tmp/a",
            "mem_mib": 256,
            "vcpus": 1,
            "image": "fixture-image",
            "rootfs": "",
            "snapshot": "/tmp/snapshot",
            "ready_ms": 13,
            "created_at": "2026-01-01T00:00:01Z",
            "ingress": [{"guest_port": 8080, "host_port": 18080, "bind": "127.0.0.1"}],
        })
        netding = self.write_vm_meta("netding", {
            "name": "netding",
            "pid": 0,
            "vsock": "/tmp/v",
            "api": "/tmp/a",
            "mem_mib": 256,
            "vcpus": 1,
            "image": "fixture-image",
            "rootfs": "",
            "snapshot": "/tmp/snapshot",
            "ready_ms": 14,
            "created_at": "2026-01-01T00:00:02Z",
            "ingress": [],
        })
        (netding / "netd.json").write_text(
            json.dumps({"pid": 123, "ingress": [
                {"guest_port": 9090, "host_port": 19090, "bind": "127.0.0.1"}
            ]}),
            encoding="utf-8",
        )
        result = self.run_host("ls", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {row["name"]: row for row in json.loads(result.stdout)}
        self.assertEqual(
            set(rows),
            {"adapter", "metaing", "netding"},
        )
        for row in rows.values():
            self.assertEqual(
                set(row),
                {"name", "status", "pid", "mem_mib", "vcpus", "ready_ms", "image", "created_at", "ingress"},
            )
            self.assertEqual(row["status"], "stopped")
        self.assertEqual(rows["metaing"]["ingress"][0]["guest_port"], 8080)
        self.assertEqual(rows["metaing"]["ingress"][0]["host_port"], 18080)
        self.assertEqual(rows["netding"]["ingress"][0]["guest_port"], 9090)
        self.assertEqual(rows["netding"]["ingress"][0]["host_port"], 19090)
        self.assertEqual(rows["adapter"]["ingress"], [])

    def test_rm_invokes_sibling_network_stop_and_preserves_failure(self):
        bin_dir = self.tmp / "netbin"
        bin_dir.mkdir(mode=0o700)
        host = bin_dir / "biodome-host"
        shutil.copy2(self.host, host)
        host.chmod(0o755)
        network = bin_dir / "biodome-network"
        network.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "home = Path(os.environ['NET_TEST_HOME'])\n"
            "name = args[1] if len(args) > 1 else ''\n"
            "sandbox = home / 'sandboxes' / name\n"
            "entry = {\n"
            "    'argv': args,\n"
            "    'dir_exists': sandbox.exists(),\n"
            "    'meta_exists': (sandbox / 'vm.json').exists(),\n"
            "}\n"
            "with open(os.environ['NET_TEST_LOG'], 'a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(entry) + '\\n')\n"
            "if os.environ.get('NET_TEST_FAIL') == '1':\n"
            "    sys.stderr.write('network stop fixture failure\\n')\n"
            "    sys.exit(7)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        network.chmod(0o755)
        log = self.tmp / "network.log"
        env = self.env.copy()
        env["NET_TEST_HOME"] = str(self.home)
        env["NET_TEST_LOG"] = str(log)
        env.pop("NET_TEST_FAIL", None)

        def read_entries():
            if not log.exists():
                return []
            return [
                json.loads(line)
                for line in log.read_text(encoding="utf-8").splitlines()
                if line
            ]

        # Offline VM with only host artifacts and empty ingress: skip the
        # expensive network helper entirely.
        offline, _ = self.make_sandbox("offline", pid=0)
        (offline / "api.sock").write_text("", encoding="utf-8")
        (offline / "vsock.sock").write_text("", encoding="utf-8")
        (offline / "serial.log").write_text("", encoding="utf-8")
        (offline / "firecracker.log").write_text("", encoding="utf-8")
        (offline / "snapshot").mkdir(mode=0o700)
        os.chmod(offline / "snapshot", 0o700)
        log.unlink(missing_ok=True)
        result = subprocess.run(
            [str(host), "rm", "offline"], cwd=self.tmp, env=env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(offline.exists())
        self.assertEqual(read_entries(), [], "offline rm invoked network stop")

        # Every network marker/state shape must preserve the stop call.
        marker_cases = [
            ("network.json", "file"),
            ("netd.json", "file"),
            ("netd-process.json", "file"),
            ("netd-extra.json", "file"),
            ("forward-8080.ready.json", "file"),
            ("forward-8080.log", "file"),
            ("vsock.sock_5001", "file"),
            ("vsock.sock_5002", "file"),
            ("egress.jsonl", "file"),
            ("unknown-marker", "file"),
            ("network-policy", "policy"),
            ("network-empty-policy", "empty-policy"),
            ("ingress-meta", "ingress"),
        ]
        for index, (marker, kind) in enumerate(marker_cases):
            with self.subTest(marker=marker):
                name = f"netcase{index}"
                sandbox, meta = self.make_sandbox(name, pid=0)
                if kind == "file":
                    (sandbox / marker).write_text("network\n", encoding="utf-8")
                elif kind == "policy":
                    meta["network"] = {"egress": ["*"], "ingress": []}
                    (sandbox / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
                elif kind == "empty-policy":
                    meta["network"] = {"egress": [], "ingress": []}
                    (sandbox / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
                else:
                    meta["ingress"] = [
                        {"guest_port": 8080, "host_port": 18080, "bind": "127.0.0.1"}
                    ]
                    (sandbox / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
                log.unlink(missing_ok=True)
                result = subprocess.run(
                    [str(host), "rm", name], cwd=self.tmp, env=env,
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(sandbox.exists())
                entries = read_entries()
                self.assertEqual(len(entries), 1, entries)
                self.assertEqual(entries[0]["argv"], ["stop", name])
                self.assertTrue(entries[0]["dir_exists"])
                self.assertTrue(entries[0]["meta_exists"])

        # Idempotent rm of a missing sandbox still asks the network helper
        # because absence of state is not proof that no daemon survived.
        log.unlink(missing_ok=True)
        result = subprocess.run(
            [str(host), "rm", "ghost"], cwd=self.tmp, env=env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = read_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["argv"], ["stop", "ghost"])

        # A network stop failure keeps sandbox state for retry.
        failing, _ = self.make_sandbox("keepme", pid=0)
        (failing / "network.json").write_text("network\n", encoding="utf-8")
        marker = failing / "marker"
        marker.write_text("keep", encoding="utf-8")
        fail_env = env.copy()
        fail_env["NET_TEST_FAIL"] = "1"
        log.unlink(missing_ok=True)
        result = subprocess.run(
            [str(host), "rm", "keepme"], cwd=self.tmp, env=fail_env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("biodome-network stop", result.stderr)
        self.assertIn("network stop fixture failure", result.stderr)
        self.assertTrue(failing.is_dir())
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
        self.assertTrue((failing / "vm.json").exists())
        self.assertTrue((failing / "network.json").exists())
        result = subprocess.run(
            [str(host), "rm", "keepme"], cwd=self.tmp, env=env,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(failing.exists())

    def test_canonical_cli_dispatches_host_commands(self):
        if not CANONICAL_CLI.is_file():
            self.skipTest(f"canonical CLI not built: {CANONICAL_CLI}")
        empty_home = self.tmp / "canonical-empty-home"
        env = self.env.copy()
        env["MICROVM_HOME"] = str(empty_home)
        result = subprocess.run(
            [str(CANONICAL_CLI), "vm", "ls", "--json"],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertFalse(empty_home.exists())

        result = subprocess.run(
            [str(CANONICAL_CLI), "vm", "create", "bad/name"],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid sandbox name", result.stderr)


if __name__ == "__main__":
    unittest.main()
