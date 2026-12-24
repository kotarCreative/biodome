#!/usr/bin/env python3
"""Opt-in live compatibility test for the native Blood `microvm` CLI.

Without --live (or BIODOME_COMPAT_LIVE=1) this exits 0 and touches nothing.
A live run imports one local Node 20 Docker image, runs a disposable mock web
app, maps a dynamic guest port onto host loopback, probes readiness, checks
push/pull/exec/rm/ls, concurrent clone isolation, rollback on a bad network
policy, blocked egress, exact loopback egress through the guest proxy, and
that a host-injected secret never leaks into CLI output or runtime logs.

    MICROVM_ASSETS=/path/to/blood/guest/bin \
    MICROVM_FIRECRACKER=/path/to/firecracker \
    python3 blood/tests/compat_live.py --live

Every VM, imported image, snapshot and log lives in one short, private,
disk-backed directory under HOME (or --tmp-parent), never the default user
MICROVM_HOME or global runtime state. No Docker pull or non-loopback network
is used. Original images, assets and checkout files are never modified.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

BLOOD = Path(__file__).resolve().parent.parent
DEFAULT_BINARY = BLOOD / "bin" / "microvm"
DEFAULT_ASSETS = BLOOD / "guest" / "bin"
DEFAULT_FIRECRACKER = (
    BLOOD.parent / "packages" / "core" / "runtime" / "microvm" / "bin" / "firecracker"
)
NODE20_IMAGES = ("node:20-slim", "node:20-bookworm-slim", "node:20")
APP_PORT = 38123
SECRET_NAME = "COMPAT_LIVE_SECRET"
MAX_TMPDIR_PATH = 20
SKIP_SECRET_SUFFIXES = (".mem", ".ext4", ".vmstate", ".tar")
SKIP_SECRET_NAMES = {"rootfs.tar", "vmlinux-6.1.102", "guest-agent", "firecracker"}

SERVER_MJS = r"""import http from "node:http";
import { readFileSync, writeFileSync } from "node:fs";
const port = %PORT%;
const input = readFileSync("/workspace/input.txt", "utf8").trim();
const server = http.createServer((req, res) => {
  if (req.url === "/health") {
    const body = JSON.stringify({
      ok: true,
      node: process.version,
      input,
      secretPresent: Object.prototype.hasOwnProperty.call(process.env, "%SECRET%"),
    });
    res.writeHead(200, {
      "content-type": "application/json",
      "content-length": Buffer.byteLength(body),
    });
    res.end(body);
    return;
  }
  res.writeHead(404, { "content-length": 0 });
  res.end();
});
server.listen(port, "127.0.0.1", () => {
  writeFileSync(
    "/workspace/app-output.json",
    JSON.stringify({ port, node: process.version, input, pid: process.pid }) + "\n",
  );
  console.log(`mock web ready on ${port}`);
});
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
""".replace("%PORT%", str(APP_PORT)).replace("%SECRET%", SECRET_NAME)

EGRESS_MJS = r"""import http from "node:http";
const [allowedPort, blockedPort] = process.argv.slice(2).map(Number);
const secret = process.env.EGRESS_SECRET || "";
function request(port, path) {
  return new Promise((resolve) => {
    const req = http.request({
      host: "127.0.0.1",
      port: 3128,
      method: "GET",
      agent: false,
      path: `http://127.0.0.1:${port}${path}`,
      headers: {
        Host: `127.0.0.1:${port}`,
        Connection: "close",
        "X-Compat-Secret": secret,
      },
      timeout: 5000,
    }, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (chunk) => { body += chunk; });
      res.on("end", () => resolve({ status: res.statusCode, body }));
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (error) => resolve({ error: String((error && error.message) || error) }));
    req.end();
  });
}
const allowed = await request(allowedPort, "/allowed");
const blocked = await request(blockedPort, "/blocked");
process.stdout.write(JSON.stringify({ allowed, blocked }) + "\n");
if (allowed.status !== 200 || !String(allowed.body || "").includes("allowed-local")) process.exit(1);
"""


def secret_forms(secret: str) -> list[str]:
    if not secret:
        return []
    forms = {secret}
    for ensure_ascii in (False, True):
        quoted = json.dumps(secret, ensure_ascii=ensure_ascii)
        forms.update((quoted, quoted[1:-1]))
    return sorted((form for form in forms if form), key=len, reverse=True)


def redact(text: object, secret: str) -> str:
    result = str(text)
    for form in secret_forms(secret):
        result = result.replace(form, f"<redacted {SECRET_NAME}>")
    return result


def make_secret() -> str:
    return f"COMPAT_LIVE_SECRET_{secrets.token_hex(12)} '$HOME' \"q\" `id` ;&"


def secret_files_clean(root: Path, secret: str, label: str) -> None:
    forms = [form.encode("utf-8") for form in secret_forms(secret)]
    for path in sorted(root.rglob("*")):
        if secret in str(path):
            raise AssertionError(f"{SECRET_NAME} leaked into path under {label}: {path}")
        if path.is_symlink() or not path.is_file():
            continue
        if path.name in SKIP_SECRET_NAMES or path.suffix in SKIP_SECRET_SUFFIXES:
            continue
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if any(form in data for form in forms):
            raise AssertionError(f"{SECRET_NAME} leaked into {label}: {path}")


class LoopbackServer:
    """Disposable HTTP server bound only to 127.0.0.1 with an ephemeral port."""

    def __init__(self, body: bytes):
        outer = self
        self.body = body
        self.hits: list[tuple[str, str | None]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                outer.hits.append((self.path, self.headers.get("X-Compat-Secret")))
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *_args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    def start(self) -> "LoopbackServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


def preflight(args) -> tuple[Path, Path, Path, str, str]:
    if sys.platform != "linux":
        raise AssertionError("compat live test requires Linux with /dev/kvm")
    if not Path("/dev/kvm").exists():
        raise AssertionError("/dev/kvm is not available")
    binary = Path(args.binary).expanduser().resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise AssertionError(f"native Blood compatibility binary missing or not executable: {binary}")
    assets = Path(args.assets or os.environ.get("MICROVM_ASSETS") or DEFAULT_ASSETS).expanduser().resolve()
    if not assets.is_dir() or not any(assets.iterdir()):
        raise AssertionError(f"MICROVM_ASSETS is not a non-empty directory: {assets}")
    firecracker = Path(
        args.firecracker or os.environ.get("MICROVM_FIRECRACKER") or DEFAULT_FIRECRACKER
    ).expanduser().resolve()
    if not firecracker.is_file() or not os.access(firecracker, os.X_OK):
        raise AssertionError(f"MICROVM_FIRECRACKER is not an executable file: {firecracker}")
    for tool in ("docker", "mkfs.ext4"):
        if shutil.which(tool) is None:
            raise AssertionError(f"required host tool not found: {tool}")

    candidates = (args.image,) if args.image else NODE20_IMAGES
    image = digest = ""
    for candidate in candidates:
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", candidate],
            capture_output=True, text=True, timeout=60,
        )
        found = result.stdout.strip()
        if result.returncode == 0 and found:
            image, digest = candidate, found
            break
    if not digest:
        raise AssertionError(
            "no local Node 20 Docker image found (no pull attempted); expected one of "
            + ", ".join(candidates)
            + " or pass --image"
        )
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise AssertionError(f"unexpected local image digest for {image}: {digest!r}")
    return binary, assets, firecracker, image, digest


def make_temp_root(explicit_parent: str | None) -> Path:
    candidates: list[Path] = []
    for raw in (explicit_parent, os.environ.get("BIODOME_COMPAT_TMP_PARENT"), os.environ.get("HOME")):
        if raw:
            candidates.append(Path(raw))
    candidates.extend((Path("/tmp/opencode"), Path("/tmp")))
    seen: set[Path] = set()
    for raw in candidates:
        try:
            parent = raw.expanduser().resolve()
        except OSError:
            continue
        if parent in seen or not parent.is_dir() or not os.access(parent, os.W_OK):
            continue
        seen.add(parent)
        room = MAX_TMPDIR_PATH - len(str(parent)) - 1
        if room < 4:
            continue
        for _ in range(64):
            suffix = secrets.token_hex(4)[: max(1, min(4, room - 3))]
            candidate = parent / (".bc" + suffix)
            if len(str(candidate)) > MAX_TMPDIR_PATH:
                continue
            try:
                candidate.mkdir(mode=0o700)
            except FileExistsError:
                continue
            os.chmod(candidate, 0o700)
            return candidate
    raise AssertionError("no writable disk parent allows a short (<=20 char) private TMPDIR")


class CompatLive:
    def __init__(self, args, binary: Path, assets: Path, firecracker: Path, image: str, digest: str):
        self.binary, self.assets, self.firecracker = binary, assets, firecracker
        self.image, self.digest = image, digest
        self.args = args
        self.secret = make_secret()
        self.root = make_temp_root(args.tmp_parent)
        self.home = self.root / "h"
        self.home.mkdir(mode=0o700)
        os.chmod(self.home, 0o700)
        self.attempted: list[str] = []
        self.live: set[str] = set()
        self.lock = threading.Lock()
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("BIODOME_") and key != SECRET_NAME
        }
        self.env.update({
            "MICROVM_HOME": str(self.home),
            "MICROVM_ASSETS": str(assets),
            "MICROVM_FIRECRACKER": str(firecracker),
            "TMPDIR": str(self.root),
            "DOCKER_CLI_HINTS": "false",
        })
        self.image_name = f"compat-live-{secrets.token_hex(4)}"

    def require(self, condition: bool, message: object) -> None:
        if not condition:
            raise AssertionError(redact(str(message), self.secret))

    def assert_clean_text(self, text: str, label: str) -> None:
        for form in secret_forms(self.secret):
            if form in text:
                raise AssertionError(f"{SECRET_NAME} leaked into {label}")

    def run(self, *args: object, env: dict[str, str] | None = None, check: bool = True, timeout: int = 120):
        argv = [str(self.binary), *map(str, args)]
        try:
            result = subprocess.run(
                argv, cwd=self.root, env=env or self.env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise AssertionError(redact(f"command timed out: {' '.join(argv)}", self.secret)) from exc
        output = (result.stdout or "") + (result.stderr or "")
        self.assert_clean_text(output, f"CLI output for {' '.join(argv)}")
        if check and result.returncode != 0:
            raise AssertionError(redact(
                f"{' '.join(argv)} exited {result.returncode}\n"
                f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}",
                self.secret,
            ))
        return result

    def ok(self, *args: object, **kwargs):
        return self.run(*args, **kwargs)

    def json_ok(self, *args: object, **kwargs):
        result = self.ok(*args, **kwargs)
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise AssertionError(redact(
                f"{' '.join(map(str, args))} did not print JSON: {exc}\n{result.stdout[-4000:]}",
                self.secret,
            )) from exc

    def track(self, name: str) -> None:
        with self.lock:
            if name not in self.attempted:
                self.attempted.append(name)

    def ls_entries(self) -> list[dict]:
        data = self.json_ok("ls", "--json", timeout=60)
        self.require(isinstance(data, list), f"ls --json returned non-list: {data!r}")
        self.require(all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in data),
                     f"ls --json returned malformed rows: {data!r}")
        return data

    def ls_names(self) -> list[str]:
        return sorted(row["name"] for row in self.ls_entries())

    def rm_tracked(self, name: str, check: bool = True, timeout: int = 60):
        result = self.run("rm", name, check=False, timeout=timeout)
        if result.returncode == 0:
            with self.lock:
                self.live.discard(name)
                if name in self.attempted:
                    self.attempted.remove(name)
        elif check:
            raise AssertionError(redact(
                f"rm {name} exited {result.returncode}: {result.stderr or result.stdout}",
                self.secret,
            ))
        return result

    def wait_probe(self, name: str, port: int, ready: bool, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.run("probe", name, "--port", str(port), check=False, timeout=30)
            if (last.returncode == 0) == ready:
                return
            time.sleep(0.05)
        log = ""
        try:
            log = self.run(
                "exec", name, "--", "sh", "-c", "cat /tmp/compat-web.log 2>/dev/null || true",
                check=False, timeout=20,
            ).stdout
        except Exception:  # noqa: BLE001 - diagnostic only
            pass
        raise AssertionError(redact(
            f"probe {name}:{port} readiness={ready} timed out; "
            f"last rc={last.returncode if last else None}; log={log[-2000:]}",
            self.secret,
        ))

    def http_json(self, port: int, path: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        last: object = "not contacted"
        while time.monotonic() < deadline:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                body = response.read()
                if response.status == 200:
                    parsed = json.loads(body)
                    self.require(isinstance(parsed, dict), f"HTTP {path} returned non-object: {parsed!r}")
                    return parsed
                last = f"HTTP {response.status}: {body[:200]!r}"
            except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                last = str(exc)
            finally:
                conn.close()
            time.sleep(0.05)
        raise AssertionError(redact(f"host HTTP {path} on 127.0.0.1:{port} never ready: {last}", self.secret))

    def run_scenarios(self, allowed: LoopbackServer, blocked: LoopbackServer) -> None:
        self.require(self.ls_names() == [], "initial ls --json was not empty")

        hash_one = self.ok("agent-hash").stdout.strip()
        hash_two = self.ok("agent-hash").stdout.strip()
        self.require(re.fullmatch(r"[0-9a-f]{64}", hash_one) is not None,
                     f"agent-hash did not return 64 lowercase hex chars: {hash_one!r}")
        self.require(hash_one == hash_two, "agent-hash was not deterministic")

        self.ok(
            "image", "import", "--docker", self.digest, "--name", self.image_name,
            "--mem", "512", "--vcpu", "1", timeout=900,
        )

        input_token = f"input-{secrets.token_hex(8)}"
        source = self.root / "src"
        source.mkdir(mode=0o700)
        (source / "server.mjs").write_text(SERVER_MJS, encoding="utf-8")
        (source / "egress.mjs").write_text(EGRESS_MJS, encoding="utf-8")
        (source / "input.txt").write_text(input_token + "\n", encoding="utf-8")
        policy = {
            "ingress": [{"port": APP_PORT}],
            "egress": [f"127.0.0.1:{allowed.port}"],
        }
        policy_path = self.root / "network.json"
        policy_path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")

        app = "app"
        self.track(app)
        created = self.json_ok(
            "create", app, "--image", self.image_name, "--network", str(policy_path), timeout=180,
        )
        with self.lock:
            self.live.add(app)
        self.require(created.get("name") == app, f"create returned unexpected name: {created!r}")
        self.require(
            self.run("image", "rm", self.image_name, check=False, timeout=60).returncode != 0,
            "image rm accepted an image backing a running VM",
        )
        ports = self.json_ok("ports", app, "--json", timeout=60)
        self.require(isinstance(ports, list) and len(ports) == 1,
                     f"ports --json expected one mapping, got {ports!r}")
        mapping = ports[0]
        self.require(isinstance(mapping, dict), f"invalid ingress mapping: {mapping!r}")
        self.require(mapping.get("guest_port") == APP_PORT,
                     f"unexpected guest_port: {mapping!r}")
        self.require(mapping.get("bind") == "127.0.0.1", f"ingress not on loopback: {mapping!r}")
        host_port = mapping.get("host_port")
        self.require(isinstance(host_port, int) and not isinstance(host_port, bool) and
                     1024 <= host_port <= 65535 and host_port != APP_PORT,
                     f"host_port was not dynamically allocated on loopback: {mapping!r}")
        if "ingress" in created:
            self.require(created["ingress"] == ports,
                         f"create ingress {created['ingress']!r} != ports {ports!r}")
        rows = {row["name"]: row for row in self.ls_entries()}
        self.require(app in rows, f"ls --json omitted {app}: {rows!r}")
        self.require(rows[app].get("status") == "running", f"sandbox not running: {rows[app]!r}")
        self.require(rows[app].get("image") == self.image_name, f"wrong image in ls: {rows[app]!r}")
        self.require(rows[app].get("mem_mib") == 512 and rows[app].get("vcpus") == 1,
                     f"image resources not reflected in ls: {rows[app]!r}")

        self.require(
            self.run("probe", app, "--port", str(APP_PORT), check=False, timeout=30).returncode != 0,
            "probe reported the guest web app ready before it started",
        )
        self.ok("push", app, str(source), "--dest", "/workspace", timeout=120)
        pushed = self.ok("exec", app, "--", "cat", "/workspace/input.txt", timeout=60)
        self.require(pushed.stdout.strip() == input_token, f"push content mismatch: {pushed.stdout!r}")
        node_version = self.ok("exec", app, "--", "node", "--version", timeout=60).stdout.strip()
        self.require(node_version.startswith("v20."), f"expected Node 20 in imported image, got {node_version!r}")

        self.ok(
            "exec", app, "--", "sh", "-c",
            "cd /workspace && node /workspace/server.mjs >/tmp/compat-web.log 2>&1 </dev/null &",
            timeout=60,
        )
        self.wait_probe(app, APP_PORT, True, timeout=20)
        health = self.http_json(host_port, "/health")
        self.require(health.get("ok") is True, f"mock web health failed: {health!r}")
        self.require(str(health.get("node", "")).startswith("v20."), f"mock web node version: {health!r}")
        self.require(health.get("input") == input_token, f"pushed input not visible to web app: {health!r}")
        self.require(health.get("secretPresent") is False, f"web app unexpectedly saw secret: {health!r}")

        pull_dir = self.root / "pull"
        self.ok("pull", app, "app-output.json", str(pull_dir), timeout=120)
        pulled = pull_dir / "app-output.json"
        self.require(pulled.is_file(), f"pull did not create {pulled}")
        pulled_doc = json.loads(pulled.read_text(encoding="utf-8"))
        self.require(
            pulled_doc.get("port") == APP_PORT and pulled_doc.get("input") == input_token and
            str(pulled_doc.get("node", "")).startswith("v20."),
            f"pulled app output mismatch: {pulled_doc!r}",
        )

        secret_env = dict(self.env, **{SECRET_NAME: self.secret})
        hash_script = (
            'const c=require("node:crypto");'
            'process.stdout.write(c.createHash("sha256").update(process.env.TOKEN,"utf8").digest("hex"))'
        )
        got_hash = self.ok(
            "exec", app, "--env-from-host", f"TOKEN={SECRET_NAME}", "--",
            "node", "-e", hash_script, env=secret_env, timeout=60,
        ).stdout.strip()
        self.require(got_hash == hashlib.sha256(self.secret.encode("utf-8")).hexdigest(),
                     "host-referenced secret did not reach the guest unchanged")
        secret_files_clean(self.root, self.secret, "runtime state and logs")

        # Ported from the Go smoke/isolation test: concurrent clones from the
        # same baked image keep independent workspaces and do not see pushed app state.
        clones = [f"iso-{i}" for i in range(3)]
        for name in clones:
            self.track(name)
        with ThreadPoolExecutor(max_workers=len(clones)) as pool:
            futures = {
                pool.submit(self.ok, "create", name, "--image", self.image_name, timeout=180): name
                for name in clones
            }
            for future, name in futures.items():
                future.result()
                with self.lock:
                    self.live.add(name)
        tokens = {name: f"token-{i}-{secrets.token_hex(6)}" for i, name in enumerate(clones)}

        def write_token(name: str) -> None:
            token = tokens[name]
            self.ok("exec", name, "--", "sh", "-c",
                    f"printf '%s\\n' '{token}' > /workspace/own.txt", timeout=60)

        with ThreadPoolExecutor(max_workers=len(clones)) as pool:
            list(pool.map(write_token, clones))
        for name in clones:
            own = self.ok("exec", name, "--", "cat", "/workspace/own.txt", timeout=60).stdout.strip()
            listing = self.ok("exec", name, "--", "sh", "-c", "ls -A /workspace", timeout=60).stdout.split()
            self.require(own == tokens[name], f"clone {name} lost its own token: {own!r}")
            self.require(listing == ["own.txt"],
                         f"clone {name} workspace was not isolated: {listing!r}")
        for name in clones:
            self.rm_tracked(name, check=True)
        self.require(self.ls_names() == [app], f"clone removal left unexpected sandboxes: {self.ls_names()!r}")

        bad_policy = self.root / "bad-network.json"
        bad_policy.write_text(json.dumps({"ingress": [{"port": 0}]}), encoding="utf-8")
        self.track("broken")
        failed = self.run(
            "create", "broken", "--image", self.image_name, "--network", str(bad_policy),
            check=False, timeout=180,
        )
        self.require(failed.returncode != 0, "create accepted invalid ingress port 0")
        self.require("broken" not in self.ls_names(), "failed network setup left sandbox state in ls")
        self.require(not [p for p in self.home.rglob("*") if p.name == "broken"],
                     "failed network setup left a partial sandbox directory")
        self.require(self.ok("rm", "broken", timeout=60).returncode == 0,
                     "rm after rolled-back create failed")
        with self.lock:
            if "broken" in self.attempted:
                self.attempted.remove("broken")

        egress_env = dict(self.env, **{SECRET_NAME: self.secret})
        deadline = time.monotonic() + 15
        result_doc = None
        last = None
        while time.monotonic() < deadline:
            last = self.run(
                "exec", app, "--env-from-host", f"EGRESS_SECRET={SECRET_NAME}", "--",
                "node", "/workspace/egress.mjs", str(allowed.port), str(blocked.port),
                env=egress_env, check=False, timeout=60,
            )
            if last.returncode == 0:
                try:
                    result_doc = json.loads(last.stdout.strip())
                    break
                except json.JSONDecodeError:
                    pass
            time.sleep(0.15)
        self.require(result_doc is not None,
                     f"guest egress proxy did not respond; last rc={last.returncode if last else None} "
                     f"stdout={last.stdout[-1000:] if last else ''} stderr={last.stderr[-1000:] if last else ''}")
        allowed_doc = result_doc.get("allowed", {})
        blocked_doc = result_doc.get("blocked", {})
        self.require(allowed_doc.get("status") == 200 and "allowed-local" in str(allowed_doc.get("body", "")),
                     f"allowed loopback egress failed: {result_doc!r}")
        self.require(blocked_doc.get("status") == 403, f"blocked egress was not denied with 403: {result_doc!r}")
        self.require("blocked-local" not in str(blocked_doc.get("body", "")),
                     f"blocked response leaked blocked server body: {result_doc!r}")
        self.require(not blocked.hits, f"blocked local server was reached: {blocked.hits!r}")
        self.require(any(header == self.secret for _, header in allowed.hits),
                     f"allowed local server did not receive the proxied request: {allowed.hits!r}")
        secret_files_clean(self.root, self.secret, "runtime logs after proxied request")

        health_again = self.http_json(host_port, "/health")
        self.require(health_again.get("ok") is True, f"web app stopped after egress checks: {health_again!r}")

        self.rm_tracked(app, check=True)
        self.require(self.ls_entries() == [], f"rm left sandboxes behind: {self.ls_entries()!r}")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex(("127.0.0.1", host_port)) != 0:
                    break
            time.sleep(0.05)
        else:
            raise AssertionError(f"host ingress listener 127.0.0.1:{host_port} survived rm")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bind:
            bind.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            bind.bind(("127.0.0.1", host_port))
        self.ok("rm", app, timeout=60)  # removal is idempotent
        self.ok("image", "rm", self.image_name, timeout=60)
        self.require(self.image_name not in self.ok("image", "ls").stdout,
                     "inactive image remained listed after image rm")

    def cleanup(self) -> list[str]:
        problems: list[str] = []
        with self.lock:
            names = list(reversed(self.attempted))
        for name in names:
            try:
                result = self.run("rm", name, check=False, timeout=60)
            except Exception as exc:  # noqa: BLE001 - report every cleanup failure
                problems.append(f"rm {name} raised {exc}")
                continue
            if result.returncode != 0:
                with self.lock:
                    exists = name in self.live
                if exists:
                    detail = result.stderr.strip() or result.stdout.strip()
                    problems.append(f"rm {name} exited {result.returncode}: {detail}")
                continue
            with self.lock:
                self.live.discard(name)
                if name in self.attempted:
                    self.attempted.remove(name)
        try:
            entries = self.ls_entries()
            if entries:
                problems.append(f"cleanup left sandboxes: {[row.get('name') for row in entries]}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"final ls --json failed: {exc}")
        return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="run against KVM, Firecracker and Docker")
    parser.add_argument("--binary", default=str(DEFAULT_BINARY), help="native Blood microvm binary")
    parser.add_argument("--assets", default="", help="guest assets directory (or MICROVM_ASSETS)")
    parser.add_argument("--firecracker", default="", help="firecracker binary (or MICROVM_FIRECRACKER)")
    parser.add_argument("--image", default="", help="override local Node 20 Docker image (no pull)")
    parser.add_argument("--tmp-parent", default="", help="preferred parent for short private temp state")
    parser.add_argument("--keep", action="store_true", help="keep the private temp state directory")
    args = parser.parse_args()

    live_requested = args.live or os.environ.get("BIODOME_COMPAT_LIVE") == "1"
    if not live_requested:
        print("skip: opt-in live test; pass --live or set BIODOME_COMPAT_LIVE=1")
        return 0

    binary, assets, firecracker, image, digest = preflight(args)
    live = CompatLive(args, binary, assets, firecracker, image, digest)
    allowed = LoopbackServer(b"allowed-local\n").start()
    blocked = LoopbackServer(b"blocked-local\n").start()
    try:
        live.run_scenarios(allowed, blocked)
    finally:
        allowed.stop()
        blocked.stop()
        problems = live.cleanup()
        if problems:
            message = redact(
                f"cleanup failed; state kept at {live.root}: " + "; ".join(problems),
                live.secret,
            )
            if sys.exc_info()[0] is None:
                raise AssertionError(message)
            print(message, file=sys.stderr)
        elif args.keep:
            print(f"kept compatibility test state: {live.root}")
        else:
            shutil.rmtree(live.root, ignore_errors=True)
    print("PASS: native Blood microvm compatibility live scenarios")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
