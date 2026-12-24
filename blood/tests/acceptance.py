#!/usr/bin/env python3
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()
MAIN = "examples/air-sentry/biodome.toml"
BASE = (ROOT / MAIN).read_text(encoding="utf-8")
SECOND = BASE.replace('name = "air-sentry"', 'name = "second-project"', 1).replace(
    'command = ["node", ".biodome/scripts/smoke.mjs"]', 'command = ["python3", "scripts/check.py"]', 1
)


def oracle(path, action, target=None):
    with (ROOT / path).open("rb") as handle:
        doc = tomllib.load(handle)
    defaults = doc.get("defaults", {})
    target = target or defaults["target"]
    chosen = doc["actions"][action]
    profile = chosen.get("profile", defaults["profile"])
    return {
        "project": doc["project"]["name"],
        "target": target,
        "runtime": doc["targets"][target]["runtime"],
        "profile": profile,
        "action": action,
        "command": chosen["command"],
        "env": doc["profiles"][profile].get("env", {}),
        "outputs": chosen.get("outputs", []),
    }


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def cli(self, *args, okay=True):
        result = subprocess.run(
            [str(BINARY), *map(str, args)], cwd=ROOT, capture_output=True, text=True, timeout=10
        )
        passed = result.returncode == 0 if okay else result.returncode > 0
        self.assertTrue(passed, f"exit {result.returncode}: {result.stderr or result.stdout}")
        return result

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def assert_plan(self, path, action, target=None):
        args = ["plan", path, action] + (["--target", target] if target else [])
        plan = json.loads(self.cli(*args).stdout)
        expected = oracle(path, action, target)
        self.assertIsInstance(plan, dict)
        self.assertLessEqual(set(expected), set(plan))
        for key, value in expected.items():
            self.assertEqual(plan[key], value)
        for key in ("project", "target", "runtime", "profile", "action"):
            self.assertIsInstance(plan[key], str)
        self.assertTrue(isinstance(plan["command"], list) and all(isinstance(x, str) for x in plan["command"]))
        self.assertTrue(isinstance(plan["env"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in plan["env"].items()))
        self.assertTrue(isinstance(plan["outputs"], list) and all(isinstance(x, str) for x in plan["outputs"]))
        return plan

    def test_valid_plans_and_overrides(self):
        self.cli("validate", MAIN)
        self.assert_plan(MAIN, "smoke")
        self.assert_plan(MAIN, "smoke", "sandbox")
        self.assert_plan(MAIN, "test")
        self.assert_plan(MAIN, "negative")
        second = self.write("second.toml", SECOND)
        self.cli("validate", second)
        plan = self.assert_plan(second, "smoke")
        self.assertEqual((plan["project"], plan["command"]), ("second-project", ["python3", "scripts/check.py"]))

    def test_rejects_unknown_references(self):
        self.cli("plan", MAIN, "smoke", "--target", "missing", okay=False)
        self.cli("plan", MAIN, "missing", okay=False)
        bad = self.write("profile.toml", BASE.replace('profile = "qa"', 'profile = "missing"', 1))
        self.cli("plan", bad, "smoke", okay=False)

    def test_rejects_invalid_configs(self):
        malformed = {
            "malformed.toml": BASE.replace("[project]", "[project", 1),
            "duplicate-key.toml": "schema = 1\n" + BASE,
            "duplicate-table.toml": BASE + "\n[project]\n",
        }
        for name, text in malformed.items():
            with self.assertRaises(tomllib.TOMLDecodeError):
                tomllib.loads(text)
            self.cli("validate", self.write(name, text), okay=False)
        bad_process = BASE.replace('requires = ["web"]', 'requires = ["missing"]', 1)
        self.assertNotEqual(bad_process, BASE)
        tomllib.loads(bad_process)
        self.cli("validate", self.write("bad-process.toml", bad_process), okay=False)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
