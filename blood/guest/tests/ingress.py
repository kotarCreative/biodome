#!/usr/bin/env python3
"""Focused live-guest ingress tests: concurrency, half-close, disconnect safety."""
import sys
sys.dont_write_bytecode = True
import argparse
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402


def boot(rootfs: Path, kernel: Path, firecracker: Path):
    work_base = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(os.environ.get("TMPDIR", "/tmp"))
    work_base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="blood-guest-ingress-", dir=str(work_base)))
    vsock = stage / "vsock.sock"
    api = stage / "api.sock"
    serial = open(stage / "serial.log", "wb")
    fc = subprocess.Popen(
        [
            str(firecracker), "--api-sock", str(api), "--id", "ingress-test",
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
        return stage, fc, guest, vsock
    except Exception:
        fc.terminate()
        try:
            fc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            fc.kill(); fc.wait()
        shutil.rmtree(stage, ignore_errors=True)
        raise


def guest_connect(vsock: Path, port: int, timeout: float = 3.0) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(vsock))
    s.sendall(f"CONNECT {port}\n".encode())
    line = b""
    while not line.endswith(b"\n"):
        chunk = s.recv(1)
        if not chunk:
            raise AssertionError(f"vsock handshake closed for port {port}: {line!r}")
        line += chunk
    if not line.startswith(b"OK "):
        s.close()
        raise AssertionError(f"vsock handshake failed for port {port}: {line!r}")
    return s


def recv_exact_until(s: socket.socket, pred, timeout: float = 3.0) -> bytes:
    s.settimeout(timeout)
    data = b""
    while not pred(data):
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def host_loopback_half_close():
    """Exercise guest relay half-close on Linux AF_VSOCK loopback (no Firecracker
    UDS mux limitation). A Python TCP service half-closes each direction."""
    agent_bin = ROOT / "bin/guest-agent"
    if not agent_bin.exists():
        raise AssertionError(f"missing guest agent binary: {agent_bin}")
    if not hasattr(socket, "AF_VSOCK"):
        print("ok: half-close skipped (host lacks AF_VSOCK)")
        return
    cid_local = getattr(socket, "VMADDR_CID_LOCAL", 1)

    def make_tcp_listener():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        s.settimeout(5)
        return s

    tcp_client_half = make_tcp_listener()
    tcp_server_half = make_tcp_listener()
    port_client_half = tcp_client_half.getsockname()[1]
    port_server_half = tcp_server_half.getsockname()[1]
    results = {}

    def serve_client_half():
        try:
            c, _ = tcp_client_half.accept()
            c.settimeout(5)
            data = b""
            while True:
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
            c.sendall(b"half:" + data)
            c.shutdown(socket.SHUT_WR)
            c.close()
            results["client_half"] = data
        except Exception as exc:  # noqa: BLE001
            results["client_half_err"] = repr(exc)
        finally:
            tcp_client_half.close()

    def serve_server_half():
        try:
            c, _ = tcp_server_half.accept()
            c.settimeout(5)
            data = b""
            while b"\n" not in data:
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
            c.sendall(b"reply:" + data)
            c.shutdown(socket.SHUT_WR)
            # Keep the read side open and collect data sent after our FIN.
            tail = b""
            while True:
                chunk = c.recv(4096)
                if not chunk:
                    break
                tail += chunk
            results["server_half"] = (data, tail)
            c.close()
        except Exception as exc:  # noqa: BLE001
            results["server_half_err"] = repr(exc)
        finally:
            tcp_server_half.close()

    import threading
    th1 = threading.Thread(target=serve_client_half, daemon=True)
    th2 = threading.Thread(target=serve_server_half, daemon=True)
    th1.start()
    th2.start()

    agent = None
    ctrl = None
    try:
        # Start the built agent directly on host AF_VSOCK loopback.
        agent_port = None
        for attempt in range(8):
            cand = 55000 + ((os.getpid() + attempt * 97) % 4000)
            agent = subprocess.Popen(
                [str(agent_bin), str(cand)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.time() + 1.0
            connected = False
            while time.time() < deadline:
                if agent.poll() is not None:
                    break
                try:
                    ctrl = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
                    ctrl.settimeout(3)
                    ctrl.connect((cid_local, cand))
                    connected = True
                    break
                except OSError:
                    try:
                        ctrl.close()
                    except Exception:
                        pass
                    ctrl = None
                    time.sleep(0.02)
            if connected:
                agent_port = cand
                break
            try:
                os.killpg(agent.pid, signal.SIGKILL)
            except OSError:
                pass
            agent.wait(timeout=2)
            agent = None
        if agent_port is None:
            raise AssertionError("could not start guest-agent on host AF_VSOCK loopback")

        ctrl.sendall((json.dumps({
            "id": 1, "op": "configure", "egress": False,
            "ingress_ports": [port_client_half, port_server_half],
        }, separators=(",", ":")) + "\n").encode())
        f = ctrl.makefile("rb")
        line = f.readline()
        resp = json.loads(line)
        assert resp["exit"] == 0 and not resp.get("err"), resp

        # Direction 1: client half-closes, service replies afterwards.
        a = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        a.settimeout(4)
        a.connect((cid_local, port_client_half))
        a.sendall(b"payload")
        a.shutdown(socket.SHUT_WR)
        got = b""
        while True:
            chunk = a.recv(4096)
            if not chunk:
                break
            got += chunk
        a.close()
        assert got == b"half:payload", got
        th1.join(timeout=3)
        assert results.get("client_half") == b"payload", results
        print("ok: host AF_VSOCK half-close client EOF -> service response")

        # Direction 2: service writes response and half-closes; client reads EOF
        # and can still send data back to the service.
        b = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        b.settimeout(4)
        b.connect((cid_local, port_server_half))
        b.sendall(b"head\n")
        got = b""
        while True:
            chunk = b.recv(4096)
            if not chunk:
                break
            got += chunk
        assert got == b"reply:head\n", got
        b.sendall(b"tail\n")
        b.shutdown(socket.SHUT_WR)
        b.close()
        th2.join(timeout=3)
        assert results.get("server_half") == (b"head\n", b"tail\n"), results
        print("ok: host AF_VSOCK half-close service FIN -> client still sends")
    finally:
        if ctrl is not None:
            try:
                ctrl.close()
            except Exception:
                pass
        if agent is not None:
            try:
                os.killpg(agent.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                agent.wait(timeout=2)
            except subprocess.TimeoutExpired:
                agent.kill(); agent.wait()
        for t in (th1, th2):
            t.join(timeout=1)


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
    stage, fc, guest, vsock = boot(rootfs, kernel, firecracker)
    try:
        out, err, code, error, _ = guest.exec(
            ["sh", "-c",
             "busybox nc -lk -p 19010 -e /bin/cat >/tmp/echo-nc.log 2>&1 </dev/null & "
             "sleep 0.3"]
        )
        assert code == 0, (out, err, code, error)
        assert guest.req(op="probe", port=19010)["exit"] == 0

        r = guest.req(op="configure", egress=False, ingress_ports=[19010])
        assert r["exit"] == 0 and not r.get("err"), r

        # One held keepalive connection must not block another connection.
        held = guest_connect(vsock, 19010)
        second = guest_connect(vsock, 19010)
        second.sendall(b"second\n")
        got = recv_exact_until(second, lambda b: b.endswith(b"\n"))
        assert got == b"second\n", got
        second.close()
        third = guest_connect(vsock, 19010)
        third.sendall(b"third\n")
        got = recv_exact_until(third, lambda b: b.endswith(b"\n"))
        assert got == b"third\n", got
        third.close()
        held.sendall(b"held-first\n")
        got = recv_exact_until(held, lambda b: b.endswith(b"\n"))
        assert got == b"held-first\n", got
        print("ok: held connection did not block concurrent ingress connections")

        # Disconnect held/idle and abruptly closed clients; ingress must stay alive.
        held.close()
        abrupt = guest_connect(vsock, 19010)
        abrupt.sendall(b"discard-me\n")
        abrupt.close()
        time.sleep(0.15)
        after = guest_connect(vsock, 19010)
        after.sendall(b"after-disconnect\n")
        got = recv_exact_until(after, lambda b: b.endswith(b"\n"))
        assert got == b"after-disconnect\n", got
        after.close()
        # Repeat a burst to catch zombie/fd exhaustion regressions.
        for i in range(20):
            c = guest_connect(vsock, 19010)
            payload = f"burst-{i}\n".encode()
            c.sendall(payload)
            got = recv_exact_until(c, lambda b: b.endswith(b"\n"))
            assert got == payload, (i, got)
            c.close()
        print("ok: ingress survives disconnects and repeated connections")

        # A failed ingress bind propagates through configure and leaves existing
        # forwarding usable. Port 5000 is owned by the agent's primary listener.
        bad = guest.req(op="configure", egress=False, ingress_ports=[5000])
        assert bad["exit"] == -1 and "ingress port 5000 bind failed" in bad.get("err", ""), bad
        # Duplicate already-running ingress ports remain a successful no-op.
        dup = guest.req(op="configure", egress=False, ingress_ports=[19010])
        assert dup["exit"] == 0, dup
        check = guest_connect(vsock, 19010)
        check.sendall(b"still-alive\n")
        got = recv_exact_until(check, lambda b: b.endswith(b"\n"))
        assert got == b"still-alive\n", got
        check.close()
        print("ok: bind failure propagated and existing ingress still works")

        host_loopback_half_close()
        print("ok: ingress (concurrency, half-close, disconnect reliability, bind errors)")
    finally:
        guest.close()
        fc.terminate()
        try:
            fc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            fc.kill(); fc.wait()
        if args.keep:
            print(f"kept stage {stage}", file=sys.stderr)
        else:
            shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    main()
