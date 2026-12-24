#!/usr/bin/env python3
"""Offline contract tests for built-in PostgreSQL and Redis image rendering.

Invoke from blood/:

    python3 tests/render_services.py bin/biodome

The tests synthesize resolved plan JSON documents and invoke the sibling
`biodome-render` binary. They do not contact Docker or start live services.
"""
import base64
import copy
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()
RENDER = BINARY if BINARY.name == "biodome-render" else BINARY.parent / "biodome-render"

PACKAGE = '{"name":"service-fixture","private":true,"scripts":{"dev":"node server.mjs"},"devDependencies":{}}\n'
LOCK = (
    '{"name":"service-fixture","version":"0.0.0","lockfileVersion":3,"requires":true,'
    '"packages":{"":{"name":"service-fixture","version":"0.0.0"}}}\n'
)

WEB = {
    "command": ["node", "server.mjs"],
    "port": 5173,
    "health": "http://localhost:5173/",
}
POSTGRES = {
    "command": ["/usr/local/bin/biodome-postgres", "5432", "postgres", "postgres"],
    "port": 5432,
    "health": "pg_isready -q -h 127.0.0.1 -p 5432 -U postgres -d postgres",
}
REDIS = {
    "command": ["/usr/local/bin/biodome-redis", "6379"],
    "port": 6379,
    "health": "redis-cli -h 127.0.0.1 -p 6379 ping | grep -qx PONG",
}


def make_plan(runtime="docker-compose", processes=None, action=""):
    return {
        "project": "service-fixture",
        "target": "local",
        "runtime": runtime,
        "profile": "qa",
        "env": {"VITE_APP_ENV": "development"},
        "recipes": {"node": {"source": "biodome/node@20"}},
        "processes": processes
        if processes is not None
        else {"web": copy.deepcopy(WEB), "postgres": copy.deepcopy(POSTGRES), "redis": copy.deepcopy(REDIS)},
        "action": action,
        "command": ["true"] if action else [],
        "outputs": [],
        "requires": [],
        "timeout": "10m",
        "cleanup": "always",
        "input": {},
    }


class RenderServicesContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for binary in (BINARY, RENDER):
            if not binary.is_file():
                raise AssertionError(f"missing binary: {binary}")

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="biodome-render-services-")))
        self.project = self.tmp / "project"
        self.project.mkdir()
        (self.project / "package.json").write_text(PACKAGE, encoding="utf-8")
        (self.project / "package-lock.json").write_text(LOCK, encoding="utf-8")
        (self.project / "server.mjs").write_text("// fixture\n", encoding="utf-8")

    def render(self, name, plan):
        plan_path = self.tmp / f"plan-{name}.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        output = self.tmp / f"out-{name}"
        result = subprocess.run(
            [str(RENDER), str(plan_path), str(self.project), str(output)],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result, output

    def rendered(self, name, plan):
        result, output = self.render(name, plan)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        compose = json.loads((output / "compose.yaml").read_text(encoding="utf-8"))
        dockerfile = (output / "Dockerfile").read_text(encoding="utf-8")
        return compose, dockerfile, output

    def startup_script(self, dockerfile):
        match = re.search(
            r"RUN printf '%s' '([^']+)' \| base64 -d > /usr/local/bin/biodome-startup",
            dockerfile,
        )
        self.assertIsNotNone(match, "missing embedded startup script")
        return base64.b64decode(match.group(1)).decode("utf-8")

    def test_compose_service_image_contract(self):
        compose, dockerfile, _ = self.rendered("compose", make_plan())
        service = compose["services"]["workspace"]
        self.assertEqual(service["ports"], ["127.0.0.1:5173:5173"])
        self.assertEqual(len(service["ports"]), 1)
        health = " ".join(service["healthcheck"]["test"])
        self.assertIn(POSTGRES["health"], health)
        self.assertIn(REDIS["health"], health)
        self.assertIn("| grep -qx PONG", health)
        self.assertIn("postgresql postgresql-client", dockerfile)
        self.assertIn("redis-server redis-tools", dockerfile)
        self.assertIn("/usr/local/bin/biodome-postgres", dockerfile)
        self.assertIn("/usr/local/bin/biodome-redis", dockerfile)
        self.assertIn("initdb -D", dockerfile)
        self.assertIn("--auth=trust", dockerfile)
        self.assertIn("mktemp -d", dockerfile)
        self.assertIn("--bind 127.0.0.1", dockerfile)
        self.assertIn('--save "" --appendonly no', dockerfile)
        self.assertIn("EXPOSE 5173\n", dockerfile)
        self.assertNotIn("EXPOSE 5432", dockerfile)
        self.assertNotIn("EXPOSE 6379", dockerfile)
        self.assertNotIn("ports: [\"5432", dockerfile)
        startup = self.startup_script(dockerfile)
        self.assertIn("wait_health()", startup)
        self.assertIn("within 60s", startup)
        self.assertIn("wait_health 'postgres'", startup)
        self.assertIn("wait_health 'redis'", startup)
        self.assertLess(startup.index("# process postgres"), startup.index("# process web"))
        self.assertLess(startup.index("# process redis"), startup.index("# process web"))
        self.assertGreater(
            startup.index("wait_health 'postgres'"),
            startup.index("# process postgres"),
        )
        self.assertLess(
            startup.index("wait_health 'redis'"),
            startup.index("# process web"),
        )

    def test_firecracker_service_image_adds_iproute2_and_scripts(self):
        compose, dockerfile, _ = self.rendered("firecracker", make_plan("firecracker"))
        service = compose["services"]["workspace"]
        self.assertEqual(service["ports"], ["127.0.0.1:5173:5173"])
        apt_line = next(line for line in dockerfile.splitlines() if "apt-get install" in line and "postgresql" in line)
        self.assertIn("postgresql postgresql-client", apt_line)
        self.assertIn("redis-server redis-tools", apt_line)
        self.assertIn("iproute2", apt_line)
        self.assertIn("/usr/local/bin/biodome-postgres", dockerfile)
        self.assertIn("/usr/local/bin/biodome-redis", dockerfile)

    def test_no_published_or_exposed_data_ports(self):
        compose, dockerfile, _ = self.rendered(
            "services-only",
            make_plan(processes={"postgres": copy.deepcopy(POSTGRES), "redis": copy.deepcopy(REDIS)}),
        )
        self.assertNotIn("ports", compose["services"]["workspace"])
        self.assertNotIn("EXPOSE ", dockerfile)
        compose, dockerfile, _ = self.rendered("action", make_plan(action="check"))
        self.assertNotIn("ports", compose["services"]["workspace"])
        self.assertIn("EXPOSE 5173\n", dockerfile)
        self.assertNotIn("EXPOSE 5432", dockerfile)
        self.assertNotIn("EXPOSE 6379", dockerfile)

    def test_nonservice_projects_have_no_service_artifacts(self):
        processes = {"web": copy.deepcopy(WEB)}
        compose, dockerfile, _ = self.rendered("plain-compose", make_plan(processes=processes))
        self.assertEqual(compose["services"]["workspace"]["ports"], ["127.0.0.1:5173:5173"])
        self.assertNotIn("postgresql", dockerfile)
        self.assertNotIn("redis-server", dockerfile)
        self.assertNotIn("/usr/local/bin/biodome-postgres", dockerfile)
        self.assertNotIn("/usr/local/bin/biodome-redis", dockerfile)
        self.assertNotIn("wait_health", self.startup_script(dockerfile))
        _, firecracker_dockerfile, _ = self.rendered(
            "plain-firecracker", make_plan("firecracker", processes=processes)
        )
        self.assertIn("apt-get install -y --no-install-recommends iproute2", firecracker_dockerfile)
        self.assertNotIn("postgresql", firecracker_dockerfile)
        self.assertNotIn("redis-server", firecracker_dockerfile)

    def test_generated_scripts_are_shell_valid(self):
        _, dockerfile, _ = self.rendered("scripts", make_plan())
        script_dir = self.tmp / "scripts"
        script_dir.mkdir()
        found = 0
        for line in dockerfile.splitlines():
            if not line.startswith("RUN printf '%s\\n' '"):
                continue
            if "/usr/local/bin/biodome-postgres" not in line and "/usr/local/bin/biodome-redis" not in line:
                continue
            found += 1
            shell_line = line[4:].replace("/usr/local/bin/", str(script_dir) + "/")
            result = subprocess.run(["sh", "-c", shell_line], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(found, 2)
        for name in ("biodome-postgres", "biodome-redis"):
            path = script_dir / name
            self.assertTrue(path.is_file(), f"missing generated script {name}")
            self.assertTrue(path.stat().st_mode & 0o111, f"script not executable: {name}")
            check = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True, timeout=10)
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_rejects_invalid_service_processes(self):
        cases = {}
        bad = make_plan()
        bad["processes"]["postgres"]["command"][0] = "/usr/local/bin/biodome-pg"
        cases["bad-pg-executable"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["command"][1] = "5433"
        cases["pg-port-mismatch"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["command"][2] = "Postgres"
        cases["pg-uppercase-user"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["command"][3] = "Bad-DB"
        cases["pg-uppercase-database"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["command"][3] = "1database"
        cases["pg-digit-database"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["command"].append("extra")
        cases["pg-extra-argument"] = bad
        bad = make_plan()
        bad["processes"]["postgres"]["health"] = "pg_isready -q"
        cases["pg-bad-health"] = bad
        bad = make_plan()
        bad["processes"]["redis"]["command"][0] = "/usr/local/bin/redis-server"
        cases["bad-redis-executable"] = bad
        bad = make_plan()
        bad["processes"]["redis"]["command"][1] = "6378"
        cases["redis-port-mismatch"] = bad
        bad = make_plan()
        bad["processes"]["redis"]["command"].append("extra")
        cases["redis-extra-argument"] = bad
        bad = make_plan()
        bad["processes"]["database"] = bad["processes"].pop("postgres")
        cases["wrong-service-name"] = bad
        for name, plan in cases.items():
            with self.subTest(case=name):
                result, output = self.render(name, plan)
                self.assertNotEqual(result.returncode, 0, f"unexpected success for {name}")
                self.assertFalse((output / "compose.yaml").exists())
                self.assertFalse((output / "Dockerfile").exists())


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
