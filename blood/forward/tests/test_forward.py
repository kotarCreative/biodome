#!/usr/bin/env python3
"""Offline tests for the native Blood `biodome-forward` helper.

Uses only loopback TCP and fake Unix-domain vsock listeners in a private
temporary directory. No Firecracker, KVM, Docker, or external networking is
involved.

Run with:
    python3 blood/forward/tests/test_forward.py blood/bin/biodome-forward
"""
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BLOOD_DIR = Path(__file__).resolve().parents[2]
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    BINARY = Path(sys.argv[1]).resolve()
    del sys.argv[1]
else:
    BINARY = (BLOOD_DIR / "bin" / "biodome-forward").resolve()

TMP_BASE = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else None


def free_port():
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        if port >= 1024:
            return port


def read_sock_line(sock, buf, max_bytes=65536):
    while b"\n" not in buf:
        if len(buf) > max_bytes:
            return None, buf
        chunk = sock.recv(4096)
        if not chunk:
            return None, buf
        buf += chunk
    line, _, rest = buf.partition(b"\n")
    return line, rest


def default_echo(sock, leftover, index):
    if leftover:
        sock.sendall(leftover)
    while True:
        data = sock.recv(65536)
        if not data:
            break
        sock.sendall(data)
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class FakeVsock:
    """A minimal Firecracker-style vsock UDS proxy with a guest agent on 5000."""

    def __init__(self, path, handlers=None, configure_delay=0.0,
                 configure_reply=None):
        self.path = Path(path)
        self.handlers = dict(handlers or {})
        self.configure_delay = configure_delay
        self.configure_reply = configure_reply
        self.events = []
        self.configure_requests = []
        self.errors = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener = None
        self._accept_thread = None
        self._conn_threads = []
        self._active_sockets = set()
        self._port_counts = {}

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        listener.listen(64)
        listener.settimeout(0.05)
        self._listener = listener
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        return self

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            self._conn_threads.append(thread)
            thread.start()

    def _record_event(self, line, port):
        with self._lock:
            self.events.append((line, port))

    def _handle_conn(self, conn):
        conn.settimeout(5.0)
        with self._lock:
            self._active_sockets.add(conn)
        try:
            line, rest = read_sock_line(conn, b"")
            if line is None:
                return
            text = line.decode("utf-8", "replace")
            fields = text.split()
            if len(fields) != 2 or fields[0] != "CONNECT":
                self.errors.append(f"bad handshake: {text!r}")
                return
            try:
                port = int(fields[1])
            except ValueError:
                self.errors.append(f"bad port: {text!r}")
                return
            self._record_event(text, port)
            conn.sendall(f"OK {port}\n".encode("ascii"))
            if port == 5000:
                self._serve_configure(conn, rest)
                return
            with self._lock:
                index = self._port_counts.get(port, 0)
                self._port_counts[port] = index + 1
            handler = self.handlers.get(port, default_echo)
            handler(conn, rest, index)
        except Exception as exc:  # keep test failures diagnosable
            self.errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._active_sockets.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _serve_configure(self, conn, rest):
        line, rest = read_sock_line(conn, rest)
        if line is None:
            return
        request = json.loads(line.decode("utf-8"))
        with self._lock:
            self.configure_requests.append(request)
        if self.configure_delay > 0:
            time.sleep(self.configure_delay)
        if self.configure_reply is not None:
            response = self.configure_reply
        else:
            response = {
                "id": request.get("id", 0),
                "exit": 0,
                "dur_ms": 0,
            }
        conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))

    def close_listener(self):
        self._stop.set()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass

    def stop(self):
        self.close_listener()
        with self._lock:
            sockets = list(self._active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for thread in list(self._conn_threads):
            thread.join(timeout=0.5)


class ForwardTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="biodome-forward-test-", dir=TMP_BASE
        )))
        self.fakes = []
        self.processes = []

    def tearDown(self):
        for proc in reversed(self.processes):
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        for fake in reversed(self.fakes):
            fake.stop()

    def new_fake(self, name="vsock.sock", **kwargs):
        fake = FakeVsock(self.tmp / name, **kwargs)
        fake.start()
        self.fakes.append(fake)
        return fake

    def start_forward(self, socket_path, guest_port, host_port=None, binary=None):
        if host_port is None:
            host_port = free_port()
        proc = subprocess.Popen(
            [str(binary or BINARY), str(socket_path), str(guest_port), str(host_port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.processes.append(proc)
        return proc, host_port

    def read_stderr_line(self, proc, timeout=5.0):
        ready, _, _ = select.select([proc.stderr], [], [], timeout)
        if not ready:
            if proc.poll() is not None:
                return ""
            raise AssertionError(f"timed out waiting for stderr line (pid {proc.pid})")
        return proc.stderr.readline()

    def wait_ready(self, proc, timeout=5.0):
        line = self.read_stderr_line(proc, timeout)
        self.assertIn("biodome-forward ready", line)
        self.assertIn("127.0.0.1:", line)
        self.assertIsNone(proc.poll(), f"helper exited during setup: {line!r}")
        return line

    def wait_exit(self, proc, timeout=3.0):
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"helper did not exit within {timeout}s")

    def wait_until(self, predicate, timeout=3.0, interval=0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(interval)
        self.fail(f"condition not met within {timeout}s")

    def test_ready_configure_loopback_and_echo(self):
        fake = self.new_fake()
        proc, host = self.start_forward(fake.path, 18080)
        ready = self.wait_ready(proc)
        self.assertIn(f"127.0.0.1:{host}", ready)
        self.assertIn("guest:18080", ready)
        self.assertTrue(fake.configure_requests)
        request = fake.configure_requests[0]
        self.assertIsInstance(request.get("id"), int)
        self.assertEqual(request.get("op"), "configure")
        self.assertEqual(request.get("egress"), False)
        self.assertIs(request.get("egress"), False)
        self.assertEqual(request.get("ingress_ports"), [18080])
        self.assertIn(("CONNECT 5000", 5000), fake.events)

        # The listener is bound only to 127.0.0.1, not all of 127/8.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        with sock:
            with self.assertRaises(OSError):
                sock.connect(("127.0.0.2", host))

        client = socket.create_connection(("127.0.0.1", host), timeout=3)
        with client:
            client.sendall(b"hello through loopback\n")
            client.shutdown(socket.SHUT_WR)
            received = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                received += chunk
        self.assertEqual(received, b"hello through loopback\n")
        self.assertIn(("CONNECT 18080", 18080), fake.events)

    def test_ephemeral_host_port_ready_file_and_explicit_bind(self):
        fake = self.new_fake(name="vsock-ephemeral.sock")
        ready_path = self.tmp / "ready.json"
        proc = subprocess.Popen(
            [str(BINARY), "--managed", str(fake.path), "18096", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={
                "PATH": "/usr/bin:/bin",
                "BIODOME_FORWARD_READY_FILE": str(ready_path),
            },
        )
        self.processes.append(proc)
        line = self.read_stderr_line(proc, timeout=5)
        self.assertIn("biodome-forward ready 127.0.0.1:", line)
        mapping = json.loads(ready_path.read_text(encoding="utf-8"))
        self.assertEqual(mapping["guest_port"], 18096)
        self.assertIsInstance(mapping["host_port"], int)
        self.assertGreaterEqual(mapping["host_port"], 1024)
        self.assertEqual(mapping["bind"], "127.0.0.1")
        self.assertIn(f"127.0.0.1:{mapping['host_port']}", line)
        self.assertEqual(ready_path.stat().st_mode & 0o777, 0o600)
        client = socket.create_connection(("127.0.0.1", mapping["host_port"]), timeout=3)
        with client:
            client.sendall(b"ephemeral")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(32), b"ephemeral")

        # Explicit bind is carried through BIODOME_FORWARD_BIND.
        fake2 = self.new_fake(name="vsock-bind.sock")
        ready2 = self.tmp / "ready-bind.json"
        proc2 = subprocess.Popen(
            [str(BINARY), str(fake2.path), "18097", "0", "--managed"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={
                "PATH": "/usr/bin:/bin",
                "BIODOME_FORWARD_READY_FILE": str(ready2),
                "BIODOME_FORWARD_BIND": "127.0.0.2",
            },
        )
        self.processes.append(proc2)
        line2 = self.read_stderr_line(proc2, timeout=5)
        self.assertIn("biodome-forward ready 127.0.0.2:", line2)
        mapping2 = json.loads(ready2.read_text(encoding="utf-8"))
        self.assertEqual(mapping2["bind"], "127.0.0.2")
        client2 = socket.create_connection(("127.0.0.2", mapping2["host_port"]), timeout=3)
        with client2:
            client2.sendall(b"bound")
            client2.shutdown(socket.SHUT_WR)
            self.assertEqual(client2.recv(32), b"bound")

    def test_foreground_loopback_ignores_internal_environment_settings(self):
        fake = self.new_fake(name="vsock-foreground.sock")
        ready_path = self.tmp / "foreground-ready.json"
        proc = subprocess.Popen(
            [str(BINARY), str(fake.path), "18098", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env={
                "PATH": "/usr/bin:/bin",
                "BIODOME_FORWARD_MANAGED": "1",
                "BIODOME_FORWARD_BIND": "0.0.0.0",
                "BIODOME_FORWARD_READY_FILE": str(ready_path),
            },
        )
        self.processes.append(proc)
        line = self.read_stderr_line(proc, timeout=5)
        self.assertIn("biodome-forward ready 127.0.0.1:", line)
        self.assertIn("guest:18098", line)
        host_port = int(line.split()[2].rsplit(":", 1)[1])
        self.assertFalse(ready_path.exists(),
                         "foreground forward wrote BIODOME_FORWARD_READY_FILE")
        self.assertFalse(ready_path.with_name(ready_path.name + ".tmp").exists())
        with socket.create_connection(("127.0.0.1", host_port), timeout=3) as client:
            client.sendall(b"loopback")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(32), b"loopback")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.3)
        with sock:
            with self.assertRaises(OSError):
                sock.connect(("127.0.0.2", host_port))

    def test_preserves_other_ingress_by_adding_only_this_port(self):
        fake = self.new_fake()
        proc1, host1 = self.start_forward(fake.path, 18081)
        self.wait_ready(proc1)
        proc2, host2 = self.start_forward(fake.path, 18082)
        self.wait_ready(proc2)
        self.assertEqual([r["ingress_ports"] for r in fake.configure_requests],
                         [[18081], [18082]])
        for req in fake.configure_requests:
            self.assertIs(req["egress"], False)

    def test_parallel_connections_and_full_duplex(self):
        count = 12
        all_connected = threading.Event()
        active = {"n": 0}
        lock = threading.Lock()

        def barrier_echo(sock, leftover, index):
            with lock:
                active["n"] += 1
                if active["n"] == count:
                    all_connected.set()
            if not all_connected.wait(timeout=3.0):
                return
            if leftover:
                sock.sendall(leftover)
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                sock.sendall(data)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        fake = self.new_fake(handlers={18083: barrier_echo})
        proc, host = self.start_forward(fake.path, 18083)
        self.wait_ready(proc)

        results = {}
        errors = []

        def worker(i):
            try:
                payload = (f"connection-{i:02d}-" + "x" * 2048 + "\n").encode()
                sock = socket.create_connection(("127.0.0.1", host), timeout=5)
                try:
                    sock.sendall(payload)
                    sock.shutdown(socket.SHUT_WR)
                    got = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        got += chunk
                    results[i] = (payload, got)
                finally:
                    sock.close()
            except Exception as exc:
                errors.append(f"{i}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive(), "client thread hung")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), count)
        for i in range(count):
            payload, got = results[i]
            self.assertEqual(got, payload)
        guest_events = [e for e in fake.events if e[1] == 18083]
        self.assertEqual(len(guest_events), count)

    def test_half_close_client_to_server(self):
        def reply_after_eof(sock, leftover, index):
            data = leftover
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            sock.sendall(b"AFTER-EOF:" + data)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        fake = self.new_fake(handlers={18084: reply_after_eof})
        proc, host = self.start_forward(fake.path, 18084)
        self.wait_ready(proc)
        client = socket.create_connection(("127.0.0.1", host), timeout=3)
        with client:
            client.sendall(b"request-body")
            client.shutdown(socket.SHUT_WR)
            received = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                received += chunk
        self.assertEqual(received, b"AFTER-EOF:request-body")

    def test_half_close_server_to_client(self):
        server_got = {}
        done = threading.Event()

        def banner_then_read(sock, leftover, index):
            sock.sendall(b"BANNER")
            sock.shutdown(socket.SHUT_WR)
            data = leftover
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            server_got["data"] = data
            done.set()

        fake = self.new_fake(handlers={18085: banner_then_read})
        proc, host = self.start_forward(fake.path, 18085)
        self.wait_ready(proc)
        client = socket.create_connection(("127.0.0.1", host), timeout=3)
        with client:
            banner = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                banner += chunk
            client.sendall(b"after-server-half-close")
            client.shutdown(socket.SHUT_WR)
        self.assertEqual(banner, b"BANNER")
        self.assertTrue(done.wait(timeout=3))
        self.assertEqual(server_got.get("data"), b"after-server-half-close")

    def test_slow_peer_backpressure_keeps_other_connections_live(self):
        total = 1024 * 1024
        payload = bytes((i % 251 for i in range(total)))
        sender_done = threading.Event()

        def mixed_handler(sock, leftover, index):
            if index != 0:
                default_echo(sock, leftover, index)
                return
            try:
                sock.sendall(payload)
                sender_done.set()
            except OSError:
                pass

        fake = self.new_fake(handlers={18086: mixed_handler})
        proc, host = self.start_forward(fake.path, 18086)
        self.wait_ready(proc)

        slow = socket.create_connection(("127.0.0.1", host), timeout=5)
        self.addCleanup(slow.close)
        # Do not read from `slow` yet. The helper must still service another
        # connection while this direction is backpressured.
        time.sleep(0.25)
        probe = socket.create_connection(("127.0.0.1", host), timeout=5)
        with probe:
            probe.sendall(b"probe-ok")
            probe.shutdown(socket.SHUT_WR)
            got = probe.recv(4096)
        self.assertEqual(got, b"probe-ok")

        received = bytearray()
        while len(received) < total:
            chunk = slow.recv(65536)
            if not chunk:
                break
            received.extend(chunk)
        self.assertEqual(bytes(received), payload)
        self.assertTrue(sender_done.wait(timeout=3))
        # After EOF, further reads return EOF.
        slow.settimeout(2)
        self.assertEqual(slow.recv(16), b"")

    def test_sigpipe_and_early_server_close_do_not_kill_helper(self):
        def close_first_or_echo(sock, leftover, index):
            if index == 0:
                return  # handshake succeeded, then close before any reply
            if leftover:
                sock.sendall(leftover)
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                sock.sendall(data)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        fake = self.new_fake(handlers={18087: close_first_or_echo})
        proc, host = self.start_forward(fake.path, 18087)
        self.wait_ready(proc)

        first = socket.create_connection(("127.0.0.1", host), timeout=3)
        with first:
            try:
                first.sendall(b"data that may hit a closed peer" * 1024)
            except OSError:
                pass
            try:
                first.settimeout(2)
                while first.recv(4096):
                    pass
            except OSError:
                pass
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "helper exited after peer closed early")

        second = socket.create_connection(("127.0.0.1", host), timeout=3)
        with second:
            second.sendall(b"still-alive")
            second.shutdown(socket.SHUT_WR)
            got = b""
            while True:
                chunk = second.recv(4096)
                if not chunk:
                    break
                got += chunk
        self.assertEqual(got, b"still-alive")

    def test_bad_handshake_closes_connection_but_helper_stays_up(self):
        def bad_handshake(sock, leftover, index):
            # The handshake line is already answered by FakeVsock; close now.
            return

        fake = self.new_fake(handlers={18088: bad_handshake})
        proc, host = self.start_forward(fake.path, 18088)
        self.wait_ready(proc)
        client = socket.create_connection(("127.0.0.1", host), timeout=3)
        with client:
            try:
                client.sendall(b"x")
                client.shutdown(socket.SHUT_WR)
                client.settimeout(2)
                while client.recv(4096):
                    pass
            except OSError:
                pass
        time.sleep(0.2)
        self.assertIsNone(proc.poll())

    def test_removed_socket_exits_without_traffic(self):
        fake = self.new_fake()
        proc, host = self.start_forward(fake.path, 18089)
        self.wait_ready(proc)
        os.unlink(fake.path)
        code = self.wait_exit(proc, timeout=2.5)
        self.assertNotEqual(code, 0)
        line = proc.stderr.readline()
        self.assertIn("vsock", line)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", host), timeout=0.5).close()

    def test_vm_gone_without_traffic_exits_even_if_path_remains(self):
        fake = self.new_fake()
        proc, host = self.start_forward(fake.path, 18090)
        self.wait_ready(proc)
        fake.close_listener()
        self.assertTrue(os.path.exists(fake.path), "test setup should keep the stale path")
        code = self.wait_exit(proc, timeout=2.5)
        self.assertNotEqual(code, 0)

    def test_replaced_vm_is_never_forwarded_to(self):
        old_fake = self.new_fake()
        proc, host = self.start_forward(old_fake.path, 18091)
        self.wait_ready(proc)

        moved = self.tmp / "old-vsock.sock"
        os.rename(old_fake.path, moved)
        new_fake = self.new_fake()
        self.assertEqual(old_fake.path, new_fake.path)

        observed = []
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                sock = socket.create_connection(("127.0.0.1", host), timeout=0.2)
            except OSError:
                break
            with sock:
                try:
                    sock.settimeout(0.3)
                    sock.sendall(b"ping")
                    sock.shutdown(socket.SHUT_WR)
                    data = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    observed.append(data)
                except OSError:
                    pass
            time.sleep(0.02)
        code = self.wait_exit(proc, timeout=2.5)
        self.assertNotEqual(code, 0)
        # Only the original VM may ever have been contacted.
        self.assertEqual(new_fake.events, [])
        self.assertEqual(new_fake.configure_requests, [])
        for data in observed:
            self.assertEqual(data, b"ping")

    def test_rejects_invalid_arguments_and_ports(self):
        fake = self.new_fake()
        regular_file = self.tmp / "not-a-socket"
        regular_file.write_text("not a socket", encoding="utf-8")
        cases = [
            [],
            [str(fake.path), "18092"],
            [str(fake.path), "18092", "19100", "extra"],
            [str(fake.path), "18092", "19100", "--managed", "--managed"],
            [str(fake.path), "0", str(free_port())],
            [str(fake.path), "65536", str(free_port())],
            [str(fake.path), "5000", str(free_port())],
            [str(fake.path), "5001", str(free_port())],
            [str(fake.path), "5002", str(free_port())],
            [str(fake.path), "abc", str(free_port())],
            [str(fake.path), "", str(free_port())],
            [str(fake.path), "18092", "1023"],
            [str(fake.path), "18092", "65536"],
            [str(fake.path), "18092", "abc"],
            [str(self.tmp / "missing.sock"), "18092", str(free_port())],
            [str(regular_file), "18092", str(free_port())],
            ["/tmp/" + "x" * 200, "18092", str(free_port())],
        ]
        for args in cases:
            with self.subTest(args=args):
                result = subprocess.run(
                    [str(BINARY), *args],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("biodome-forward ready", result.stderr)
        self.assertEqual(fake.configure_requests, [])
        self.assertEqual(fake.events, [])

    def test_host_port_in_use_fails_without_ready(self):
        fake = self.new_fake()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        host = listener.getsockname()[1]
        result = subprocess.run(
            [str(BINARY), str(fake.path), "18093", str(host)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error:", result.stderr)
        self.assertNotIn("biodome-forward ready", result.stderr)
        self.assertEqual(fake.configure_requests, [])

    def test_sigint_sigterm_exit_cleanly_without_children(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig.name):
                fake = self.new_fake(name=f"vsock-{sig.name}.sock")
                proc, host = self.start_forward(fake.path, 18094)
                self.wait_ready(proc)
                client = socket.create_connection(("127.0.0.1", host), timeout=3)
                try:
                    client.sendall(b"hold-open")
                    time.sleep(0.1)
                    children_path = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
                    if children_path.exists():
                        children = children_path.read_text(encoding="utf-8").strip()
                        self.assertEqual(children, "")
                    os.kill(proc.pid, sig)
                    code = self.wait_exit(proc, timeout=2.5)
                    self.assertNotEqual(code, 0)
                finally:
                    client.close()
                # The helper was started as a process-group leader; no child
                # in its group may survive after it exits.
                with self.assertRaises(ProcessLookupError):
                    os.killpg(proc.pid, 0)

    def test_setup_failure_from_guest_is_reported(self):
        fake = self.new_fake(configure_reply={
            "id": 1, "exit": -1, "err": "simulated refusal", "dur_ms": 0,
        })
        result = subprocess.run(
            [str(BINARY), str(fake.path), "18095", str(free_port())],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error:", result.stderr)
        self.assertNotIn("biodome-forward ready", result.stderr)
        self.assertEqual(len(fake.configure_requests), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
