#!/usr/bin/env python3
"""Contract tests for the native `biodome resolve` command.

`resolve` is the read-only native configuration contract that replaces the
JavaScript planner for the Air Sentry fixture. It accepts optional target,
profile and action overrides and returns the fully resolved plan as JSON.
"""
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

REQUIRED_KEYS = {
    "project",
    "target",
    "runtime",
    "profile",
    "env",
    "recipes",
    "processes",
    "action",
    "command",
    "outputs",
    "requires",
    "timeout",
    "cleanup",
    "input",
}

MINIMAL = """\
schema = 1

[project]
name = "minimal"

[defaults]
target = "local"
profile = "base"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
X = "1"

[actions.hello]
command = ["python3", "-c", "print('ok')"]

[actions.url]
command = ["node", "check.mjs"]
baseUrl = "http://example.test"

[actions.timed]
command = ["node", "timed.mjs"]
timeout = "45s"
cleanup = "on-success"
"""


class ResolveContract(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def cli(self, *args, okay=True):
        result = subprocess.run(
            [str(BINARY), "resolve", *map(str, args)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        passed = result.returncode == 0 if okay else result.returncode > 0
        self.assertTrue(passed, f"exit {result.returncode}: {result.stderr or result.stdout}")
        return result

    def resolve(self, path, *flags):
        result = self.cli(path, *flags)
        data = json.loads(result.stdout)
        self.assert_shape(data)
        return data

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def assert_string_list(self, value, name):
        self.assertIsInstance(value, list, name)
        self.assertTrue(all(isinstance(item, str) for item in value), name)

    def assert_shape(self, data):
        self.assertIsInstance(data, dict)
        self.assertLessEqual(REQUIRED_KEYS, set(data))
        for key in ("project", "target", "runtime", "profile", "action", "timeout", "cleanup"):
            self.assertIsInstance(data[key], str, key)
        self.assertIsInstance(data["env"], dict)
        self.assertTrue(
            all(isinstance(k, str) and isinstance(v, str) for k, v in data["env"].items()),
            "env must map strings to strings",
        )
        self.assertIsInstance(data["recipes"], dict)
        for name, recipe in data["recipes"].items():
            self.assertIsInstance(name, str)
            self.assertIsInstance(recipe, dict, name)
            self.assertIsInstance(recipe.get("source"), str, f"recipes.{name}.source")
        self.assertIsInstance(data["processes"], dict)
        for name, process in data["processes"].items():
            self.assertIsInstance(name, str)
            self.assertIsInstance(process, dict, name)
            self.assert_string_list(process.get("command"), f"processes.{name}.command")
            self.assertIsInstance(process.get("port"), int, f"processes.{name}.port")
            self.assertNotIsInstance(process.get("port"), bool)
            self.assertIsInstance(process.get("health"), str, f"processes.{name}.health")
        self.assert_string_list(data["command"], "command")
        self.assert_string_list(data["outputs"], "outputs")
        self.assert_string_list(data["requires"], "requires")
        self.assertIsInstance(data["input"], dict)

    def test_fixture_declares_native_contract(self):
        with (ROOT / MAIN).open("rb") as handle:
            doc = tomllib.load(handle)
        self.assertEqual(doc["project"]["name"], "air-sentry")
        self.assertEqual(doc["defaults"], {"target": "local", "profile": "development"})
        self.assertEqual(doc["targets"]["local"]["runtime"], "docker-compose")
        self.assertEqual(doc["targets"]["sandbox"]["runtime"], "firecracker")
        self.assertEqual(doc["recipes"]["node"]["source"], "biodome/node@22")
        self.assertEqual(doc["recipes"]["browser"]["source"], "biodome/computer-use@1")
        process = doc["processes"]["web"]
        self.assertEqual(
            process["command"],
            ["npm", "run", "dev:web", "--", "--host", "0.0.0.0", "--port", "5173", "--strictPort"],
        )
        self.assertEqual(process["port"], 5173)
        self.assertEqual(process["health"], "http://localhost:5173/")
        smoke = doc["actions"]["smoke"]
        self.assertEqual(smoke["profile"], "qa")
        self.assertEqual(smoke["baseUrl"], "http://localhost:5173")
        self.assertEqual(smoke["timeout"], "10m")
        self.assertEqual(smoke["cleanup"], "always")
        self.assertEqual(
            smoke["outputs"],
            [
                ".biodome-build/qa/report.json",
                ".biodome-build/qa/desktop.png",
                ".biodome-build/qa/mobile.png",
            ],
        )
        self.assertEqual(smoke["requires"], ["web"])
        self.assertEqual(doc["actions"]["typecheck"]["command"], ["npm", "run", "typecheck"])
        self.assertEqual(doc["actions"]["negative"]["profile"], "qa")

    def test_resolves_air_sentry_smoke(self):
        data = self.resolve(MAIN, "--action", "smoke")
        self.assertEqual(data["project"], "air-sentry")
        self.assertEqual(data["target"], "local")
        self.assertEqual(data["runtime"], "docker-compose")
        self.assertEqual(data["profile"], "qa")
        self.assertEqual(data["env"], {"VITE_CONVEX_URL": "http://127.0.0.1:3210"})
        self.assertEqual(
            data["recipes"],
            {
                "node": {"source": "biodome/node@22"},
                "browser": {"source": "biodome/computer-use@1"},
            },
        )
        self.assertEqual(
            data["processes"],
            {
                "web": {
                    "command": [
                        "npm",
                        "run",
                        "dev:web",
                        "--",
                        "--host",
                        "0.0.0.0",
                        "--port",
                        "5173",
                        "--strictPort",
                    ],
                    "port": 5173,
                    "health": "http://localhost:5173/",
                }
            },
        )
        self.assertEqual(data["action"], "smoke")
        self.assertEqual(data["command"], ["node", ".biodome/scripts/smoke.mjs"])
        self.assertEqual(
            data["outputs"],
            [
                ".biodome-build/qa/report.json",
                ".biodome-build/qa/desktop.png",
                ".biodome-build/qa/mobile.png",
            ],
        )
        self.assertEqual(data["requires"], ["web"])
        self.assertEqual(data["timeout"], "10m")
        self.assertEqual(data["cleanup"], "always")
        self.assertEqual(data["input"], {"baseUrl": "http://localhost:5173"})

    def test_resolves_no_action_and_target_override(self):
        data = self.resolve(MAIN)
        self.assertEqual(data["project"], "air-sentry")
        self.assertEqual(data["target"], "local")
        self.assertEqual(data["runtime"], "docker-compose")
        self.assertEqual(data["profile"], "development")
        self.assertEqual(data["env"], {"VITE_APP_ENV": "development"})
        self.assertEqual(data["action"], "")
        self.assertEqual(data["command"], [])
        self.assertEqual(data["outputs"], [])
        self.assertEqual(data["requires"], [])
        self.assertEqual(data["timeout"], "10m")
        self.assertEqual(data["cleanup"], "always")
        self.assertEqual(data["input"], {})

        sandbox = self.resolve(MAIN, "--action", "smoke", "--target", "sandbox")
        self.assertEqual(sandbox["target"], "sandbox")
        self.assertEqual(sandbox["runtime"], "firecracker")
        self.assertEqual(sandbox["profile"], "qa")
        self.assertEqual(sandbox["command"], ["node", ".biodome/scripts/smoke.mjs"])

    def test_resolves_other_actions_and_profile_override(self):
        test = self.resolve(MAIN, "--action", "test")
        self.assertEqual(test["profile"], "development")
        self.assertEqual(test["env"], {"VITE_APP_ENV": "development"})
        self.assertEqual(test["action"], "test")
        self.assertEqual(test["command"], ["npm", "test"])
        self.assertEqual(test["outputs"], [])
        self.assertEqual(test["requires"], [])
        self.assertEqual(test["timeout"], "10m")
        self.assertEqual(test["cleanup"], "always")
        self.assertEqual(test["input"], {})

        typecheck = self.resolve(MAIN, "--action", "typecheck")
        self.assertEqual(typecheck["action"], "typecheck")
        self.assertEqual(typecheck["command"], ["npm", "run", "typecheck"])
        self.assertEqual(typecheck["profile"], "development")
        self.assertEqual(typecheck["outputs"], [])
        self.assertEqual(typecheck["timeout"], "10m")
        self.assertEqual(typecheck["cleanup"], "always")

        negative = self.resolve(MAIN, "--action", "negative")
        self.assertEqual(negative["profile"], "qa")
        self.assertEqual(negative["env"], {"VITE_CONVEX_URL": "http://127.0.0.1:3210"})
        self.assertEqual(negative["command"], ["node", ".biodome/scripts/negative.mjs"])
        self.assertEqual(negative["outputs"], [".biodome-build/qa/negative.json"])
        self.assertEqual(negative["timeout"], "10m")
        self.assertEqual(negative["cleanup"], "always")

        override = self.resolve(MAIN, "--action", "smoke", "--profile", "development")
        self.assertEqual(override["profile"], "development")
        self.assertEqual(override["env"], {"VITE_APP_ENV": "development"})
        self.assertEqual(override["command"], ["node", ".biodome/scripts/smoke.mjs"])

    def test_defaults_and_input_for_minimal_config(self):
        path = self.write("minimal.toml", MINIMAL)
        no_action = self.resolve(path)
        self.assertEqual(no_action["project"], "minimal")
        self.assertEqual(no_action["profile"], "base")
        self.assertEqual(no_action["env"], {"X": "1"})
        self.assertEqual(no_action["recipes"], {})
        self.assertEqual(no_action["processes"], {})
        self.assertEqual(no_action["action"], "")
        self.assertEqual(no_action["command"], [])
        self.assertEqual(no_action["timeout"], "10m")
        self.assertEqual(no_action["cleanup"], "always")
        self.assertEqual(no_action["input"], {})

        hello = self.resolve(path, "--action", "hello")
        self.assertEqual(hello["action"], "hello")
        self.assertEqual(hello["command"], ["python3", "-c", "print('ok')"])
        self.assertEqual(hello["timeout"], "10m")
        self.assertEqual(hello["cleanup"], "always")
        self.assertEqual(hello["input"], {})

        url = self.resolve(path, "--action", "url")
        self.assertEqual(url["input"], {"baseUrl": "http://example.test"})
        self.assertEqual(url["timeout"], "10m")
        self.assertEqual(url["cleanup"], "always")

        timed = self.resolve(path, "--action", "timed")
        self.assertEqual(timed["timeout"], "45s")
        self.assertEqual(timed["cleanup"], "on-success")
        self.assertEqual(timed["input"], {})

    def test_rejects_unknown_references_and_invalid_configs(self):
        self.cli(MAIN, "--action", "smoke", "--target", "missing", okay=False)
        self.cli(MAIN, "--action", "smoke", "--profile", "missing", okay=False)
        self.cli(MAIN, "--action", "missing", okay=False)

        base = (ROOT / MAIN).read_text(encoding="utf-8")
        bad_requires = base.replace('requires = ["web"]', 'requires = ["missing"]', 1)
        self.assertNotEqual(bad_requires, base)
        tomllib.loads(bad_requires)
        self.cli(self.write("bad-requires.toml", bad_requires), "--action", "smoke", okay=False)

        malformed = {
            "malformed.toml": base.replace("[project]", "[project", 1),
            "duplicate-key.toml": "schema = 1\n" + base,
            "duplicate-table.toml": base + "\n[project]\n",
        }
        for name, text in malformed.items():
            with self.assertRaises(tomllib.TOMLDecodeError):
                tomllib.loads(text)
            self.cli(self.write(name, text), "--action", "smoke", okay=False)

        missing_action = self.write("no-action.toml", MINIMAL.replace("[actions.hello]", "[profiles.other.env]\nY = \"2\"\n\n[actions.other]", 1))
        self.cli(missing_action, "--action", "hello", okay=False)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
