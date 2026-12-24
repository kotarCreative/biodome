#!/usr/bin/env python3
"""Offline native `biodome run` integration checks with a fake Docker CLI."""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "bin" / "biodome").resolve()
ENGINE, RENDER = BINARY.parent / "biodome-engine", BINARY.parent / "biodome-render"
FIXTURE = ROOT / "examples" / "air-sentry" / "biodome.toml"
PACKAGE = '{"name":"air-sentry","private":true,"scripts":{"dev:web":"vite"}}\n'
LOCK = '{"name":"air-sentry","version":"0.0.0","lockfileVersion":3,"requires":true,"packages":{"":{"name":"air-sentry","version":"0.0.0"}}}\n'
FAKE_DOCKER = r'''#!__PY__
import json, os, re, sys
from pathlib import Path
a = sys.argv[1:]
log, cp = Path(os.environ["FAKE_DOCKER_LOG"]), Path(os.environ["FAKE_DOCKER_CONFIG"])
cfg = json.loads(cp.read_text()) if cp.exists() else {}
arts = cfg.get("artifacts", {})
with log.open("a") as f: f.write(json.dumps({"argv": a, "cwd": os.getcwd()}) + "\n")
def out(s, err=False):
    if s: (sys.stderr if err else sys.stdout).write(s)
def art(src, dst):
    key = re.sub(r"^/+workspace/+", "", src.split(":", 1)[-1]).lstrip("/")
    if key not in arts: return False
    p = Path(dst)
    if p.is_dir(): p = p / Path(key).name
    p.parent.mkdir(parents=True, exist_ok=True)
    v = arts[key]; p.write_text("".join(v) if isinstance(v, list) else v); return True
def exe(rest):
    while rest and rest[0].startswith("-"):
        o = rest.pop(0)
        if o == "--": break
        if o in ("-u", "--user", "-e", "--env", "-w", "--workdir"): rest.pop(0)
    if len(rest) < 2: return 0
    text = " ".join(rest[1:])
    for spec in cfg.get("commands", []):
        if spec["contains"] in text:
            out(spec.get("stdout", "")); out(spec.get("stderr", ""), True); return int(spec.get("exit", 0))
    if "cat" in text:
        for key, value in arts.items():
            if key in text: out("".join(value) if isinstance(value, list) else value); return 0
    return 0
def compose(rest):
    sub, i = None, 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-f", "--file", "-p", "--project-name"): i += 2; continue
        if arg.startswith("-"): i += 1; continue
        sub, rest = arg, rest[i + 1:]; break
    if sub in ("build", "up", "down"): return int(cfg.get("fail_" + sub, 0))
    if sub == "ps": out(cfg.get("ps_output", "[]")); return 0
    if sub == "exec": return exe(rest)
    if sub == "cp":
        r = [x for x in rest if not x.startswith("-")]
        return 0 if len(r) >= 2 and art(r[-2], r[-1]) else 1
    return 0
if not a: sys.exit(0)
if a[0] in ("version", "--version", "info"): out("Docker version fake\n"); sys.exit(0)
if a[0] == "compose": sys.exit(compose(a[1:]))
if a[0] == "exec": sys.exit(exe(a[1:]))
if a[0] == "cp":
    r = [x for x in a[1:] if not x.startswith("-")]
    sys.exit(0 if len(r) >= 2 and art(r[-2], r[-1]) else 1)
if a[0] == "image" and "inspect" in a: out("sha256:" + "a" * 64 + "\n"); sys.exit(0)
sys.exit(0)
'''
FAKE_SANDBOX = r"""#!__PY__
import json, os, stat, sys
from pathlib import Path
args = sys.argv[1:]
verb = args[0]
plan_path = Path(args[1])
out_dir = Path(args[3])
event = {
    "argv": args,
    "verb": verb,
    "cwd": os.getcwd(),
    "stdin_hex": sys.stdin.buffer.read().hex(),
    "plan_mode": stat.S_IMODE(plan_path.stat().st_mode),
    "plan_dir_mode": stat.S_IMODE(plan_path.parent.stat().st_mode),
    "plan_parent": str(plan_path.parent),
    "output_dir": str(out_dir),
    "output_dir_mode": stat.S_IMODE(out_dir.stat().st_mode) if out_dir.exists() else None,
    "output_exists": out_dir.is_dir(),
}
with Path(os.environ["FAKE_SANDBOX_LOG"]).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(event, sort_keys=True) + "\n")
sys.stdout.buffer.write(b"S\x00\xff\n")
sys.stdout.buffer.flush()
sys.stderr.buffer.write(b"E\x00\xfe\n")
sys.stderr.buffer.flush()
sys.exit(int(os.environ.get("FAKE_SANDBOX_EXIT", "0")))
"""

class EngineIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for path in (BINARY, ENGINE, RENDER):
            if not path.is_file(): raise AssertionError(f"missing binary: {path}")
        cls.fixture_text = FIXTURE.read_text(encoding="utf-8")
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="biodome-engine-")))
        self.runtime, self.fakebin, self.project = self.tmp / "runtime", self.tmp / "fakebin", self.tmp / "project"
        for d in (self.runtime, self.fakebin, self.project, self.tmp / "tmp"): d.mkdir()
        for p in (BINARY, ENGINE, RENDER): shutil.copy2(p, self.runtime / p.name)
        docker = self.fakebin / "docker"
        docker.write_text(FAKE_DOCKER.replace("__PY__", sys.executable), encoding="utf-8"); docker.chmod(0o755)
        self.docker_log, self.docker_cfg = self.tmp / "docker.jsonl", self.tmp / "docker.json"
        self.docker_cfg.write_text("{}", encoding="utf-8"); self.write_config()
    def write_config(self, text=None):
        d = self.project / ".biodome"
        (d / "scripts").mkdir(parents=True, exist_ok=True)
        (d / "biodome.toml").write_text(self.fixture_text if text is None else text, encoding="utf-8")
        for name in ("smoke.mjs", "negative.mjs"): (d / "scripts" / name).write_text("// fixture\n", encoding="utf-8")
        (self.project / "package.json").write_text(PACKAGE, encoding="utf-8")
        (self.project / "package-lock.json").write_text(LOCK, encoding="utf-8")
    def cli(self, action, env_extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BIODOME_", "FAKE_", "DOCKER_"))}
        env.update({"PATH": f"{self.runtime}:{self.fakebin}:{env.get('PATH', '/usr/bin:/bin')}",
                    "FAKE_DOCKER_LOG": str(self.docker_log), "FAKE_DOCKER_CONFIG": str(self.docker_cfg),
                    "TMPDIR": str(self.tmp / "tmp")})
        if env_extra:
            env.update({key: str(value) for key, value in env_extra.items()})
        return subprocess.run([str(self.runtime / "biodome"), "run", action, "--target", "local"],
                              cwd=self.project, env=env, capture_output=True, text=True, timeout=30)
    def secret_config(self):
        text = self.fixture_text.replace(
            'command = ["node", ".biodome/scripts/smoke.mjs"]',
            'command = ["node", ".biodome/scripts/smoke.mjs"]\nsecrets = ["QA_TOKEN"]',
            1,
        )
        self.assertNotEqual(text, self.fixture_text)
        return text
    def set_docker(self, **cfg): self.docker_cfg.write_text(json.dumps(cfg), encoding="utf-8")
    def calls(self):
        if not self.docker_log.exists(): return []
        return [json.loads(line) for line in self.docker_log.read_text().splitlines() if line.strip()]
    def hits(self, *needles):
        return [c["argv"] for c in self.calls() if all(n in " ".join(c["argv"]) for n in needles)]
    def assert_collected(self, relative, content):
        build = self.project / ".biodome-build"
        matches = [p for p in build.rglob(Path(relative).name)
                   if p.is_file() and "artifacts" in p.parts and p.read_text() == content]
        self.assertTrue(matches, f"missing collected artifact {relative}")
    def test_run_success_collects_artifacts_and_cleans_up(self):
        outputs = {".biodome-build/qa/report.json": '{"ok":true}', ".biodome-build/qa/desktop.png": "desktop", ".biodome-build/qa/mobile.png": "mobile"}
        self.set_docker(commands=[{"contains": "smoke.mjs", "exit": 0, "stdout": "ok\n"}], artifacts=outputs)
        result = self.cli("smoke")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.hits("smoke.mjs"))
        calls = [entry["argv"] for entry in self.calls()]
        self.assertEqual(sum("build" in args for args in calls), 1)
        self.assertIn("--no-build", next(args for args in calls if "up" in args))
        for path, content in outputs.items(): self.assert_collected(path, content)
        self.assertTrue(self.hits("down"), "cleanup=always did not stop the environment")
    def test_failure_preserves_exit_collects_artifacts_then_cleans_up(self):
        artifact = '{"negative":true}'
        self.set_docker(commands=[{"contains": "negative.mjs", "exit": 17, "stderr": "boom\n"}],
                        artifacts={".biodome-build/qa/negative.json": artifact})
        result = self.cli("negative")
        self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
        self.assert_collected(".biodome-build/qa/negative.json", artifact)
        calls = [c["argv"] for c in self.calls()]
        collect = [i for i, a in enumerate(calls) if any(t in ("cp", "cat") for t in a)]
        down = [i for i, a in enumerate(calls) if "down" in a]
        self.assertTrue(collect and down); self.assertLess(max(collect), min(down))
    def test_cleanup_runs_when_start_fails(self):
        self.set_docker(fail_up=23, commands=[{"contains": "smoke.mjs", "exit": 0}])
        result = self.cli("smoke")
        self.assertNotEqual(result.returncode, 0)
        calls = [c["argv"] for c in self.calls()]
        up = [i for i, a in enumerate(calls) if "up" in a]
        down = [i for i, a in enumerate(calls) if "down" in a]
        self.assertTrue(up and down); self.assertGreater(max(down), max(up))
    def test_unsupported_cleanup_fails_before_docker(self):
        for policy in ("never", "on-success"):
            with self.subTest(cleanup=policy):
                text = self.fixture_text.replace('cleanup = "always"', f'cleanup = "{policy}"', 1)
                self.assertNotEqual(text, self.fixture_text)
                self.write_config(text)
                result = self.cli("smoke")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("cleanup", result.stderr)
                self.assertEqual(self.calls(), [], f"Docker invoked for cleanup={policy}")
                self.assertFalse((self.project / ".biodome-build").exists(),
                                 f"work directory created for cleanup={policy}")
    def test_action_arguments_never_reach_host_shell(self):
        marker = self.tmp / "pwned"
        payloads = [f"$(touch {marker})", f"; touch {marker} #", f"`touch {marker}`", f'" && touch {marker} && echo "']
        old = 'command = ["node", ".biodome/scripts/smoke.mjs"]'
        new = "command = [" + ", ".join(json.dumps(x) for x in ["node", ".biodome/scripts/smoke.mjs", *payloads]) + "]"
        self.assertIn(old, self.fixture_text); self.write_config(self.fixture_text.replace(old, new, 1))
        self.set_docker(commands=[{"contains": "smoke.mjs", "exit": 0}], artifacts={
            ".biodome-build/qa/report.json": "{}", ".biodome-build/qa/desktop.png": "d", ".biodome-build/qa/mobile.png": "m"})
        result = self.cli("smoke")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(marker.exists(), "action argument executed on the host shell")
        hits = self.hits("smoke.mjs"); self.assertTrue(hits)
        joined = "\n".join(arg for call in hits for arg in call)
        for payload in payloads: self.assertIn(payload, joined)
    def test_secret_injection_requires_exact_allowlist_and_passes_name_only(self):
        token = "fake-qa-token-value-7c1f"
        self.write_config(self.secret_config())
        outputs = {".biodome-build/qa/report.json": '{"ok":true}', ".biodome-build/qa/desktop.png": "desktop", ".biodome-build/qa/mobile.png": "mobile"}
        self.set_docker(commands=[{"contains": "smoke.mjs", "exit": 0, "stdout": "ok\n"}], artifacts=outputs)
        result = self.cli("smoke", env_extra={
            "BIODOME_ALLOW_DIRECT_SECRETS": "OTHER_TOKEN, QA_TOKEN",
            "QA_TOKEN": token,
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [entry["argv"] for entry in self.calls()]
        exec_call = next(argv for argv in calls if "exec" in argv)
        pairs = [exec_call[i + 1] for i in range(len(exec_call) - 1) if exec_call[i] == "-e"]
        self.assertIn("QA_TOKEN", pairs)
        self.assertFalse(any(token in arg for arg in exec_call), "secret value reached command argv")
        self.assertFalse(any(arg.startswith("QA_TOKEN=") for arg in exec_call), "secret value passed with name")
        self.assertNotIn(token, result.stdout + result.stderr)
        for path in (self.project / ".biodome-build").rglob("*"):
            if path.is_file():
                data = path.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn(token, data, f"secret value leaked into {path}")
                self.assertNotIn("QA_TOKEN", data, f"secret name leaked into {path}")

    def test_secret_injection_disabled_without_exact_allowlist(self):
        token = "fake-unapproved-token-value-9d2e"
        self.write_config(self.secret_config())
        for allow in (None, "", "OTHER_TOKEN", "*", "QA_*", "QA_TOKEN_EXTRA", "QA_TOKEN=1"):
            with self.subTest(allow=allow):
                if self.docker_log.exists():
                    self.docker_log.unlink()
                self.docker_cfg.write_text("{}", encoding="utf-8")
                env_extra = {"QA_TOKEN": token}
                if allow is not None:
                    env_extra["BIODOME_ALLOW_DIRECT_SECRETS"] = allow
                result = self.cli("smoke", env_extra=env_extra)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("direct secret injection disabled for QA_TOKEN", result.stderr)
                self.assertNotIn(token, result.stdout + result.stderr)
                if allow:
                    self.assertNotIn(allow, result.stderr)
                self.assertEqual(self.calls(), [], f"Docker invoked for allowlist {allow!r}")
                self.assertFalse((self.project / ".biodome-build").exists(),
                                 f"provisioning started for allowlist {allow!r}")

    def test_allowed_secret_missing_or_empty_fails_before_docker(self):
        self.write_config(self.secret_config())
        for value in (None, "", "   "):
            with self.subTest(value=value):
                if self.docker_log.exists():
                    self.docker_log.unlink()
                self.docker_cfg.write_text("{}", encoding="utf-8")
                env_extra = {"BIODOME_ALLOW_DIRECT_SECRETS": "QA_TOKEN"}
                if value is not None:
                    env_extra["QA_TOKEN"] = value
                result = self.cli("smoke", env_extra=env_extra)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("QA_TOKEN", result.stderr)
                if value is None:
                    self.assertIn("not set", result.stderr)
                else:
                    self.assertIn("empty", result.stderr)
                self.assertEqual(self.calls(), [], f"Docker invoked for missing/empty secret {value!r}")
                self.assertFalse((self.project / ".biodome-build").exists(),
                                 f"provisioning started for missing/empty secret {value!r}")

    def test_firecracker_lifecycle_dispatches_to_sibling_sandbox(self):
        sandbox = self.runtime / "biodome-sandbox"
        sandbox.write_text(FAKE_SANDBOX.replace("__PY__", sys.executable), encoding="utf-8")
        sandbox.chmod(0o755)
        self.sandbox_log = self.tmp / "sandbox.jsonl"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BIODOME_", "FAKE_", "DOCKER_"))}
        env.update({
            "PATH": f"{self.runtime}:{self.fakebin}:{env.get('PATH', '/usr/bin:/bin')}",
            "FAKE_SANDBOX_LOG": str(self.sandbox_log),
            "TMPDIR": str(self.tmp / "tmp"),
        })

        def sandbox_events():
            if not self.sandbox_log.exists():
                return []
            return [json.loads(line) for line in self.sandbox_log.read_text(encoding="utf-8").splitlines() if line.strip()]

        def run(args, stdin=b"", exit_code=0):
            values = dict(env)
            values["FAKE_SANDBOX_EXIT"] = str(exit_code)
            return subprocess.run(
                [str(self.runtime / "biodome"), *map(str, args)],
                cwd=self.project,
                env=values,
                input=stdin,
                capture_output=True,
                timeout=30,
            )

        calls = [
            (["up", "sandbox", "--profile", "qa", "--file", ".biodome/biodome.toml"], b"up\x00"),
            (["status", "sandbox", "--profile", "qa", "--file", ".biodome/biodome.toml"], b"status"),
            (["down", "sandbox", "--profile", "qa", "--file", ".biodome/biodome.toml"], b"down\xff"),
            ([
                "exec", "--target", "sandbox", "--profile", "qa", "--file", ".biodome/biodome.toml",
                "--", "sh", "-c", "echo $(touch pwned); #", "", "--flag",
            ], b"exec\x00\x01"),
        ]
        stable_output = None
        for args, stdin in calls:
            with self.subTest(verb=args[0]):
                result = run(args, stdin=stdin)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"S\x00\xff\n")
                self.assertEqual(result.stderr, b"E\x00\xfe\n")
                events = sandbox_events()
                event = events[-1]
                self.assertEqual(event["verb"], args[0])
                self.assertEqual(event["cwd"], str(self.project))
                self.assertEqual(event["stdin_hex"], stdin.hex())
                self.assertEqual(event["plan_mode"], 0o600)
                self.assertEqual(event["plan_dir_mode"], 0o700)
                self.assertEqual(event["output_dir_mode"], 0o700)
                self.assertTrue(event["output_exists"])
                self.assertFalse(Path(event["plan_parent"]).exists(), "plan temp dir was not cleaned")
                self.assertTrue(event["output_dir"].startswith(str(self.project / ".biodome-build/targets/")))
                self.assertTrue(event["output_dir"].endswith("/engine"))
                if stable_output is None:
                    stable_output = event["output_dir"]
                else:
                    self.assertEqual(event["output_dir"], stable_output, "lifecycle output dir changed")
                if args[0] == "exec":
                    self.assertEqual(event["argv"][4:], ["--", *args[args.index("--") + 1:]])
                else:
                    self.assertEqual(len(event["argv"]), 4)
        self.assertFalse((self.project / "pwned").exists(), "exec argv reached a shell")

        result = run(
            ["up", "sandbox", "--profile", "qa", "--file", ".biodome/biodome.toml"],
            stdin=b"exit-input",
            exit_code=29,
        )
        self.assertEqual(result.returncode, 29)
        self.assertEqual(result.stdout, b"S\x00\xff\n")
        self.assertEqual(result.stderr, b"E\x00\xfe\n")

if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
