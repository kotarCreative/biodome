#!/usr/bin/env python3
"""Action declaration tests for the native Blood planner."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()
MAIN = "examples/air-sentry/biodome.toml"

BASE = """\
schema = 1

[project]
name = "actions"

[defaults]
target = "local"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
A = "1"

[actions.base]
command = ["echo", "base"]
"""


class ActionPlanTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def cli(self, *args, okay=True):
        result = subprocess.run(
            [str(BINARY), *map(str, args)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        passed = result.returncode == 0 if okay else result.returncode > 0
        self.assertTrue(passed, f"exit {result.returncode}: {result.stderr or result.stdout}")
        return result

    def resolve(self, path, action=None):
        args = ["resolve", path]
        if action is not None:
            args += ["--action", action]
        return json.loads(self.cli(*args).stdout)

    def action_config(self, action_block):
        return self.write(self.id().split(".")[-1] + ".toml", BASE + "\n" + action_block)

    def test_optional_fields_only_when_set_and_plan_unchanged(self):
        path = self.write("base.toml", BASE)
        plan = json.loads(self.cli("plan", path, "base").stdout)
        self.assertEqual(
            plan,
            {
                "project": "actions",
                "target": "local",
                "runtime": "docker-compose",
                "profile": "",
                "action": "base",
                "command": ["echo", "base"],
                "env": {},
                "outputs": [],
            },
        )
        resolved = self.resolve(path, "base")
        self.assertNotIn("intent", resolved)
        self.assertNotIn("result", resolved)
        self.assertEqual(resolved["input"], {})
        self.assertEqual(resolved["outputs"], [])

        no_action = self.resolve(path)
        self.assertNotIn("intent", no_action)
        self.assertNotIn("result", no_action)
        self.assertEqual(no_action["input"], {})

    def test_declared_intent_result_and_input(self):
        path = self.action_config(
            """\
[actions.qa]
command = ["node", "qa.mjs"]
intent = "Check the branch journey"
input = '{"journey":"checkout","viewport":"desktop","retries":2,"flags":{"headed":false}}'
outputs = ["report.json"]
result = "qa/result.json"
"""
        )
        data = self.resolve(path, "qa")
        self.assertEqual(data["intent"], "Check the branch journey")
        self.assertEqual(data["result"], "qa/result.json")
        self.assertEqual(data["outputs"], ["report.json", "qa/result.json"])
        self.assertEqual(
            data["input"],
            {
                "journey": "checkout",
                "viewport": "desktop",
                "retries": 2,
                "flags": {"headed": False},
            },
        )
        plan = json.loads(self.cli("plan", path, "qa").stdout)
        self.assertEqual(plan["outputs"], ["report.json", "qa/result.json"])

    def test_result_is_included_exactly_once(self):
        path = self.action_config(
            """\
[actions.dupe]
command = ["true"]
outputs = ["a.json", "qa/result.json", "b.json"]
result = "qa/result.json"

[actions.append]
command = ["true"]
outputs = ["a.json"]
result = "qa/result.json"
"""
        )
        dupe = self.resolve(path, "dupe")
        self.assertEqual(dupe["outputs"], ["a.json", "qa/result.json", "b.json"])
        append = self.resolve(path, "append")
        self.assertEqual(append["outputs"], ["a.json", "qa/result.json"])

    def test_escaped_json_input(self):
        block = r'''
[actions.single]
command = ["true"]
input = '{"text":"line\nquote\" slash\\ tab\t unicode\u2603","nested":{"items":[1,-2.5,true,null]}}'

[actions.double]
command = ["true"]
input = "{\"text\":\"line\\nquote\\\" slash\\\\ tab\\t unicode\\u2603\",\"nested\":{\"items\":[1,-2.5,true,null]}}"
'''
        path = self.write("escaped.toml", BASE + block)
        expected = {
            "text": 'line\nquote" slash\\ tab\t unicode\u2603',
            "nested": {"items": [1, -2.5, True, None]},
        }
        self.assertEqual(self.resolve(path, "single")["input"], expected)
        self.assertEqual(self.resolve(path, "double")["input"], expected)

    def test_rejects_invalid_intent(self):
        cases = {
            "blank": 'intent = ""',
            "spaces": 'intent = "   \\t"',
            "large": 'intent = "' + ("x" * 16385) + '"',
        }
        for name, field in cases.items():
            with self.subTest(name=name):
                path = self.write(
                    f"intent-{name}.toml",
                    BASE + f'\n[actions.bad]\ncommand = ["true"]\n{field}\n',
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_rejects_unsafe_result_paths(self):
        bad_paths = ["", "/abs.json", "../escape.json", "a/../b.json", "C:/tmp/a.json", "a\\b.json"]
        for index, value in enumerate(bad_paths):
            with self.subTest(result=value):
                path = self.write(
                    f"result-{index}.toml",
                    BASE + f'\n[actions.bad]\ncommand = ["true"]\nresult = {json.dumps(value)}\n',
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_rejects_invalid_input_objects(self):
        deep = '{"a":' * 65 + "1" + "}" * 65
        oversized = '{"blob":"' + ("x" * 65536) + '"}'
        cases = {
            "invalid": '{"a":',
            "string": '"text"',
            "array": "[1,2]",
            "number": "1",
            "deep": deep,
            "large": oversized,
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                encoded = value.replace("\\", "\\\\").replace('"', '\\"')
                path = self.write(
                    f"input-{name}.toml",
                    BASE + f'\n[actions.bad]\ncommand = ["true"]\ninput = "{encoded}"\n',
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_rejects_input_base_url_conflict(self):
        cases = {
            "base-first": """\
[actions.bad]
command = ["true"]
baseUrl = "http://localhost:5173"
input = '{"fixture":"qa"}'
""",
            "input-first": """\
[actions.bad]
command = ["true"]
input = '{"fixture":"qa"}'
baseUrl = "http://localhost:5173"
""",
            "base-key": """\
[actions.bad]
command = ["true"]
baseUrl = "http://localhost:5173"
input = '{"baseUrl":"http://localhost:5000"}'
""",
        }
        for name, block in cases.items():
            with self.subTest(name=name):
                path = self.write(f"conflict-{name}.toml", BASE + "\n" + block)
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_air_sentry_existing_actions_unchanged(self):
        plan = json.loads(self.cli("plan", MAIN, "smoke").stdout)
        self.assertEqual(
            plan,
            {
                "project": "air-sentry",
                "target": "local",
                "runtime": "docker-compose",
                "profile": "qa",
                "action": "smoke",
                "command": ["node", ".biodome/scripts/smoke.mjs"],
                "env": {"VITE_CONVEX_URL": "http://127.0.0.1:3210"},
                "outputs": [
                    ".biodome-build/qa/report.json",
                    ".biodome-build/qa/desktop.png",
                    ".biodome-build/qa/mobile.png",
                ],
            },
        )
        negative = self.resolve(MAIN, "negative")
        self.assertNotIn("intent", negative)
        self.assertNotIn("result", negative)
        self.assertEqual(negative["action"], "negative")
        self.assertEqual(negative["profile"], "qa")
        self.assertEqual(negative["command"], ["node", ".biodome/scripts/negative.mjs"])
        self.assertEqual(negative["outputs"], [".biodome-build/qa/negative.json"])
        self.assertEqual(negative["input"], {})


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
