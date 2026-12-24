#!/usr/bin/env python3
"""Offline tests for the native Blood `biodome-network` helper.

Uses only loopback TCP and a fake Unix-domain vsock proxy in a private
temporary directory. Real sibling `biodome-forward` and `biodome-egress`
binaries are copied into a disposable runtime tree; no Firecracker, KVM,
Docker, or external networking is involved.

Run with:
    python3 blood/network/tests/offline.py blood/bin/biodome-network
"""
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BLOOD_DIR = Path(__file__).resolve().parents[2]
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    NETWORK_BIN = Path(sys.argv[1]).resolve()
    del sys.argv[1]
else:
    NETWORK_BIN = (BLOOD_DIR / "bin" / "biodome-network").resolve()

TMP_BASE = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else None


def sibling_bin(env_name, filename):
    override = os.environ.get(env_name)
    if override:
        return Path(override).resolve()
    candidate = NETWORK_BIN.parent / filename
    return candidate if candidate.is_file() else None


FORWARD_BIN = sibling_bin("BLOOD_FORWARD_BIN", "biodome-forward")
EGRESS_BIN = sibling_bin("BLOOD_EGRESS_BIN", "biodome-egress")


def free_port(bind_addr="127.0.0.1"):
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind_addr, 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        if port >= 1024:
            return port


def bindable(bind_addr, port, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_addr, port))
            return True
        except OSError:
            time.sleep(0.02)
        finally:
            sock.close()
    return False


def read_line(sock, buf, max_bytes=65536):
    while b"\n" not in buf:
        if len(buf) > max_bytes:
            return None, buf
        chunk = sock.recv(4096)
        if not chunk:
            return None, buf
        buf += chunk
    line, _, rest = buf.partition(b"\n")
    return line, rest


def proc_cmdline(pid):
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def proc_environ(pid):
    try:
        return Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return b""


def processes_for_socket(vsock):
    target = str(vsock).encode() + b"\0"
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        raw = proc_cmdline(pid)
        if not raw:
            continue
        args = raw.split(b"\0")
        if any((a.endswith(b"/biodome-forward") or a.endswith(b"/biodome-egress") or
                a in (b"biodome-forward", b"biodome-egress")) for a in args) and \
                any(a == str(vsock).encode() for a in args):
            try:
                state = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].strip().split()[0]
            except OSError:
                continue
            if state not in ("Z", "X", "x"):
                found.append(pid)
    return sorted(found)


class FakeVsock:
    def __init__(self, path):
        self.path = Path(path)
        self.configure_requests = []
        self.events = []
        self.errors = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener = None
        self._thread = None

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self.path))
        self._listener.listen(64)
        self._listener.settimeout(0.05)
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()
        return self

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        conn.settimeout(5.0)
        try:
            line, rest = read_line(conn, b"")
            if line is None:
                return
            fields = line.decode("utf-8", "replace").split()
            if len(fields) != 2 or fields[0] != "CONNECT":
                self.errors.append(f"bad handshake: {line!r}")
                return
            port = int(fields[1])
            with self._lock:
                self.events.append((line.decode(), port))
            conn.sendall(f"OK {port}\n".encode())
            if port == 5000:
                req_line, rest = read_line(conn, rest)
                if req_line is None:
                    return
                request = json.loads(req_line.decode("utf-8"))
                with self._lock:
                    self.configure_requests.append(request)
                response = {"id": request.get("id", 0), "exit": 0, "dur_ms": 0}
                conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())
                return
            if rest:
                conn.sendall(rest)
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                conn.sendall(data)
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        except Exception as exc:  # keep failures visible in tests
            self.errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass


class LoopbackEchoServer:
    """A tiny loopback TCP echo server for egress proxy tests."""

    def __init__(self):
        self.received = []
        self.port = 0
        self._server = None
        self._thread = None

    def start(self):
        received = self.received

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                while True:
                    data = self.request.recv(65536)
                    if not data:
                        break
                    received.append(data)
                    self.request.sendall(b"ECHO:" + data)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(NETWORK_BIN.is_file(), f"missing network binary: {NETWORK_BIN}")
        self.assertTrue(FORWARD_BIN and FORWARD_BIN.is_file(),
                        f"missing sibling biodome-forward next to {NETWORK_BIN}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="biodome-network-test-", dir=TMP_BASE
        )))
        self.runtime = self.tmp / "rt"
        self.runtime.mkdir(mode=0o700)
        shutil.copy2(NETWORK_BIN, self.runtime / "biodome-network")
        shutil.copy2(FORWARD_BIN, self.runtime / "biodome-forward")
        if EGRESS_BIN and EGRESS_BIN.is_file():
            shutil.copy2(EGRESS_BIN, self.runtime / "biodome-egress")
        for path in self.runtime.iterdir():
            path.chmod(0o755)
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        self.sandbox_dir = self.home / "sandboxes" / "app"
        self.sandbox_dir.mkdir(parents=True, mode=0o700)
        self.vsock = self.sandbox_dir / "vsock.sock"
        self.fake = FakeVsock(self.vsock).start()
        (self.sandbox_dir / "vm.json").write_text(json.dumps({
            "name": "app",
            "pid": os.getpid(),
            "vsock": str(self.vsock),
        }), encoding="utf-8")
        self.env = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": str(self.tmp),
            "MICROVM_HOME": str(self.home),
            "NETWORK_TEST_SECRET": "do-not-leak-into-daemons",
        }
        self.policies = []

    def tearDown(self):
        # Best-effort cleanup of any detached daemons started by a failed test.
        try:
            if self.sandbox_dir.exists():
                subprocess.run(
                    [str(self.runtime / "biodome-network"), "stop", "app"],
                    env=self.env, capture_output=True, text=True, timeout=10,
                )
        except Exception:
            pass
        for pid in processes_for_socket(self.vsock):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            self.fake.stop()
        except Exception:
            pass

    def policy_file(self, policy):
        index = len(self.policies)
        path = self.tmp / f"policy-{index}.json"
        if isinstance(policy, str):
            path.write_text(policy, encoding="utf-8")
        else:
            path.write_text(json.dumps(policy), encoding="utf-8")
        self.policies.append(path)
        return path

    def net(self, *args, env=None, timeout=20):
        return subprocess.run(
            [str(self.runtime / "biodome-network"), *map(str, args)],
            env=env or self.env,
            cwd=str(self.tmp),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def ok(self, *args, env=None, timeout=20):
        result = self.net(*args, env=env, timeout=timeout)
        self.assertEqual(result.returncode, 0, f"{args}: {result.stdout}\n{result.stderr}")
        return result

    def test_validate_accepts_and_rejects_invalid_policies(self):
        valid = [
            {},
            {"egress": [], "ingress": []},
            {"egress": ["*", "example.com", "example.com:443", "*.example.com:443",
                        "127.0.0.1:8080", "10.0.0.0/8"],
             "ingress": [{"port": 3000},
                         {"port": 3001, "hostPort": 4001, "bind": "127.0.0.1"},
                         {"port": 3002, "host_port": 4002, "bind": "0.0.0.0", "wait": True}]},
        ]
        for policy in valid:
            with self.subTest(valid=policy):
                path = self.policy_file(policy)
                result = self.ok("validate", path)
                self.assertEqual(result.stdout, "")
        invalid = [
            "{",
            "[]",
            {"unknown": True},
            {"egress": "example.com"},
            {"egress": [123]},
            {"egress": [" "]},
            {"egress": ["bad host"]},
            {"egress": ["example.com:0"]},
            {"egress": ["example.com:99999"]},
            {"egress": ["10.0.0.0/99"]},
            {"ingress": {}},
            {"ingress": [{}]},
            {"ingress": [{"port": 0}]},
            {"ingress": [{"port": 65536}]},
            {"ingress": [{"port": "3000"}]},
            {"ingress": [{"port": 5000}]},
            {"ingress": [{"port": 5001}]},
            {"ingress": [{"port": 5002}]},
            {"ingress": [{"port": 3000, "hostPort": 0}]},
            {"ingress": [{"port": 3000, "hostPort": 80}]},
            {"ingress": [{"port": 3000, "hostPort": 65536}]},
            {"ingress": [{"port": 3000, "hostPort": 4000, "host_port": 4001}]},
            {"ingress": [{"port": 3000, "bind": ""}]},
            {"ingress": [{"port": 3000, "bind": "0.0.0.0 bad"}]},
            {"ingress": [{"port": 3000, "bind": "::1"}]},
            {"ingress": [{"port": 3000, "wait": "yes"}]},
            {"ingress": [{"port": 3000, "extra": 1}]},
            {"ingress": [{"port": 3000}, {"port": 3000}]},
            {"ingress": [{"port": 3000, "hostPort": 4000},
                         {"port": 3001, "hostPort": 4000}]},
        ]
        for policy in invalid:
            with self.subTest(invalid=policy):
                path = self.policy_file(policy)
                result = self.net("validate", path)
                self.assertNotEqual(result.returncode, 0, f"accepted {policy!r}")
                self.assertIn("error:", result.stderr)
        # Duplicate JSON keys are rejected, not silently collapsed.
        duplicate = self.policy_file('{"egress":[],"egress":[]}')
        self.assertNotEqual(self.net("validate", duplicate).returncode, 0)
        self.assertEqual(self.fake.configure_requests, [])

    def test_ports_empty_without_network_state_on_existing_vm(self):
        self.assertFalse((self.sandbox_dir / "network.json").exists())
        self.assertFalse((self.sandbox_dir / "netd.json").exists())
        result = self.ok("ports", "app", "--json")
        self.assertEqual(result.stdout, "[]\n")
        self.assertEqual(json.loads(self.ok("egress", "app").stdout), [])
        self.assertFalse((self.sandbox_dir / "network.json").exists())
        self.assertFalse((self.sandbox_dir / "netd.json").exists())

    def test_start_ports_egress_order_environment_and_stop(self):
        if not (self.runtime / "biodome-egress").is_file():
            self.skipTest("sibling biodome-egress binary not available")
        pinned = free_port()
        echo = LoopbackEchoServer().start()
        self.addCleanup(echo.stop)
        policy = self.policy_file({
            "ingress": [{"port": 18001}, {"port": 18002, "hostPort": pinned}],
            "egress": [f"127.0.0.1:{echo.port}"],
        })
        started = self.ok("start", "app", policy)
        ingress = json.loads(started.stdout)
        self.assertEqual(len(ingress), 2)
        self.assertEqual(ingress[0]["guest_port"], 18001)
        self.assertGreaterEqual(ingress[0]["host_port"], 1024)
        self.assertEqual(ingress[0]["bind"], "127.0.0.1")
        self.assertNotEqual(ingress[0]["host_port"], 18001)
        self.assertEqual(ingress[1], {
            "guest_port": 18002, "host_port": pinned, "bind": "127.0.0.1",
        })
        self.assertEqual(json.loads(self.ok("ports", "app", "--json").stdout), ingress)
        self.assertEqual(json.loads(self.ok("egress", "app").stdout),
                         [f"127.0.0.1:{echo.port}"])
        # Go-compatible netd.json also carries the resolved ingress array.
        netd = json.loads((self.sandbox_dir / "netd.json").read_text(encoding="utf-8"))
        self.assertEqual(netd["ingress"], ingress)
        self.assertTrue((self.sandbox_dir / "egress.jsonl").exists())
        self.assertTrue((self.sandbox_dir / "vsock.sock_5001").exists())
        self.assertTrue((self.sandbox_dir / "vsock.sock_5002").exists())

        # Ingress was configured before egress, and the final guest state keeps
        # both ingress mappings and egress enabled.
        configs = self.fake.configure_requests
        egress_true = [i for i, r in enumerate(configs) if r.get("egress") is True]
        self.assertTrue(egress_true, configs)
        self.assertEqual(len(egress_true), 1)
        egress_index = egress_true[0]
        for port in (18001, 18002):
            hits = [i for i, r in enumerate(configs)
                    if r.get("egress") is False and r.get("ingress_ports") == [port]]
            self.assertTrue(hits, (port, configs))
            self.assertLess(hits[0], egress_index)

        # The CLI has exited; detached forwarders must still serve traffic.
        for mapping in ingress:
            with socket.create_connection(("127.0.0.1", mapping["host_port"]), timeout=3) as client:
                payload = f"hello-{mapping['guest_port']}".encode()
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
                received = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    received += chunk
                self.assertEqual(received, payload)

        state = json.loads((self.sandbox_dir / "network.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(d["kind"] for d in state["daemons"]),
                         ["egress", "forward", "forward"])
        daemon_pids = processes_for_socket(self.vsock)
        self.assertEqual(len(daemon_pids), 3, daemon_pids)
        for pid in daemon_pids:
            environ = proc_environ(pid)
            self.assertNotIn(b"NETWORK_TEST_SECRET", environ)
            self.assertNotIn(b"do-not-leak-into-daemons", environ)

        # Real egress proxy allows the explicitly listed loopback endpoint and
        # denies an unlisted loopback endpoint, recording both decisions.
        blocked = LoopbackEchoServer().start()
        self.addCleanup(blocked.stop)
        proxy_path = self.sandbox_dir / "vsock.sock_5001"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as proxy:
            proxy.settimeout(5)
            proxy.connect(str(proxy_path))
            proxy.sendall(f"CONNECT 127.0.0.1:{echo.port}\n".encode())
            self.assertEqual(proxy.recv(64), b"OK\n")
            proxy.sendall(b"allowed-payload")
            self.assertEqual(proxy.recv(1024), b"ECHO:allowed-payload")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as proxy:
            proxy.settimeout(5)
            proxy.connect(str(proxy_path))
            proxy.sendall(f"CONNECT 127.0.0.1:{blocked.port}\n".encode())
            reply = proxy.recv(4096)
            self.assertTrue(reply.startswith(b"DENY "), reply)
        self.assertEqual(blocked.received, [])
        log_lines = [json.loads(line) for line in
                     (self.sandbox_dir / "egress.jsonl").read_text(encoding="utf-8").splitlines()
                     if line.strip()]
        allowed_events = [e for e in log_lines if e.get("allowed") is True and e.get("port") == echo.port]
        denied_events = [e for e in log_lines if e.get("allowed") is False and e.get("port") == blocked.port]
        self.assertTrue(allowed_events, log_lines)
        self.assertTrue(denied_events, log_lines)

        self.ok("stop", "app")
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue((self.sandbox_dir / "egress.jsonl").exists())
        self.assertTrue(bindable("127.0.0.1", pinned))
        for name in ("network.json", "netd.json", "netd-process.json",
                     "vsock.sock_5001", "vsock.sock_5002"):
            self.assertFalse((self.sandbox_dir / name).exists(), name)
        self.assertEqual(json.loads(self.ok("ports", "app", "--json").stdout), [])
        self.assertEqual(json.loads(self.ok("egress", "app").stdout), [])
        self.ok("stop", "app")  # idempotent

    def test_empty_policy_and_explicit_bind(self):
        empty = self.policy_file({})
        result = self.ok("start", "app", empty)
        self.assertEqual(json.loads(result.stdout), [])
        self.assertEqual(json.loads(self.ok("ports", "app", "--json").stdout), [])
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.ok("stop", "app")

        pinned = free_port()
        bind_policy = self.policy_file({
            "ingress": [{"port": 18003, "hostPort": pinned, "bind": "0.0.0.0"}],
        })
        ingress = json.loads(self.ok("start", "app", bind_policy).stdout)
        self.assertEqual(ingress, [{
            "guest_port": 18003, "host_port": pinned, "bind": "0.0.0.0",
        }])
        with socket.create_connection(("127.0.0.1", pinned), timeout=3) as client:
            client.sendall(b"bind-ok")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(32), b"bind-ok")
        self.ok("stop", "app")
        self.assertTrue(bindable("0.0.0.0", pinned))

    def test_wait_flag_and_invalid_invocations(self):
        wait_policy = self.policy_file({"ingress": [{"port": 18004, "wait": True}]})
        ingress = json.loads(self.ok("start", "app", wait_policy).stdout)
        self.assertEqual(ingress[0]["guest_port"], 18004)
        self.ok("stop", "app")

        for args in (
            (),
            ("start",),
            ("start", "app"),
            ("start", "../bad", wait_policy),
            ("start", "app", self.tmp / "missing.json"),
            ("validate",),
            ("ports",),
            ("ports", "app", "--bogus"),
            ("egress",),
            ("stop",),
            ("stop", "../bad"),
            ("unknown",),
        ):
            with self.subTest(args=args):
                result = self.net(*args)
                self.assertNotEqual(result.returncode, 0, args)
                self.assertIn("error:", result.stderr)

        missing = self.net("start", "missing", wait_policy)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("error:", missing.stderr)

    def test_partial_failure_cleanup_for_forward_and_egress(self):
        # Runtime copy with recording fake helpers to verify ordering and
        # cleanup without relying on environment inheritance.
        log_path = self.tmp / "calls.log"
        fake_runtime = self.tmp / "fake-rt"
        fake_runtime.mkdir(mode=0o700)
        shutil.copy2(NETWORK_BIN, fake_runtime / "biodome-network")
        (fake_runtime / "biodome-network").chmod(0o755)
        (fake_runtime / "biodome-forward").write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, socket, sys, time\n"
            f"log = {str(log_path)!r}\n"
            "def note(x):\n"
            "    with open(log, 'a', encoding='utf-8') as f: f.write(x + '\\n')\n"
            "note('forward:' + '|'.join(sys.argv[1:]))\n"
            "note('forward-env:' + ','.join(sorted(os.environ)))\n"
            "ready = os.environ.get('BIODOME_FORWARD_READY_FILE')\n"
            "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "sock.bind(('127.0.0.1', int(sys.argv[3])))\n"
            "sock.listen(8)\n"
            "port = sock.getsockname()[1]\n"
            "if ready:\n"
            "    with open(ready + '.tmp', 'w', encoding='utf-8') as f:\n"
            "        json.dump({'guest_port': int(sys.argv[2]), 'host_port': port, 'bind': '127.0.0.1'}, f)\n"
            "    os.replace(ready + '.tmp', ready)\n"
            "print(f'biodome-forward ready 127.0.0.1:{port} guest:{sys.argv[2]}', file=sys.stderr, flush=True)\n"
            "while True:\n"
            "    try:\n"
            "        c, _ = sock.accept(); c.close()\n"
            "    except OSError:\n"
            "        break\n",
            encoding="utf-8",
        )
        (fake_runtime / "biodome-forward").chmod(0o755)
        egress_fail = self.tmp / "egress-fail"
        egress_ok = self.tmp / "egress-ok"
        for name, control in (("biodome-egress-fail", egress_fail), ("biodome-egress-ok", egress_ok)):
            script = (
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                f"log = {str(log_path)!r}\n"
                "def note(x):\n"
                "    with open(log, 'a', encoding='utf-8') as f: f.write(x + '\\n')\n"
                "note('egress:' + '|'.join(sys.argv[1:]))\n"
                "note('egress-env:' + ','.join(sorted(os.environ)))\n"
            )
            if control == egress_fail:
                script += (
                    "if sys.argv[1] == 'start':\n"
                    "    sys.stderr.write('simulated egress start failure\\n')\n"
                    "    sys.exit(9)\n"
                    "sys.exit(0)\n"
                )
            else:
                script += "sys.exit(0)\n"
            path = (fake_runtime / name)
            path.write_text(script, encoding="utf-8")
            path.chmod(0o755)

        # Egress validate failure happens before any ingress forwarder starts.
        shutil.copy2(fake_runtime / name, fake_runtime / "biodome-egress")
        (fake_runtime / "biodome-egress").chmod(0o755)
        pinned_before = free_port()
        fail_validate = self.policy_file({
            "ingress": [{"port": 18005, "hostPort": pinned_before}],
            "egress": ["*"],
        })
        # Make validate fail by swapping in a script that exits 7 for validate.
        (fake_runtime / "biodome-egress").write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"open({str(log_path)!r}, 'a').write('egress-validate-fail:' + '|'.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        (fake_runtime / "biodome-egress").chmod(0o755)
        result = subprocess.run(
            [str(fake_runtime / "biodome-network"), "start", "app", str(fail_validate)],
            env=self.env, cwd=str(self.tmp), capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("egress policy validation failed", result.stderr)
        self.assertFalse((self.sandbox_dir / "network.json").exists())
        self.assertFalse(log_path.exists() and "forward:" in log_path.read_text(encoding="utf-8"))
        self.assertTrue(bindable("127.0.0.1", pinned_before))

        # Egress start failure happens after ingress; the forwarder and port
        # must be cleaned up.
        shutil.copy2(fake_runtime / "biodome-egress-ok", fake_runtime / "biodome-egress")
        # Replace validate behavior with success and start with failure.
        (fake_runtime / "biodome-egress").write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"log = {str(log_path)!r}\n"
            "def note(x):\n"
            "    with open(log, 'a', encoding='utf-8') as f: f.write(x + '\\n')\n"
            "note('egress:' + '|'.join(sys.argv[1:]))\n"
            "if sys.argv[1] == 'start':\n"
            "    sys.stderr.write('simulated egress start failure\\n')\n"
            "    sys.exit(9)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        (fake_runtime / "biodome-egress").chmod(0o755)
        log_path.unlink(missing_ok=True)
        pinned = free_port()
        fail_start = self.policy_file({
            "ingress": [{"port": 18006, "hostPort": pinned}],
            "egress": ["*"],
        })
        result = subprocess.run(
            [str(fake_runtime / "biodome-network"), "start", "app", str(fail_start)],
            env=self.env, cwd=str(self.tmp), capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("egress", result.stderr)
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", pinned))
        for name in ("network.json", "netd.json", "netd-process.json"):
            self.assertFalse((self.sandbox_dir / name).exists(), name)
        calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
        self.assertEqual(calls[0].split(":")[0], "egress")  # validate first
        self.assertTrue(any(c.startswith("forward:") for c in calls), calls)
        forward_call = next(c for c in calls if c.startswith("forward:"))
        self.assertIn("--managed", forward_call.split(":", 1)[1])
        forward_env = next(c for c in calls if c.startswith("forward-env:"))
        self.assertIn("BIODOME_FORWARD_READY_FILE", forward_env)
        self.assertNotIn("BIODOME_FORWARD_MANAGED", forward_env)
        for c in calls:
            self.assertNotIn("NETWORK_TEST_SECRET", c)
            self.assertNotIn("NETWORK_TEST_SECRET=", c)

        # Ordering on success: validate -> forward -> egress start. The fake
        # egress start spawns no daemon, which is fine for this orchestration check.
        (fake_runtime / "biodome-egress").write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"log = {str(log_path)!r}\n"
            "with open(log, 'a', encoding='utf-8') as f: f.write('egress:' + '|'.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        (fake_runtime / "biodome-egress").chmod(0o755)
        log_path.unlink(missing_ok=True)
        ok_policy = self.policy_file({
            "ingress": [{"port": 18007}],
            "egress": ["*"],
        })
        result = subprocess.run(
            [str(fake_runtime / "biodome-network"), "start", "app", str(ok_policy)],
            env=self.env, cwd=str(self.tmp), capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = log_path.read_text(encoding="utf-8").splitlines()
        kinds = [c.split(":")[0] for c in calls if not c.endswith("-env:")]
        self.assertEqual(kinds[0], "egress")
        self.assertIn("forward", kinds)
        self.assertGreater(kinds.index("forward"), 0)
        self.assertGreater(kinds.index("egress", 1), kinds.index("forward"))
        for c in calls:
            self.assertNotIn("NETWORK_TEST_SECRET", c)
        subprocess.run(
            [str(fake_runtime / "biodome-network"), "stop", "app"],
            env=self.env, cwd=str(self.tmp), capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", json.loads(result.stdout)[0]["host_port"]))

        # Runtime port conflict: first forward succeeds, second fails to bind.
        conflict = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        conflict.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        conflict.bind(("127.0.0.1", 0))
        conflict.listen(1)
        self.addCleanup(conflict.close)
        conflict_port = conflict.getsockname()[1]
        first = free_port()
        conflict_policy = self.policy_file({
            "ingress": [
                {"port": 18008, "hostPort": first},
                {"port": 18009, "hostPort": conflict_port},
            ],
        })
        result = self.net("start", "app", conflict_policy)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", first))
        for name in ("network.json", "netd.json", "netd-process.json"):
            self.assertFalse((self.sandbox_dir / name).exists(), name)

    def test_pid_safe_stop_ignores_unrelated_recorded_pid(self):
        policy = self.policy_file({"ingress": [{"port": 18010}]})
        ingress = json.loads(self.ok("start", "app", policy).stdout)
        port = ingress[0]["host_port"]
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        state_path = self.sandbox_dir / "network.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for daemon in state["daemons"]:
            daemon["pid"] = sleeper.pid
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.ok("stop", "app")
        self.assertIsNone(sleeper.poll(), "stop killed an unrelated recorded pid")
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", port))

    def test_vsock_removal_exits_daemons_and_stop_cleans_state(self):
        if not (self.runtime / "biodome-egress").is_file():
            self.skipTest("sibling biodome-egress binary not available")
        echo = LoopbackEchoServer().start()
        self.addCleanup(echo.stop)
        pinned = free_port()
        policy = self.policy_file({
            "ingress": [{"port": 18011, "hostPort": pinned}],
            "egress": [f"127.0.0.1:{echo.port}"],
        })
        self.ok("start", "app", policy)
        pids = processes_for_socket(self.vsock)
        self.assertEqual(len(pids), 2, pids)
        os.unlink(self.vsock)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not processes_for_socket(self.vsock):
                break
            time.sleep(0.05)
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", pinned))
        self.ok("stop", "app")
        for name in ("network.json", "netd.json", "netd-process.json"):
            self.assertFalse((self.sandbox_dir / name).exists(), name)

    def test_stop_ignores_foreground_forward_without_managed_argument(self):
        policy = self.policy_file({"ingress": [{"port": 18020}]})
        ingress = json.loads(self.ok("start", "app", policy).stdout)
        managed_port = ingress[0]["host_port"]
        fg_port = free_port()
        fg_ready = self.tmp / "fg-ready.json"
        fg = subprocess.Popen(
            [str(self.runtime / "biodome-forward"), str(self.vsock), "18021", str(fg_port)],
            env={
                "PATH": "/usr/bin:/bin",
                "BIODOME_FORWARD_MANAGED": "1",
                "BIODOME_FORWARD_BIND": "0.0.0.0",
                "BIODOME_FORWARD_READY_FILE": str(fg_ready),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            line = fg.stderr.readline()
            self.assertIn("biodome-forward ready 127.0.0.1:", line)
            self.assertFalse(fg_ready.exists())
            self.ok("stop", "app")
            self.assertIsNone(fg.poll(), "stop killed an unmanaged foreground forward")
            self.assertIn(fg.pid, processes_for_socket(self.vsock))
            self.assertTrue(bindable("127.0.0.1", managed_port))
            with socket.create_connection(("127.0.0.1", fg_port), timeout=3) as client:
                client.sendall(b"foreground")
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(client.recv(32), b"foreground")
        finally:
            if fg.poll() is None:
                fg.terminate()
                try:
                    fg.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    fg.kill()
                    fg.wait(timeout=2)
            for stream in (fg.stdout, fg.stderr):
                stream.close()

    def test_stop_cleans_real_egress_daemon_with_and_without_state(self):
        if not (self.runtime / "biodome-egress").is_file():
            self.skipTest("sibling biodome-egress binary not available")
        echo = LoopbackEchoServer().start()
        self.addCleanup(echo.stop)
        policy = self.policy_file({"egress": [f"127.0.0.1:{echo.port}"]})
        for remove_state in (False, True):
            with self.subTest(remove_state=remove_state):
                started = self.ok("start", "app", policy)
                self.assertEqual(json.loads(started.stdout), [])
                self.assertTrue((self.sandbox_dir / "vsock.sock_5001").exists())
                self.assertTrue((self.sandbox_dir / "vsock.sock_5002").exists())
                pids = processes_for_socket(self.vsock)
                self.assertEqual(len(pids), 1, pids)
                state = json.loads((self.sandbox_dir / "network.json").read_text(encoding="utf-8"))
                self.assertEqual([d["kind"] for d in state["daemons"]], ["egress"])
                self.assertEqual(state["daemons"][0]["pid"], pids[0])
                if remove_state:
                    for name in ("network.json", "netd.json", "netd-process.json"):
                        (self.sandbox_dir / name).unlink()
                self.ok("stop", "app")
                self.assertEqual(processes_for_socket(self.vsock), [])
                for name in ("network.json", "netd.json", "netd-process.json",
                             "vsock.sock_5001", "vsock.sock_5002"):
                    self.assertFalse((self.sandbox_dir / name).exists(), name)
                self.assertTrue((self.sandbox_dir / "egress.jsonl").exists())
                self.assertEqual(json.loads(self.ok("ports", "app", "--json").stdout), [])

    def test_missing_egress_helper_fails_before_side_effects(self):
        (self.runtime / "biodome-egress").unlink(missing_ok=True)
        pinned = free_port()
        policy = self.policy_file({
            "ingress": [{"port": 18012, "hostPort": pinned}],
            "egress": ["*"],
        })
        result = self.net("start", "app", policy)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error:", result.stderr)
        self.assertEqual(processes_for_socket(self.vsock), [])
        self.assertTrue(bindable("127.0.0.1", pinned))
        self.assertFalse((self.sandbox_dir / "network.json").exists())
        validate = self.net("validate", policy)
        self.assertNotEqual(validate.returncode, 0)
        self.assertIn("error:", validate.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
