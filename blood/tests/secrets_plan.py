#!/usr/bin/env python3
"""Secret declaration tests for the native Blood planner."""
import json
import os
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
name = "secrets"

[defaults]
target = "local"

[targets.local]
runtime = "docker-compose"

[actions.base]
command = ["true"]
"""


class SecretPlanTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def cli(self, *args, okay=True, env=None):
        result = subprocess.run(
            [str(BINARY), *map(str, args)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        passed = result.returncode == 0 if okay else result.returncode > 0
        self.assertTrue(passed, f"exit {result.returncode}: {result.stderr or result.stdout}")
        return result

    def resolve(self, path, action="base"):
        args = ["resolve", path]
        if action is not None:
            args += ["--action", action]
        return json.loads(self.cli(*args).stdout)

    def config(self, name, extra):
        return self.write(name, BASE + "\n" + extra)

    def test_emits_secret_names_only_in_resolve(self):
        path = self.config(
            "positive.toml",
            """\
[actions.qa]
command = ["node", "qa.mjs"]
secrets = ["TOKEN", "QA_KEY"]
""",
        )
        env = os.environ.copy()
        env["TOKEN"] = "literal-token-value-must-not-appear"
        env["QA_KEY"] = "qa-secret-value-must-not-appear"
        result = self.cli("resolve", path, "--action", "qa", env=env)
        self.assertNotIn("literal-token-value-must-not-appear", result.stdout)
        self.assertNotIn("qa-secret-value-must-not-appear", result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data["secrets"], ["TOKEN", "QA_KEY"])
        self.assertNotIn("TOKEN", data["env"])
        self.assertNotIn("QA_KEY", data["env"])

        plan = json.loads(self.cli("plan", path, "qa", env=env).stdout)
        self.assertNotIn("secrets", plan)
        self.assertNotIn("literal-token-value-must-not-appear", json.dumps(plan))
        self.assertNotIn("secrets", self.resolve(path, "base"))
        self.assertNotIn("secrets", self.resolve(path, None))

    def test_empty_secrets_is_omitted(self):
        path = self.config(
            "empty.toml",
            """\
[actions.empty]
command = ["true"]
secrets = []
""",
        )
        self.assertNotIn("secrets", self.resolve(path, "empty"))

    def test_accepts_32_names_and_128_char_name(self):
        long_name = "S" + ("A" * 126) + "1"
        names = ["SECRET_" + str(i) for i in range(31)] + [long_name]
        self.assertEqual(len(names), 32)
        self.assertEqual(len(names[-1]), 128)
        block = "[actions.many]\ncommand = [\"true\"]\nsecrets = [" + ", ".join(
            json.dumps(name) for name in names
        ) + "]\n"
        path = self.config("many.toml", block)
        data = self.resolve(path, "many")
        self.assertEqual(data["secrets"], names)

    def test_rejects_invalid_secret_names(self):
        bad_names = [
            "",
            "lowercase",
            "MixedCase",
            "1TOKEN",
            "TOKEN-NAME",
            "TOKEN NAME",
            "TOKEN=VALUE",
            "TOKEN:VALUE",
            "TOKEN.NAME",
            ".env",
            ".env.local",
            "./secrets.env",
            "secrets.env",
            "TOKEN\nNAME",
            "ghp_1234567890abcdef",
            "sk_live_1234567890abcdef",
            "github_pat_abc123",
        ]
        for index, name in enumerate(bad_names):
            with self.subTest(name=name):
                path = self.write(
                    f"bad-name-{index}.toml",
                    BASE
                    + f'\n[actions.bad]\ncommand = ["true"]\nsecrets = [{json.dumps(name)}]\n',
                )
                for command in (("validate", path), ("resolve", path, "--action", "bad")):
                    result = self.cli(*command, okay=False)
                    if name:
                        self.assertNotIn(name, result.stdout + result.stderr)

    def test_rejects_too_long_name_too_many_and_duplicates(self):
        too_long = "S" + ("A" * 128)
        cases = {
            "too-long": f'secrets = [{json.dumps(too_long)}]',
            "too-many": "secrets = ["
            + ", ".join(json.dumps(f"SECRET_{i}") for i in range(33))
            + "]",
            "duplicate": 'secrets = ["TOKEN", "TOKEN"]',
        }
        for name, field in cases.items():
            with self.subTest(name=name):
                path = self.write(
                    f"{name}.toml",
                    BASE + f'\n[actions.bad]\ncommand = ["true"]\n{field}\n',
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_rejects_runtime_controls(self):
        controls = [
            "BIODOME_TOKEN",
            "BIODOME_ACTION_NAME",
            "MICROVM_HOME",
            "DOCKER_HOST",
            "COMPOSE_FILE",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "DYLD_LIBRARY_PATH",
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "ENV",
            "BASH_ENV",
            "BASH_FUNC_TOKEN",
            "NODE_OPTIONS",
            "NODE_PATH",
            "TMPDIR",
            "TMP",
            "TEMP",
            "PWD",
            "IFS",
            "PROMPT_COMMAND",
            "PYTHONPATH",
            "LC_ALL",
            "XDG_RUNTIME_DIR",
            "MALLOC_CHECK_",
            "GLIBC_TUNABLES",
            "SSH_AUTH_SOCK",
            "PERL5LIB",
            "JAVA_TOOL_OPTIONS",
            "GIT_SSH_COMMAND",
        ]
        for index, name in enumerate(controls):
            with self.subTest(control=name):
                path = self.write(
                    f"control-{index}.toml",
                    BASE
                    + f'\n[actions.bad]\ncommand = ["true"]\nsecrets = [{json.dumps(name)}]\n',
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_rejects_profile_env_collisions(self):
        path = self.write(
            "profile-collision.toml",
            """\
schema = 1

[project]
name = "secrets"

[defaults]
target = "local"
profile = "base"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
TOKEN = "declared-value"

[profiles.other.env]
QA_KEY = "declared-in-other-profile"

[actions.bad]
command = ["true"]
secrets = ["TOKEN"]

[actions.other-conflict]
command = ["true"]
secrets = ["QA_KEY"]
""",
        )
        self.cli("validate", path, okay=False)
        self.cli("resolve", path, "--action", "bad", okay=False)
        self.cli("resolve", path, "--action", "other-conflict", okay=False)

    def test_rejects_service_env_collisions(self):
        cases = {
            "postgres-pghost": (
                "[services.postgres]\n",
                '"PGHOST"',
            ),
            "postgres-database-url": (
                "[services.postgres]\n",
                '"DATABASE_URL"',
            ),
            "postgres-pguser": (
                "[services.postgres]\n",
                '"PGUSER"',
            ),
            "redis-url": (
                "[services.redis]\n",
                '"REDIS_URL"',
            ),
        }
        for name, (service, secret) in cases.items():
            with self.subTest(name=name):
                path = self.write(
                    f"{name}.toml",
                    BASE
                    + f"\n{service}\n[actions.bad]\ncommand = [\"true\"]\nsecrets = [{secret}]\n",
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "bad", okay=False)

    def test_fixture_schema_unchanged(self):
        data = self.resolve(MAIN, "smoke")
        self.assertNotIn("secrets", data)
        plan = json.loads(self.cli("plan", MAIN, "smoke").stdout)
        self.assertNotIn("secrets", plan)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
