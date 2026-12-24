#!/usr/bin/env python3
"""Opt-in live Firecracker lifecycle and cache test for the native CLI.

Without --live this exits 0 and touches nothing. A live run stages a tiny
Node 20 project (npm lockfile, loopback web service, QA profile) in a short,
private, disk-backed TMPDIR under HOME with an isolated MICROVM_HOME:

    python3 tests/live_project.py bin/biodome --live

It verifies persistent up/exec/status/down, state reuse and clean replacement,
isolated action results and receipts without mutation, loopback forwarding
(concurrent requests, SIGTERM cleanup, and down while relaying), action
runtime-secret injection/absence and fail-fast validation, vm ls cleanup, and
cache listing/pruning while protecting a live VM. Cleanup removes only this
run's fixture, sandboxes, cached templates, and unique Docker image.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BLOOD = Path(__file__).resolve().parent.parent
DEFAULT_BINARY = BLOOD / "bin" / "biodome"
TARGET, PROFILE, PROJECT, PORT = "sandbox", "qa", "live-project", 4317
BASE_URL = f"http://127.0.0.1:{PORT}"
DOCKER_IMAGE = "node:20-slim"
SECRET_NAME = "QA_TEST_TOKEN"
SECRET_APPROVAL_ENV = "BIODOME_ALLOW_DIRECT_SECRETS"
MAX_TMPDIR_PATH = 20
SECRET_SCAN_SKIP = {
    "snapshot.mem", "rootfs.ext4", "rootfs-base.ext4", "vmlinux-6.1.102",
}
HELPERS = (
    "biodome-engine", "biodome-render", "biodome-images",
    "biodome-sandbox", "biodome-host", "biodome-client",
    "biodome-forward",
)

SERVER_MJS = """\
import http from "node:http";
const host = "127.0.0.1";
const port = Number(process.env.LIVE_PORT || "%PORT%");
const profile = process.env.LIVE_PROFILE || "";
const server = http.createServer((req, res) => {
  if (req.url === "/health") {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({
      ok: true,
      profile,
      pid: process.pid,
      secretPresent: Object.prototype.hasOwnProperty.call(process.env, "QA_TEST_TOKEN"),
    }));
    return;
  }
  res.writeHead(404, { "content-type": "text/plain" });
  res.end("not found");
});
server.listen(port, host, () => console.log(`listening on ${host}:${port}`));
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
"""

CHECK_MJS = """\
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
const input = JSON.parse(process.env.BIODOME_ACTION_INPUT || "{}");
const secret = process.env.QA_TEST_TOKEN;
if (typeof secret !== "string" || secret.length === 0) {
  throw new Error("QA_TEST_TOKEN was not injected into the action environment");
}
if (process.argv.some((arg) => arg.includes(secret))) {
  throw new Error("QA_TEST_TOKEN was exposed in process argv");
}
const secretSha256 = createHash("sha256").update(secret, "utf8").digest("hex");
const response = await fetch(`${input.baseUrl || "%BASE_URL%"}/health`);
if (!response.ok) throw new Error(`loopback web health returned ${response.status}`);
const health = await response.json();
if (health.ok !== true || health.profile !== "qa") {
  throw new Error(`unexpected loopback health: ${JSON.stringify(health)}`);
}
if (existsSync("/workspace/live-state.txt")) {
  throw new Error("isolated action observed persistent sandbox state");
}
mkdirSync("/workspace/qa", { recursive: true });
writeFileSync("/workspace/qa/evidence.txt", `profile=${health.profile}\\n`);
writeFileSync("/workspace/isolated-mutation.txt", `${process.env.BIODOME_RUN_ID || "missing"}\\n`);
const resultPath = process.env.BIODOME_ACTION_RESULT;
if (!resultPath) throw new Error("BIODOME_ACTION_RESULT is not set");
mkdirSync(dirname(resultPath), { recursive: true });
writeFileSync(resultPath, JSON.stringify({
  runId: process.env.BIODOME_RUN_ID,
  result: {
    ok: true,
    profile: health.profile,
    loopback: true,
    isolated: true,
    secretSha256,
  },
}) + "\\n");
"""

BIODOME_TOML = """\
schema = 1

[project]
name = "live-project"

[defaults]
target = "sandbox"
profile = "qa"

[targets.sandbox]
runtime = "firecracker"

[profiles.qa.env]
LIVE_PROFILE = "qa"
LIVE_PORT = "%PORT%"

[recipes.node]
source = "biodome/node@20"

[processes.web]
command = ["node", "server.mjs"]
port = %PORT%
health = "http://127.0.0.1:%PORT%/health"

[actions.check]
command = ["node", "check.mjs"]
profile = "qa"
baseUrl = "http://127.0.0.1:%PORT%"
intent = "Verify the loopback service in an isolated VM without mutating persistent state"
result = "qa/result.json"
outputs = ["qa/evidence.txt"]
requires = ["web"]
timeout = "2m"
cleanup = "always"
secrets = ["QA_TEST_TOKEN"]
"""


def write_fixture(project: Path) -> None:
    (project / ".biodome").mkdir(parents=True, exist_ok=True)
    package = {
        "name": PROJECT, "version": "1.0.0", "private": True,
        "scripts": {"start": "node server.mjs"},
    }
    lock = {
        "name": PROJECT, "version": "1.0.0", "lockfileVersion": 3, "requires": True,
        "packages": {"": {"name": PROJECT, "version": "1.0.0"}},
    }
    files = {
        "package.json": json.dumps(package, indent=2) + "\n",
        "package-lock.json": json.dumps(lock, indent=2) + "\n",
        "server.mjs": SERVER_MJS.replace("%PORT%", str(PORT)),
        "check.mjs": CHECK_MJS.replace("%BASE_URL%", BASE_URL),
        ".biodome/biodome.toml": BIODOME_TOML.replace("%PORT%", str(PORT)),
    }
    for relative, text in files.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def make_private_root(home: Path) -> Path:
    home = home.resolve()
    room = MAX_TMPDIR_PATH - len(str(home)) - 1
    if room < 4:
        raise AssertionError(
            f"HOME is too long for a TMPDIR path of at most {MAX_TMPDIR_PATH} characters: {home}"
        )
    width = min(6, room - 2)
    for _ in range(128):
        candidate = home / ("lp" + secrets.token_hex(4)[:width])
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError:
            continue
        os.chmod(candidate, 0o700)
        if len(str(candidate)) > MAX_TMPDIR_PATH:
            raise AssertionError(f"TMPDIR path exceeds {MAX_TMPDIR_PATH} characters: {candidate}")
        return candidate
    raise AssertionError(f"could not allocate a short private TMPDIR under {home}")


def make_env(root: Path, home: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("BIODOME_") or key in {
            "COMPOSE_PROJECT_NAME", "COMPOSE_FILE", "COMPOSE_PROFILES", SECRET_NAME,
        }:
            env.pop(key, None)
    env.update(TMPDIR=str(root), MICROVM_HOME=str(home), DOCKER_CLI_HINTS="false")
    return env


def tree_signature(directories: list[Path]) -> dict[str, tuple[str, int, int]]:
    signature = {}
    for directory in directories:
        if not directory.exists():
            continue
        for path in sorted(directory.rglob("*")):
            rel = f"{directory}:{path.relative_to(directory)}"
            if path.is_symlink():
                signature[rel] = ("link", path.lstat().st_size, 0)
            elif path.is_file():
                st = path.stat()
                signature[rel] = ("file", st.st_size, st.st_mtime_ns)
            elif path.is_dir():
                signature[rel] = ("dir", 0, 0)
    return signature


def template_identifiers(template: Path) -> list[str]:
    ids = [template.name, str(template)]
    try:
        doc = json.loads((template / "identity.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ids
    ids.extend(doc.get(key) for key in ("digest", "identity_sha256") if isinstance(doc.get(key), str))
    return [value for value in ids if value]


def mentions_template(payload: object, template: Path) -> bool:
    text = json.dumps(payload, sort_keys=True)
    return any(value in text for value in template_identifiers(template))


def owned_sandbox_image_tag(project_root: Path) -> str:
    # Mirrors biodome-sandbox's stable compose project name for this root.
    raw = (
        "biodome-sandbox-project-v1\n"
        f"{project_root}\n{json.dumps(PROJECT)}\n{json.dumps(TARGET)}"
    )
    return f"biodome-native-biodome-{hashlib.sha256(raw.encode()).hexdigest()[:16]}:latest"


class LiveProject:
    def __init__(self, binary: Path, home_dir: Path):
        self.binary, self.home_dir = binary, home_dir
        self.root: Path | None = None
        self.home: Path | None = None
        self.alt_home: Path | None = None
        self.project: Path | None = None
        self.env: dict[str, str] = {}
        self.alt_env: dict[str, str] = {}
        self.up_active = False
        self.secret_sentinel = ""
        self.secret_value = ""
        self.secret_sha256 = ""
        self.forward_processes: list[subprocess.Popen[str]] = []
        self.forward_outputs: dict[int, tuple[int | None, str, str]] = {}

    def cli(self, *args: object, env: dict[str, str] | None = None, timeout: int = 600):
        cwd = self.project if self.project and self.project.is_dir() else self.home_dir
        return subprocess.run(
            [str(self.binary), *map(str, args)], cwd=cwd, env=env or self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        )

    def ok(self, *args: object, env=None, timeout=600, label=None):
        result = self.cli(*args, env=env, timeout=timeout)
        if result.returncode != 0:
            name = label or " ".join(map(str, args))
            raise AssertionError(
                f"biodome {name} exited {result.returncode}\n"
                f"stdout:\n{result.stdout[-6000:]}\nstderr:\n{result.stderr[-6000:]}"
            )
        return result

    def json_cli(self, *args: object, env=None, timeout=600, label=None):
        result = self.ok(*args, env=env, timeout=timeout, label=label)
        try:
            return json.loads(result.stdout), result.stdout
        except json.JSONDecodeError as exc:
            name = label or " ".join(map(str, args))
            raise AssertionError(
                f"biodome {name} did not print JSON: {exc}\n"
                f"stdout:\n{result.stdout[-6000:]}\nstderr:\n{result.stderr[-6000:]}"
            ) from exc

    def vm_names(self, env: dict[str, str]) -> list[str]:
        parsed, _ = self.json_cli("vm", "ls", "--json", env=env, timeout=120, label="vm ls")
        if not isinstance(parsed, list):
            raise AssertionError(f"vm ls --json returned {type(parsed).__name__}, expected array")
        names = []
        for entry in parsed:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise AssertionError(f"invalid vm ls entry: {entry!r}")
            names.append(entry["name"])
        return sorted(names)

    def exec_guest(self, *command: str, timeout: int = 120, env=None):
        return self.ok(
            "exec", "--target", TARGET, "--profile", PROFILE, "--", *command,
            env=env, timeout=timeout, label=f"exec guest {' '.join(command)}",
        )

    def make_secret(self) -> None:
        assert self.root is not None
        sentinel = f"BIODOME_LIVE_SECRET_{secrets.token_hex(16)}"
        pwned = self.root / "secret-shell-pwned"
        self.secret_sentinel = sentinel
        self.secret_value = (
            f"{sentinel}'; echo injected \"$(touch {pwned})\" `id` $HOME * ? [x] ; | & < >\n"
            f"line2: 'single;quoted' \"double $USER\" \\backslash\ttab\n"
            f"line3: {secrets.token_hex(8)}"
        )
        self.secret_sha256 = hashlib.sha256(self.secret_value.encode("utf-8")).hexdigest()

    def env_with_host_token(self) -> dict[str, str]:
        env = self.env.copy()
        env[SECRET_NAME] = self.secret_value
        return env

    def env_for_secret_injection(self) -> dict[str, str]:
        env = self.env_with_host_token()
        env[SECRET_APPROVAL_ENV] = SECRET_NAME
        return env

    def env_with_approval_only(self) -> dict[str, str]:
        env = self.env.copy()
        env[SECRET_APPROVAL_ENV] = SECRET_NAME
        return env

    def assert_rejected_before_provisioning(
        self, env: dict[str, str], label: str, terms: tuple[str, ...] = (SECRET_NAME,),
    ) -> None:
        assert self.project and self.root
        before_vms = self.vm_names(self.env)
        before_templates = self.template_dirs()
        before_receipts = set(self.receipts())
        build_dir = self.project / ".biodome-build"
        before_build = sorted(
            str(p.relative_to(self.project))
            for p in build_dir.rglob("*") if p.is_file()
        ) if build_dir.exists() else []
        owned_tag = owned_sandbox_image_tag(self.project)
        before_image = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", owned_tag],
            capture_output=True, text=True, timeout=60,
        )
        result = self.cli(
            "run", "check", "--target", TARGET, "--profile", PROFILE,
            env=env, timeout=300,
        )
        assert result.returncode != 0, (
            f"{label} run unexpectedly succeeded\n"
            f"stdout:\n{result.stdout[-6000:]}\nstderr:\n{result.stderr[-6000:]}"
        )
        text = result.stderr + "\n" + result.stdout
        assert any(term in text for term in terms), (
            f"{label} failure did not identify {' or '.join(terms)}:\n{text[-6000:]}"
        )
        assert self.secret_sentinel not in text and self.secret_value not in text, (
            f"{label} failure output leaked the secret value"
        )
        assert self.vm_names(self.env) == before_vms, f"{label} run changed VM state"
        assert self.template_dirs() == before_templates, f"{label} run prepared a template"
        assert set(self.receipts()) == before_receipts, f"{label} run wrote a receipt"
        after_build = sorted(
            str(p.relative_to(self.project))
            for p in build_dir.rglob("*") if p.is_file()
        ) if build_dir.exists() else []
        assert after_build == before_build, (
            f"{label} run provisioned build files: {sorted(set(after_build) - set(before_build))}"
        )
        if before_image.returncode != 0:
            after_image = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", owned_tag],
                capture_output=True, text=True, timeout=60,
            )
            assert after_image.returncode != 0, f"{label} run built the sandbox image"
        self.assert_no_secret_leak(f"{label} state")

    def assert_no_secret_leak(self, label: str) -> None:
        assert self.root is not None and self.secret_sentinel and self.secret_value
        sentinel = self.secret_sentinel.encode("utf-8")
        full = self.secret_value.encode("utf-8")
        for path in self.root.rglob("*"):
            assert self.secret_sentinel not in str(path), f"secret sentinel leaked into path: {path}"
            if path.is_symlink() or not path.is_file() or path.name in SECRET_SCAN_SKIP:
                continue
            try:
                if path.stat().st_size > 32 * 1024 * 1024:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            assert sentinel not in data and full not in data, (
                f"runtime QA secret leaked into {label}: {path}"
            )
        assert not (self.root / "secret-shell-pwned").exists(), (
            "secret shell metacharacters were executed"
        )

    def assert_secret_absent_persistent(self) -> None:
        result = self.exec_guest(
            "sh", "-c",
            'if [ "${QA_TEST_TOKEN+x}" = x ]; then printf leaked; exit 1; fi; printf absent',
            env=self.env_with_host_token(),
        )
        assert result.stdout == "absent", f"persistent exec saw QA_TEST_TOKEN: {result.stdout!r}"

    def free_loopback_port(self) -> int:
        for _ in range(64):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            if port == PORT or port < 1024:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex(("127.0.0.1", port)) != 0:
                    return port
        raise AssertionError("could not allocate a free loopback port for forward")

    def http_health(self, port: int, timeout: float = 5.0) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def parse_forward_health(self, status: int, raw: bytes) -> dict[str, object]:
        assert status == 200, f"forward health returned HTTP {status}: {raw!r}"
        body = json.loads(raw)
        assert body.get("ok") is True and body.get("profile") == PROFILE, body
        assert body.get("secretPresent") is False, f"persistent server saw QA_TEST_TOKEN: {body}"
        return body

    def start_forward(self, port: int) -> subprocess.Popen[str]:
        assert self.project is not None
        proc = subprocess.Popen(
            [
                str(self.binary), "forward", "web", "--target", TARGET,
                "--profile", PROFILE, "--port", str(port),
            ],
            cwd=self.project,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.forward_processes.append(proc)
        return proc

    def stop_forward(self, proc: subprocess.Popen[str], timeout: float = 10.0, strict: bool = False):
        if proc.pid in self.forward_outputs:
            return self.forward_outputs[proc.pid]
        timed_out = False
        if proc.poll() is None:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                out, err = proc.communicate(timeout=5)
        else:
            out, err = proc.communicate()
        result = (proc.returncode, out or "", err or "")
        self.forward_outputs[proc.pid] = result
        if strict and timed_out:
            raise AssertionError(
                f"forward did not exit after SIGTERM\nstdout:\n{result[1]}\nstderr:\n{result[2]}"
            )
        return result

    def wait_forward_ready(self, proc: subprocess.Popen[str], port: int, timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        last = "not contacted"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                rc, out, err = self.stop_forward(proc)
                raise AssertionError(
                    f"forward exited early with code {rc}\nstdout:\n{out}\nstderr:\n{err}"
                )
            try:
                status, raw = self.http_health(port, timeout=2.0)
            except (OSError, http.client.HTTPException) as exc:
                last = str(exc)
                time.sleep(0.05)
                continue
            if status != 200:
                last = f"HTTP {status}: {raw!r}"
                time.sleep(0.05)
                continue
            return self.parse_forward_health(status, raw)
        raise AssertionError(f"forward on 127.0.0.1:{port} never became ready: {last}")

    def concurrent_forward_requests(self, port: int, count: int = 12) -> list[dict[str, object]]:
        barrier = threading.Barrier(count)

        def one(_index: int):
            barrier.wait(timeout=10)
            status, raw = self.http_health(port, timeout=10.0)
            return self.parse_forward_health(status, raw)

        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(one, range(count)))
        assert len(results) == count, results
        pids = {body.get("pid") for body in results}
        assert len(pids) == 1, f"forward requests hit different servers: {pids}"
        return results

    def wait_port_closed(self, port: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex(("127.0.0.1", port)) != 0:
                    return
            time.sleep(0.05)
        raise AssertionError(f"forward port 127.0.0.1:{port} stayed open")

    @staticmethod
    def session_pids(session_id: int) -> list[int]:
        pids = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                if os.getsid(pid) == session_id:
                    pids.append(pid)
            except (OSError, ProcessLookupError, PermissionError):
                pass
        return sorted(pids)

    @staticmethod
    def forward_process_pids(port: int) -> list[int]:
        pids = []
        port_text = str(port)
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
            joined = " ".join(args)
            if port_text in joined and (
                "biodome-forward" in joined
                or ("biodome" in joined and "forward" in args)
            ):
                pids.append(pid)
        return sorted(pids)

    def wait_no_orphans(self, session_id: int, port: int, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pids = sorted(set(self.session_pids(session_id)) | set(self.forward_process_pids(port)))
            if not pids:
                return
            time.sleep(0.05)
        raise AssertionError(f"orphan forward processes remain for port {port}: {pids}")

    def test_forward_lifetime(self) -> None:
        before = self.vm_names(self.env)
        assert before, "persistent VM missing before forward test"
        port = self.free_loopback_port()
        proc = self.start_forward(port)
        session_id = proc.pid
        try:
            self.wait_forward_ready(proc, port)
            self.concurrent_forward_requests(port)
            assert proc.poll() is None, "forward command exited during requests"
            self.stop_forward(proc, strict=True)
        finally:
            if proc.poll() is None:
                self.stop_forward(proc, timeout=5)
        self.wait_port_closed(port)
        self.wait_no_orphans(session_id, port)
        assert self.vm_names(self.env) == before, "terminating forward changed the persistent VM"
        self.assert_health()
        self.assert_secret_absent_persistent()

    def test_down_while_forwarding(self) -> None:
        port = self.free_loopback_port()
        proc = self.start_forward(port)
        session_id = proc.pid
        try:
            self.wait_forward_ready(proc, port)
            self.concurrent_forward_requests(port, count=4)
            assert proc.poll() is None, "forward exited before down started"
            self.ok(
                "down", TARGET, "--profile", PROFILE, env=self.env_with_host_token(),
                timeout=600, label="down sandbox while forwarding",
            )
            self.up_active = False
            assert self.vm_names(self.env) == [], "down left a VM while forward was active"
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            self.stop_forward(proc, strict=True)
        finally:
            if proc.poll() is None:
                self.stop_forward(proc, timeout=5)
        self.wait_port_closed(port)
        self.wait_no_orphans(session_id, port)

    def template_dirs(self) -> list[Path]:
        assert self.root is not None
        return sorted(self.root.glob("biodome-sandbox-*/tpl-*"))

    def receipts(self) -> list[Path]:
        assert self.project is not None
        base = self.project / ".biodome-build"
        return sorted(p for p in base.rglob("receipts/*.json") if p.is_file()) if base.is_dir() else []

    def assert_health(self) -> None:
        script = (
            "fetch(process.argv[1]).then(async (r) => {"
            "if (!r.ok) throw new Error('status ' + r.status);"
            "const body = await r.json();"
            "if (body.ok !== true || body.profile !== 'qa') throw new Error(JSON.stringify(body));"
            "process.stdout.write(JSON.stringify(body));"
            "}).catch((e) => { console.error(e); process.exit(1); })"
        )
        result = self.exec_guest("node", "-e", script, f"{BASE_URL}/health")
        body = json.loads(result.stdout.strip())
        assert body.get("ok") is True and body.get("profile") == "qa", body
        assert body.get("secretPresent") is False, f"persistent server saw QA_TEST_TOKEN: {body}"

    def assert_non_root_guest(self) -> None:
        result = self.exec_guest(
            "sh", "-c", 'printf "%s|%s|%s" "$(id -u)" "$(id -un)" "${LIVE_PROFILE:-}"'
        )
        parts = result.stdout.split("|")
        if len(parts) != 3 or not parts[0].isdigit():
            raise AssertionError(f"unexpected guest identity output: {result.stdout!r}")
        assert int(parts[0]) != 0 and parts[1] != "root", f"guest exec ran as root: {result.stdout!r}"
        assert parts[2] == PROFILE, f"QA profile env missing from guest exec: {result.stdout!r}"

    def run_live(self) -> None:
        assert self.project and self.env and self.home and self.root
        self.make_secret()
        plan, _ = self.json_cli(
            "resolve", ".biodome/biodome.toml", "--target", TARGET,
            "--profile", PROFILE, "--action", "check", timeout=60, label="resolve fixture",
        )
        assert plan["runtime"] == "firecracker" and plan["profile"] == PROFILE, plan
        assert plan["recipes"]["node"]["source"] == "biodome/node@20", plan
        web = plan["processes"]["web"]
        assert (web["port"], web["health"]) == (PORT, f"{BASE_URL}/health"), plan
        assert plan["result"] == "qa/result.json" and plan["result"] in plan["outputs"], plan
        assert plan.get("secrets") == [SECRET_NAME], f"resolved plan missing action secrets: {plan}"
        self.assert_no_secret_leak("fixture source")
        assert self.vm_names(self.env) == [], "main MICROVM_HOME was not initially empty"

        # Approved-but-missing value and unapproved host-token runs must both
        # fail before any image, template, artifact or VM provisioning.
        self.assert_rejected_before_provisioning(
            self.env_with_approval_only(), "approved missing-secret",
        )
        self.assert_rejected_before_provisioning(
            self.env_with_host_token(), "unapproved direct-secret",
            terms=(SECRET_NAME, SECRET_APPROVAL_ENV),
        )

        self.ok(
            "up", TARGET, "--profile", PROFILE, env=self.env_with_host_token(),
            timeout=1200, label="up sandbox",
        )
        self.up_active = True
        self.assert_non_root_guest()
        self.assert_health()
        self.assert_secret_absent_persistent()
        self.assert_no_secret_leak("persistent runtime")

        token = f"state-{secrets.token_hex(6)}"
        result = self.exec_guest(
            "sh", "-c",
            'set -eu; printf "%s\\n" "$1" > /workspace/live-state.txt; cat /workspace/live-state.txt',
            "sh", token,
        )
        assert result.stdout.strip() == token, result.stdout

        self.ok(
            "up", TARGET, "--profile", PROFILE, env=self.env_with_host_token(),
            timeout=1200, label="second up sandbox",
        )
        result = self.exec_guest("sh", "-c", "cat /workspace/live-state.txt")
        assert result.stdout.strip() == token, f"state lost across second up: {result.stdout!r}"
        self.assert_health()
        self.assert_secret_absent_persistent()

        status = self.ok("status", TARGET, "--profile", PROFILE, timeout=300, label="status sandbox")
        status_text = (status.stdout + "\n" + status.stderr).strip()
        lowered = status_text.lower()
        assert status_text and TARGET in lowered, f"status did not identify target: {status_text!r}"
        assert any(word in lowered for word in ("running", "healthy", "ready")), (
            f"status did not report a running sandbox: {status_text!r}"
        )

        self.test_forward_lifetime()

        before_run_vms = self.vm_names(self.env)
        assert before_run_vms, "persistent up did not leave a sandbox visible to vm ls"
        receipts_before = set(self.receipts())
        self.ok(
            "run", "check", "--target", TARGET, "--profile", PROFILE,
            env=self.env_for_secret_injection(), timeout=1200, label="run check",
        )

        new_receipts = sorted(set(self.receipts()) - receipts_before)
        assert len(new_receipts) == 1, f"expected one new receipt, got {new_receipts}"
        receipt_path = new_receipts[0]
        receipt_text = receipt_path.read_text(encoding="utf-8")
        assert self.secret_sentinel not in receipt_text and self.secret_value not in receipt_text, (
            f"QA secret leaked into receipt {receipt_path}"
        )
        receipt = json.loads(receipt_text)
        run_id = receipt.get("runId")
        expected_result = {
            "ok": True,
            "profile": "qa",
            "loopback": True,
            "isolated": True,
            "secretSha256": self.secret_sha256,
        }
        assert isinstance(run_id, str) and run_id == receipt_path.stem, receipt
        assert (receipt.get("action"), receipt.get("target"), receipt.get("profile")) == (
            "check", TARGET, PROFILE
        ), receipt
        assert receipt.get("exitCode") == 0, receipt
        assert isinstance(receipt.get("durationMs"), int) and receipt["durationMs"] >= 0, receipt
        assert "resultError" not in receipt and receipt.get("result") == expected_result, receipt

        artifact_dir = Path(receipt["artifactDir"])
        build_root = (self.project / ".biodome-build").resolve()
        assert artifact_dir.is_dir() and artifact_dir.resolve().is_relative_to(build_root), artifact_dir
        assert receipt_path.resolve().is_relative_to(build_root), receipt_path
        outputs = {item["path"]: item for item in receipt.get("outputs", [])}
        assert outputs["qa/result.json"]["collected"] is True, outputs
        assert outputs["qa/evidence.txt"]["collected"] is True, outputs
        result_doc = json.loads((artifact_dir / "qa/result.json").read_text(encoding="utf-8"))
        assert result_doc == {"runId": run_id, "result": expected_result}, result_doc
        assert (artifact_dir / "qa/evidence.txt").read_text(encoding="utf-8") == "profile=qa\n"
        self.assert_no_secret_leak("action artifacts and snapshot configs")
        self.assert_secret_absent_persistent()

        assert not (self.project / "isolated-mutation.txt").exists(), "run mutated host checkout"
        assert not (self.project / "live-state.txt").exists(), "state leaked to host checkout"
        result = self.exec_guest(
            "sh", "-c",
            'test "$(cat /workspace/live-state.txt)" = "$1" && '
            "test ! -e /workspace/isolated-mutation.txt && printf unchanged",
            "sh", token,
        )
        assert result.stdout == "unchanged", result.stdout
        assert self.vm_names(self.env) == before_run_vms, "isolated run left or replaced a sandbox"
        self.assert_health()

        self.test_down_while_forwarding()
        self.ok("down", TARGET, "--profile", PROFILE, timeout=600, label="second down sandbox")
        assert self.vm_names(self.env) == [], "down left sandboxes behind"

        self.ok("up", TARGET, "--profile", PROFILE, timeout=1200, label="new up sandbox")
        self.up_active = True
        result = self.exec_guest(
            "sh", "-c",
            "test ! -e /workspace/live-state.txt && "
            "test ! -e /workspace/isolated-mutation.txt && printf clean",
        )
        assert result.stdout == "clean", f"new sandbox was not clean: {result.stdout!r}"
        self.assert_health()
        self.ok("down", TARGET, "--profile", PROFILE, timeout=600, label="final down sandbox")
        self.up_active = False
        assert self.vm_names(self.env) == [], "final down did not empty vm ls"
        self.assert_no_secret_leak("final runtime state")
        self.check_cache()

    def check_cache(self) -> None:
        templates = self.template_dirs()
        assert templates and all(t.is_relative_to(self.root) for t in templates), templates
        listed, _ = self.json_cli("cache", "ls", "--json", timeout=120, label="cache ls")
        assert isinstance(listed, list) and listed, (
            f"cache ls --json must return a non-empty JSON array: {listed!r}"
        )
        for template in templates:
            assert mentions_template(listed, template), f"cache ls omitted {template}: {listed!r}"

        before = tree_signature(templates)
        dry, _ = self.json_cli(
            "cache", "prune", "--older-than", "0", "--json",
            env=self.env, timeout=120, label="cache prune dry-run",
        )
        for template in templates:
            assert mentions_template(dry, template), f"dry-run omitted {template}: {dry!r}"
        if isinstance(dry, dict):
            assert dry.get("dry_run") is True, dry
            if "applied" in dry:
                assert dry["applied"] is False, dry
            if "dryRun" in dry:
                assert dry["dryRun"] is True, dry
            if isinstance(dry.get("would_remove"), list):
                for template in templates:
                    assert str(template) in dry["would_remove"], dry
            assert dry.get("removed") == [], dry
        assert tree_signature(templates) == before, "dry-run prune changed owned cache files"

        # A live VM in a separate MICROVM_HOME using a cached template must
        # keep that template intact even when prune runs with the main home.
        assert self.alt_home and self.alt_env
        alt_name = "cache-protected"
        protected_template = templates[0]
        snapshot = protected_template / "snapshot"
        alt_live = False
        try:
            self.ok(
                "vm", "fork", alt_name, "--snapshot", str(snapshot),
                env=self.alt_env, timeout=300, label="vm fork protected",
            )
            alt_live = True
            assert alt_name in self.vm_names(self.alt_env)
            signature = tree_signature([protected_template])
            protected, _ = self.json_cli(
                "cache", "prune", "--older-than", "0", "--apply", "--json",
                env=self.env, timeout=120, label="cache prune --apply with live VM",
            )
            if isinstance(protected, dict):
                assert protected.get("dry_run") is False, protected
                if isinstance(protected.get("removed"), list):
                    assert str(protected_template) not in protected["removed"], protected
                if isinstance(protected.get("in_use"), list):
                    assert str(protected_template) in protected["in_use"], protected
            assert protected_template.exists(), (
                f"prune removed live VM template {protected_template}"
            )
            assert tree_signature([protected_template]) == signature, (
                "prune changed live VM template files"
            )
            alive = self.ok(
                "vm", "exec", alt_name, "--", "/bin/sh", "-c", "printf alive",
                env=self.alt_env, timeout=120, label="vm exec protected",
            )
            assert alive.stdout == "alive", alive.stdout
        finally:
            if alt_live:
                self.ok("vm", "rm", alt_name, env=self.alt_env, timeout=120, label="vm rm protected")
                alt_live = False
                assert self.vm_names(self.alt_env) == [], "protected VM cleanup left sandboxes"

        applied, _ = self.json_cli(
            "cache", "prune", "--older-than", "0", "--apply", "--json",
            env=self.env, timeout=120, label="cache prune --apply",
        )
        if isinstance(applied, dict):
            assert applied.get("dry_run") is False, applied
            if isinstance(applied.get("removed"), list):
                assert applied["removed"], applied
        for template in templates:
            assert not template.exists(), f"cache prune --apply did not remove {template}"
        assert self.project.is_dir(), "cache prune removed the project directory"
        after, _ = self.json_cli("cache", "ls", "--json", timeout=120, label="cache ls after prune")
        assert after == [], f"cache ls --json must be an empty array after pruning: {after!r}"

    def cleanup(self) -> list[str]:
        problems: list[str] = []
        for proc in self.forward_processes:
            try:
                if proc.pid not in self.forward_outputs:
                    self.stop_forward(proc, timeout=5)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"forward cleanup raised: {exc}")
        if self.up_active and self.project and self.project.is_dir():
            try:
                result = self.cli("down", TARGET, "--profile", PROFILE, env=self.env, timeout=180)
                if result.returncode == 0:
                    self.up_active = False
                else:
                    problems.append(f"cleanup down failed: {result.stderr.strip() or result.stdout.strip()}")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"cleanup down raised: {exc}")

        for home, env in ((self.home, self.env), (self.alt_home, self.alt_env)):
            if not home or not env or not home.exists():
                continue
            names: set[str] = set()
            try:
                names.update(self.vm_names(env))
            except Exception:
                pass
            sandboxes = home / "sandboxes"
            if sandboxes.is_dir() and not sandboxes.is_symlink():
                names.update(
                    child.name for child in sandboxes.iterdir()
                    if child.is_dir() and not child.is_symlink()
                )
            for name in sorted(names):
                try:
                    result = self.cli("vm", "rm", name, env=env, timeout=120)
                    if result.returncode != 0:
                        problems.append(
                            f"cleanup vm rm {name} failed: "
                            f"{result.stderr.strip() or result.stdout.strip()}"
                        )
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"cleanup vm rm {name} raised: {exc}")
            if names:
                try:
                    remaining = self.vm_names(env)
                except Exception as exc:  # noqa: BLE001
                    remaining = [f"unverified: {exc}"]
                if remaining:
                    problems.append(f"cleanup left sandboxes in {home}: {remaining}")

        if self.project is not None:
            tag = owned_sandbox_image_tag(self.project)
            try:
                inspect = subprocess.run(
                    ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                    capture_output=True, text=True, timeout=60,
                )
                if inspect.returncode == 0 and inspect.stdout.strip():
                    removed = subprocess.run(
                        ["docker", "image", "rm", tag],
                        capture_output=True, text=True, timeout=120,
                    )
                    if removed.returncode != 0:
                        problems.append(
                            f"could not remove owned image {tag}: "
                            f"{removed.stderr.strip() or removed.stdout.strip()}"
                        )
            except Exception as exc:  # noqa: BLE001
                problems.append(f"owned image cleanup for {tag} raised: {exc}")

        if self.root is not None and self.root.exists():
            if not problems and (
                self.root.parent.resolve() == self.home_dir.resolve()
                and self.root.name.startswith("lp")
                and not self.root.is_symlink()
            ):
                shutil.rmtree(self.root)
            elif problems:
                problems.append(f"preserved private test root for inspection: {self.root}")
            else:
                problems.append(f"refusing unsafe cleanup of unexpected root {self.root}")
        return problems


def preflight(binary: Path) -> None:
    if sys.platform != "linux" or not Path("/dev/kvm").exists():
        raise AssertionError("live test requires Linux with /dev/kvm")
    for tool in ("docker", "mkfs.ext4"):
        if shutil.which(tool) is None:
            raise AssertionError(f"required tool not found: {tool}")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise AssertionError(f"required binary missing or not executable: {binary}")
    for helper in HELPERS:
        path = binary.parent / helper
        if not path.is_file() or not os.access(path, os.X_OK):
            raise AssertionError(f"required sibling helper missing or not executable: {path}")
    image = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", DOCKER_IMAGE],
        capture_output=True, text=True, timeout=60,
    )
    if image.returncode != 0 or not image.stdout.strip().startswith("sha256:"):
        detail = image.stderr.strip() or image.stdout.strip()
        raise AssertionError(
            f"required local Docker image {DOCKER_IMAGE} not found (no pull attempted): {detail}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="?", default=str(DEFAULT_BINARY))
    parser.add_argument("--live", action="store_true", help="run the real KVM/Docker test")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.live:
        print("skip: opt-in live test; pass --live")
        return 0

    binary = Path(args.binary).expanduser().resolve()
    preflight(binary)
    home_value = os.environ.get("HOME", "")
    if not home_value or not Path(home_value).is_dir():
        raise AssertionError("HOME is not set to an existing directory")
    test = LiveProject(binary, Path(home_value).expanduser().resolve())
    error: BaseException | None = None
    try:
        test.root = make_private_root(test.home_dir)
        test.home, test.alt_home = test.root / "m", test.root / "a"
        test.project = test.root / "p"
        for directory in (test.home, test.alt_home, test.project):
            directory.mkdir(mode=0o700)
            os.chmod(directory, 0o700)
        test.env = make_env(test.root, test.home)
        test.alt_env = make_env(test.root, test.alt_home)
        write_fixture(test.project)
        test.run_live()
    except BaseException as exc:
        error = exc
    finally:
        problems = test.cleanup()
    if error is not None:
        if problems:
            print("cleanup problems: " + "; ".join(problems), file=sys.stderr)
        raise error
    if problems:
        raise AssertionError("cleanup failed: " + "; ".join(problems))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"live project test failed: {exc}", file=sys.stderr)
        sys.exit(1)
