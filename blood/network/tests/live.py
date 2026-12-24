#!/usr/bin/env python3
"""Opt-in live KVM test for the native Blood network orchestration.

Starts a disposable Firecracker VM with the real Blood host/client helpers,
runs `biodome-network` with a real `biodome-forward` and `biodome-egress`,
verifies dynamic and pinned loopback ingress, guest egress allow/deny behavior
and audit logging, guest egress preservation, and cleanup on stop/removal.

Without --live this exits 0 and touches nothing.

    python3 blood/network/tests/live.py --live \
      blood/bin/biodome-network
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

BLOOD_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BLOOD_DIR.parent
TMP_BASE = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else None
APP_PORT = 38190
PINNED_PORT = 38191


def free_port():
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setblocking(False)
            try:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            except OSError:
                continue
        if port >= 1024 and port not in (APP_PORT, PINNED_PORT):
            return port


def bindable(port, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            time.sleep(0.05)
        finally:
            sock.close()
    return False


class LoopbackHttp:
    def __init__(self, label):
        self.label = label
        self.hits = []
        self._server = None
        self._thread = None
        self.port = 0

    def start(self):
        hits = self.hits
        label = self.label

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                body = f"{label}-ok\n".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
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


def wait_for(predicate, timeout=10.0, interval=0.05, label="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception as exc:  # noqa: BLE001
            value = None
            last = repr(exc)
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}: {last}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("network", nargs="?", default=str(BLOOD_DIR / "bin" / "biodome-network"))
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--assets", default=os.environ.get(
        "MICROVM_ASSETS", str(BLOOD_DIR / "guest" / "bin")))
    parser.add_argument("--firecracker", default=os.environ.get(
        "MICROVM_FIRECRACKER",
        str(REPO_ROOT / "packages" / "core" / "runtime" / "microvm" / "bin" / "firecracker"),
    ))
    args = parser.parse_args()
    live = args.live or os.environ.get("BIODOME_NETWORK_LIVE") == "1"
    if not live:
        print("skip: opt-in live KVM test; pass --live or set BIODOME_NETWORK_LIVE=1")
        return 0
    if not Path("/dev/kvm").exists():
        raise AssertionError("/dev/kvm is required for the live network test")

    network_bin = Path(args.network).resolve()
    runtime = network_bin.parent
    siblings = {
        name: runtime / name
        for name in ("biodome-network", "biodome-forward", "biodome-egress",
                     "biodome-host", "biodome-client")
    }
    for name, path in siblings.items():
        if not path.is_file():
            raise AssertionError(f"missing sibling binary {name}: {path}")
    assets = Path(args.assets).resolve()
    firecracker = Path(args.firecracker).resolve()
    for path in (assets / "rootfs-base.ext4", assets / "vmlinux-6.1.102", firecracker):
        if not path.is_file():
            raise AssertionError(f"missing live test asset: {path}")

    root = Path(tempfile.mkdtemp(prefix="bnet-live-", dir=TMP_BASE))
    home = root / "h"
    home.mkdir(mode=0o700)
    os.chmod(home, 0o700)
    name = "net"
    sandbox_dir = home / "sandboxes" / name
    vsock_path = sandbox_dir / "vsock.sock"
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(root),
        "MICROVM_HOME": str(home),
        "MICROVM_ASSETS": str(assets),
        "MICROVM_FIRECRACKER": str(firecracker),
        "TMPDIR": str(root),
        "NETWORK_LIVE_SECRET": "live-secret-must-not-leak",
    }
    allowed = LoopbackHttp("allowed").start()
    blocked = LoopbackHttp("blocked").start()
    started = False
    vm_created = False
    problems = []

    def run(argv, timeout=60, check=True):
        result = subprocess.run(
            argv, env=env, cwd=str(root), capture_output=True, text=True, timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"command failed ({result.returncode}): {' '.join(map(str, argv))}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result

    try:
        # Create a disposable bare-rootfs VM via the real Blood host helper.
        created = json.loads(run([
            str(siblings["biodome-host"]), "create", name, "--mem", "256", "--vcpu", "1",
        ], timeout=90).stdout)
        vm_created = True
        if created.get("name") != name:
            raise AssertionError(f"unexpected host create result: {created!r}")

        def guest_exec(command, timeout=60):
            return run([
                str(siblings["biodome-client"]), "exec", name, "--",
                "sh", "-c", command,
            ], timeout=timeout)

        empty_ports = run([
            str(siblings["biodome-network"]), "ports", name, "--json",
        ])
        if empty_ports.stdout.strip() != "[]":
            raise AssertionError(f"ports for a VM without network was not []: {empty_ports.stdout!r}")
        empty_egress = run([
            str(siblings["biodome-network"]), "egress", name,
        ])
        if empty_egress.stdout.strip() != "[]":
            raise AssertionError(f"egress for a VM without network was not []: {empty_egress.stdout!r}")

        pinned = free_port()
        policy = {
            "ingress": [
                {"port": APP_PORT},
                {"port": PINNED_PORT, "hostPort": pinned, "bind": "127.0.0.1"},
            ],
            "egress": [f"127.0.0.1:{allowed.port}"],
        }
        policy_path = root / "policy.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")

        run([str(siblings["biodome-network"]), "validate", str(policy_path)])
        ingress = json.loads(run([
            str(siblings["biodome-network"]), "start", name, str(policy_path),
        ], timeout=60).stdout)
        started = True
        if len(ingress) != 2:
            raise AssertionError(f"expected two ingress mappings, got {ingress!r}")
        dynamic = next((m for m in ingress if m["guest_port"] == APP_PORT), None)
        pinned_map = next((m for m in ingress if m["guest_port"] == PINNED_PORT), None)
        assert dynamic is not None and pinned_map is not None, ingress
        if dynamic["bind"] != "127.0.0.1" or not (1024 <= dynamic["host_port"] <= 65535):
            raise AssertionError(f"bad dynamic ingress: {dynamic!r}")
        if dynamic["host_port"] == APP_PORT:
            raise AssertionError(f"dynamic port unexpectedly equals guest port: {dynamic!r}")
        if pinned_map != {"guest_port": PINNED_PORT, "host_port": pinned, "bind": "127.0.0.1"}:
            raise AssertionError(f"bad pinned ingress: {pinned_map!r}")
        ports = json.loads(run([
            str(siblings["biodome-network"]), "ports", name, "--json",
        ]).stdout)
        if ports != ingress:
            raise AssertionError(f"ports mismatch: {ports!r} != {ingress!r}")
        if not (sandbox_dir / "netd.json").is_file():
            raise AssertionError("netd.json was not published")
        egress_out = json.loads(run([
            str(siblings["biodome-network"]), "egress", name,
        ]).stdout)
        if egress_out != [f"127.0.0.1:{allowed.port}"]:
            raise AssertionError(f"unexpected egress policy: {egress_out!r}")

        # Egress was started after ingress, so the guest agent's egress state
        # and proxy environment must still be enabled.
        env_out = guest_exec('printf "%s|%s" "$HTTP_PROXY" "$http_proxy"').stdout.strip()
        if env_out != "http://127.0.0.1:3128|http://127.0.0.1:3128":
            raise AssertionError(f"guest egress environment was not preserved: {env_out!r}")
        if not (sandbox_dir / "egress.jsonl").exists():
            raise AssertionError("egress.jsonl was not created")
        if not (sandbox_dir / "vsock.sock_5001").exists():
            raise AssertionError("egress proxy socket was not created")
        live_state = json.loads((sandbox_dir / "network.json").read_text(encoding="utf-8"))
        if sorted(d["kind"] for d in live_state["daemons"]) != ["egress", "forward", "forward"]:
            raise AssertionError(f"network state daemons unexpected: {live_state['daemons']!r}")

        # Ingress: one listener per rule, both reachable after start exits.
        for guest_port, mapping in ((APP_PORT, dynamic), (PINNED_PORT, pinned_map)):
            guest_exec(
                f"rm -f /tmp/ingress-{guest_port}.out; "
                f"busybox nc -l -p {guest_port} > /tmp/ingress-{guest_port}.out 2>&1 </dev/null & "
                "sleep 0.3"
            )
            deadline = time.monotonic() + 5
            while True:
                try:
                    conn = socket.create_connection(("127.0.0.1", mapping["host_port"]), timeout=2)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            with conn:
                payload = f"live-ingress-{guest_port}\n".encode()
                conn.sendall(payload)
                conn.shutdown(socket.SHUT_WR)
                try:
                    conn.recv(64)
                except OSError:
                    pass
            out = wait_for(
                lambda: guest_exec(f"cat /tmp/ingress-{guest_port}.out 2>/dev/null").stdout.strip(),
                timeout=5, label=f"guest ingress file {guest_port}",
            )
            if out != f"live-ingress-{guest_port}":
                raise AssertionError(f"guest port {guest_port} got {out!r}")

        # Egress: all egress traffic goes through the CONNECT proxy on 3128.
        allowed_cmd = (
            f"printf 'CONNECT 127.0.0.1:{allowed.port} HTTP/1.1\\r\\n"
            "Host: 127.0.0.1\\r\\n\\r\\n"
            "GET /allowed HTTP/1.0\\r\\nHost: 127.0.0.1\\r\\n\\r\\n' | "
            "busybox nc 127.0.0.1 3128"
        )
        allowed_res = guest_exec(allowed_cmd, timeout=30)
        if ("200 Connection Established" not in allowed_res.stdout or
                "allowed-ok" not in allowed_res.stdout):
            raise AssertionError(
                f"allowed egress failed: rc={allowed_res.returncode} out={allowed_res.stdout!r} "
                f"err={allowed_res.stderr!r}"
            )
        if allowed.hits != ["/allowed"]:
            raise AssertionError(f"allowed server hits mismatch: {allowed.hits!r}")

        blocked_cmd = (
            f"printf 'CONNECT 127.0.0.1:{blocked.port} HTTP/1.1\\r\\n"
            "Host: 127.0.0.1\\r\\n\\r\\n' | busybox nc 127.0.0.1 3128"
        )
        blocked_res = guest_exec(blocked_cmd, timeout=30)
        if "403" not in blocked_res.stdout and "Forbidden" not in blocked_res.stdout:
            raise AssertionError(
                f"blocked egress was not denied: out={blocked_res.stdout!r} err={blocked_res.stderr!r}"
            )
        if blocked.hits:
            raise AssertionError(f"blocked server was reached: {blocked.hits!r}")

        events = [
            json.loads(line)
            for line in (sandbox_dir / "egress.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not any(e.get("allowed") is True and e.get("port") == allowed.port for e in events):
            raise AssertionError(f"allowed event missing from egress log: {events!r}")
        if not any(e.get("allowed") is False and e.get("port") == blocked.port for e in events):
            raise AssertionError(f"denied event missing from egress log: {events!r}")
        # No inherited environment in any daemon for this VM.
        networks_dir = Path("/proc")
        daemon_pids = []
        for entry in networks_dir.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            is_forward = any(a in (b"biodome-forward", b"/biodome-forward") or
                             a.endswith(b"/biodome-forward") for a in cmdline)
            is_egress = any(a in (b"biodome-egress", b"/biodome-egress") or
                            a.endswith(b"/biodome-egress") for a in cmdline)
            if ((is_forward and b"--managed" in cmdline) or is_egress) and \
                    any(a == str(vsock_path).encode() for a in cmdline):
                daemon_pids.append(pid)
        if len(daemon_pids) < 2:
            raise AssertionError(f"expected forward and egress daemons, found {daemon_pids}")
        for pid in daemon_pids:
            try:
                environ = Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                environ = b""
            if b"NETWORK_LIVE_SECRET" in environ or b"live-secret-must-not-leak" in environ:
                raise AssertionError(f"daemon {pid} inherited NETWORK_LIVE_SECRET")

        # Stop must clean daemons, sockets, and listeners while leaving the VM.
        run([str(siblings["biodome-network"]), "stop", name], timeout=30)
        started = False
        for port in (dynamic["host_port"], pinned):
            if not bindable(port):
                raise AssertionError(f"ingress port {port} was not released by stop")
        for suffix in ("_5001", "_5002"):
            if Path(f"{vsock_path}{suffix}").exists():
                raise AssertionError(f"egress socket {suffix} survived stop")
        for filename in ("network.json", "netd.json", "netd-process.json"):
            if (sandbox_dir / filename).exists():
                raise AssertionError(f"{filename} survived stop")
        if json.loads(run([
            str(siblings["biodome-network"]), "ports", name, "--json",
        ]).stdout) != []:
            raise AssertionError("ports remained after stop")
        guest_exec("true")

        # Host rm integrates biodome-network stop; restart ingress then rm.
        run([str(siblings["biodome-network"]), "start", name, str(policy_path)], timeout=60)
        started = True
        run([str(siblings["biodome-host"]), "rm", name], timeout=60)
        vm_created = False
        started = False
        if not bindable(pinned):
            raise AssertionError(f"ingress port {pinned} survived sandbox removal")
    except Exception as exc:  # noqa: BLE001
        problems.append(str(exc))
    finally:
        if started:
            try:
                run([str(siblings["biodome-network"]), "stop", name], timeout=20, check=False)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"network stop cleanup: {exc}")
        if vm_created:
            try:
                run([str(siblings["biodome-host"]), "rm", name], timeout=20, check=False)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"host rm cleanup: {exc}")
        # Kill any stray daemon whose cmdline still references this disposable vsock.
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if any(a == str(vsock_path).encode() for a in cmdline) and any(
                a.endswith(b"/biodome-forward") or a.endswith(b"/biodome-egress")
                or a in (b"biodome-forward", b"biodome-egress")
                for a in cmdline
            ):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        allowed.stop()
        blocked.stop()
        if problems:
            if args.keep:
                print(f"kept live test state: {root}", file=sys.stderr)
            else:
                shutil.rmtree(root, ignore_errors=True)
            raise AssertionError("; ".join(problems))
        if args.keep:
            print(f"kept live test state: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
    print("PASS: biodome-network live KVM scenarios")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
