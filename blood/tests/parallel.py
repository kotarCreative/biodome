#!/usr/bin/env python3
"""Integration checks for native `biodome parallel` with a fake sandbox helper.

The real Blood CLI, engine, resolver and planner are used. A scripted sibling
`biodome-sandbox` stands in for Firecracker work, so no Docker, VM or KVM is
required. The script records exclusive prepare/run calls, concurrency overlap,
template propagation and output directories.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "bin" / "biodome").resolve()
ENGINE = BINARY.parent / "biodome-engine"
RENDER = BINARY.parent / "biodome-render"

ACTIONS = [
    "a", "b", "c", "d", "e", "f",
    "slow", "fast", "ok1", "ok2", "fail-slow", "fail-fast", "negative",
    "secret",
]

FIXTURE = (
    'schema = 1\n\n'
    '[project]\nname = "parallel-fixture"\n\n'
    '[defaults]\ntarget = "sandbox"\nprofile = "qa"\n\n'
    '[targets.local]\nruntime = "docker-compose"\n\n'
    '[targets.sandbox]\nruntime = "firecracker"\n\n'
    '[profiles.qa.env]\nQA_PROFILE = "qa"\n\n'
    '[recipes.node]\nsource = "biodome/node@22"\n\n'
    '[processes.web]\ncommand = ["true"]\nport = 5173\nhealth = "http://localhost:5173/"\n\n'
    + "".join(
        f'[actions.{name}]\ncommand = ["true"]\ncleanup = "always"\n'
        + ('secrets = ["QA_TOKEN"]\n' if name == "secret" else "")
        + "\n"
        for name in ACTIONS
    )
)

FAKE_SANDBOX = r'''#!__PY__
import fcntl, json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if len(args) != 4:
    sys.stderr.write("fake sandbox expected 4 arguments\n")
    sys.exit(64)
verb, plan_path, project_root, output_dir = args
spec_path = os.environ.get("PARALLEL_TEST_SPEC")
spec = json.loads(Path(spec_path).read_text()) if spec_path and Path(spec_path).is_file() else {}


def record(event):
    log = os.environ.get("PARALLEL_TEST_LOG")
    if not log:
        return
    with open(log, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(event, sort_keys=True) + "\n")
        handle.flush()
        fcntl.flock(handle, fcntl.LOCK_UN)


plan = {}
try:
    with open(plan_path, "r", encoding="utf-8") as handle:
        plan = json.load(handle)
except Exception:
    plan = {}
action = str(plan.get("action", ""))

if verb == "prepare":
    record({
        "verb": "prepare",
        "argv": args,
        "cwd": os.getcwd(),
        "action": action,
        "template_env": os.environ.get("BIODOME_TEMPLATE", ""),
        "output_dir": output_dir,
        "plan_path": plan_path,
    })
    for line in spec.get("prepare_stdout", ["preparing template"]):
        sys.stdout.write(str(line) + "\n")
    if spec.get("prepare_stderr"):
        sys.stderr.write(str(spec["prepare_stderr"]))
    code = int(spec.get("prepare_exit", 0))
    sys.stdout.flush()
    sys.stderr.flush()
    if code:
        sys.exit(code)
    if not spec.get("prepare_no_template", False):
        template = spec.get("template", str(Path(project_root) / ".fake-template"))
        sys.stdout.write("BIODOME_TEMPLATE=" + template + "\n")
        sys.stdout.flush()
    sys.exit(0)

if verb == "run":
    action_spec = spec.get("actions", {}).get(action, {})
    start = time.time()
    time.sleep(float(action_spec.get("sleep", spec.get("default_sleep", 0.0))))
    end = time.time()
    code = int(action_spec.get("exit", 0))
    if action_spec.get("stdout") is not None:
        sys.stdout.write(str(action_spec["stdout"]))
        sys.stdout.flush()
    if action_spec.get("stderr") is not None:
        sys.stderr.write(str(action_spec["stderr"]))
        sys.stderr.flush()
    record({
        "verb": "run",
        "action": action,
        "argv": args,
        "cwd": os.getcwd(),
        "start": start,
        "end": end,
        "exit": code,
        "template": os.environ.get("BIODOME_TEMPLATE", ""),
        "output_dir": output_dir,
        "plan_path": plan_path,
        "pid": os.getpid(),
        "output_exists": os.path.isdir(output_dir),
    })
    sys.exit(code)

sys.stderr.write("fake sandbox unknown verb: " + verb + "\n")
sys.exit(65)
'''

FAKE_RESOLVER = r'''#!__PY__
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("PARALLEL_FAKE_RESOLVER_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\n")
if not args or args[0] != "resolve":
    sys.stderr.write("fake resolver only supports resolve\n")
    sys.exit(88)
action = ""
i = 2
while i < len(args):
    if args[i] == "--action":
        action = args[i + 1]
        i += 2
    elif args[i] in ("--target", "--profile"):
        i += 2
    else:
        i += 1
diff = os.environ.get("PARALLEL_FAKE_DIFF", "env")
first = action == "ok1"
env = {"SHARED": "first"} if first else {"SHARED": "second"}
recipes = {"node": {"source": "biodome/node@22" if first else "biodome/node@24"}}
processes = {
    "web": {
        "command": ["true"] if first else ["false"],
        "port": 5173,
        "health": "http://localhost:5173/",
    }
}
if diff == "env":
    pass
elif diff == "recipes":
    env = {"SHARED": "same"}
elif diff == "processes":
    env = {"SHARED": "same"}
    recipes = {"node": {"source": "biodome/node@22"}}
else:
    env = {"SHARED": "same"}
    recipes = {"node": {"source": "biodome/node@22"}}
    processes = {"web": {"command": ["true"], "port": 5173, "health": "http://localhost:5173/"}}
plan = {
    "project": "parallel-fixture",
    "target": "sandbox",
    "runtime": "firecracker",
    "profile": "qa",
    "env": env,
    "recipes": recipes,
    "processes": processes,
    "action": action,
    "command": ["true"],
    "outputs": [],
    "requires": [],
    "timeout": "10s",
    "cleanup": "always",
    "input": {},
}
sys.stdout.write(json.dumps(plan) + "\n")
'''


class ParallelIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for path in (BINARY, ENGINE):
            if not path.is_file():
                raise AssertionError(f"missing binary: {path}")
        cls.fixture_text = FIXTURE

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="biodome-parallel-")))
        self.runtime = self.tmp / "runtime"
        self.project = self.tmp / "project"
        self.scratch = self.tmp / "tmp"
        for directory in (self.runtime, self.project, self.scratch):
            directory.mkdir()
        for source in (BINARY, ENGINE):
            shutil.copy2(source, self.runtime / source.name)
        if RENDER.is_file():
            shutil.copy2(RENDER, self.runtime / RENDER.name)
        self.sandbox = self.runtime / "biodome-sandbox"
        self.sandbox.write_text(FAKE_SANDBOX.replace("__PY__", sys.executable), encoding="utf-8")
        self.sandbox.chmod(0o755)
        self.log = self.tmp / "sandbox.jsonl"
        self.spec_path = self.tmp / "spec.json"
        self.template = self.tmp / "fake-template"
        self.set_spec()
        self.write_config()

    def set_spec(self, **updates):
        spec = {
            "template": str(self.template),
            "prepare_stdout": ["preparing fixture template"],
            "default_sleep": 0.0,
            "actions": {},
        }
        spec.update(updates)
        self.spec = spec
        self.spec_path.write_text(json.dumps(spec), encoding="utf-8")

    def write_config(self, text=None):
        config = self.project / ".biodome"
        config.mkdir(parents=True, exist_ok=True)
        (config / "biodome.toml").write_text(text or self.fixture_text, encoding="utf-8")

    def run_cli(self, *args, env_extra=None, binary=None, timeout=30):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("BIODOME_", "PARALLEL_"))}
        env.update({
            "PATH": f"{self.runtime}:{env.get('PATH', '/usr/bin:/bin')}",
            "PARALLEL_TEST_LOG": str(self.log),
            "PARALLEL_TEST_SPEC": str(self.spec_path),
            "TMPDIR": str(self.scratch),
        })
        if env_extra:
            env.update({k: str(v) for k, v in env_extra.items()})
        executable = binary if binary is not None else self.runtime / "biodome"
        return subprocess.run(
            [str(executable), *map(str, args)],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def events(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def last_json(self, result):
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertTrue(lines, f"no stdout JSON line: {result.stdout!r} stderr={result.stderr!r}")
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError as error:
            self.fail(f"final stdout line is not JSON: {lines[-1]!r}: {error}")

    def max_overlap(self, intervals):
        points = []
        for start, end in intervals:
            points.append((start, 1))
            points.append((end, -1))
        points.sort(key=lambda item: (item[0], -item[1]))
        active = 0
        maximum = 0
        for _, delta in points:
            active += delta
            maximum = max(maximum, active)
        return maximum

    def test_parallel_success_bounds_jobs_and_records_deterministic_json(self):
        actions = ["a", "b", "c", "d", "e", "f"]
        self.set_spec(actions={name: {"sleep": 0.25} for name in actions})
        result = self.run_cli(
            "parallel", *actions,
            "--target", "sandbox", "--profile", "qa",
            "--file", ".biodome/biodome.toml", "--jobs", "2",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = self.last_json(result)
        self.assertEqual(len([line for line in result.stdout.splitlines() if line.strip()]), 1,
                         f"stdout should contain only final JSON line: {result.stdout!r}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["exitCode"], 0)
        self.assertEqual(data["target"], "sandbox")
        self.assertEqual(data["profile"], "qa")
        self.assertEqual(data["jobs"], 2)
        self.assertEqual(data["total"], len(actions))
        self.assertEqual(data["failed"], 0)
        self.assertEqual([item["action"] for item in data["results"]], actions)
        self.assertEqual([item["status"] for item in data["results"]], [0] * len(actions))
        self.assertTrue(all(isinstance(item["durationMs"], int) and item["durationMs"] >= 0
                            for item in data["results"]))

        events = self.events()
        prepares = [event for event in events if event["verb"] == "prepare"]
        runs = [event for event in events if event["verb"] == "run"]
        self.assertEqual(len(prepares), 1, f"prepare must run exactly once: {events}")
        self.assertEqual(len(runs), len(actions))
        self.assertEqual(sorted(event["action"] for event in runs), sorted(actions))
        overlap = self.max_overlap([(event["start"], event["end"]) for event in runs])
        self.assertLessEqual(overlap, 2, f"job bound exceeded: {overlap}")
        self.assertGreaterEqual(overlap, 2, "actions did not run concurrently")
        for event in runs:
            self.assertEqual(event["template"], str(self.template))
            self.assertTrue(event["output_exists"])
            self.assertEqual(event["cwd"], str(self.project))
        output_dirs = [event["output_dir"] for event in runs]
        self.assertEqual(len(set(output_dirs)), len(actions), f"run dirs collided: {output_dirs}")
        plan_dirs = [str(Path(event["plan_path"]).parent) for event in runs]
        self.assertEqual(len(set(plan_dirs)), len(actions), f"plan dirs collided: {plan_dirs}")
        self.assertFalse(list(self.scratch.glob("biodome-engine-*")), "temporary plan dirs leaked")

    def test_default_jobs_is_bounded_and_concurrent(self):
        actions = ["a", "b", "c", "d"]
        self.set_spec(actions={name: {"sleep": 0.2} for name in actions})
        result = self.run_cli("parallel", *actions, "--target", "sandbox", "--profile", "qa")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = self.last_json(result)
        self.assertEqual(data["jobs"], 4)
        runs = [event for event in self.events() if event["verb"] == "run"]
        overlap = self.max_overlap([(event["start"], event["end"]) for event in runs])
        self.assertGreaterEqual(overlap, 2)
        self.assertLessEqual(overlap, 8)

    def test_first_declared_failure_preserved_after_all_reaped(self):
        actions = ["ok1", "fail-slow", "ok2", "fail-fast"]
        self.set_spec(actions={
            "ok1": {"sleep": 0.05, "exit": 0},
            "fail-slow": {"sleep": 0.35, "exit": 7, "stderr": "slow failed\n"},
            "ok2": {"sleep": 0.1, "exit": 0},
            "fail-fast": {"sleep": 0.02, "exit": 9, "stderr": "fast failed\n"},
        })
        result = self.run_cli(
            "parallel", *actions, "--target", "sandbox", "--profile", "qa", "--jobs", "4"
        )
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        data = self.last_json(result)
        self.assertFalse(data["ok"])
        self.assertEqual(data["exitCode"], 7)
        self.assertEqual(data["failed"], 2)
        self.assertEqual([item["action"] for item in data["results"]], actions)
        self.assertEqual([item["status"] for item in data["results"]], [0, 7, 0, 9])
        runs = [event for event in self.events() if event["verb"] == "run"]
        self.assertEqual(sorted(event["action"] for event in runs), sorted(actions))
        self.assertIn("slow failed", result.stderr)
        self.assertIn("fast failed", result.stderr)

    def test_user_pinned_template_reuses_path_without_prepare(self):
        pinned = str(self.tmp / "pinned;touch pwned")
        marker = self.project / "pwned"
        result = self.run_cli(
            "parallel", "a", "b", "--target", "sandbox", "--profile", "qa",
            env_extra={"BIODOME_TEMPLATE": pinned},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(marker.exists(), "template path was interpolated into a shell")
        events = self.events()
        self.assertFalse([event for event in events if event["verb"] == "prepare"],
                         "prepare must not run when BIODOME_TEMPLATE is pinned")
        runs = [event for event in events if event["verb"] == "run"]
        self.assertEqual(len(runs), 2)
        for event in runs:
            self.assertEqual(event["template"], pinned)
        # Explicit --template takes precedence over the environment.
        self.log.unlink()
        explicit = str(self.tmp / "explicit-template")
        result = self.run_cli(
            "parallel", "a", "--target", "sandbox", "--profile", "qa",
            "--template", explicit,
            env_extra={"BIODOME_TEMPLATE": pinned},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = self.events()
        self.assertFalse([event for event in events if event["verb"] == "prepare"])
        runs = [event for event in events if event["verb"] == "run"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["template"], explicit)

    def test_validation_errors_fail_before_sandbox(self):
        cases = [
            (["parallel", "a", "a", "--target", "sandbox", "--profile", "qa"], "duplicate"),
            (["parallel", "a", "--target", "sandbox", "--profile", "qa", "--jobs", "0"], "jobs"),
            (["parallel", "a", "--target", "sandbox", "--profile", "qa", "--jobs", "9"], "jobs"),
            (["parallel", "a", "--target", "sandbox", "--profile", "qa", "--jobs", "abc"], "jobs"),
            (["parallel", "a", "--profile", "qa"], "--target"),
            (["parallel", "a", "--target", "sandbox"], "--profile"),
            (["parallel", "--target", "sandbox", "--profile", "qa"], "ACTION"),
            (["parallel", "missing", "--target", "sandbox", "--profile", "qa"], ""),
            (["parallel", "a", "--target", "local", "--profile", "qa"], "firecracker"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                if self.log.exists():
                    self.log.unlink()
                result = self.run_cli(*args)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                if expected:
                    self.assertIn(expected.lower(), result.stderr.lower())
                self.assertEqual(self.events(), [], f"sandbox invoked for invalid CLI: {args}")

    def test_incompatible_actions_rejected_before_prepare(self):
        # Keep the real CLI as `biodome-real`; the engine finds the fake resolver
        # as its sibling `biodome`, while main still finds the real engine sibling.
        real_cli = self.runtime / "biodome"
        renamed_cli = self.runtime / "biodome-real"
        real_cli.rename(renamed_cli)
        resolver_log = self.tmp / "resolver.jsonl"
        fake_resolver = self.runtime / "biodome"
        fake_resolver.write_text(FAKE_RESOLVER.replace("__PY__", sys.executable), encoding="utf-8")
        fake_resolver.chmod(0o755)
        for diff in ("env", "recipes", "processes"):
            with self.subTest(diff=diff):
                if resolver_log.exists():
                    resolver_log.unlink()
                if self.log.exists():
                    self.log.unlink()
                result = self.run_cli(
                    "parallel", "ok1", "ok2", "--target", "sandbox", "--profile", "qa",
                    binary=renamed_cli,
                    env_extra={
                        "PARALLEL_FAKE_RESOLVER_LOG": str(resolver_log),
                        "PARALLEL_FAKE_DIFF": diff,
                    },
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("does not share", result.stderr)
                self.assertFalse(self.events(), "sandbox must not run after incompatible plans")
                self.assertTrue(resolver_log.exists(), "fake resolver was not invoked")
                calls = [json.loads(line) for line in resolver_log.read_text().splitlines() if line.strip()]
                self.assertTrue(all(call and call[0] == "resolve" for call in calls), calls)
                self.assertEqual(len([call for call in calls if "--action" in call]), 2)

    def test_prepare_failure_and_bad_template_fail_before_runs(self):
        self.set_spec(prepare_exit=23, prepare_stderr="prepare exploded\n", prepare_no_template=True)
        result = self.run_cli("parallel", "a", "b", "--target", "sandbox", "--profile", "qa")
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertIn("prepare exploded", result.stderr)
        events = self.events()
        self.assertEqual(len([event for event in events if event["verb"] == "prepare"]), 1)
        self.assertFalse([event for event in events if event["verb"] == "run"])

        if self.log.exists():
            self.log.unlink()
        self.set_spec(prepare_stdout=["no template marker here"], prepare_no_template=True)
        result = self.run_cli("parallel", "a", "b", "--target", "sandbox", "--profile", "qa")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BIODOME_TEMPLATE", result.stderr)
        events = self.events()
        self.assertFalse([event for event in events if event["verb"] == "run"])

        if self.log.exists():
            self.log.unlink()
        self.set_spec(prepare_stdout=["relative"], template="relative/template")
        result = self.run_cli("parallel", "a", "--target", "sandbox", "--profile", "qa")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event for event in self.events() if event["verb"] == "run"], [])

    def test_parallel_rejects_unsupported_cleanup_before_sandbox(self):
        for policy in ("never", "on-success"):
            with self.subTest(cleanup=policy):
                text = self.fixture_text.replace(
                    '[actions.a]\ncommand = ["true"]\ncleanup = "always"',
                    f'[actions.a]\ncommand = ["true"]\ncleanup = "{policy}"',
                    1,
                )
                self.assertNotEqual(text, self.fixture_text)
                self.write_config(text)
                if self.log.exists():
                    self.log.unlink()
                result = self.run_cli(
                    "parallel", "a", "b", "--target", "sandbox", "--profile", "qa"
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("cleanup", result.stderr)
                self.assertEqual(self.events(), [], "sandbox must not run for unsupported cleanup")

    def test_parallel_secret_allowlist_preflight_before_prepare(self):
        token = "fake-parallel-secret-value-4a8b"
        # Unset/empty/wildcard allowlists deny before prepare.
        for allow in (None, "", "*", "QA_*", "OTHER_TOKEN"):
            with self.subTest(allow=allow):
                if self.log.exists():
                    self.log.unlink()
                env_extra = {"QA_TOKEN": token}
                if allow is not None:
                    env_extra["BIODOME_ALLOW_DIRECT_SECRETS"] = allow
                result = self.run_cli(
                    "parallel", "secret", "--target", "sandbox", "--profile", "qa",
                    env_extra=env_extra,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("direct secret injection disabled for QA_TOKEN", result.stderr)
                self.assertNotIn(token, result.stdout + result.stderr)
                self.assertEqual(self.events(), [], "prepare/run started for unapproved secret")
                self.assertFalse((self.project / ".biodome-build").exists())

        # Allowed but missing/empty still fails before prepare.
        for value in (None, "", "   "):
            with self.subTest(value=value):
                if self.log.exists():
                    self.log.unlink()
                env_extra = {"BIODOME_ALLOW_DIRECT_SECRETS": "QA_TOKEN"}
                if value is not None:
                    env_extra["QA_TOKEN"] = value
                result = self.run_cli(
                    "parallel", "secret", "--target", "sandbox", "--profile", "qa",
                    env_extra=env_extra,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("QA_TOKEN", result.stderr)
                self.assertEqual(self.events(), [], "prepare/run started for missing/empty secret")

        # Exact approved name and non-empty value reaches prepare/run.
        if self.log.exists():
            self.log.unlink()
        result = self.run_cli(
            "parallel", "secret", "--target", "sandbox", "--profile", "qa",
            env_extra={"BIODOME_ALLOW_DIRECT_SECRETS": "OTHER_TOKEN,QA_TOKEN", "QA_TOKEN": token},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(token, result.stdout + result.stderr)
        events = self.events()
        self.assertEqual(len([event for event in events if event["verb"] == "prepare"]), 1)
        self.assertEqual(len([event for event in events if event["verb"] == "run"]), 1)
        self.assertNotIn(token, json.dumps(events))

    def test_file_path_and_template_args_are_never_shell_evaluated(self):
        weird = self.project / "$(touch pwned); echo bad"
        (weird / ".biodome").mkdir(parents=True)
        (weird / ".biodome" / "biodome.toml").write_text(self.fixture_text, encoding="utf-8")
        pinned = str(self.tmp / "tpl$(touch${IFS}pwned);echo")
        result = self.run_cli(
            "parallel", "a", "b", "--target", "sandbox", "--profile", "qa",
            "--file", "$(touch pwned); echo bad/.biodome/biodome.toml",
            "--jobs", "2",
            env_extra={"BIODOME_TEMPLATE": pinned},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.project / "pwned").exists())
        self.assertFalse((self.project / "bad").exists())
        runs = [event for event in self.events() if event["verb"] == "run"]
        self.assertEqual(len(runs), 2)
        for event in runs:
            self.assertEqual(event["template"], pinned)
            self.assertEqual(event["cwd"], str(weird))
            self.assertEqual(Path(event["argv"][2]), weird)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
