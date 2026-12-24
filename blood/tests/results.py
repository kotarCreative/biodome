#!/usr/bin/env python3
"""Structured result and receipt regression tests for the native Blood engine.

The real `biodome-engine` binary is copied into a private temporary runtime
directory. Sibling resolver, renderer, sandbox and Docker commands are stubs,
so these tests exercise only the engine and never touch a live runtime, VM,
Docker daemon or benchmark state.

Usage:
    python3 tests/results.py [PATH_TO_BIODOME_ENGINE]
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
ENGINE = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "bin" / "biodome-engine").resolve()

STUB_RESOLVER = r'''#!__PY__
import json, os, sys
from pathlib import Path
cfg = json.loads(Path(os.environ["FAKE_ENGINE_CONFIG"]).read_text())
with Path(os.environ["FAKE_ENGINE_LOG"]).open("a", encoding="utf-8") as f:
    f.write(json.dumps({"tool": "resolve", "argv": sys.argv[1:]}) + "\n")
if cfg.get("resolve_exit", 0):
    sys.stderr.write(cfg.get("resolve_stderr", "resolve failed\n"))
    sys.exit(int(cfg["resolve_exit"]))
if "resolve_raw" in cfg:
    sys.stdout.write(cfg["resolve_raw"])
else:
    sys.stdout.write(json.dumps(cfg["plan"], separators=(",", ":")))
'''

STUB_RENDERER = r'''#!__PY__
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_ENGINE_LOG"]).open("a", encoding="utf-8") as f:
    f.write(json.dumps({"tool": "render", "argv": sys.argv[1:]}) + "\n")
render_dir = Path(sys.argv[3])
render_dir.mkdir(parents=True, exist_ok=True)
(render_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
(render_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
'''

STUB_SANDBOX = r'''#!__PY__
import json, os, sys
from pathlib import Path
cfg = json.loads(Path(os.environ["FAKE_ENGINE_CONFIG"]).read_text())
with Path(os.environ["FAKE_ENGINE_LOG"]).open("a", encoding="utf-8") as f:
    f.write(json.dumps({"tool": "sandbox", "argv": sys.argv[1:]}) + "\n")
args = sys.argv[1:]
if args and args[0] == "run":
    output_dir = Path(args[3])
    run_id = output_dir.name
    for rel, content in cfg.get("artifacts", {}).items():
        path = output_dir / "artifacts" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content).replace("{run_id}", run_id), encoding="utf-8")
    sys.stdout.write(cfg.get("sandbox_stdout", ""))
    sys.stderr.write(cfg.get("sandbox_stderr", ""))
    sys.exit(int(cfg.get("sandbox_exit", 0)))
sys.exit(0)
'''

STUB_DOCKER = r'''#!__PY__
import json, os, sys
from pathlib import Path
cfg = json.loads(Path(os.environ["FAKE_ENGINE_CONFIG"]).read_text())
argv = sys.argv[1:]
log_path = Path(os.environ["FAKE_ENGINE_LOG"])
state_path = Path(os.environ["FAKE_ENGINE_STATE"])
def log(extra=None):
    entry = {"tool": "docker", "argv": argv, "cwd": os.getcwd()}
    if extra:
        entry.update(extra)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
def state():
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {}
if not argv:
    sys.exit(0)
if argv[0] != "compose":
    log()
    sys.exit(0)
rest = argv[1:]
sub = None
subargs = []
i = 0
while i < len(rest):
    arg = rest[i]
    if arg in ("-p", "--project-name", "-f", "--file"):
        i += 2
        continue
    if arg.startswith("-"):
        i += 1
        continue
    sub = arg
    subargs = rest[i + 1:]
    break
if sub in ("build", "up", "down"):
    extra = {}
    if sub == "down":
        extra["receipts_present"] = sorted(str(p) for p in Path(os.environ["FAKE_ENGINE_PROJECT"]).glob(".biodome-build/targets/*/receipts/*.json"))
    log(extra)
    if sub == "build":
        sys.exit(int(cfg.get("docker_build_exit", 0)))
    if sub == "up":
        sys.exit(int(cfg.get("docker_up_exit", 0)))
    sys.exit(int(cfg.get("docker_down_exit", 0)))
if sub == "exec":
    env = {}
    j = 0
    while j < len(subargs):
        arg = subargs[j]
        if arg == "-e" and j + 1 < len(subargs):
            pair = subargs[j + 1]
            if "=" in pair:
                key, value = pair.split("=", 1)
                env[key] = value
            j += 2
            continue
        j += 1
    state_path.write_text(json.dumps({"run_id": env.get("BIODOME_RUN_ID", ""), "env": env}), encoding="utf-8")
    log({"env": env})
    sys.stdout.write(cfg.get("action_stdout", ""))
    sys.stderr.write(cfg.get("action_stderr", ""))
    sys.exit(int(cfg.get("action_exit", 0)))
if sub == "cp":
    tokens = [x for x in subargs if not x.startswith("-")]
    if len(tokens) < 2:
        log({"cp_error": "missing operands"})
        sys.exit(1)
    source, dest = tokens[-2], tokens[-1]
    rel = None
    marker = ":/workspace/"
    if marker in source:
        rel = source.split(marker, 1)[1]
    elif source.startswith("/workspace/"):
        rel = source[len("/workspace/"):]
    content = cfg.get("artifacts", {}).get(rel) if rel is not None else None
    log({"rel": rel, "dest": dest, "present": content is not None})
    if content is None:
        sys.exit(1)
    run_id = state().get("run_id", "")
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(str(content).replace("{run_id}", run_id), encoding="utf-8")
    sys.exit(0)
log()
sys.exit(0)
'''


class ResultsIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not ENGINE.is_file():
            raise AssertionError(f"missing engine binary: {ENGINE}")

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="biodome-results-")))
        self.runtime = self.tmp / "runtime"
        self.fakebin = self.tmp / "fakebin"
        self.project = self.tmp / "project"
        self.tmpdir = self.tmp / "tmp"
        for directory in (self.runtime, self.fakebin, self.project / ".biodome", self.tmpdir):
            directory.mkdir(parents=True, exist_ok=True)
        engine_dest = self.runtime / "biodome-engine"
        shutil.copy2(ENGINE, engine_dest)
        engine_dest.chmod(0o755)

        def stub(path, content):
            path.write_text(content.replace("__PY__", sys.executable), encoding="utf-8")
            path.chmod(0o755)

        stub(self.runtime / "biodome", STUB_RESOLVER)
        stub(self.runtime / "biodome-render", STUB_RENDERER)
        stub(self.runtime / "biodome-sandbox", STUB_SANDBOX)
        stub(self.fakebin / "docker", STUB_DOCKER)
        self.config_path = self.project / ".biodome" / "biodome.toml"
        self.config_path.write_text("schema = 1\n", encoding="utf-8")
        self.fake_config = self.tmp / "engine-config.json"
        self.log_path = self.tmp / "engine-log.jsonl"
        self.state_path = self.tmp / "docker-state.json"

    def plan(self, *, action="validate", runtime="docker-compose", intents="Check checkout flow",
             result="qa/result.json", outputs=None, command=None):
        plan = {
            "target": "local",
            "runtime": runtime,
            "profile": "qa",
            "action": action,
            "command": command if command is not None else ["node", "check.mjs"],
            "outputs": list(outputs) if outputs is not None else ["evidence/report.txt"],
            "requires": [],
            "timeout": "10s",
            "cleanup": "always",
            "input": {},
        }
        if intents is not None:
            plan["intent"] = intents
        if result is not None:
            plan["result"] = result
        return plan

    def configure(self, plan=None, **options):
        config = {"plan": plan if plan is not None else self.plan()}
        config.update(options)
        self.fake_config.write_text(json.dumps(config), encoding="utf-8")

    def run_engine(self, action="validate", timeout=30):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("BIODOME_", "FAKE_", "DOCKER_"))}
        env.update({
            "PATH": f"{self.runtime}:{self.fakebin}:{env.get('PATH', '/usr/bin:/bin')}",
            "FAKE_ENGINE_CONFIG": str(self.fake_config),
            "FAKE_ENGINE_LOG": str(self.log_path),
            "FAKE_ENGINE_STATE": str(self.state_path),
            "FAKE_ENGINE_PROJECT": str(self.project),
            "TMPDIR": str(self.tmpdir),
            "ENGINE_TEST_SECRET": "do-not-print-this-secret",
        })
        return subprocess.run(
            [str(self.runtime / "biodome-engine"), "run", action,
             "--target", "local", "--profile", "qa", "--file", str(self.config_path)],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def calls(self, tool=None):
        if not self.log_path.exists():
            return []
        result = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                if tool is None or entry.get("tool") == tool:
                    result.append(entry)
        return result

    def receipts(self):
        return sorted((self.project / ".biodome-build").rglob("receipts/*.json"))

    def read_receipt(self, receipt_path):
        return json.loads(Path(receipt_path).read_text(encoding="utf-8"))

    def compose_env(self):
        execs = [c for c in self.calls("docker") if c.get("env") is not None]
        self.assertTrue(execs, "docker compose exec was not invoked")
        return execs[-1]["env"]

    def test_compose_success_writes_receipt_and_injects_action_metadata(self):
        result_doc = json.dumps({"runId": "{run_id}", "result": {"verdict": "passed", "count": 2}})
        self.configure(
            self.plan(intents="check checkout flow", result="qa/result.json", outputs=["evidence/report.txt"]),
            action_stdout="action-output\n",
            artifacts={
                "qa/result.json": result_doc,
                "evidence/report.txt": "evidence-body",
            },
            action_exit=0,
        )
        completed = self.run_engine()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "action-output\n", "engine leaked extra stdout")
        self.assertEqual(completed.stderr, "")
        self.assertNotIn("do-not-print-this-secret", completed.stdout + completed.stderr)

        env = self.compose_env()
        self.assertEqual(env.get("BIODOME_ACTION_INTENT"), "check checkout flow")
        self.assertEqual(env.get("BIODOME_ACTION_RESULT"), "/workspace/qa/result.json")
        self.assertIn("evidence/report.txt", env.get("BIODOME_ACTION_OUTPUTS", ""))
        self.assertIn("qa/result.json", env.get("BIODOME_ACTION_OUTPUTS", ""))
        self.assertTrue(env.get("BIODOME_RUN_ID"), "missing engine run id")
        self.assertTrue(any("down" in c["argv"] for c in self.calls("docker")), "cleanup did not run")
        downs = [c for c in self.calls("docker") if "down" in c["argv"]]
        self.assertEqual(downs[-1].get("receipts_present"), [],
                         "receipt should be written only after collection and cleanup")

        receipts = self.receipts()
        self.assertEqual(len(receipts), 1, f"expected one receipt, got {receipts}")
        receipt = self.read_receipt(receipts[0])
        run_id = env["BIODOME_RUN_ID"]
        self.assertEqual(receipts[0].name, f"{run_id}.json")
        self.assertEqual(receipt["runId"], run_id)
        self.assertEqual(receipt["action"], "validate")
        self.assertEqual(receipt["target"], "local")
        self.assertEqual(receipt["profile"], "qa")
        self.assertEqual(receipt["exitCode"], 0)
        self.assertIsInstance(receipt["durationMs"], int)
        self.assertGreaterEqual(receipt["durationMs"], 0)
        artifact_dir = Path(receipt["artifactDir"])
        self.assertEqual(artifact_dir.name, run_id)
        self.assertEqual(artifact_dir.parent.name, "artifacts")
        self.assertTrue((artifact_dir / "evidence/report.txt").is_file())
        self.assertTrue((artifact_dir / "qa/result.json").is_file())
        outputs = {item["path"]: item for item in receipt["outputs"]}
        self.assertTrue(outputs["evidence/report.txt"]["collected"])
        self.assertTrue(outputs["qa/result.json"]["collected"])
        self.assertGreater(outputs["evidence/report.txt"]["sizeBytes"], 0)
        self.assertEqual(receipt["result"], {"verdict": "passed", "count": 2})
        self.assertNotIn("resultError", receipt)

    def test_compose_invalid_result_fails_successful_action_and_records_error(self):
        self.configure(
            self.plan(result="qa/result.json"),
            action_stdout="action-output\n",
            artifacts={
                "qa/result.json": json.dumps({"runId": "stale-run", "result": {"ok": True}}),
                "evidence/report.txt": "evidence-body",
            },
            action_exit=0,
        )
        completed = self.run_engine()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertEqual(completed.stdout, "action-output\n")
        self.assertIn("result", completed.stderr)
        receipts = self.receipts()
        self.assertEqual(len(receipts), 1)
        receipt = self.read_receipt(receipts[0])
        self.assertEqual(receipt["exitCode"], 1)
        self.assertNotIn("result", receipt)
        self.assertIn("resultError", receipt)
        self.assertIn("runId", receipt["resultError"])

    def test_compose_preserves_nonzero_action_exit_with_valid_or_invalid_result(self):
        valid = json.dumps({"runId": "{run_id}", "result": {"partial": True}})
        for name, content, expect_result in (
            ("valid", valid, True),
            ("invalid", "{not-json", False),
            ("missing", None, False),
        ):
            with self.subTest(name=name):
                shutil.rmtree(self.project / ".biodome-build", ignore_errors=True)
                if self.log_path.exists():
                    self.log_path.unlink()
                artifacts = {"evidence/report.txt": "evidence"}
                if content is not None:
                    artifacts["qa/result.json"] = content
                self.configure(
                    self.plan(result="qa/result.json"),
                    action_stdout="failed-output\n",
                    action_stderr="action-boom\n",
                    artifacts=artifacts,
                    action_exit=17,
                )
                completed = self.run_engine()
                self.assertEqual(completed.returncode, 17, completed.stderr)
                self.assertEqual(completed.stdout, "failed-output\n")
                receipt = self.read_receipt(self.receipts()[0])
                self.assertEqual(receipt["exitCode"], 17)
                self.assertEqual("result" in receipt, expect_result)
                self.assertEqual("resultError" in receipt, not expect_result)

    def test_compose_without_configured_result_still_writes_receipt(self):
        self.configure(
            self.plan(intents=None, result=None, outputs=["evidence/report.txt"]),
            action_stdout="ok\n",
            artifacts={"evidence/report.txt": "evidence"},
            action_exit=0,
        )
        completed = self.run_engine()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        env = self.compose_env()
        self.assertEqual(env.get("BIODOME_ACTION_INTENT"), "")
        self.assertEqual(env.get("BIODOME_ACTION_RESULT"), "")
        receipt = self.read_receipt(self.receipts()[0])
        self.assertEqual(receipt["exitCode"], 0)
        self.assertNotIn("result", receipt)
        self.assertNotIn("resultError", receipt)
        self.assertEqual({item["path"] for item in receipt["outputs"]}, {"evidence/report.txt"})

    def test_engine_rejects_non_string_intent_or_result_before_docker(self):
        for field, value in (("intent", 42), ("result", ["qa/result.json"])):
            with self.subTest(field=field):
                plan = self.plan()
                plan[field] = value
                self.configure(plan)
                completed = self.run_engine()
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertIn(field, completed.stderr)
                self.assertEqual(self.calls("docker"), [])
                self.assertEqual(self.receipts(), [])

    def test_firecracker_success_uses_engine_run_id_and_same_receipt_location(self):
        result_doc = json.dumps({"runId": "{run_id}", "result": {"verdict": "reproduced", "exit": 0}})
        self.configure(
            self.plan(runtime="firecracker", intents="why firecracker", result="qa/result.json",
                      outputs=["qa/result.json", "evidence/report.txt"]),
            artifacts={
                "qa/result.json": result_doc,
                "evidence/report.txt": "firecracker-evidence",
            },
            sandbox_exit=0,
        )
        completed = self.run_engine()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(completed.stderr, "")
        sandbox_calls = self.calls("sandbox")
        self.assertEqual(len(sandbox_calls), 1)
        sandbox_args = sandbox_calls[0]["argv"]
        self.assertEqual(sandbox_args[0], "run")
        output_dir = Path(sandbox_args[3])
        run_id = output_dir.name
        self.assertTrue((output_dir / "artifacts/qa/result.json").is_file())

        receipts = self.receipts()
        self.assertEqual(len(receipts), 1, f"expected one receipt, got {receipts}")
        self.assertEqual(receipts[0].name, f"{run_id}.json")
        self.assertEqual(receipts[0].parent, output_dir.parent.parent / "receipts")
        receipt = self.read_receipt(receipts[0])
        self.assertEqual(receipt["runId"], run_id)
        self.assertEqual(receipt["action"], "validate")
        self.assertEqual(receipt["target"], "local")
        self.assertEqual(receipt["profile"], "qa")
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(Path(receipt["artifactDir"]), output_dir / "artifacts")
        self.assertEqual(receipt["result"], {"verdict": "reproduced", "exit": 0})
        self.assertNotIn("resultError", receipt)
        outputs = {item["path"]: item for item in receipt["outputs"]}
        self.assertTrue(outputs["qa/result.json"]["collected"])
        self.assertTrue(outputs["evidence/report.txt"]["collected"])

    def test_firecracker_invalid_result_exit_one_and_nonzero_preserved(self):
        cases = (
            ("missing", {}, 0, 1, True),
            ("malformed", {"qa/result.json": "{bad", "evidence/report.txt": "e"}, 0, 1, True),
            ("nonzero-invalid", {"qa/result.json": json.dumps({"runId": "wrong", "result": {}})}, 23, 23, True),
            ("nonzero-valid", {"qa/result.json": json.dumps({"runId": "{run_id}", "result": {"ok": True}})}, 23, 23, False),
        )
        for name, artifacts, sandbox_exit, want_code, want_error in cases:
            with self.subTest(name=name):
                shutil.rmtree(self.project / ".biodome-build", ignore_errors=True)
                if self.log_path.exists():
                    self.log_path.unlink()
                self.configure(
                    self.plan(runtime="firecracker", result="qa/result.json",
                              outputs=["qa/result.json", "evidence/report.txt"]),
                    artifacts=artifacts,
                    sandbox_exit=sandbox_exit,
                )
                completed = self.run_engine()
                self.assertEqual(completed.returncode, want_code, completed.stderr)
                receipts = self.receipts()
                self.assertEqual(len(receipts), 1)
                receipt = self.read_receipt(receipts[0])
                self.assertEqual(receipt["exitCode"], want_code)
                self.assertEqual("resultError" in receipt, want_error)
                self.assertEqual("result" in receipt, not want_error)

    def test_firecracker_without_outputs_or_result_still_writes_receipt(self):
        self.configure(
            self.plan(runtime="firecracker", intents=None, result=None, outputs=[]),
            artifacts={},
            sandbox_exit=0,
        )
        completed = self.run_engine()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipts = self.receipts()
        self.assertEqual(len(receipts), 1)
        output_dir = Path(self.calls("sandbox")[0]["argv"][3])
        self.assertEqual(receipts[0].name, f"{output_dir.name}.json")
        receipt = self.read_receipt(receipts[0])
        self.assertEqual(receipt["exitCode"], 0)
        self.assertEqual(receipt["outputs"], [])
        self.assertNotIn("result", receipt)
        self.assertNotIn("resultError", receipt)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
