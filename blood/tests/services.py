#!/usr/bin/env python3
"""Service declaration tests for the native Blood planner."""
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
name = "services"

[defaults]
target = "local"
profile = "base"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
APP_ENV = "test"

[actions.check]
command = ["node", "check.mjs"]
"""


class ServicePlanTests(unittest.TestCase):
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

    def resolve(self, path, action="check"):
        args = ["resolve", path]
        if action is not None:
            args += ["--action", action]
        return json.loads(self.cli(*args).stdout)

    def config(self, name, extra):
        return self.write(name, BASE + "\n" + extra)

    def test_postgres_defaults_prepend_process_requires_and_env(self):
        path = self.config(
            "postgres-defaults.toml",
            """\
[services.postgres]

[processes.web]
command = ["npm", "run", "dev"]
port = 5173

[actions.with_web]
command = ["node", "qa.mjs"]
requires = ["web"]
""",
        )
        data = self.resolve(path, "with_web")
        self.assertEqual(list(data["processes"].keys()), ["postgres", "web"])
        self.assertEqual(
            data["processes"]["postgres"],
            {
                "command": [
                    "/usr/local/bin/biodome-postgres",
                    "5432",
                    "postgres",
                    "postgres",
                ],
                "port": 5432,
                "health": "pg_isready -q -h 127.0.0.1 -p 5432 -U postgres -d postgres",
            },
        )
        self.assertEqual(data["requires"], ["postgres", "web"])
        self.assertEqual(
            data["env"],
            {
                "APP_ENV": "test",
                "PGHOST": "127.0.0.1",
                "PGPORT": "5432",
                "PGUSER": "postgres",
                "PGDATABASE": "postgres",
                "DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/postgres",
            },
        )

        no_action = self.resolve(path, None)
        self.assertEqual(list(no_action["processes"].keys()), ["postgres", "web"])
        self.assertEqual(no_action["env"]["DATABASE_URL"], "postgresql://postgres@127.0.0.1:5432/postgres")

    def test_postgres_custom_port_user_database(self):
        path = self.config(
            "postgres-custom.toml",
            """\
[services.postgres]
port = 55432
user = "app_user"
database = "app_db"
""",
        )
        data = self.resolve(path)
        self.assertEqual(
            data["processes"]["postgres"],
            {
                "command": [
                    "/usr/local/bin/biodome-postgres",
                    "55432",
                    "app_user",
                    "app_db",
                ],
                "port": 55432,
                "health": "pg_isready -q -h 127.0.0.1 -p 55432 -U app_user -d app_db",
            },
        )
        self.assertEqual(data["requires"], ["postgres"])
        self.assertEqual(data["env"]["PGPORT"], "55432")
        self.assertEqual(data["env"]["PGUSER"], "app_user")
        self.assertEqual(data["env"]["PGDATABASE"], "app_db")
        self.assertEqual(
            data["env"]["DATABASE_URL"],
            "postgresql://app_user@127.0.0.1:55432/app_db",
        )

    def test_redis_defaults_and_custom_port(self):
        path = self.config(
            "redis.toml",
            """\
[services.redis]

[actions.redis-default]
command = ["true"]
""",
        )
        data = self.resolve(path, "redis-default")
        self.assertEqual(list(data["processes"].keys()), ["redis"])
        self.assertEqual(
            data["processes"]["redis"],
            {
                "command": ["/usr/local/bin/biodome-redis", "6379"],
                "port": 6379,
                "health": "redis-cli -h 127.0.0.1 -p 6379 ping | grep -qx PONG",
            },
        )
        self.assertEqual(data["requires"], ["redis"])
        self.assertEqual(data["env"]["REDIS_URL"], "redis://127.0.0.1:6379/0")

        custom = self.config(
            "redis-custom.toml",
            """\
[services.redis]
port = 6380
""",
        )
        data = self.resolve(custom)
        self.assertEqual(
            data["processes"]["redis"]["command"],
            ["/usr/local/bin/biodome-redis", "6380"],
        )
        self.assertEqual(
            data["processes"]["redis"]["health"],
            "redis-cli -h 127.0.0.1 -p 6380 ping | grep -qx PONG",
        )
        self.assertEqual(data["env"]["REDIS_URL"], "redis://127.0.0.1:6380/0")

    def test_both_services_order_and_deduplicated_requires(self):
        path = self.config(
            "both.toml",
            """\
[services.postgres]

[services.redis]

[processes.web]
command = ["npm", "run", "dev"]
port = 5173

[actions.explicit]
command = ["true"]
requires = ["web", "postgres"]

[actions.none]
command = ["true"]
""",
        )
        data = self.resolve(path, "explicit")
        self.assertEqual(list(data["processes"].keys()), ["postgres", "redis", "web"])
        self.assertEqual(data["requires"], ["postgres", "redis", "web"])
        self.assertEqual(
            data["env"],
            {
                "APP_ENV": "test",
                "PGHOST": "127.0.0.1",
                "PGPORT": "5432",
                "PGUSER": "postgres",
                "PGDATABASE": "postgres",
                "DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/postgres",
                "REDIS_URL": "redis://127.0.0.1:6379/0",
            },
        )
        self.assertEqual(self.resolve(path, "none")["requires"], ["postgres", "redis"])

    def test_rejects_unknown_services_fields_and_secrets(self):
        bad_blocks = {
            "unknown-service": "[services.mysql]\n",
            "unknown-field": '[services.postgres]\nhost = "localhost"\n',
            "password-postgres": '[services.postgres]\npassword = "secret"\n',
            "password-redis": '[services.redis]\npassword = "secret"\n',
            "redis-user": '[services.redis]\nuser = "app"\n',
            "redis-database": '[services.redis]\ndatabase = "app"\n',
            "postgres-port-zero": "[services.postgres]\nport = 0\n",
            "postgres-port-large": "[services.postgres]\nport = 65536\n",
            "redis-port-string": '[services.redis]\nport = "6379"\n',
        }
        for name, block in bad_blocks.items():
            with self.subTest(name=name):
                path = self.write(f"bad-{name}.toml", BASE + "\n" + block)
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "check", okay=False)

    def test_rejects_unsafe_postgres_identifiers(self):
        bad_values = ["", "Postgres", "app-user", "app user", "1app", "app;drop", "app.name"]
        for index, value in enumerate(bad_values):
            with self.subTest(value=value):
                escaped = json.dumps(value)
                for field in ("user", "database"):
                    with self.subTest(field=field):
                        path = self.write(
                            f"ident-{index}-{field}.toml",
                            BASE + f"\n[services.postgres]\n{field} = {escaped}\n",
                        )
                        self.cli("validate", path, okay=False)
                        self.cli("resolve", path, "--action", "check", okay=False)

    def test_rejects_duplicate_names_and_port_collisions(self):
        cases = {
            "service-process-name": """\
[services.postgres]

[processes.postgres]
command = ["true"]
port = 6000
""",
            "service-service-port": """\
[services.postgres]
port = 6379

[services.redis]
port = 6379
""",
            "service-process-port": """\
[services.postgres]

[processes.web]
command = ["true"]
port = 5432
""",
            "process-process-port": """\
[processes.web]
command = ["true"]
port = 6000

[processes.other]
command = ["true"]
port = 6000
""",
            "duplicate-table": """\
[services.postgres]

[services.postgres]
""",
        }
        for name, block in cases.items():
            with self.subTest(name=name):
                path = self.write(f"collision-{name}.toml", BASE + "\n" + block)
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "check", okay=False)

    def test_rejects_conflicting_profile_env_overrides(self):
        conflicting = {
            "PGHOST": '"localhost"',
            "PGPORT": '"5433"',
            "PGUSER": '"other"',
            "PGDATABASE": '"other"',
            "DATABASE_URL": '"postgresql://other@127.0.0.1:5432/other"',
        }
        for key, value in conflicting.items():
            with self.subTest(key=key):
                path = self.write(
                    f"conflict-{key}.toml",
                    f"""\
schema = 1

[project]
name = "services"

[defaults]
target = "local"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
{key} = {value}

[services.postgres]

[actions.check]
command = ["true"]
""",
                )
                self.cli("validate", path, okay=False)
                self.cli("resolve", path, "--action", "check", okay=False)

        redis_conflict = self.config(
            "redis-conflict.toml",
            """\
[services.redis]
""",
        )
        text = redis_conflict.read_text(encoding="utf-8").replace(
            'APP_ENV = "test"', 'APP_ENV = "test"\nREDIS_URL = "redis://127.0.0.1:9999/0"'
        )
        redis_conflict.write_text(text, encoding="utf-8")
        self.cli("validate", redis_conflict, okay=False)
        self.cli("resolve", redis_conflict, "--action", "check", okay=False)

    def test_matching_profile_env_is_not_a_conflict(self):
        path = self.write(
            "matching.toml",
            """\
schema = 1

[project]
name = "services"

[defaults]
target = "local"

[targets.local]
runtime = "docker-compose"

[profiles.base.env]
PGHOST = "127.0.0.1"

[services.postgres]

[actions.check]
command = ["true"]
""",
        )
        data = self.resolve(path)
        self.assertEqual(data["env"]["PGHOST"], "127.0.0.1")
        self.assertEqual(data["env"]["DATABASE_URL"], "postgresql://postgres@127.0.0.1:5432/postgres")

    def test_fixture_output_has_no_builtin_services(self):
        data = self.resolve(MAIN, "smoke")
        self.assertEqual(set(data["processes"].keys()), {"web"})
        self.assertEqual(set(data["env"].keys()), {"VITE_CONVEX_URL"})
        self.assertEqual(data["requires"], ["web"])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
