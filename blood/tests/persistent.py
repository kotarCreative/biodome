#!/usr/bin/env python3
"""Offline lifecycle tests for the native persistent Firecracker sandbox.

These tests run the real `biodome-sandbox` helper with a scripted sibling
`biodome` host and a validated fixture template. They never start Firecracker,
use /dev/kvm, invoke Docker or touch the user's real MICROVM_HOME.

Usage:
    python3 tests/persistent.py [PATH_TO_BIODOME_SANDBOX]
"""
import base64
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

ROOT = Path(__file__).resolve().parent.parent
SANDBOX = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "bin" / "biodome-sandbox").resolve()
IMAGE_ID = "sha256:" + ("d" * 64)

FAKE_HOST = r'''#!__PY__
import base64
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

LOG = Path(os.environ["PERSIST_TEST_LOG"])
CONTROL = Path(os.environ.get("PERSIST_TEST_CONTROL", ""))


def control():
    if str(CONTROL) and CONTROL.is_file():
        try:
            return json.loads(CONTROL.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def log(entry):
    entry["time"] = time.time()
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def home():
    return Path(os.environ["MICROVM_HOME"])


def vm_dir(name):
    return home() / "sandboxes" / name


cfg = control()
args = sys.argv[1:]
if args and args[0] == "vm":
    args = args[1:]
if not args:
    log({"op": "noop", "argv": sys.argv[1:]})
    sys.exit(0)
sub = args[0]

if sub == "fork":
    if len(args) < 2 or "--snapshot" not in args:
        log({"op": "fork_bad_args", "argv": sys.argv[1:]})
        sys.exit(64)
    name = args[1]
    snapshot = args[args.index("--snapshot") + 1]
    log({"op": "fork", "argv": sys.argv[1:], "name": name, "snapshot": snapshot})
    if cfg.get("check_template_lock"):
        template = str(Path(snapshot).parent)
        fd = os.open(template, os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                log({"op": "template_lock_missing", "template": template})
                sys.exit(90)
            except BlockingIOError:
                log({"op": "template_lock_held", "template": template})
        finally:
            os.close(fd)
    delay = float(cfg.get("fork_delay", 0.0))
    if delay > 0:
        time.sleep(delay)
    fork_exit = int(cfg.get("fork_exit", 0))
    if fork_exit and not cfg.get("fork_create_on_fail", False):
        sys.exit(fork_exit)
    directory = vm_dir(name)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    (directory / "vsock.sock").write_text("fake vsock\n", encoding="utf-8")
    pidfile = directory / ".test.pid"
    if pidfile.exists():
        pid = int(pidfile.read_text(encoding="utf-8").strip())
    else:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        pid = child.pid
        pidfile.write_text(str(pid), encoding="utf-8")
    meta = {
        "name": name,
        "pid": pid,
        "vsock": str(directory / "vsock.sock"),
        "api": str(directory / "api.sock"),
        "mem_mib": 4096,
        "vcpus": 2,
        "image": "",
        "rootfs": "",
        "snapshot": snapshot,
        "ready_ms": 12,
        "created_at": "2026-01-01T00:00:00Z",
        "ingress": [],
    }
    temp = directory / "vm.json.tmp"
    temp.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    os.replace(temp, directory / "vm.json")
    sys.exit(fork_exit)

if sub == "rm":
    if len(args) < 2:
        log({"op": "rm_bad_args", "argv": sys.argv[1:]})
        sys.exit(64)
    name = args[1]
    log({"op": "rm", "argv": sys.argv[1:], "name": name})
    if cfg.get("rm_fail"):
        sys.exit(int(cfg.get("rm_fail", 1)))
    directory = vm_dir(name)
    if directory.exists():
        meta_path = directory / "vm.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                pid = int(meta.get("pid", 0))
                if pid > 1:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            except Exception:
                pass
        pidfile = directory / ".test.pid"
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text(encoding="utf-8").strip()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
        shutil.rmtree(directory, ignore_errors=True)
    sys.exit(0)

if sub == "exec":
    if len(args) < 2 or "--" not in args:
        log({"op": "exec_bad_args", "argv": sys.argv[1:]})
        sys.exit(64)
    name = args[1]
    sep = args.index("--")
    before = args[1:sep]
    command = args[sep + 1:]
    user = ""
    cwd = ""
    envs = []
    timeout = ""
    i = 0
    while i < len(before):
        arg = before[i]
        if arg == "--user" and i + 1 < len(before):
            user = before[i + 1]
            i += 2
        elif arg == "--cwd" and i + 1 < len(before):
            cwd = before[i + 1]
            i += 2
        elif arg == "--env" and i + 1 < len(before):
            envs.append(before[i + 1])
            i += 2
        elif arg == "--timeout-ms" and i + 1 < len(before):
            timeout = before[i + 1]
            i += 2
        else:
            i += 1
    log({
        "op": "exec",
        "argv": sys.argv[1:],
        "name": name,
        "user": user,
        "cwd": cwd,
        "env": envs,
        "timeout": timeout,
        "command": command,
    })
    joined = " ".join(command)
    if "biodome-process" in command:
        match = cfg.get("fail_start_match")
        if match and match in joined:
            sys.exit(int(cfg.get("fail_start_exit", 1)))
        sys.exit(int(cfg.get("start_exit", 0)))
    if command and command[0] == "biodome-test-exec":
        if cfg.get("exec_stdout_b64"):
            sys.stdout.buffer.write(base64.b64decode(cfg["exec_stdout_b64"]))
            sys.stdout.buffer.flush()
        if cfg.get("exec_stderr_b64"):
            sys.stderr.buffer.write(base64.b64decode(cfg["exec_stderr_b64"]))
            sys.stderr.buffer.flush()
        sys.exit(int(cfg.get("exec_exit", 0)))
    match = cfg.get("fail_health_match")
    if match and match in joined:
        sys.exit(int(cfg.get("fail_health_exit", 1)))
    sys.exit(int(cfg.get("health_exit", 0)))

log({"op": sub, "argv": sys.argv[1:]})
sys.exit(0)
'''

FAKE_RENDER = r'''#!__PY__
import os
from pathlib import Path
import sys

out = Path(sys.argv[3])
out.mkdir(parents=True, exist_ok=True)
(out / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
(out / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
log = os.environ.get("PERSIST_TEST_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        import json
        handle.write(json.dumps({"op": "render", "argv": sys.argv[1:], "time": __import__("time").time()}) + "\n")
'''

FAKE_DOCKER = r'''#!__PY__
import json
import os
import sys
import time

args = sys.argv[1:]
log = os.environ.get("PERSIST_TEST_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"op": "docker", "argv": args, "time": time.time()}) + "\n")
if "image" in args and "inspect" in args:
    sys.stdout.write(os.environ.get("PERSIST_TEST_IMAGE_ID", "") + "\n")
    sys.exit(0)
if "config" in args:
    sys.stdout.write("fake-app:latest\n")
    sys.exit(0)
sys.exit(0)
'''

FAKE_IMAGES = r'''#!__PY__
import hashlib
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
if not args or args[0] not in ("key", "prepare"):
    sys.stderr.write("fake images expected key or prepare\n")
    sys.exit(64)
log = os.environ.get("PERSIST_TEST_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"op": "images", "argv": args, "time": __import__("time").time()}) + "\n")
if args[0] == "key":
    exit_code = os.environ.get("PERSIST_TEST_KEY_EXIT")
    if exit_code is not None:
        sys.exit(int(exit_code))
    override = os.environ.get("PERSIST_TEST_KEY_OUTPUT")
    if override is not None:
        sys.stdout.write(override)
        sys.stdout.flush()
        sys.exit(0)
    image_id = args[1]
    key = hashlib.sha256((image_id + "\n" + " ".join(args[2:])).encode("utf-8")).hexdigest()[:32]
    sys.stdout.write(key + "\n")
    sys.exit(0)
image_id = args[1]
template = Path(args[2])
template.mkdir(parents=True, exist_ok=True)
os.chmod(template, 0o700)
snap = template / "snapshot"
snap.mkdir(exist_ok=True)
os.chmod(snap, 0o700)
rootfs = b"fake rootfs image\n"
vmstate = b"fake vmstate\n"
mem = b"fake memory\n"
(template / "rootfs.ext4").write_bytes(rootfs)
(snap / "snapshot.vmstate").write_bytes(vmstate)
(snap / "snapshot.mem").write_bytes(mem)
fields = {
    "format_version": 1,
    "snapshot_format": "firecracker-full-v1",
    "digest": image_id,
    "mem_mib": 4096,
    "vcpus": 2,
    "agent_sha256": "a" * 64,
    "init_sha256": "b" * 64,
    "loader_sha256": "c" * 64,
    "libc_sha256": "d" * 64,
    "kernel_sha256": "e" * 64,
    "firecracker_sha256": "f" * 64,
    "rootfs_bytes": len(rootfs),
    "snapshot_vmstate_bytes": len(vmstate),
    "snapshot_mem_bytes": len(mem),
}
canon = (
    "biodome-images-identity-v1\n"
    f"format_version={fields['format_version']}\n"
    f"snapshot_format={fields['snapshot_format']}\n"
    f"digest={fields['digest']}\n"
    f"mem_mib={fields['mem_mib']}\n"
    f"vcpus={fields['vcpus']}\n"
    f"agent_sha256={fields['agent_sha256']}\n"
    f"init_sha256={fields['init_sha256']}\n"
    f"loader_sha256={fields['loader_sha256']}\n"
    f"libc_sha256={fields['libc_sha256']}\n"
    f"kernel_sha256={fields['kernel_sha256']}\n"
    f"firecracker_sha256={fields['firecracker_sha256']}\n"
).encode("utf-8")
fields["identity_sha256"] = hashlib.sha256(canon).hexdigest()
(template / "identity.json").write_text(json.dumps(fields) + "\n", encoding="utf-8")
sys.exit(0)
'''

FAKE_FORWARD = r'''#!__PY__
import json
import os
from pathlib import Path
import signal
import sys
import time

LOG = Path(os.environ["PERSIST_TEST_LOG"])
CONTROL = Path(os.environ.get("PERSIST_TEST_CONTROL", ""))


def cfg():
    if str(CONTROL) and CONTROL.is_file():
        try:
            return json.loads(CONTROL.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def log(entry):
    entry["time"] = time.time()
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def stop(signum, _frame):
    log({"op": "forward_signal", "signal": signum, "pid": os.getpid()})
    sys.exit(128 + signum)


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
log({"op": "forward", "argv": sys.argv[1:], "pid": os.getpid(), "ppid": os.getppid()})
delay = float(cfg().get("forward_delay", 0.0))
if delay > 0:
    time.sleep(delay)
log({"op": "forward_exit", "pid": os.getpid()})
sys.exit(0)
'''


def temp_parent():
    for candidate in ("/tmp/opencode", os.environ.get("TMPDIR"), tempfile.gettempdir()):
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_dir() and os.access(path, os.W_OK):
            return str(path)
    raise AssertionError("no writable temporary directory")


def write_executable(path, source):
    path.write_text(source.replace("__PY__", sys.executable), encoding="utf-8")
    path.chmod(0o755)
    return path


def json_string(value):
    if isinstance(value, Path):
        value = str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_array(values):
    return "[" + ",".join(json_string(v) for v in values) + "]"


def plan_content_key(plan, project_root):
    project_root = str(project_root)
    out = "biodome-sandbox-config-v1\n"
    out += str(project_root) + "\n"
    out += json_string(plan["project"]) + "\n"
    out += json_string(plan["target"]) + "\n"
    out += json_string(plan["runtime"]) + "\n"
    out += json_string(plan["profile"]) + "\n"
    out += "env|"
    for key, value in plan["env"].items():
        out += json_string(key) + "=" + json_string(value) + ";"
    out += "recipes|"
    for name, recipe in plan["recipes"].items():
        out += json_string(name) + "=" + json_string(recipe["source"]) + ";"
    out += "processes|"
    for name, proc in plan["processes"].items():
        out += (
            json_string(name)
            + ":"
            + json_array(proc["command"])
            + ":"
            + str(proc["port"])
            + ":"
            + json_string(proc["health"])
            + ";"
        )
    return hashlib.sha256(out.encode("utf-8")).hexdigest()[:32]


def fake_template_key(image_id):
    return hashlib.sha256((image_id + "\n--mem 4096 --vcpu 2").encode("utf-8")).hexdigest()[:32]


def write_template(template, plan, project_root, digest=None):
    project_root = str(project_root)
    template.mkdir(parents=True, exist_ok=True)
    os.chmod(template, 0o700)
    snap = template / "snapshot"
    snap.mkdir(exist_ok=True)
    os.chmod(snap, 0o700)
    rootfs = b"rootfs fixture\n"
    vmstate = b"vmstate fixture\n"
    mem = b"mem fixture\n"
    (template / "rootfs.ext4").write_bytes(rootfs)
    (snap / "snapshot.vmstate").write_bytes(vmstate)
    (snap / "snapshot.mem").write_bytes(mem)
    fields = {
        "format_version": 1,
        "snapshot_format": "firecracker-full-v1",
        "digest": digest or ("sha256:" + "a" * 64),
        "mem_mib": 4096,
        "vcpus": 2,
        "agent_sha256": "1" * 64,
        "init_sha256": "2" * 64,
        "loader_sha256": "3" * 64,
        "libc_sha256": "4" * 64,
        "kernel_sha256": "5" * 64,
        "firecracker_sha256": "6" * 64,
        "rootfs_bytes": len(rootfs),
        "snapshot_vmstate_bytes": len(vmstate),
        "snapshot_mem_bytes": len(mem),
    }
    canon = (
        "biodome-images-identity-v1\n"
        f"format_version={fields['format_version']}\n"
        f"snapshot_format={fields['snapshot_format']}\n"
        f"digest={fields['digest']}\n"
        f"mem_mib={fields['mem_mib']}\n"
        f"vcpus={fields['vcpus']}\n"
        f"agent_sha256={fields['agent_sha256']}\n"
        f"init_sha256={fields['init_sha256']}\n"
        f"loader_sha256={fields['loader_sha256']}\n"
        f"libc_sha256={fields['libc_sha256']}\n"
        f"kernel_sha256={fields['kernel_sha256']}\n"
        f"firecracker_sha256={fields['firecracker_sha256']}\n"
    ).encode("utf-8")
    fields["identity_sha256"] = hashlib.sha256(canon).hexdigest()
    (template / "identity.json").write_text(json.dumps(fields) + "\n", encoding="utf-8")
    config_key = plan_content_key(plan, project_root)
    metadata = {
        "format_version": 1,
        "project": plan["project"],
        "target": plan["target"],
        "runtime": plan["runtime"],
        "profile": plan["profile"],
        "project_root": project_root,
        "config_key": config_key,
        "image_id": fields["digest"],
        "mem_mib": 4096,
        "vcpus": 2,
    }
    meta_path = template / f".biodome-sandbox-config-{config_key}.json"
    meta_path.write_text(json.dumps(metadata) + "\n", encoding="utf-8")
    os.chmod(meta_path, 0o600)
    return template


def base_plan(project="demo", target="sandbox", profile="qa", action="", command=None, requires=None):
    return {
        "project": project,
        "target": target,
        "runtime": "firecracker",
        "profile": profile,
        "env": {"QA_MODE": "test", "SECRET_TOKEN": "profile-value"},
        "recipes": {"node": {"source": "biodome/node@22"}},
        "processes": {
            "postgres": {
                "command": ["/usr/local/bin/biodome-postgres", "-D", "/tmp/biodome-postgres"],
                "port": 5432,
                "health": "pg_isready -q -h 127.0.0.1 -p 5432 -U postgres -d postgres",
            },
            "redis": {
                "command": ["/usr/local/bin/biodome-redis"],
                "port": 6379,
                "health": "redis-cli -h 127.0.0.1 -p 6379 ping | grep -qx PONG",
            },
            "web": {
                "command": ["node", "server.js"],
                "port": 3000,
                "health": "http://localhost:3000/",
            },
        },
        "action": action,
        "command": list(command) if command is not None else [],
        "outputs": [],
        "requires": list(requires) if requires is not None else [],
        "timeout": "5s",
        "cleanup": "always",
        "input": {},
    }


class PersistentLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SANDBOX.is_file():
            raise AssertionError(
                f"missing sandbox binary: {SANDBOX}; run `make -C blood docker-sandbox`"
            )

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bdper-", dir=temp_parent()))
        self.addCleanup(self.cleanup)
        self.runtime = self.tmp / "runtime"
        self.project = self.tmp / "project"
        self.output = self.tmp / "output"
        self.home = self.tmp / "home"
        self.scratch = self.tmp / "scratch"
        for directory in (self.runtime, self.project, self.output, self.home, self.scratch):
            directory.mkdir()
            os.chmod(directory, 0o700)
        sandbox = self.runtime / "biodome-sandbox"
        shutil.copy2(SANDBOX, sandbox)
        sandbox.chmod(0o755)
        self.host = write_executable(self.runtime / "biodome", FAKE_HOST)
        self.forward = write_executable(self.runtime / "biodome-forward", FAKE_FORWARD)
        write_executable(self.runtime / "biodome-render", FAKE_RENDER)
        write_executable(self.runtime / "biodome-images", FAKE_IMAGES)
        write_executable(self.runtime / "docker", FAKE_DOCKER)
        self.log = self.tmp / "host.log"
        self.control_path = self.tmp / "control.json"
        self.set_control()
        self.plan_path = self.project / "plan.json"
        self.plan = base_plan()
        self.write_plan(self.plan)
        self.template = write_template(self.tmp / "template", self.plan, self.project)
        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith(("BIODOME_", "PERSIST_TEST_")):
                self.env.pop(key)
        self.env.update({
            "MICROVM_HOME": str(self.home),
            "TMPDIR": str(self.scratch),
            "PERSIST_TEST_LOG": str(self.log),
            "PERSIST_TEST_CONTROL": str(self.control_path),
            "PERSIST_TEST_IMAGE_ID": IMAGE_ID,
            "PATH": f"{self.runtime}:{self.env.get('PATH', '/usr/bin:/bin')}",
            "BIODOME_TEMPLATE": str(self.template),
        })

    def cleanup(self):
        # Kill any fake sleeper left in the private test home.
        for pidfile in self.tmp.rglob(".test.pid"):
            try:
                pid = int(pidfile.read_text(encoding="utf-8").strip())
                os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass
        for meta in self.tmp.rglob("vm.json"):
            try:
                pid = int(json.loads(meta.read_text(encoding="utf-8")).get("pid", 0))
                os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError, TypeError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_control(self, **updates):
        control = {
            "check_template_lock": False,
            "fork_delay": 0.0,
            "fork_exit": 0,
            "fork_create_on_fail": False,
            "rm_fail": 0,
            "start_exit": 0,
            "health_exit": 0,
            "forward_delay": 0.0,
        }
        control.update(updates)
        self.control_path.write_text(json.dumps(control), encoding="utf-8")

    def write_plan(self, plan):
        self.plan_path.write_text(json.dumps(plan, separators=(",", ":")) + "\n", encoding="utf-8")

    def run_sandbox(self, verb, *extra, env_extra=None, timeout=30):
        env = self.env.copy()
        if env_extra:
            for key, value in env_extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = str(value)
        argv = [
            str(self.runtime / "biodome-sandbox"),
            verb,
            str(self.plan_path),
            str(self.project),
            str(self.output),
            *extra,
        ]
        return subprocess.run(
            argv,
            cwd=self.project,
            env=env,
            capture_output=True,
            timeout=timeout,
        )

    def events(self):
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def op_events(self, op):
        return [event for event in self.events() if event.get("op") == op]

    def status(self):
        result = self.run_sandbox("status")
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(result.stderr, b"", result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, result.stdout)
        return json.loads(lines[0].decode("utf-8"))

    def marker_files(self):
        return sorted((self.home / "biodome-sandbox" / "projects").glob("*.json"))

    def marker_for(self, name):
        for path in self.marker_files():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("name") == name:
                return path, data
        self.fail(f"ownership marker for {name} not found")

    def sandbox_dir(self, name):
        return self.home / "sandboxes" / name

    def start_events(self):
        return [
            event for event in self.op_events("exec")
            if "biodome-process" in event.get("command", [])
        ]

    def health_events(self):
        return [
            event for event in self.op_events("exec")
            if "biodome-process" not in event.get("command", [])
            and not (event.get("command") and event["command"][0] == "biodome-test-exec")
        ]

    def test_up_starts_services_first_waits_health_and_is_idempotent(self):
        result = self.run_sandbox("up")
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

        forks = self.op_events("fork")
        self.assertEqual(len(forks), 1, forks)
        self.assertEqual(forks[0]["snapshot"], str(self.template / "snapshot"))
        self.assertEqual(forks[0]["name"], self.status()["name"])
        self.assertEqual(self.op_events("images"), [], "pinned template lookup must not rebuild")

        status = self.status()
        self.assertEqual(status["status"], "running")
        self.assertTrue(status["running"])
        self.assertTrue(status["present"])
        self.assertTrue(status["owned"])
        self.assertEqual(status["phase"], "ready")
        name = status["name"]
        marker_path, marker = self.marker_for(name)
        self.assertEqual(marker["phase"], "ready")
        self.assertEqual(marker["project"], "demo")
        self.assertEqual(marker["target"], "sandbox")
        self.assertEqual(marker["profile"], "qa")
        self.assertEqual(marker["project_root"], str(self.project))
        self.assertEqual(marker["snapshot"], str(self.template / "snapshot"))
        self.assertEqual(marker_path.stat().st_mode & 0o077, 0)
        self.assertEqual(marker_path.stat().st_uid, os.geteuid())
        for directory in (
            self.home / "biodome-sandbox",
            self.home / "biodome-sandbox" / "projects",
            self.home / "biodome-sandbox" / "locks",
        ):
            self.assertEqual(directory.stat().st_mode & 0o077, 0)
        self.assertTrue((self.sandbox_dir(name) / "vm.json").is_file())

        execs = self.op_events("exec")
        starts = self.start_events()
        healths = self.health_events()
        self.assertEqual(len(starts), 3, starts)
        self.assertEqual(len(healths), 3, healths)
        start_pg = next(i for i, e in enumerate(execs) if "biodome-postgres" in " ".join(e["command"]))
        start_redis = next(i for i, e in enumerate(execs) if "biodome-redis" in " ".join(e["command"]))
        start_web = next(i for i, e in enumerate(execs) if "server.js" in " ".join(e["command"]))
        health_pg = next(i for i, e in enumerate(execs) if "pg_isready" in " ".join(e["command"]))
        health_redis = next(i for i, e in enumerate(execs) if "redis-cli" in " ".join(e["command"]))
        health_web = next(i for i, e in enumerate(execs) if "localhost:3000" in " ".join(e["command"]))
        self.assertLess(start_pg, health_pg)
        self.assertLess(health_pg, start_redis)
        self.assertLess(start_redis, health_redis)
        self.assertLess(health_redis, start_web)
        self.assertLess(start_web, health_web)
        for event in starts:
            self.assertEqual(event["user"], "biodome")
            self.assertEqual(event["cwd"], "/workspace")
            self.assertIn("QA_MODE=test", event["env"])
            self.assertIn("SECRET_TOKEN=profile-value", event["env"])
        for event in healths:
            self.assertEqual(event["user"], "biodome")
            self.assertEqual(event["cwd"], "/workspace")

        # A healthy repeat is a no-op: no extra fork or process starts.
        before_events = len(self.events())
        repeat = self.run_sandbox("up")
        self.assertEqual(repeat.returncode, 0, repeat.stderr.decode("utf-8", "replace"))
        self.assertEqual(repeat.stdout, b"")
        self.assertEqual(len(self.op_events("fork")), 1)
        self.assertEqual(len(self.start_events()), 3)
        self.assertGreaterEqual(len(self.events()), before_events)
        self.assertEqual(self.status()["pid"], status["pid"])

        down = self.run_sandbox("down")
        self.assertEqual(down.returncode, 0, down.stderr.decode("utf-8", "replace"))
        self.assertFalse(self.sandbox_dir(name).exists())
        self.assertFalse(marker_path.exists())
        again = self.run_sandbox("down")
        self.assertEqual(again.returncode, 0, again.stderr.decode("utf-8", "replace"))
        self.assertFalse(self.sandbox_dir(name).exists())

    def test_failed_startup_rolls_back_and_allows_retry(self):
        self.set_control(fail_start_match="/usr/local/bin/biodome-redis", fail_start_exit=23)
        failed = self.run_sandbox("up")
        self.assertEqual(failed.returncode, 23, failed.stderr.decode("utf-8", "replace"))
        self.assertEqual(self.marker_files(), [])
        self.assertEqual(list((self.home / "sandboxes").glob("*")) if (self.home / "sandboxes").exists() else [], [])
        self.assertTrue(self.op_events("rm"), "rollback did not remove the failed VM")

        # Failure after the fork created metadata must also roll back.
        self.log.unlink(missing_ok=True)
        self.set_control(fork_exit=19, fork_create_on_fail=True)
        failed_fork = self.run_sandbox("up")
        self.assertEqual(failed_fork.returncode, 19, failed_fork.stderr.decode("utf-8", "replace"))
        self.assertEqual(self.marker_files(), [])
        self.assertEqual(list((self.home / "sandboxes").glob("*")) if (self.home / "sandboxes").exists() else [], [])
        self.assertTrue(self.op_events("rm"))

        # Health readiness failure rolls back too.
        self.log.unlink(missing_ok=True)
        self.set_control(fail_health_match="pg_isready", fail_health_exit=127)
        failed_health = self.run_sandbox("up")
        self.assertNotEqual(failed_health.returncode, 0)
        self.assertEqual(self.marker_files(), [])
        self.assertEqual(list((self.home / "sandboxes").glob("*")) if (self.home / "sandboxes").exists() else [], [])

        self.set_control()
        recovered = self.run_sandbox("up")
        self.assertEqual(recovered.returncode, 0, recovered.stderr.decode("utf-8", "replace"))
        status = self.status()
        self.assertEqual(status["status"], "running")
        self.assertTrue(self.marker_for(status["name"])[0].is_file())

    def test_status_reports_stopped_and_detects_dead_process(self):
        before = self.status()
        self.assertEqual(before["status"], "stopped")
        self.assertFalse(before["running"])
        self.assertFalse(before["present"])
        self.assertFalse(before["owned"])

        self.assertEqual(self.run_sandbox("up").returncode, 0)
        running = self.status()
        self.assertEqual(running["status"], "running")
        self.assertTrue(running["running"])
        self.assertGreater(running["pid"], 1)
        self.assertEqual(running["name"], self.marker_for(running["name"])[1]["name"])

        os.kill(running["pid"], signal.SIGKILL)
        for _ in range(50):
            if self.status()["running"] is False:
                break
            time.sleep(0.05)
        stopped = self.status()
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse(stopped["running"])
        self.assertTrue(stopped["present"])
        self.assertTrue(stopped["owned"])
        # An unhealthy/dead owned VM is removed and replaced on the next up.
        self.set_control()
        self.assertEqual(self.run_sandbox("up").returncode, 0)
        self.assertTrue(self.status()["running"])
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_down_is_scoped_and_refuses_foreign_or_mismatched_state(self):
        template_b = write_template(self.tmp / "template-b", base_plan(project="other"), self.tmp / "other-project")
        other = self.tmp / "other-project"
        other.mkdir(mode=0o700)
        plan_b = base_plan(project="other")
        plan_b_path = other / "plan.json"
        plan_b_path.write_text(json.dumps(plan_b, separators=(",", ":")) + "\n", encoding="utf-8")
        output_b = self.tmp / "output-b"
        output_b.mkdir(mode=0o700)
        env_b = self.env.copy()
        env_b["BIODOME_TEMPLATE"] = str(template_b)

        up_a = self.run_sandbox("up")
        self.assertEqual(up_a.returncode, 0, up_a.stderr.decode("utf-8", "replace"))
        name_a = self.status()["name"]
        up_b = subprocess.run(
            [str(self.runtime / "biodome-sandbox"), "up", str(plan_b_path), str(other), str(output_b)],
            cwd=other,
            env=env_b,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(up_b.returncode, 0, up_b.stderr.decode("utf-8", "replace"))
        status_b = subprocess.run(
            [str(self.runtime / "biodome-sandbox"), "status", str(plan_b_path), str(other), str(output_b)],
            cwd=other,
            env=env_b,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(status_b.returncode, 0, status_b.stderr.decode("utf-8", "replace"))
        name_b = json.loads(status_b.stdout.decode())["name"]
        self.assertNotEqual(name_a, name_b)
        self.assertTrue(self.sandbox_dir(name_a).is_dir())
        self.assertTrue(self.sandbox_dir(name_b).is_dir())

        down_b = subprocess.run(
            [str(self.runtime / "biodome-sandbox"), "down", str(plan_b_path), str(other), str(output_b)],
            cwd=other,
            env=env_b,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(down_b.returncode, 0, down_b.stderr.decode("utf-8", "replace"))
        self.assertFalse(self.sandbox_dir(name_b).exists())
        self.assertTrue(self.sandbox_dir(name_a).is_dir())
        self.assertTrue(self.sandbox_dir(name_a).is_dir())
        self.assertEqual(self.status()["status"], "running")

        # Tampering with the marker must prevent deletion of the VM.
        marker_path, marker = self.marker_for(name_a)
        original = marker_path.read_text(encoding="utf-8")
        tampered = dict(marker, project_root="/different/project")
        marker_path.write_text(json.dumps(tampered), encoding="utf-8")
        os.chmod(marker_path, 0o600)
        refused = self.run_sandbox("down")
        self.assertNotEqual(refused.returncode, 0)
        self.assertTrue(self.sandbox_dir(name_a).is_dir())
        marker_path.write_text(original, encoding="utf-8")
        os.chmod(marker_path, 0o600)

        # A host sandbox without our ownership marker is never removed.
        foreign_plan = base_plan(project="foreign")
        foreign_root = self.tmp / "foreign-root"
        foreign_root.mkdir(mode=0o700)
        foreign_plan_path = foreign_root / "plan.json"
        foreign_plan_path.write_text(json.dumps(foreign_plan, separators=(",", ":")) + "\n", encoding="utf-8")
        foreign_out = self.tmp / "foreign-out"
        foreign_out.mkdir(mode=0o700)
        env_foreign = self.env.copy()
        env_foreign["BIODOME_TEMPLATE"] = str(write_template(self.tmp / "template-foreign", foreign_plan, foreign_root))
        # Discover deterministic name by starting an owned status (no marker needed).
        probe = subprocess.run(
            [str(self.runtime / "biodome-sandbox"), "status", str(foreign_plan_path), str(foreign_root), str(foreign_out)],
            cwd=foreign_root,
            env=env_foreign,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr.decode("utf-8", "replace"))
        foreign_name = json.loads(probe.stdout.decode())["name"]
        foreign_dir = self.sandbox_dir(foreign_name)
        foreign_dir.mkdir(parents=True, mode=0o700)
        os.chmod(foreign_dir, 0o700)
        foreign_down = subprocess.run(
            [str(self.runtime / "biodome-sandbox"), "down", str(foreign_plan_path), str(foreign_root), str(foreign_out)],
            cwd=foreign_root,
            env=env_foreign,
            capture_output=True,
            timeout=30,
        )
        self.assertNotEqual(foreign_down.returncode, 0)
        self.assertTrue(foreign_dir.is_dir())

        self.assertEqual(self.run_sandbox("down").returncode, 0)
        self.assertFalse(self.sandbox_dir(name_a).exists())

    def test_exec_preserves_bytes_exit_and_profile_env(self):
        missing = self.run_sandbox("exec", "--", "biodome-test-exec")
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, b"")

        self.assertEqual(self.run_sandbox("up").returncode, 0)
        stdout_bytes = b"\x00\xffhello\n"
        stderr_bytes = b"\x01boom\xfe"
        self.set_control(
            exec_stdout_b64=base64.b64encode(stdout_bytes).decode("ascii"),
            exec_stderr_b64=base64.b64encode(stderr_bytes).decode("ascii"),
            exec_exit=7,
        )
        result = self.run_sandbox("exec", "--", "biodome-test-exec", "arg-one")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, stdout_bytes)
        self.assertEqual(result.stderr, stderr_bytes)
        exec_events = [
            event for event in self.op_events("exec")
            if event.get("command") and event["command"][0] == "biodome-test-exec"
        ]
        self.assertEqual(len(exec_events), 1, exec_events)
        event = exec_events[0]
        self.assertEqual(event["user"], "biodome")
        self.assertEqual(event["cwd"], "/workspace")
        self.assertEqual(event["command"], ["biodome-test-exec", "arg-one"])
        self.assertEqual(event["timeout"], "5000")
        self.assertIn("QA_MODE=test", event["env"])
        self.assertIn("SECRET_TOKEN=profile-value", event["env"])
        self.assertNotIn("BIODOME_ACTION_NAME=smoke", event["env"])
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_actions_and_up_hold_shared_template_lock_during_fork(self):
        self.set_control(check_template_lock=True)
        up = self.run_sandbox("up")
        self.assertEqual(up.returncode, 0, up.stderr.decode("utf-8", "replace"))
        self.assertTrue(any(e.get("op") == "template_lock_held" for e in self.events()))
        self.assertFalse(any(e.get("op") == "template_lock_missing" for e in self.events()))
        self.assertEqual(self.run_sandbox("down").returncode, 0)

        self.log.unlink(missing_ok=True)
        action_plan = base_plan(
            action="smoke",
            command=["biodome-test-exec"],
            requires=["web", "redis", "postgres"],
        )
        self.write_plan(action_plan)
        action_template = write_template(self.tmp / "action-template", action_plan, self.project)
        run = self.run_sandbox("run", env_extra={"BIODOME_TEMPLATE": str(action_template)})
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", "replace"))
        self.assertTrue(any(e.get("op") == "template_lock_held" for e in self.events()))
        self.assertFalse(any(e.get("op") == "template_lock_missing" for e in self.events()))
        self.assertEqual(self.status()["status"], "stopped")

    def test_template_lock_verifies_directory_still_exists(self):
        lock_fd = os.open(self.template, os.O_RDONLY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            proc = subprocess.Popen(
                [
                    str(self.runtime / "biodome-sandbox"),
                    "up",
                    str(self.plan_path),
                    str(self.project),
                    str(self.output),
                ],
                cwd=self.project,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                time.sleep(0.3)
                self.assertIsNone(proc.poll(), "up should wait for the template directory lock")
                shutil.rmtree(self.template)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            stdout, stderr = proc.communicate(timeout=15)
            self.assertNotEqual(proc.returncode, 0, stdout + stderr)
            self.assertEqual(self.op_events("fork"), [])
            self.assertEqual(self.marker_files(), [])
        finally:
            try:
                os.close(lock_fd)
            except OSError:
                pass

    def test_action_secrets_pass_names_only_and_never_reach_other_steps(self):
        action_plan = base_plan(
            action="check",
            command=["biodome-test-exec", "action"],
            requires=["web", "redis", "postgres"],
        )
        action_plan["secrets"] = ["API_TOKEN", "QA_KEY"]
        self.write_plan(action_plan)
        secret_values = {
            "API_TOKEN": "literal-api-token-value-must-not-leak",
            "QA_KEY": "qa-secret-value-must-not-leak",
        }
        env_extra = dict(secret_values)
        env_extra["BIODOME_ALLOW_DIRECT_SECRETS"] = "API_TOKEN,QA_KEY"
        result = self.run_sandbox("run", env_extra=env_extra)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        events = self.events()
        serialized = json.dumps(events, sort_keys=True)
        for value in secret_values.values():
            self.assertNotIn(value, serialized)
            self.assertNotIn(value, result.stdout.decode("utf-8", "replace"))
            self.assertNotIn(value, result.stderr.decode("utf-8", "replace"))

        action_events = [
            event for event in self.op_events("exec")
            if event.get("command") and event["command"][0] == "biodome-test-exec"
        ]
        self.assertEqual(len(action_events), 1, action_events)
        argv = action_events[0]["argv"]
        sep = argv.index("--")
        secret_args = [
            (i, argv[i + 1])
            for i in range(sep)
            if argv[i] == "--env-from-host"
        ]
        self.assertEqual(secret_args, [
            (argv.index("--env-from-host"), "API_TOKEN"),
            (argv.index("--env-from-host", argv.index("--env-from-host") + 1), "QA_KEY"),
        ])
        for index, name in secret_args:
            self.assertLess(index + 1, sep)
            self.assertEqual(argv[index], "--env-from-host")
            self.assertTrue(name.startswith("API_") or name.startswith("QA_"))
        self.assertNotIn("API_TOKEN=", " ".join(argv))
        self.assertNotIn("QA_KEY=", " ".join(argv))
        self.assertNotIn("--env-from-host=API_TOKEN", argv)

        for event in self.start_events() + self.health_events():
            self.assertNotIn("--env-from-host", event["argv"])
            self.assertNotIn("API_TOKEN", event["argv"])
            self.assertNotIn("QA_KEY", event["argv"])

        # The template config metadata is independent of secret names.
        metadata_files = list(self.template.glob(".biodome-sandbox-config-*.json"))
        self.assertEqual(len(metadata_files), 1, metadata_files)
        metadata_text = metadata_files[0].read_text(encoding="utf-8")
        self.assertNotIn("API_TOKEN", metadata_text)
        self.assertNotIn("QA_KEY", metadata_text)
        for value in secret_values.values():
            self.assertNotIn(value, metadata_text)

    def test_action_secret_missing_or_empty_fails_before_provisioning(self):
        env_with_secret = {"MISSING_TOKEN": None, "EMPTY_TOKEN": ""}
        for secret, env_value in env_with_secret.items():
            with self.subTest(secret=secret):
                plan = base_plan(action="check", command=["biodome-test-exec"])
                plan["secrets"] = [secret]
                self.write_plan(plan)
                self.log.unlink(missing_ok=True)
                compose = self.output / "compose.yaml"
                compose.unlink(missing_ok=True)
                result = self.run_sandbox(
                    "run",
                    env_extra={
                        "BIODOME_TEMPLATE": None,
                        "BIODOME_ALLOW_DIRECT_SECRETS": secret,
                        secret: env_value,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(secret.encode(), result.stderr)
                self.assertFalse(self.log.exists() and self.events(), self.events())
                self.assertFalse(compose.exists())

    def test_action_secret_injection_requires_exact_worker_allowlist(self):
        def run_denied(label, secrets, allow_value, environment):
            with self.subTest(case=label):
                plan = base_plan(action="check", command=["biodome-test-exec"])
                plan["secrets"] = list(secrets)
                self.write_plan(plan)
                self.log.unlink(missing_ok=True)
                env_extra = {"BIODOME_TEMPLATE": None, "BIODOME_ALLOW_DIRECT_SECRETS": allow_value}
                env_extra.update(environment)
                result = self.run_sandbox("run", env_extra=env_extra)
                self.assertNotEqual(result.returncode, 0, f"case {label} was allowed")
                self.assertFalse(self.log.exists() and self.events(), self.events())

        value = "worker-secret-value-must-not-leak"
        run_denied("default-deny", ["API_TOKEN"], None, {"API_TOKEN": value})
        run_denied("empty-allowlist", ["API_TOKEN"], "", {"API_TOKEN": value})
        run_denied("wildcard", ["API_TOKEN"], "*", {"API_TOKEN": value})
        run_denied("prefix-wildcard", ["API_TOKEN"], "API_*", {"API_TOKEN": value})
        run_denied("prefix-name", ["API_TOKEN"], "API_TOKEN_EXTRA", {"API_TOKEN": value})
        run_denied(
            "not-all-listed",
            ["API_TOKEN", "QA_KEY"],
            "API_TOKEN",
            {"API_TOKEN": value, "QA_KEY": "other-secret-value-must-not-leak"},
        )
        # Profile/plan env must never grant direct secret injection.
        plan = base_plan(action="check", command=["biodome-test-exec"])
        plan["secrets"] = ["API_TOKEN"]
        plan["env"]["BIODOME_ALLOW_DIRECT_SECRETS"] = "API_TOKEN"
        self.write_plan(plan)
        self.log.unlink(missing_ok=True)
        profile_grant = self.run_sandbox(
            "run",
            env_extra={
                "BIODOME_TEMPLATE": None,
                "API_TOKEN": value,
                "BIODOME_ALLOW_DIRECT_SECRETS": None,
            },
        )
        self.assertNotEqual(profile_grant.returncode, 0)
        self.assertIn(b"not permitted", profile_grant.stderr)
        self.assertFalse(self.log.exists() and self.events(), self.events())

        # An allowlist entry is exact, and surrounding whitespace is harmless.
        plan = base_plan(action="check", command=["biodome-test-exec"])
        plan["secrets"] = ["API_TOKEN"]
        self.write_plan(plan)
        allowed = self.run_sandbox(
            "run",
            env_extra={
                "BIODOME_TEMPLATE": None,
                "BIODOME_ALLOW_DIRECT_SECRETS": " QA_KEY , API_TOKEN ",
                "API_TOKEN": value,
            },
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr.decode("utf-8", "replace"))

    def test_secrets_are_ignored_by_persistent_up_and_exec(self):
        plan = base_plan()
        plan["secrets"] = ["API_TOKEN"]
        self.write_plan(plan)
        self.env.pop("API_TOKEN", None)
        up = self.run_sandbox("up")
        self.assertEqual(up.returncode, 0, up.stderr.decode("utf-8", "replace"))
        for event in self.op_events("exec") + self.op_events("fork"):
            self.assertNotIn("--env-from-host", event.get("argv", []))
            self.assertNotIn("API_TOKEN", event.get("argv", []))
        status = self.status()
        name = status["name"]
        marker_text = self.marker_for(name)[0].read_text(encoding="utf-8")
        self.assertNotIn("API_TOKEN", marker_text)
        control = json.loads(self.control_path.read_text(encoding="utf-8"))
        control["exec_exit"] = 0
        self.control_path.write_text(json.dumps(control), encoding="utf-8")
        executed = self.run_sandbox("exec", "--", "biodome-test-exec")
        self.assertEqual(executed.returncode, 0, executed.stderr)
        exec_events = [
            event for event in self.op_events("exec")
            if event.get("command") and event["command"][0] == "biodome-test-exec"
        ]
        self.assertEqual(len(exec_events), 1)
        self.assertNotIn("--env-from-host", exec_events[0]["argv"])
        self.assertNotIn("API_TOKEN", exec_events[0]["argv"])
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_rejects_invalid_secret_declarations(self):
        cases = [
            ["lowertoken"],
            ["TOKEN", "TOKEN"],
            ["PATH"],
            ["BIODOME_TOKEN"],
            ["TOKEN=VALUE"],
            [""],
        ]
        for index, secrets in enumerate(cases):
            with self.subTest(secrets=secrets):
                plan = base_plan(action="check", command=["biodome-test-exec"])
                plan["secrets"] = secrets
                self.write_plan(plan)
                result = self.run_sandbox("run")
                self.assertNotEqual(result.returncode, 0, f"accepted {secrets}")
                self.assertFalse(self.log.exists() and self.events())

    def _forward_args_for(self, *args):
        result = self.run_sandbox("forward", "--", *args)
        return result

    def test_forward_resolves_process_and_ports_and_requires_live_owned_vm(self):
        # No live environment yet.
        missing = self._forward_args_for("web")
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(self.op_events("forward"), [])

        self.assertEqual(self.run_sandbox("up").returncode, 0)
        status = self.status()
        name = status["name"]
        expected_socket = str(self.sandbox_dir(name) / "vsock.sock")

        default = self._forward_args_for("web")
        self.assertEqual(default.returncode, 0, default.stderr.decode("utf-8", "replace"))
        forwards = self.op_events("forward")
        self.assertEqual(len(forwards), 1, forwards)
        self.assertEqual(forwards[0]["argv"], [expected_socket, "3000", "3000"])

        explicit = self._forward_args_for("web", "4123")
        self.assertEqual(explicit.returncode, 0, explicit.stderr.decode("utf-8", "replace"))
        forwards = self.op_events("forward")
        self.assertEqual(len(forwards), 2, forwards)
        self.assertEqual(forwards[-1]["argv"], [expected_socket, "3000", "4123"])

        # Boundary host ports.
        for port in ("1024", "65535"):
            result = self._forward_args_for("web", port)
            self.assertEqual(result.returncode, 0, (port, result.stderr))
        for bad in ("0", "1023", "65536", "abc", "1.5", "-1", "", "999999999999999999999"):
            before = len(self.op_events("forward"))
            result = self._forward_args_for("web", bad)
            self.assertNotEqual(result.returncode, 0, f"accepted host port {bad!r}")
            self.assertEqual(len(self.op_events("forward")), before)

        # Unknown and reserved service processes are refused.
        before = len(self.op_events("forward"))
        for process in ("unknown", "postgres", "redis"):
            result = self._forward_args_for(process)
            self.assertNotEqual(result.returncode, 0, f"forwarded {process}")
            self.assertEqual(len(self.op_events("forward")), before)

        # Invalid guest ports (reserved range, out of range) are refused.
        for port in (5000, 5001, 5002, 0, 65536, 80):
            plan = base_plan()
            plan["processes"]["web"]["port"] = port
            self.write_plan(plan)
            before = len(self.op_events("forward"))
            if port == 80:
                no_host = self._forward_args_for("web")
                self.assertNotEqual(no_host.returncode, 0)
                self.assertEqual(len(self.op_events("forward")), before)
                explicit_host = self._forward_args_for("web", "8080")
                self.assertEqual(explicit_host.returncode, 0, explicit_host.stderr)
                self.assertEqual(self.op_events("forward")[-1]["argv"][1:], ["80", "8080"])
            else:
                result = self._forward_args_for("web", "9000")
                self.assertNotEqual(result.returncode, 0, f"accepted guest port {port}")
                self.assertEqual(len(self.op_events("forward")), before)

        # Restore the valid plan and verify ownership markers are required.
        self.write_plan(self.plan)
        marker_path = self.marker_for(name)[0]
        original = marker_path.read_text(encoding="utf-8")
        tampered = dict(json.loads(original), project_root="/not/this/project")
        marker_path.write_text(json.dumps(tampered), encoding="utf-8")
        os.chmod(marker_path, 0o600)
        before = len(self.op_events("forward"))
        refused = self._forward_args_for("web")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(len(self.op_events("forward")), before)
        marker_path.write_text(original, encoding="utf-8")
        os.chmod(marker_path, 0o600)

        self.assertEqual(self.run_sandbox("down").returncode, 0)
        after_down = self._forward_args_for("web")
        self.assertNotEqual(after_down.returncode, 0)

    def test_forward_does_not_fall_back_to_PATH(self):
        self.assertEqual(self.run_sandbox("up").returncode, 0)
        backup = self.forward.with_name("biodome-forward.saved")
        self.forward.rename(backup)
        path_dir = self.tmp / "pathdir"
        path_dir.mkdir(mode=0o700)
        path_forward = write_executable(
            path_dir / "biodome-forward",
            "#!/usr/bin/env python3\nimport os, pathlib, sys\n"
            "p = pathlib.Path(os.environ['PERSIST_TEST_LOG'])\n"
            "p.write_text('PATH_FALLBACK\\n', encoding='utf-8')\n"
            "sys.exit(0)\n",
        )
        self.assertTrue(path_forward.is_file())
        try:
            result = self.run_sandbox(
                "forward", "--", "web",
                env_extra={"PATH": f"{path_dir}:{self.env['PATH']}"},
            )
            self.assertNotEqual(result.returncode, 0)
            text = self.log.read_text(encoding="utf-8") if self.log.exists() else ""
            self.assertNotIn("PATH_FALLBACK", text)
        finally:
            backup.rename(self.forward)
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_down_works_during_forward_and_signals_stop_relay(self):
        self.assertEqual(self.run_sandbox("up").returncode, 0)
        name = self.status()["name"]
        self.set_control(forward_delay=10.0)
        proc = subprocess.Popen(
            [
                str(self.runtime / "biodome-sandbox"),
                "forward",
                str(self.plan_path),
                str(self.project),
                str(self.output),
                "--",
                "web",
            ],
            cwd=self.project,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.op_events("forward"):
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(self.op_events("forward"), "fake forward did not start")
            self.assertIsNone(proc.poll(), "forward exited too early")
            forward_pid = self.op_events("forward")[-1]["pid"]
            self.assertEqual(forward_pid, proc.pid, "sandbox did not exec-replace into forward")

            down = self.run_sandbox("down", timeout=10)
            self.assertEqual(down.returncode, 0, down.stderr.decode("utf-8", "replace"))
            self.assertFalse(self.sandbox_dir(name).exists())
            self.assertEqual(self.marker_files(), [])
            self.assertIsNone(proc.poll(), "down should not require killing the forward process")

            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=5)
            self.assertIsNotNone(proc.poll())
            self.assertTrue(any(e.get("op") == "forward_signal" for e in self.events()))
            self.assertFalse(Path(f"/proc/{forward_pid}").exists())
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.communicate(timeout=3)
                except Exception:
                    pass

    def test_concurrent_up_serializes_with_advisory_lock(self):
        self.set_control(fork_delay=0.4)
        argv = [
            str(self.runtime / "biodome-sandbox"),
            "up",
            str(self.plan_path),
            str(self.project),
            str(self.output),
        ]
        first = subprocess.Popen(argv, cwd=self.project, env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        second = subprocess.Popen(argv, cwd=self.project, env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out1, err1 = first.communicate(timeout=20)
        out2, err2 = second.communicate(timeout=20)
        self.assertEqual(first.returncode, 0, err1.decode("utf-8", "replace"))
        self.assertEqual(second.returncode, 0, err2.decode("utf-8", "replace"))
        self.assertEqual(len(self.op_events("fork")), 1, "concurrent up forked twice")
        self.assertEqual(len(self.start_events()), 3, "concurrent up started processes twice")
        self.assertEqual(self.status()["status"], "running")
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_up_prepares_template_when_not_pinned(self):
        env = self.env.copy()
        env.pop("BIODOME_TEMPLATE", None)
        result = subprocess.run(
            [
                str(self.runtime / "biodome-sandbox"),
                "up",
                str(self.plan_path),
                str(self.project),
                str(self.output),
            ],
            cwd=self.project,
            env=env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertTrue((self.output / "compose.yaml").is_file())
        self.assertTrue((self.output / "Dockerfile").is_file())
        ops = [event.get("op") for event in self.events()]
        self.assertIn("render", ops)
        self.assertIn("docker", ops)
        self.assertIn("images", ops)
        image_events = [e for e in self.op_events("images") if e.get("argv")]
        key_events = [e for e in image_events if e["argv"][0] == "key"]
        prepare_events = [e for e in image_events if e["argv"][0] == "prepare"]
        self.assertEqual(len(key_events), 1, image_events)
        self.assertEqual(len(prepare_events), 1, image_events)
        self.assertEqual(key_events[0]["argv"], ["key", IMAGE_ID, "--mem", "4096", "--vcpu", "2"])
        expected_key = fake_template_key(IMAGE_ID)
        expected_template = str(self.scratch / f"biodome-sandbox-{os.geteuid()}" / f"tpl-{expected_key}")
        self.assertEqual(
            prepare_events[0]["argv"],
            ["prepare", IMAGE_ID, expected_template, "--mem", "4096", "--vcpu", "2"],
        )
        forks = self.op_events("fork")
        self.assertEqual(len(forks), 1)
        self.assertEqual(forks[0]["snapshot"], expected_template + "/snapshot")
        self.assertTrue(Path(forks[0]["snapshot"]).parent.is_dir())
        status = self.status()
        self.assertEqual(status["status"], "running")
        self.assertEqual(status["template"], expected_template)

        prepare_count = sum(1 for e in self.events() if e.get("op") in ("render", "images"))
        repeat = subprocess.run(
            [
                str(self.runtime / "biodome-sandbox"),
                "up",
                str(self.plan_path),
                str(self.project),
                str(self.output),
            ],
            cwd=self.project,
            env=env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(repeat.returncode, 0, repeat.stderr.decode("utf-8", "replace"))
        self.assertEqual(
            sum(1 for e in self.events() if e.get("op") in ("render", "images")),
            prepare_count,
            "healthy repeat must not rebuild the template",
        )
        self.assertEqual(len(self.op_events("fork")), 1)
        self.assertEqual(self.run_sandbox("down").returncode, 0)

    def test_rejects_invalid_template_keys_and_accepts_trimmed_valid_key(self):
        base_env = self.env.copy()
        base_env.pop("BIODOME_TEMPLATE", None)
        valid_key = fake_template_key(IMAGE_ID)
        invalid_cases = [
            ("empty", {"PERSIST_TEST_KEY_OUTPUT": ""}),
            ("short", {"PERSIST_TEST_KEY_OUTPUT": "a" * 31 + "\n"}),
            ("long", {"PERSIST_TEST_KEY_OUTPUT": "a" * 33 + "\n"}),
            ("uppercase", {"PERSIST_TEST_KEY_OUTPUT": "A" * 32 + "\n"}),
            ("non-hex", {"PERSIST_TEST_KEY_OUTPUT": "g" * 32 + "\n"}),
            ("multiline", {"PERSIST_TEST_KEY_OUTPUT": "a" * 32 + "\n" + "b" * 32 + "\n"}),
            ("prefixed", {"PERSIST_TEST_KEY_OUTPUT": "tpl-" + "a" * 32 + "\n"}),
            ("key-failed", {"PERSIST_TEST_KEY_OUTPUT": None, "PERSIST_TEST_KEY_EXIT": "7"}),
        ]
        for label, overrides in invalid_cases:
            with self.subTest(case=label):
                self.write_plan(self.plan)
                self.log.unlink(missing_ok=True)
                env = base_env.copy()
                for key, value in overrides.items():
                    if value is None:
                        env.pop(key, None)
                    else:
                        env[key] = value
                result = subprocess.run(
                    [
                        str(self.runtime / "biodome-sandbox"),
                        "up",
                        str(self.plan_path),
                        str(self.project),
                        str(self.output),
                    ],
                    cwd=self.project,
                    env=env,
                    capture_output=True,
                    timeout=30,
                )
                self.assertNotEqual(result.returncode, 0, f"accepted invalid key case {label}")
                image_events = [e for e in self.op_events("images") if e.get("argv")]
                self.assertTrue(any(e["argv"][0] == "key" for e in image_events), image_events)
                self.assertFalse(any(e["argv"][0] == "prepare" for e in image_events), image_events)
                self.assertEqual(self.marker_files(), [])
                self.assertEqual(
                    list((self.home / "sandboxes").glob("*")) if (self.home / "sandboxes").exists() else [],
                    [],
                )

        # Leading/trailing whitespace around a valid key is trimmed.
        self.log.unlink(missing_ok=True)
        env = base_env.copy()
        env["PERSIST_TEST_KEY_OUTPUT"] = "  " + valid_key + "\n"
        trimmed = subprocess.run(
            [
                str(self.runtime / "biodome-sandbox"),
                "up",
                str(self.plan_path),
                str(self.project),
                str(self.output),
            ],
            cwd=self.project,
            env=env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(trimmed.returncode, 0, trimmed.stderr.decode("utf-8", "replace"))
        status = self.status()
        expected_template = str(self.scratch / f"biodome-sandbox-{os.geteuid()}" / f"tpl-{valid_key}")
        self.assertEqual(status["template"], expected_template)
        self.assertEqual(self.run_sandbox("down").returncode, 0)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
