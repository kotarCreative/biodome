#!/usr/bin/env python3
"""Offline tests for the native Blood `biodome-egress` daemon.

All traffic is loopback or Unix-domain fixtures in a private temporary
directory. No Firecracker, KVM, Docker, or external networking is used.

Run with:
    python3 blood/egress/tests/test_egress.py blood/bin/biodome-egress
"""
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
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
    BINARY = (BLOOD_DIR / "bin" / "biodome-egress").resolve()

TMP_BASE = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else None


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def read_sock_line(sock, buf, max_bytes=65536, timeout=5.0):
    deadline = time.monotonic() + timeout
    while b"\n" not in buf:
        if len(buf) > max_bytes:
            return None, buf
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("line timeout")
        ready, _, _ = select.select([sock], [], [], remaining)
        if not ready:
            raise socket.timeout("line timeout")
        chunk = sock.recv(4096)
        if not chunk:
            return None, buf
        buf += chunk
    line, _, rest = buf.partition(b"\n")
    return line, rest


class FakeVsock:
    """Firecracker-style vsock Unix proxy with a fake guest agent on port 5000."""

    def __init__(self, path, configure_reply=None, configure_delay=0.0):
        self.path = Path(path)
        self.configure_reply = configure_reply
        self.configure_delay = configure_delay
        self.events = []
        self.configure_requests = []
        self.errors = []
        self.peer_pids = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener = None
        self._accept_thread = None
        self._active = set()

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
            thread = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            thread.start()

    def _handle(self, conn):
        conn.settimeout(10.0)
        with self._lock:
            self._active.add(conn)
        try:
            cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, uid, gid = struct.unpack("3i", cred)
            with self._lock:
                self.peer_pids.append(pid)
            line, rest = read_sock_line(conn, b"")
            if line is None:
                return
            text = line.decode("utf-8", "replace")
            fields = text.split()
            if len(fields) != 2 or fields[0] != "CONNECT":
                with self._lock:
                    self.errors.append("bad handshake: " + repr(text))
                return
            port = int(fields[1])
            with self._lock:
                self.events.append((text, port))
            conn.sendall(f"OK {port}\n".encode())
            if port != 5000:
                with self._lock:
                    self.errors.append("unexpected vsock port")
                return
            req_line, _ = read_sock_line(conn, rest)
            if req_line is None:
                return
            request = json.loads(req_line.decode("utf-8"))
            with self._lock:
                self.configure_requests.append(request)
            if self.configure_delay > 0:
                time.sleep(self.configure_delay)
            if self.configure_reply is not None:
                response = self.configure_reply
            else:
                response = {"id": request.get("id", 0), "exit": 0, "dur_ms": 0}
            conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())
        except Exception as exc:
            with self._lock:
                self.errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._active.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def unlink(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def stop(self):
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
        with self._lock:
            active = list(self._active)
        for sock in active:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class EchoServer:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.connections = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.sock.settimeout(0.05)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.connections += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                conn.sendall(data)
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        self._thread.join(timeout=1.0)
        try:
            self.sock.close()
        except OSError:
            pass


def proxy_request(path, line, payload=None, timeout=4.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(path))
    try:
        sock.sendall(line)
        if payload is not None:
            sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        head = b""
        while b"\n" not in head and len(head) < 4096:
            chunk = sock.recv(1)
            if not chunk:
                break
            head += chunk
        if not head.endswith(b"\n"):
            return head, b""
        if not head.startswith(b"OK"):
            return head, b""
        out = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
        return head, out
    finally:
        sock.close()


def build_dns_query(name, qtype=1, qclass=1, txid=b"\x12\x34",
                    flags=b"\x01\x00", qdcount=1, ancount=0, nscount=0,
                    arcount=0, qname_raw=None):
    if qname_raw is None:
        qname_raw = b"".join(
            bytes([len(label)]) + label.encode("ascii")
            for label in name.rstrip(".").split(".")
            if label
        ) + b"\x00"
    header = (
        txid
        + flags
        + qdcount.to_bytes(2, "big")
        + ancount.to_bytes(2, "big")
        + nscount.to_bytes(2, "big")
        + arcount.to_bytes(2, "big")
    )
    return header + qname_raw + qtype.to_bytes(2, "big") + qclass.to_bytes(2, "big")


def dns_exchange(path, query, timeout=3.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(str(path))
    try:
        sock.sendall(len(query).to_bytes(2, "big") + query)
        sock.shutdown(socket.SHUT_WR)
        try:
            size = sock.recv(2)
        except (socket.timeout, ConnectionResetError):
            return None
        if not size:
            return b""
        if len(size) != 2:
            raise AssertionError(f"truncated DNS response length prefix: {size!r}")
        rlen = int.from_bytes(size, "big")
        body = b""
        while len(body) < rlen:
            chunk = sock.recv(rlen - len(body))
            if not chunk:
                break
            body += chunk
        if len(body) != rlen:
            raise AssertionError(f"truncated DNS response body: {len(body)} != {rlen}")
        return body
    finally:
        sock.close()


class EgressTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="biodome-egress-test-", dir=TMP_BASE
        )))
        self.fakes = []
        self.servers = []
        self.daemon_pids = set()

    def tearDown(self):
        for pid in list(self.daemon_pids):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        for server in reversed(self.servers):
            server.close()
        for fake in reversed(self.fakes):
            fake.stop()

    def new_fake(self, name="vsock.sock", **kwargs):
        fake = FakeVsock(self.tmp / name, **kwargs)
        fake.start()
        self.fakes.append(fake)
        return fake

    def new_echo(self):
        server = EchoServer()
        self.servers.append(server)
        return server

    def write_policy(self, obj, name="policy.json"):
        path = self.tmp / name
        if isinstance(obj, str):
            path.write_text(obj)
        else:
            path.write_text(json.dumps(obj))
        return path

    def validate(self, path):
        return subprocess.run(
            [str(BINARY), "validate", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def start(self, socket_path, policy_path, env=None, timeout=10):
        return subprocess.run(
            [str(BINARY), "start", str(socket_path), str(policy_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    def start_daemon(self, fake, policy, env=None):
        policy_path = self.write_policy(policy)
        start_env = os.environ.copy()
        if env:
            start_env.update(env)
        result = self.start(fake.path, policy_path, env=start_env)
        self.assertEqual(result.returncode, 0, f"start failed: {result.stderr}")
        # The configure connection identifies the daemon process.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not fake.peer_pids:
            time.sleep(0.01)
        self.assertTrue(fake.peer_pids, "daemon did not configure guest")
        pid = fake.peer_pids[-1]
        self.daemon_pids.add(pid)
        return pid

    def wait_until(self, predicate, timeout=3.0, interval=0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(interval)
        self.fail(f"condition not met within {timeout}s")

    def read_audit(self, dirpath, wait_lines=1):
        path = Path(dirpath) / "egress.jsonl"
        deadline = time.monotonic() + 2.0
        lines = []
        while time.monotonic() < deadline:
            if path.exists():
                lines = [json.loads(x) for x in path.read_text().splitlines() if x]
                if len(lines) >= wait_lines:
                    return lines
            time.sleep(0.02)
        return lines

    # ---------------------------------------------------------------- validate

    def test_validate_accepts_ts_and_go_policies(self):
        for policy in [
            {"egress": [], "ingress": []},
            {"egress": ["*"]},
            {"egress": ["example.com", "example.com:443", "*.example.com:8443",
                        "127.0.0.1:8080", "[::1]:8443", "10.0.0.0/8", "fd00::/8"]},
            {"egress": ["*:443", "127.0.0.0/8:8080", "[fd00::/8]:443"]},
            {"egress": ["example.com"], "ingress": [
                {"port": 3000, "hostPort": 8080, "bind": "127.0.0.1", "wait": True}
            ]},
            {"egress": [], "ingress": [{"port": 3000, "host_port": 8080, "wait": False}]},
            {"egress": [], "ingress": [{"port": 3000, "hostPort": 0}]},
            {},
        ]:
            result = self.validate(self.write_policy(policy))
            self.assertEqual(result.returncode, 0, (policy, result.stderr))

    def test_validate_fails_closed_on_unknown_and_malformed(self):
        bad_texts = [
            "",
            "[]",
            "null",
            '{"egress":"*"}',
            '{"egress":[""]}',
            '{"egress":[123]}',
            '{"egress":["bad host"]}',
            '{"egress":["http://example.com"]}',
            '{"egress":["example.com:0"]}',
            '{"egress":["example.com:70000"]}',
            '{"egress":["10.0.0.0/33"]}',
            '{"egress":["2001:db8::/129"]}',
            '{"egress":["*.*.com"]}',
            '{"egress":["example.com"],"extra":1}',
            '{"egress":["*"],"egress":[]}',
            '{"ingress":{}}',
            '{"ingress":[{}]}',
            '{"ingress":[{"port":0}]}',
            '{"ingress":[{"port":3000,"unknown":true}]}',
            '{"ingress":[{"port":3000,"hostPort":1,"host_port":1}]}',
            '{"ingress":[{"port":3000,"bind":"bad bind"}]}',
            '{"egress":["*"]} trailing',
            '{"egress":["*"]}\n{"egress":[]}',
        ]
        for text in bad_texts:
            result = self.validate(self.write_policy(text))
            self.assertNotEqual(result.returncode, 0, text)

    def test_validate_missing_file_fails(self):
        result = self.validate(self.tmp / "missing.json")
        self.assertNotEqual(result.returncode, 0)

    # ---------------------------------------------------------------- daemon lifecycle

    def test_start_ready_configures_guest_and_detaches_sanitized(self):
        fake = self.new_fake()
        pid = self.start_daemon(
            fake,
            {"egress": ["127.0.0.1"], "ingress": [{"port": 3000, "wait": True}]},
            env={"BIODOME_TEST_SECRET": "must-not-leak"},
        )
        self.assertEqual(len(fake.configure_requests), 1)
        req = fake.configure_requests[0]
        self.assertEqual(req.get("op"), "configure")
        self.assertIs(req.get("egress"), True)
        self.assertNotIn("ingress_ports", req)
        self.assertIn(("CONNECT 5000", 5000), fake.events)
        self.assertEqual(fake.errors, [])
        self.assertTrue((self.tmp / f"{fake.path}_5001").is_socket())
        self.assertTrue((self.tmp / f"{fake.path}_5002").is_socket())
        self.assertTrue((self.tmp / "egress.jsonl").is_file())

        # Detached process: new session/process group and sanitized environment.
        stat = Path(f"/proc/{pid}/stat").read_text()
        tail = stat[stat.rfind(")") + 2:].split()
        pgrp = int(tail[2])
        session = int(tail[3])
        self.assertEqual(pgrp, pid)
        self.assertEqual(session, pid)
        env_raw = Path(f"/proc/{pid}/environ").read_bytes()
        env_entries = [x.decode(errors="replace") for x in env_raw.split(b"\0") if x]
        self.assertFalse(any(e.startswith("BIODOME_TEST_SECRET=") for e in env_entries))
        self.assertTrue(any(e.startswith("PATH=") for e in env_entries))
        self.assertLessEqual(len(env_entries), 2)

    def test_start_rolls_back_when_configure_fails(self):
        fake = self.new_fake(configure_reply={"id": 1, "exit": -1, "err": "no egress"})
        policy = self.write_policy({"egress": ["127.0.0.1"]})
        result = self.start(fake.path, policy)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("configure", result.stderr)
        self.assertFalse(Path(f"{fake.path}_5001").exists())
        self.assertFalse(Path(f"{fake.path}_5002").exists())
        # No daemon remains to clean up later.
        for pid in fake.peer_pids:
            self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_start_fails_without_vsock_socket(self):
        policy = self.write_policy({"egress": ["*"]})
        result = self.start(self.tmp / "missing.sock", policy)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(Path(f"{self.tmp / 'missing.sock'}_5001").exists())
        self.assertFalse(Path(f"{self.tmp / 'missing.sock'}_5002").exists())

    def test_removed_vsock_socket_cleans_up_and_exits(self):
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": ["*"]})
        fake.stop()
        self.wait_until(lambda: not Path(f"/proc/{pid}").exists(), timeout=3.0)
        self.assertFalse(Path(f"{fake.path}_5001").exists())
        self.assertFalse(Path(f"{fake.path}_5002").exists())

    def test_replaced_vsock_socket_old_daemon_exits_without_removing_new(self):
        old = self.new_fake()
        old_pid = self.start_daemon(old, {"egress": ["*"]})
        moved = self.tmp / "old.sock"
        os.rename(old.path, moved)
        new = self.new_fake()
        # Both daemons share the original socket path after replacement.
        new_pid = self.start_daemon(new, {"egress": ["*"]})
        self.wait_until(lambda: not Path(f"/proc/{old_pid}").exists(), timeout=3.0)
        # Old cleanup must not unlink the new daemon's listeners.
        self.assertTrue(Path(f"{new.path}_5001").is_socket())
        self.assertTrue(Path(f"{new.path}_5002").is_socket())
        # New daemon still serves.
        server = self.new_echo()
        fake = self.new_fake("dummy.sock")
        # Replace policy by starting a fresh daemon is not needed; use helper on
        # new daemon's existing configured listeners with a fresh policy? The
        # new daemon was configured with allow-all; loopback is denied though,
        # so assert a loopback denial still responds.
        head, _ = proxy_request(Path(f"{new.path}_5001"), f"CONNECT 127.0.0.1:{server.port}\n".encode())
        self.assertTrue(head.startswith(b"DENY"), head)
        self.assertIsNotNone(new_pid)

    def test_gone_vsock_listener_exits_even_if_path_remains(self):
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": ["*"]})
        fake._stop.set()
        if fake._accept_thread is not None:
            fake._accept_thread.join(timeout=2.0)
        if fake._listener is not None:
            fake._listener.close()
            fake._listener = None
        # Keep the stale socket path in place.
        self.wait_until(lambda: not Path(f"/proc/{pid}").exists(), timeout=3.0)
        self.assertFalse(Path(f"{fake.path}_5001").exists())
        self.assertFalse(Path(f"{fake.path}_5002").exists())

    # ---------------------------------------------------------------- egress policy

    def test_loopback_explicit_ip_and_port_echo_and_audit(self):
        server = self.new_echo()
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": [f"127.0.0.1:{server.port}"]})
        proxy = Path(f"{fake.path}_5001")

        head, body = proxy_request(
            proxy,
            f"CONNECT 127.0.0.1:{server.port}\n".encode(),
            b"hello-through-policy\n",
        )
        self.assertEqual(head, b"OK\n")
        self.assertEqual(body, b"hello-through-policy\n")

        # Wrong port is refused even for the same IP.
        other = self.new_echo()
        head2, _ = proxy_request(proxy, f"CONNECT 127.0.0.1:{other.port}\n".encode())
        self.assertTrue(head2.startswith(b"DENY"), head2)

        # Pipelined request bytes sent with the CONNECT line are preserved too.
        head3, body3 = proxy_request(
            proxy,
            f"CONNECT 127.0.0.1:{server.port}\nPIPELINED".encode(),
        )
        self.assertEqual(head3, b"OK\n")
        self.assertEqual(body3, b"PIPELINED")

        entries = self.read_audit(self.tmp, wait_lines=3)
        self.assertGreaterEqual(len(entries), 3)
        allowed = [e for e in entries if e.get("allowed") is True]
        denied = [e for e in entries if e.get("allowed") is False]
        self.assertTrue(any(e["host"] == "127.0.0.1" and e["port"] == server.port for e in allowed))
        self.assertTrue(any(e["port"] == other.port for e in denied))
        audit_text = (self.tmp / "egress.jsonl").read_text()
        self.assertNotIn("hello-through-policy", audit_text)
        self.assertNotIn("must-not-leak", audit_text)

    def test_cidr_allows_explicit_private_and_metadata_never_allowed(self):
        server = self.new_echo()
        fake = self.new_fake()
        # 127.0.0.0/8 explicitly allows loopback; metadata is still denied even
        # with an explicit metadata IP/CIDR (or *).
        pid = self.start_daemon(
            fake,
            {"egress": [f"127.0.0.0/8:{server.port}", "169.254.169.254:80", "169.254.0.0/16"]},
        )
        proxy = Path(f"{fake.path}_5001")
        head, body = proxy_request(
            proxy, f"CONNECT 127.0.0.1:{server.port}\n".encode(), b"cidr-ok"
        )
        self.assertEqual(head, b"OK\n")
        self.assertEqual(body, b"cidr-ok")

        head_meta, _ = proxy_request(proxy, b"CONNECT 169.254.169.254:80\n")
        self.assertTrue(head_meta.startswith(b"DENY"), head_meta)
        self.assertEqual(server.connections, 1)

    def test_default_denies_private_and_malformed_requests(self):
        server = self.new_echo()
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": ["*"]})
        proxy = Path(f"{fake.path}_5001")

        # (*) permits public targets only; loopback and metadata stay denied.
        for target in [
            f"127.0.0.1:{server.port}",
            "169.254.169.254:80",
            "10.0.0.1:80",
            "192.168.1.1:80",
            "[::1]:80",
            "0.0.0.0:80",
        ]:
            head, _ = proxy_request(proxy, f"CONNECT {target}\n".encode())
            self.assertTrue(head.startswith(b"DENY"), (target, head))
        self.assertEqual(server.connections, 0)

        for line in [
            b"GET / HTTP/1.1\r\n",
            b"CONNECT\n",
            b"CONNECT host\n",
            b"CONNECT host:notaport\n",
            b"CONNECT user@host:80\n",
            b"CONNECT a b c\n",
            b"CONNECT 127.0.0.1:0\n",
        ]:
            head, _ = proxy_request(proxy, line)
            self.assertTrue(head.startswith(b"DENY") or head == b"", (line, head))

    def test_proxy_rejects_hostnames_without_hostname_rule_and_keeps_private_safe(self):
        server = self.new_echo()
        proxy_port = server.port

        # IP/CIDR rules authorize literal IP targets only; they must not
        # authorize a hostname target, even when it resolves to loopback.
        fake = self.new_fake("ip-only.sock")
        self.start_daemon(fake, {"egress": [f"127.0.0.1:{proxy_port}"]})
        head, _ = proxy_request(
            Path(f"{fake.path}_5001"), f"CONNECT localhost:{proxy_port}\n".encode()
        )
        self.assertTrue(head.startswith(b"DENY"), head)
        entries = self.read_audit(self.tmp, wait_lines=1)
        self.assertTrue(any(e["host"] == "localhost" and e["allowed"] is False for e in entries))

        # A matching domain rule permits resolution, but a loopback/private
        # resolved address is still denied.
        fake2 = self.new_fake("domain-local.sock")
        self.start_daemon(fake2, {"egress": [f"localhost:{proxy_port}"]})
        head2, _ = proxy_request(
            Path(f"{fake2.path}_5001"), f"CONNECT localhost:{proxy_port}\n".encode()
        )
        self.assertTrue(head2.startswith(b"DENY"), head2)

        # Explicit wildcard preauthorizes lookup, but private destinations
        # remain denied after resolution.
        fake3 = self.new_fake("wildcard.sock")
        self.start_daemon(fake3, {"egress": ["*"]})
        head3, _ = proxy_request(
            Path(f"{fake3.path}_5001"), f"CONNECT localhost:{proxy_port}\n".encode()
        )
        self.assertTrue(head3.startswith(b"DENY"), head3)
        self.assertEqual(server.connections, 0)

        # Literal loopback with the IP rule still works.
        head4, body4 = proxy_request(
            Path(f"{fake.path}_5001"),
            f"CONNECT 127.0.0.1:{proxy_port}\n".encode(),
            b"literal-ip-ok",
        )
        self.assertEqual(head4, b"OK\n")
        self.assertEqual(body4, b"literal-ip-ok")

    def test_ipv6_loopback_explicit_when_available(self):
        try:
            srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            srv.bind(("::1", 0))
            srv.listen(8)
            port = srv.getsockname()[1]
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        stop = threading.Event()

        def serve():
            srv.settimeout(0.05)
            while not stop.is_set():
                try:
                    c, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    data = c.recv(4096)
                    if data:
                        c.sendall(data)
                finally:
                    c.close()
            srv.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            fake = self.new_fake("v6.sock")
            self.start_daemon(fake, {"egress": [f"[::1]:{port}"]})
            head, body = proxy_request(
                Path(f"{fake.path}_5001"), f"CONNECT [::1]:{port}\n".encode(), b"v6-ok"
            )
            self.assertEqual(head, b"OK\n")
            self.assertEqual(body, b"v6-ok")
        finally:
            stop.set()
            thread.join(timeout=1.0)

    def test_concurrent_loopback_proxy_connections(self):
        server = self.new_echo()
        fake = self.new_fake()
        self.start_daemon(fake, {"egress": [f"127.0.0.0/8:{server.port}"]})
        proxy = Path(f"{fake.path}_5001")
        errors = []
        results = {}
        lock = threading.Lock()

        def worker(i):
            try:
                payload = (f"worker-{i:02d}-" + "x" * 2048).encode()
                head, body = proxy_request(
                    proxy, f"CONNECT 127.0.0.1:{server.port}\n".encode(), payload, timeout=8
                )
                with lock:
                    if head != b"OK\n" or body != payload:
                        errors.append((i, head, len(body)))
                    else:
                        results[i] = True
            except Exception as exc:
                with lock:
                    errors.append((i, repr(exc)))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=12)
            self.assertFalse(thread.is_alive(), "client thread hung")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 16)

    def test_half_close_both_directions(self):
        # Server sends a banner, half-closes its write side, and still reads
        # the client's later request through the same tunnel.
        received = {}
        done = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]

        def serve():
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.sendall(b"BANNER")
                    conn.shutdown(socket.SHUT_WR)
                    data = b""
                    while True:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    received["data"] = data
                    done.set()
            finally:
                srv.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            fake = self.new_fake()
            self.start_daemon(fake, {"egress": [f"127.0.0.1:{port}"]})
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(str(Path(f"{fake.path}_5001")))
            try:
                sock.sendall(f"CONNECT 127.0.0.1:{port}\n".encode())
                head = b""
                while b"\n" not in head:
                    head += sock.recv(1)
                self.assertEqual(head, b"OK\n")
                banner = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    banner += chunk
                self.assertEqual(banner, b"BANNER")
                sock.sendall(b"after-half-close")
                sock.shutdown(socket.SHUT_WR)
                self.assertEqual(sock.recv(16), b"")
            finally:
                sock.close()
            self.assertTrue(done.wait(timeout=3))
            self.assertEqual(received.get("data"), b"after-half-close")
        finally:
            thread.join(timeout=1.0)

    def test_handshake_timeout_closes_slow_client(self):
        fake = self.new_fake()
        self.start_daemon(fake, {"egress": [f"127.0.0.1:{free_port()}"]})
        proxy = Path(f"{fake.path}_5001")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(7.0)
        sock.connect(str(proxy))
        started = time.monotonic()
        sock.sendall(b"CONNECT 127.0.0.1:12")
        try:
            data = sock.recv(64)
            self.assertEqual(data, b"")
        finally:
            sock.close()
        self.assertLess(time.monotonic() - started, 6.5)

    def test_start_rolls_back_listener_when_second_bind_fails(self):
        fake = self.new_fake()
        policy = self.write_policy({"egress": ["*"]})
        dns_path = Path(f"{fake.path}_5002")
        dns_path.mkdir()
        try:
            result = self.start(fake.path, policy)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(Path(f"{fake.path}_5001").exists())
            self.assertTrue(dns_path.is_dir())
        finally:
            try:
                dns_path.rmdir()
            except OSError:
                pass

    def test_start_rolls_back_when_audit_path_is_symlink(self):
        fake = self.new_fake()
        policy = self.write_policy({"egress": ["*"]})
        target = self.tmp / "other.txt"
        target.write_text("keep\n")
        audit = self.tmp / "egress.jsonl"
        audit.symlink_to(target)
        result = self.start(fake.path, policy)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(Path(f"{fake.path}_5001").exists())
        self.assertFalse(Path(f"{fake.path}_5002").exists())
        self.assertEqual(target.read_text(), "keep\n")

    def test_sigterm_cleans_up_listeners(self):
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": []})
        os.kill(pid, signal.SIGTERM)
        self.wait_until(lambda: not Path(f"/proc/{pid}").exists(), timeout=3.0)
        self.assertFalse(Path(f"{fake.path}_5001").exists())
        self.assertFalse(Path(f"{fake.path}_5002").exists())

    def test_dns_listener_bounds_and_bad_frames(self):
        fake = self.new_fake()
        self.start_daemon(fake, {"egress": []})
        dns = Path(f"{fake.path}_5002")
        for frame in [b"", b"\x00", b"\x00\x00", b"\xff\xff" + b"x" * 16,
                      b"\x00\x05abcde", b"\x00\x0c" + b"\x00" * 12]:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3.0)
            sock.connect(str(dns))
            try:
                if frame:
                    sock.sendall(frame)
                sock.shutdown(socket.SHUT_WR)
                while True:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        self.fail(f"DNS bad frame did not close: {frame!r}")
                    except ConnectionResetError:
                        break
                    if not chunk:
                        break
            finally:
                sock.close()
        # Daemon remains healthy after malformed frames.
        fake2 = self.new_fake("check.sock")
        self.assertIsNotNone(fake2)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2)
        sock.connect(str(dns))
        sock.close()

    def local_resolver_available(self):
        try:
            text = Path("/etc/resolv.conf").read_text()
        except OSError:
            return False
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver":
                return parts[1].startswith("127.") or parts[1] == "::1"
        return False

    def test_dns_forwards_only_approved_a_aaaa_queries(self):
        if not self.local_resolver_available():
            self.skipTest("no loopback resolver configured")
        fake = self.new_fake("dns-policy.sock")
        self.start_daemon(
            fake,
            {"egress": ["localhost:443", "*.approved.localhost"]},
        )
        dns_path = Path(f"{fake.path}_5002")

        # Exact approved name, A and AAAA, framed exactly like the Blood guest:
        # 2-byte big-endian length + DNS message, response likewise framed.
        for qtype in (1, 28):
            query = build_dns_query("localhost", qtype=qtype)
            resp = dns_exchange(dns_path, query)
            if resp is None:
                self.skipTest("local resolver did not answer")
            self.assertGreaterEqual(len(resp), 12)
            self.assertEqual(resp[0:2], b"\x12\x34")
            self.assertTrue(resp[2] & 0x80, f"query type {qtype} was not answered")

        # Unauthorized hostname is dropped before any resolver forwarding.
        started = time.monotonic()
        for name in [
            "evil.invalid",
            "not-localhost.test",
            "sub.approved.localhost.evil",
            "approved.localhost",  # apex is not a subdomain of itself
        ]:
            resp = dns_exchange(dns_path, build_dns_query(name))
            self.assertEqual(resp, b"", name)
        self.assertLess(time.monotonic() - started, 2.0)

        # Exact rules must not authorize subdomains.
        fake_exact = self.new_fake("dns-exact.sock")
        self.start_daemon(fake_exact, {"egress": ["localhost:443"]})
        exact_dns = Path(f"{fake_exact.path}_5002")
        self.assertEqual(dns_exchange(exact_dns, build_dns_query("sub.localhost")), b"")
        self.assertEqual(dns_exchange(exact_dns, build_dns_query("approved.localhost")), b"")

        # Subdomains matching *.approved.localhost are forwarded; the local
        # resolver may answer with data or NXDOMAIN, but must answer.
        wild_sub = dns_exchange(dns_path, build_dns_query("sub.approved.localhost"))
        self.assertIsNotNone(wild_sub)
        self.assertGreaterEqual(len(wild_sub), 12)
        self.assertEqual(wild_sub[0:2], b"\x12\x34")
        self.assertTrue(wild_sub[2] & 0x80)

        # Only A/AAAA IN queries are forwarded; other qtypes/classes are dropped.
        for bad in [
            build_dns_query("localhost", qtype=15),  # MX
            build_dns_query("localhost", qtype=12),  # PTR
            build_dns_query("localhost", qtype=1, qclass=3),  # CHAOS
            build_dns_query("localhost", qtype=1, qdcount=2),
            build_dns_query("localhost", qtype=1, ancount=1),
            build_dns_query("localhost", qtype=1, flags=b"\x09\x00"),  # opcode != 0
            build_dns_query("localhost", qtype=1, flags=b"\x81\x00"),  # response bit
        ]:
            self.assertEqual(dns_exchange(dns_path, bad), b"")

        # IP-only rules never authorize DNS forwarding for a hostname.
        fake_ip = self.new_fake("dns-ip-only.sock")
        self.start_daemon(fake_ip, {"egress": [f"127.0.0.1:{free_port()}"]})
        ip_dns = Path(f"{fake_ip.path}_5002")
        self.assertEqual(dns_exchange(ip_dns, build_dns_query("localhost")), b"")

        # Explicit wildcard (including port-specific) is a wildcard permission.
        fake_any = self.new_fake("dns-wildcard.sock")
        self.start_daemon(fake_any, {"egress": ["*:443"]})
        any_dns = Path(f"{fake_any.path}_5002")
        resp_any = dns_exchange(any_dns, build_dns_query("localhost"))
        if resp_any is None:
            self.skipTest("local resolver did not answer wildcard query")
        self.assertGreaterEqual(len(resp_any), 12)
        self.assertEqual(resp_any[0:2], b"\x12\x34")
        self.assertTrue(resp_any[2] & 0x80)

    def test_original_socket_removed_only_own_listeners_cleaned(self):
        fake = self.new_fake()
        pid = self.start_daemon(fake, {"egress": []})
        proxy_path = Path(f"{fake.path}_5001")
        dns_path = Path(f"{fake.path}_5002")
        self.assertTrue(proxy_path.exists() and dns_path.exists())
        fake.unlink()
        self.wait_until(lambda: not Path(f"/proc/{pid}").exists(), timeout=3.0)
        self.assertFalse(proxy_path.exists())
        self.assertFalse(dns_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
