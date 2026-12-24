#!/usr/bin/env python3
"""End-to-end smoke test against a disposable Firecracker microVM.

Boots the locally built Blood guest agent rootfs with the bundled Firecracker
and kernel assets, then exercises the newline-delimited JSON vsock protocol.
Nothing in the runtime asset directories is modified.
"""
import argparse
import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]


def api_call(sock_path: Path, method: str, path: str, body=None):
    data = b"" if body is None else json.dumps(body).encode()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(sock_path))
    req = (
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + data
    s.sendall(req)
    out = b""
    while True:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        out += chunk
    s.close()
    head, _, resp = out.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0]
    if b" 2" not in status and b" 204" not in status:
        raise RuntimeError(f"firecracker API {method} {path}: {status!r} {resp!r}")
    return resp


class Guest:
    def __init__(self, sock_path: Path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(15)
        self.s.connect(str(sock_path))
        self.s.sendall(b"CONNECT 5000\n")
        self.f = self.s.makefile("rb")
        line = self.f.readline()
        if not line.startswith(b"OK "):
            raise RuntimeError(f"vsock handshake failed: {line!r}")
        self.seq = 0

    def close(self):
        try:
            self.f.close()
        finally:
            self.s.close()

    def req(self, op=None, timeout=20, **fields):
        self.seq += 1
        msg = {"id": self.seq}
        if op is not None:
            msg["op"] = op
        msg.update(fields)
        self.s.settimeout(timeout)
        self.s.sendall((json.dumps(msg, separators=(",", ":")) + "\n").encode())
        line = self.f.readline()
        if not line:
            raise RuntimeError("connection closed before response")
        return json.loads(line)

    def exec(self, cmd, cwd="", env=None, user="", timeout_ms=10000):
        fields = {"cmd": cmd, "cwd": cwd, "timeout_ms": timeout_ms}
        if env is not None:
            fields["env"] = env
        if user:
            fields["user"] = user
        r = self.req(**fields)
        return (
            base64.b64decode(r.get("stdout", "")),
            base64.b64decode(r.get("stderr", "")),
            r["exit"],
            r.get("err", ""),
            r,
        )

    def wait_ready(self, timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                out, err, code, error, _ = self.exec(["true"], timeout_ms=2000)
                if code == 0:
                    return
                last = (code, error)
            except Exception as exc:  # connection may not be accepted yet
                last = repr(exc)
            time.sleep(0.05)
        raise AssertionError(f"guest agent not ready: {last}")


def wait_file(path: Path, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def read_agent_log(stage: Path):
    # Best effort: the VM serial log is enough on boot failures.
    serial = stage / "serial.log"
    return serial.read_text(errors="replace") if serial.exists() else ""


def make_tar(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, body, mode in files:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.size = len(body)
            info.mtime = 1700000000
            tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


class MockNetd:
    """Minimal stand-in for the host-side netd used by offline tests."""

    def __init__(self, vsock_path: Path):
        self.vsock = vsock_path
        self.proxy_path = Path(str(vsock_path) + "_5001")
        self.dns_path = Path(str(vsock_path) + "_5002")
        self.stop = threading.Event()
        self.listeners = []
        self.host_http = None
        self._start_http()
        self._start_proxy()
        self._start_dns()

    def _start_http(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"proxy-ok\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.host_http = HTTPServer(("127.0.0.1", 18090), Handler)
        threading.Thread(target=self.host_http.serve_forever, daemon=True).start()

    def _unix_listener(self, path: Path):
        path.unlink(missing_ok=True)
        ln = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ln.bind(str(path))
        ln.listen(32)
        self.listeners.append(ln)
        return ln

    def _relay(self, a: socket.socket, b: socket.socket):
        import select
        socks = [a, b]
        try:
            while not self.stop.is_set():
                r, _, _ = select.select(socks, [], [], 0.2)
                if not r:
                    continue
                for s in r:
                    other = b if s is a else a
                    data = s.recv(65536)
                    if not data:
                        return
                    other.sendall(data)
        finally:
            a.close()
            b.close()

    def _start_proxy(self):
        ln = self._unix_listener(self.proxy_path)

        def serve():
            while not self.stop.is_set():
                try:
                    c, _ = ln.accept()
                except OSError:
                    return
                threading.Thread(target=self._handle_proxy, args=(c,), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()

    def _handle_proxy(self, c: socket.socket):
        try:
            buf = b""
            while b"\n" not in buf and len(buf) < 4096:
                chunk = c.recv(4096)
                if not chunk:
                    c.close()
                    return
                buf += chunk
            line, _, rest = buf.partition(b"\n")
            fields = line.decode(errors="replace").split()
            if len(fields) != 2 or fields[0] != "CONNECT":
                c.sendall(b"DENY bad request\n")
                c.close()
                return
            host, _, port_s = fields[1].rpartition(":")
            if host == "blocked.test":
                c.sendall(b"DENY blocked\n")
                c.close()
                return
            if host != "mock.test":
                c.sendall(b"DENY not allowed\n")
                c.close()
                return
            up = socket.create_connection(("127.0.0.1", int(port_s)), timeout=3)
            up.settimeout(None)
            c.sendall(b"OK\n")
            if rest:
                up.sendall(rest)
            self._relay(c, up)
        except Exception:
            try:
                c.close()
            except Exception:
                pass

    def _start_dns(self):
        ln = self._unix_listener(self.dns_path)

        def serve():
            while not self.stop.is_set():
                try:
                    c, _ = ln.accept()
                except OSError:
                    return
                try:
                    hdr = b""
                    while len(hdr) < 2:
                        chunk = c.recv(2 - len(hdr))
                        if not chunk:
                            break
                        hdr += chunk
                    if len(hdr) != 2:
                        c.close()
                        continue
                    qlen = int.from_bytes(hdr, "big")
                    q = b""
                    while len(q) < qlen:
                        chunk = c.recv(qlen - len(q))
                        if not chunk:
                            break
                        q += chunk
                    if len(q) == qlen and len(q) >= 12:
                        # Echo the question, add one A answer 127.0.0.1.
                        i = 12
                        while i < len(q) and q[i] != 0:
                            i += 1 + q[i]
                        end = min(len(q), i + 5)
                        question = q[12:end]
                        resp = bytearray()
                        resp += q[:2] + b"\x81\x80" + b"\x00\x01\x00\x01\x00\x00\x00\x00"
                        resp += question
                        resp += b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\x7f\x00\x00\x01"
                        c.sendall(len(resp).to_bytes(2, "big") + bytes(resp))
                except Exception:
                    pass
                finally:
                    c.close()

        threading.Thread(target=serve, daemon=True).start()

    def close(self):
        self.stop.set()
        for ln in self.listeners:
            try:
                ln.close()
            except Exception:
                pass
        if self.host_http is not None:
            self.host_http.shutdown()
            self.host_http.server_close()
        for p in (self.proxy_path, self.dns_path):
            try:
                p.unlink()
            except Exception:
                pass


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
            raise SystemExit(f"missing test asset: {p}")

    work_base = Path(os.environ.get("TMPDIR", "/tmp")) / "opencode"
    work_base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="blood-guest-smoke-", dir=str(work_base)))
    fc = None
    guest = None
    try:
        vsock = stage / "vsock.sock"
        api = stage / "api.sock"
        serial = open(stage / "serial.log", "wb")
        fc = subprocess.Popen(
            [
                str(firecracker),
                "--api-sock", str(api),
                "--id", "guest-smoke",
                "--log-path", str(stage / "firecracker.log"),
                "--level", "Warning",
            ],
            stdout=serial,
            stderr=serial,
            start_new_session=True,
        )
        wait_file(api)
        api_call(api, "PUT", "/boot-source", {
            "kernel_image_path": str(kernel),
            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro init=/sbx-init",
        })
        api_call(api, "PUT", "/drives/rootfs", {
            "drive_id": "rootfs",
            "path_on_host": str(rootfs),
            "is_root_device": True,
            "is_read_only": True,
            "cache_type": "Unsafe",
        })
        api_call(api, "PUT", "/machine-config", {
            "vcpu_count": 2,
            "mem_size_mib": 384,
            "smt": False,
            "track_dirty_pages": True,
        })
        api_call(api, "PUT", "/vsock", {"guest_cid": 3, "uds_path": str(vsock)})
        api_call(api, "PUT", "/actions", {"action_type": "InstanceStart"})
        wait_file(vsock, timeout=10)
        guest = Guest(vsock)
        try:
            guest.wait_ready(timeout=12)
        except Exception:
            print(read_agent_log(stage), file=sys.stderr)
            raise

        # Basic argv, env, cwd, stdout/stderr and exit status.
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", 'printf "%s|%s|%s" "$HOME" "$FOO" "$PWD"'],
            cwd="/workspace",
            env={"FOO": "bar=baz"},
        )
        assert (out, err, code, error) == (b"/|bar=baz|/workspace", b"", 0, ""), (out, err, code, error)
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", 'printf "%s" "$HOME"'], cwd="/", env={"HOME": "/custom"}
        )
        assert (out, err, code, error) == (b"/custom", b"", 0, ""), (out, err, code, error)

        out, err, code, error, _ = guest.exec(["sh", "-c", "exit 7"])
        assert code == 7 and error == "", (out, err, code, error)

        out, err, code, error, _ = guest.exec(["sh", "-c", "printf out; printf err >&2"])
        assert (out, err, code, error) == (b"out", b"err", 0, ""), (out, err, code, error)

        # Missing executable yields the Go-compatible error shape.
        out, err, code, error, _ = guest.exec(["definitely-not-a-real-command"])
        assert code == -1 and "not found" in error.lower(), (out, err, code, error)

        # Timeout kills the whole process group, including shell descendants.
        t0 = time.time()
        out, err, code, error, _ = guest.exec(["sh", "-c", "sleep 10 & wait"], timeout_ms=100)
        dt = time.time() - t0
        assert code == 124 and error == "timeout" and dt < 2.5, (code, error, dt)

        # User switching and env override ordering.
        out, err, code, error, _ = guest.exec(["sh", "-c", "id -u; id -g"], user="65534:65534", cwd="/")
        assert (out, err, code, error) == (b"65534\n65534\n", b"", 0, ""), (out, err, code, error)
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", 'printf "%s" "$HOME"'], user="65534:65534", cwd="/", env={"HOME": "/custom"}
        )
        assert (out, err, code, error) == (b"/custom", b"", 0, ""), (out, err, code, error)

        # Put (tar extract) and Get (tar create), including chown.
        tar = make_tar([
            ("input.txt", b"uploaded\n", 0o640),
            ("nested/data.txt", b"nested\n", 0o600),
        ])
        r = guest.req(op="put", dest="/tmp/upload", chown="65534:65534", tar=base64.b64encode(tar).decode())
        assert r["exit"] == 0 and not r.get("err"), r
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "cat /tmp/upload/input.txt; cat /tmp/upload/nested/data.txt; stat -c '%u:%g' /tmp/upload/input.txt /tmp/upload"]
        )
        assert code == 0, (out, err, code, error)
        assert out.splitlines()[:3] == [b"uploaded", b"nested", b"65534:65534"], out
        assert out.splitlines()[3] == b"65534:65534", out

        r = guest.req(op="get", cwd="/tmp/upload", paths=["input.txt", "nested"])
        assert r["exit"] == 0 and not r.get("err"), r
        got = base64.b64decode(r.get("tar", ""))
        with tarfile.open(fileobj=io.BytesIO(got), mode="r:*") as tf:
            names = {m.name: m for m in tf.getmembers()}
            assert "input.txt" in names and names["input.txt"].size == len(b"uploaded\n"), names
            body = tf.extractfile("input.txt").read()
            assert body == b"uploaded\n", body
            assert "nested/data.txt" in names, names

        # Chown optimization/symlink safety regression: already-target-owned
        # entries must not be lchowned again (ctime/setuid preserved), wrong
        # owners are fixed, and lchown never follows symlinks.
        setup = guest.exec([
            "sh", "-c",
            "rm -rf /tmp/chown-reg /tmp/chown-outside && "
            "mkdir -p /tmp/chown-reg /tmp/chown-outside && "
            "printf seed > /tmp/chown-reg/seed.txt && "
            "printf outside > /tmp/chown-outside/target.txt && "
            "ln -s /tmp/chown-outside/target.txt /tmp/chown-reg/seed-link && "
            "printf already > /tmp/chown-reg/already.txt && "
            "chown 65534:65534 /tmp/chown-reg/already.txt && "
            "chmod 4755 /tmp/chown-reg/already.txt && "
            "stat -c '%a|%z' /tmp/chown-reg/already.txt",
        ])
        assert setup[2] == 0, setup
        before_stat = setup[0].strip()
        upload = io.BytesIO()
        with tarfile.open(fileobj=upload, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            info = tarfile.TarInfo("new.txt")
            info.mode = 0o644
            info.size = 4
            tf.addfile(info, io.BytesIO(b"new\n"))
            link = tarfile.TarInfo("new-link")
            link.type = tarfile.SYMTYPE
            link.linkname = "/tmp/chown-outside/target.txt"
            tf.addfile(link)
        r = guest.req(
            op="put", dest="/tmp/chown-reg", chown="65534:65534",
            tar=base64.b64encode(upload.getvalue()).decode(),
        )
        assert r["exit"] == 0 and not r.get("err"), r
        out, err, code, error, _ = guest.exec([
            "sh", "-c",
            "stat -c '%a|%z' /tmp/chown-reg/already.txt; "
            "stat -c '%u:%g' /tmp/chown-reg/seed.txt /tmp/chown-reg/new.txt "
            "/tmp/chown-reg/seed-link /tmp/chown-reg/new-link /tmp/chown-reg "
            "/tmp/chown-outside/target.txt",
        ])
        assert code == 0, (out, err, code, error)
        lines = out.splitlines()
        assert lines[0] == before_stat, (lines[0], before_stat)
        assert lines[1:6] == [b"65534:65534"] * 5, lines
        assert lines[6] == b"0:0", lines
        print("ok: push chown skips already-owned entries and does not follow symlinks")

        # Symlinks, long PAX names and symlink targets round-trip through put/get.
        long_dir = "d" * 90
        long_file = long_dir + "/" + ("f" * 90) + ".txt"
        long_link = "l" * 120
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            d = tarfile.TarInfo("longdir")
            d.type = tarfile.DIRTYPE
            d.mode = 0o750
            tf.addfile(d)
            f = tarfile.TarInfo(long_file)
            f.mode = 0o644
            f.size = 4
            tf.addfile(f, io.BytesIO(b"long"))
            sl = tarfile.TarInfo("link-to-file")
            sl.type = tarfile.SYMTYPE
            sl.linkname = "../" + long_link
            tf.addfile(sl)
            dl = tarfile.TarInfo(long_link)
            dl.type = tarfile.SYMTYPE
            dl.linkname = "/tmp"
            tf.addfile(dl)
        r = guest.req(op="put", dest="/tmp/longtest", tar=base64.b64encode(buf.getvalue()).decode())
        assert r["exit"] == 0 and not r.get("err"), r
        out, err, code, error, _ = guest.exec(["sh", "-c", "readlink /tmp/longtest/link-to-file; readlink /tmp/longtest/" + long_link])
        assert code == 0 and out.splitlines() == [b"../" + long_link.encode(), b"/tmp"], (out, err, code, error)
        r = guest.req(op="get", cwd="/tmp/longtest", paths=["."])
        assert r["exit"] == 0 and not r.get("err"), r
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(r.get("tar", ""))), mode="r:*") as tf:
            members = {m.name.rstrip("/"): m for m in tf.getmembers()}
            full_long = "longtest/" + long_file
            assert full_long in members, sorted(members)[:20]
            assert tf.extractfile(full_long).read() == b"long"
            assert members["longtest/link-to-file"].linkname == "../" + long_link
            assert members["longtest/" + long_link].linkname == "/tmp"
            assert members["longtest"].isdir()

        # Configure + probe a real loopback listener started inside the guest.
        r = guest.req(op="configure", egress=False, ingress_ports=[])
        assert r["exit"] == 0, r
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "busybox nc -l -p 18080 >/tmp/nc.log 2>&1 </dev/null & sleep 0.3"]
        )
        assert code == 0, (out, err, code, error)
        r = guest.req(op="probe", port=18080)
        assert r["exit"] == 0, r
        r = guest.req(op="probe", port=18081)
        assert r["exit"] != 0, r
        r = guest.req(op="probe", port=0)
        assert r["exit"] != 0, r

        # Egress shims proxy HTTP/SOCKS/DNS over virtio-vsock to the host netd.
        mock = MockNetd(vsock)
        r = guest.req(op="configure", egress=True, ingress_ports=[19000])
        assert r["exit"] == 0, r
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "wget -qO- http://mock.test:18090/"]
        )
        assert code == 0 and out == b"proxy-ok\n", (out, err, code, error)
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "printf 'CONNECT mock.test:18090 HTTP/1.1\\r\\nHost: mock.test\\r\\n\\r\\n"
                         "GET / HTTP/1.0\\r\\nHost: mock.test\\r\\n\\r\\n' | "
                         "busybox nc 127.0.0.1 3128"]
        )
        assert code == 0 and b"200 Connection Established" in out and b"proxy-ok" in out, (out, err, code, error)
        socks_req = (
            b"\x05\x01\x00"  # greeting: v5, one method
            b"\x05\x01\x00\x03\x09mock.test" + (18090).to_bytes(2, "big")
            + b"GET / HTTP/1.0\r\nHost: mock.test\r\n\r\n"
        )
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "echo ${SOCKS_B64} | base64 -d | busybox nc 127.0.0.1 1080".replace(
                "${SOCKS_B64}", base64.b64encode(socks_req).decode()
            )]
        )
        assert code == 0 and b"proxy-ok" in out and out.startswith(b"\x05\x00\x05\x00"), (out, err, code, error)
        out, err, code, error, _ = guest.exec(["sh", "-c", "nslookup mock.test 127.0.0.1"])
        assert code == 0 and b"127.0.0.1" in out, (out, err, code, error)

        # Ingress: host vsock connection on the guest port is forwarded to TCP.
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", "busybox nc -l -p 19000 > /tmp/ingress.out 2>&1 </dev/null & sleep 0.2"]
        )
        assert code == 0, (out, err, code, error)
        host_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        host_sock.settimeout(5)
        deadline = time.time() + 3
        while True:
            try:
                host_sock.connect(str(vsock))
                host_sock.sendall(b"CONNECT 19000\n")
                if host_sock.makefile("rb").readline().startswith(b"OK "):
                    break
            except OSError:
                pass
            if time.time() > deadline:
                raise AssertionError("ingress vsock port never became ready")
            time.sleep(0.05)
        host_sock.sendall(b"ingress-ok\n")
        host_sock.shutdown(socket.SHUT_WR)
        time.sleep(0.2)
        host_sock.close()
        out, err, code, error, _ = guest.exec(["sh", "-c", "sleep 0.2; cat /tmp/ingress.out"])
        assert code == 0 and out == b"ingress-ok\n", (out, err, code, error)
        mock.close()

        # Malformed request and unknown op errors.
        guest.s.sendall(b"{\n")
        bad = json.loads(guest.f.readline())
        assert bad["exit"] == -1 and "bad request" in bad.get("err", ""), bad
        r = guest.req(op="no-such-op")
        assert r["exit"] == -1 and "unknown op" in r.get("err", ""), r

        print("ok: boot, ready, exec, timeout, user, push/pull, probe, egress, ingress, protocol errors")
    finally:
        if guest is not None:
            guest.close()
        if fc is not None:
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
