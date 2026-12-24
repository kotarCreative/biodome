#!/usr/bin/env python3
"""Offline contract tests for the native Blood renderer.

Invoke from blood/:

    python3 tests/render.py bin/biodome

The sibling `biodome-render` binary is resolved next to the supplied CLI.
Plans are produced by the real `biodome resolve` command for a minimal
temporary project and rendered with the real helper; no Docker daemon is
contacted.
"""
import base64
import copy
import fnmatch
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()
RENDER = BINARY.parent / "biodome-render"
SECRET_MARKER = "BIODOME_RENDER_OFFLINE_SECRET_MARKER"

PACKAGE = '{"name":"render-fixture","private":true,"scripts":{"dev":"vite"},"devDependencies":{}}\n'
LOCK = (
    '{"name":"render-fixture","version":"0.0.0","lockfileVersion":3,"requires":true,'
    '"packages":{"":{"name":"render-fixture","version":"0.0.0"}}}\n'
)

FIXTURE = """\
schema = 1

[project]
name = "render-fixture"

[defaults]
target = "local"
profile = "qa"

[targets.local]
runtime = "docker-compose"

[targets.sandbox]
runtime = "firecracker"

[profiles.qa.env]
VITE_CONVEX_URL = "http://127.0.0.1:3210"

[recipes.node]
source = "biodome/node@22"

[recipes.browser]
source = "biodome/computer-use@1"

[processes.web]
command = ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "5173", "--strictPort"]
port = 5173
health = "http://localhost:5173/"

[actions.smoke]
command = ["node", ".biodome/scripts/smoke.mjs"]
profile = "qa"
baseUrl = "http://localhost:5173"
outputs = [".biodome-build/qa/report.json"]
requires = ["web"]
timeout = "10m"
cleanup = "always"
"""


def ignored(relative, patterns):
    """Small Dockerignore matcher for the generated reject-only patterns."""
    relative = relative.lstrip("/")
    parts = relative.split("/")
    for raw in patterns:
        pattern = raw.strip()
        if not pattern or pattern.startswith("#"):
            continue
        if pattern.startswith("**/"):
            pattern = pattern[3:]
            if "/" not in pattern:
                if any(fnmatch.fnmatchcase(part, pattern) for part in parts):
                    return True
                continue
            for i in range(len(parts)):
                suffix = "/".join(parts[i:])
                if fnmatch.fnmatchcase(suffix, pattern):
                    return True
                prefix = pattern.rstrip("/")
                if suffix == prefix or suffix.startswith(prefix + "/"):
                    return True
            continue
        if "/" not in pattern:
            if any(fnmatch.fnmatchcase(part, pattern) for part in parts):
                return True
        else:
            if fnmatch.fnmatchcase(relative, pattern):
                return True
            prefix = pattern.rstrip("/")
            if relative == prefix or relative.startswith(prefix + "/"):
                return True
    return False


def compose_build_path(path):
    """Compose interpolation plus Buildx bake ${...} protection for build paths."""
    text = str(path)
    out = []
    for index, char in enumerate(text):
        if char == "$" and index + 1 < len(text) and text[index + 1] == "{":
            out.append("$$")
        else:
            out.append(char)
    return "".join(out).replace("$", "$$")


class RenderContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for binary in (BINARY, RENDER):
            if not binary.is_file():
                raise AssertionError(f"missing binary: {binary}")

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="biodome-render-test-")))
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.toml = self.project / ".biodome" / "biodome.toml"
        self.toml.parent.mkdir(parents=True)
        self.toml.write_text(FIXTURE, encoding="utf-8")
        (self.project / "package.json").write_text(PACKAGE, encoding="utf-8")
        (self.project / "package-lock.json").write_text(LOCK, encoding="utf-8")
        for relative, text in (
            (".biodome/scripts/smoke.mjs", "// fixture\n"),
            (".biodome/lib/browser.mjs", "export {};\n"),
            ("convex/_generated/api.js", "export {};\n"),
            ("src/main.ts", "export {};\n"),
            ("src/environment.ts", "export {};\n"),
        ):
            path = self.project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for relative in (
            ".env",
            ".env.local",
            "config/.env.production",
            "prod.env",
            "foo.env.local",
            ".git/config",
            ".biodome-build/secret.txt",
            "node_modules/pkg/token",
            "credentials.json",
            "id_rsa",
            "secret.pem",
            ".npmrc",
            "nested/.npmrc",
            ".docker/config.json",
            "nested/.config/docker/config.json",
            "nested/.config/containers/auth.json",
            ".dockercfg",
            "containers/auth.json",
            ".aws/credentials",
            ".ssh/id_rsa",
            ".netrc",
            ".pypirc",
        ):
            path = self.project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{SECRET_MARKER}\n", encoding="utf-8")

    def resolve(self, toml=None, *flags, okay=True):
        result = subprocess.run(
            [str(BINARY), "resolve", str(toml or self.toml), *map(str, flags)],
            cwd=self.project,
            capture_output=True,
            text=True,
            timeout=10,
        )
        passed = result.returncode == 0 if okay else result.returncode > 0
        self.assertTrue(passed, f"resolve exit {result.returncode}: {result.stderr or result.stdout}")
        return json.loads(result.stdout) if okay else result

    def render(self, name, toml=None, *flags):
        plan = self.resolve(toml, *flags)
        return self.render_plan(name, plan)

    def render_plan(self, name, plan):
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
        return result, plan, output

    def rendered(self, name, *flags):
        result, plan, output = self.render(name, None, *flags)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        compose = json.loads((output / "compose.yaml").read_text(encoding="utf-8"))
        dockerfile = (output / "Dockerfile").read_text(encoding="utf-8")
        ignore = (output / "Dockerfile.dockerignore").read_text(encoding="utf-8")
        return plan, output, compose, dockerfile, ignore

    def service(self, compose):
        self.assertEqual(list(compose.get("services", {})), ["workspace"])
        return compose["services"]["workspace"]

    def test_interactive_and_action_rendering(self):
        plan, output, compose, dockerfile, _ = self.rendered("interactive")
        service = self.service(compose)
        self.assertEqual(plan["action"], "")
        self.assertEqual(service["ports"], ["127.0.0.1:5173:5173"])
        self.assertTrue(all(port.startswith("127.0.0.1:") for port in service["ports"]))
        self.assertNotIn("0.0.0.0", json.dumps(service["ports"]))
        self.assertEqual(service["working_dir"], "/workspace")
        self.assertEqual(Path(service["build"]["context"]), self.project.resolve())
        self.assertEqual(Path(service["build"]["dockerfile"]), (output / "Dockerfile").resolve())
        self.assertEqual(service["image"], "biodome-native-${COMPOSE_PROJECT_NAME}:latest")
        self.assertNotIn("volumes", compose)
        self.assertNotIn("volumes", service)
        self.assertNotIn("container_name", service)
        env = service["environment"]
        self.assertEqual(env["VITE_CONVEX_URL"], "http://127.0.0.1:3210")
        self.assertFalse(any(key.startswith("BIODOME_ACTION_") for key in env))
        health = " ".join(service["healthcheck"]["test"])
        self.assertIn("curl", health)
        self.assertIn("http://localhost:5173/", health)
        self.assertIn("FROM node:22-slim AS base", dockerfile)
        self.assertIn("npm ci", dockerfile)
        self.assertIn("COPY . /workspace/", dockerfile)
        self.assertIn("USER biodome", dockerfile)
        self.assertIn("agent-browser --version", dockerfile)
        self.assertIn("/usr/local/bin/biodome-chromium", dockerfile)

        action_plan, _, action_compose, _, _ = self.rendered("smoke", "--action", "smoke")
        action_service = self.service(action_compose)
        self.assertEqual(action_plan["action"], "smoke")
        self.assertNotIn("ports", action_service)
        self.assertEqual(action_service["image"], service["image"])
        self.assertNotIn("volumes", action_compose)
        self.assertNotIn("volumes", action_service)
        action_env = action_service["environment"]
        self.assertEqual(action_env["BIODOME_ACTION_NAME"], "smoke")
        self.assertEqual(
            json.loads(action_env["BIODOME_ACTION_INPUT"]),
            {"baseUrl": "http://localhost:5173"},
        )
        self.assertEqual(
            json.loads(action_env["BIODOME_ACTION_OUTPUTS"]),
            [".biodome-build/qa/report.json"],
        )
        self.assertTrue(action_env["AGENT_BROWSER_EXECUTABLE_PATH"].endswith("biodome-chromium"))

    def test_generated_ignore_excludes_credentials_and_keeps_sources(self):
        _, output, _, _, ignore = self.rendered("ignore")
        patterns = ignore.splitlines()
        for path in (
            ".env",
            ".env.local",
            "config/.env.production",
            "prod.env",
            "foo.env.local",
            ".git/config",
            ".biodome-build/secret.txt",
            "node_modules/pkg/token",
            "credentials.json",
            "id_rsa",
            "secret.pem",
            ".npmrc",
            "nested/.npmrc",
            ".docker/config.json",
            "nested/.config/docker/config.json",
            "nested/.config/containers/auth.json",
            ".dockercfg",
            "containers/auth.json",
            ".aws/credentials",
            ".ssh/id_rsa",
            ".netrc",
            ".pypirc",
        ):
            self.assertTrue(ignored(path, patterns), f"not ignored: {path}")
        for path in (
            "package.json",
            "package-lock.json",
            "src/main.ts",
            "src/environment.ts",
            "convex/_generated/api.js",
            ".biodome/scripts/smoke.mjs",
            ".biodome/lib/browser.mjs",
        ):
            self.assertFalse(ignored(path, patterns), f"unexpectedly ignored: {path}")
        for name in ("compose.yaml", "Dockerfile", "Dockerfile.dockerignore"):
            text = (output / name).read_text(encoding="utf-8")
            self.assertNotIn(SECRET_MARKER, text, f"secret marker leaked into {name}")
            self.assertNotIn(".env.local", text if name != "Dockerfile.dockerignore" else "")

    def test_node_versions_preserve_browser_recipe(self):
        dockerfiles = {}
        for version in ("20", "22", "24"):
            toml = self.project / f"node-{version}.toml"
            toml.write_text(
                FIXTURE.replace(
                    'source = "biodome/node@22"',
                    f'source = "biodome/node@{version}"',
                    1,
                ),
                encoding="utf-8",
            )
            result, plan, output = self.render(f"node-{version}", toml)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(plan["recipes"]["node"]["source"], f"biodome/node@{version}")
            dockerfile = (output / "Dockerfile").read_text(encoding="utf-8")
            compose = json.loads((output / "compose.yaml").read_text(encoding="utf-8"))
            self.assertIn(f"FROM node:{version}-slim AS base\n", dockerfile)
            self.assertIn("RUN agent-browser --version", dockerfile)
            self.assertIn("/usr/local/bin/biodome-chromium", dockerfile)
            self.assertIn("fonts-noto-cjk", dockerfile)
            self.assertEqual(
                compose["services"]["workspace"]["environment"]["AGENT_BROWSER_EXECUTABLE_PATH"],
                "/usr/local/bin/biodome-chromium",
            )
            dockerfiles[version] = dockerfile
        normalized = {
            version: text.replace(f"FROM node:{version}-slim AS base", "FROM node:X-slim AS base")
            for version, text in dockerfiles.items()
        }
        self.assertEqual(normalized["20"], normalized["22"])
        self.assertEqual(normalized["24"], normalized["22"])

    def test_accepts_intent_and_result_metadata_without_rendering_values(self):
        base_result, _, output = self.render("meta-base", None, "--action", "smoke")
        self.assertEqual(base_result.returncode, 0, base_result.stderr or base_result.stdout)
        baseline = {
            name: (output / name).read_bytes()
            for name in ("compose.yaml", "Dockerfile", "Dockerfile.dockerignore")
        }
        plan = self.resolve(None, "--action", "smoke")
        plan["intent"] = "Verify renderer metadata acceptance only"
        plan["result"] = "qa/result.json"
        plan_path = self.tmp / "plan-meta.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        result = subprocess.run(
            [str(RENDER), str(plan_path), str(self.project), str(output)],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for name, expected in baseline.items():
            self.assertEqual(
                (output / name).read_bytes(),
                expected,
                f"metadata changed {name}",
            )
            self.assertNotIn(plan["intent"], (output / name).read_text(encoding="utf-8"))
            self.assertNotIn(plan["result"], (output / name).read_text(encoding="utf-8"))

    def test_accepts_secret_names_without_rendering_them(self):
        base_plan = self.resolve(None, "--action", "smoke")
        result, _, output = self.render_plan("secrets", base_plan)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        baseline = {
            name: (output / name).read_bytes()
            for name in ("compose.yaml", "Dockerfile", "Dockerfile.dockerignore")
        }
        plan = copy.deepcopy(base_plan)
        plan["secrets"] = ["ACTION_TOKEN", "DB_PASSWORD", "_PRIVATE_2"]
        result, _, _ = self.render_plan("secrets", plan)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for name, expected in baseline.items():
            data = (output / name).read_bytes()
            self.assertEqual(data, expected, f"secrets changed {name}")
            text = data.decode("utf-8")
            for secret in plan["secrets"]:
                self.assertNotIn(secret, text, f"secret name leaked into {name}")
        plan["secrets"] = []
        result, _, _ = self.render_plan("secrets", plan)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for name, expected in baseline.items():
            self.assertEqual((output / name).read_bytes(), expected, f"empty secrets changed {name}")

    def test_rejects_malformed_secrets(self):
        base_plan = self.resolve(None, "--action", "smoke")
        bad_values = {
            "string": "ACTION_TOKEN",
            "object": {"ACTION_TOKEN": "SECRET_VALUE"},
            "number-item": [123],
            "lowercase": ["action_token"],
            "mixed-case": ["ActionToken"],
            "leading-digit": ["1TOKEN"],
            "hyphen": ["ACTION-TOKEN"],
            "assignment": ["ACTION_TOKEN=value"],
            "dollar": ["$ACTION_TOKEN"],
            "braces": ["${ACTION_TOKEN}"],
            "empty": [""],
            "space": [" ACTION_TOKEN"],
            "duplicate": ["ACTION_TOKEN", "ACTION_TOKEN"],
            "nul": ["ACTION_TOKEN\u0000"],
        }
        for name, value in bad_values.items():
            with self.subTest(case=name):
                plan = copy.deepcopy(base_plan)
                plan["secrets"] = value
                result, _, output = self.render_plan(f"bad-secrets-{name}", plan)
                self.assertNotEqual(result.returncode, 0, f"unexpected success for {name}")
                self.assertFalse((output / "compose.yaml").exists())
                self.assertFalse((output / "Dockerfile").exists())

    def test_escapes_dollars_in_paths_env_health_and_commands(self):
        project = self.tmp / "proj$DOLLAR${HOME}"
        project.mkdir()
        (project / "package.json").write_text(PACKAGE, encoding="utf-8")
        (project / "package-lock.json").write_text(LOCK, encoding="utf-8")
        (project / "server.mjs").write_text("// fixture\n", encoding="utf-8")
        output = self.tmp / "out$MOCK${USER}"
        plan = self.resolve(None, "--action", "smoke")
        plan["env"]["DOLLAR_ENV"] = "literal$HOME${USER}$(echo x)"
        plan["processes"]["web"]["command"] = [
            "node",
            "server.mjs",
            "$HOME",
            "${USER}",
            "$(touch /tmp/should-not-run)",
        ]
        plan["processes"]["web"]["health"] = 'test "$COMPOSE_FLAG" = yes'
        plan["input"] = {"token": "$SECRET${X}"}
        plan_path = self.tmp / "plan-dollar.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        result = subprocess.run(
            [str(RENDER), str(plan_path), str(project), str(output)],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        compose = json.loads((output / "compose.yaml").read_text(encoding="utf-8"))
        service = self.service(compose)
        expected_context = compose_build_path(project.resolve())
        expected_dockerfile = compose_build_path((output / "Dockerfile").resolve())
        self.assertEqual(service["build"]["context"], expected_context)
        self.assertEqual(service["build"]["dockerfile"], expected_dockerfile)
        self.assertIn("$$DOLLAR$$$${HOME}", service["build"]["context"])
        self.assertIn("$$MOCK$$$${USER}", service["build"]["dockerfile"])
        self.assertEqual(service["image"], "biodome-native-${COMPOSE_PROJECT_NAME}:latest")
        env = service["environment"]
        self.assertEqual(env["DOLLAR_ENV"], "literal$$HOME$${USER}$$(echo x)")
        self.assertIn("$$SECRET$${X}", env["BIODOME_ACTION_INPUT"])
        health = " ".join(service["healthcheck"]["test"])
        self.assertIn('test "$$COMPOSE_FLAG" = yes', health)
        dockerfile = (output / "Dockerfile").read_text(encoding="utf-8")
        match = re.search(
            r"RUN printf '%s' '([^']+)' \| base64 -d > /usr/local/bin/biodome-startup",
            dockerfile,
        )
        self.assertIsNotNone(match)
        startup = base64.b64decode(match.group(1)).decode("utf-8")
        self.assertIn("'$HOME'", startup)
        self.assertIn("'${USER}'", startup)
        self.assertIn("'$(touch /tmp/should-not-run)'", startup)
        self.assertFalse(Path("/tmp/should-not-run").exists())

    def test_rejects_unsafe_outputs(self):
        bad = self.project / "unsafe.toml"
        bad.write_text(
            FIXTURE
            + "\n[actions.unsafe]\ncommand = [\"true\"]\noutputs = [\"../escape.json\"]\n",
            encoding="utf-8",
        )
        self.resolve(bad, "--action", "unsafe", okay=False)
        # A caller can also supply a JSON plan directly to the renderer.
        plan = self.resolve(self.toml, "--action", "smoke")
        plan["outputs"] = ["../escape.json"]
        result, _, output = self.render_plan("unsafe", plan)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((output / "compose.yaml").exists())
        self.assertFalse((output / "Dockerfile").exists())

    def test_rejects_unsupported_recipes(self):
        browser_bad = self.project / "bad-browser-recipe.toml"
        browser_bad.write_text(
            FIXTURE.replace('source = "biodome/computer-use@1"', 'source = "biodome/computer-use@2"', 1),
            encoding="utf-8",
        )
        plan = self.resolve(browser_bad, "--action", "smoke")
        self.assertEqual(plan["recipes"]["browser"]["source"], "biodome/computer-use@2")
        result, _, output = self.render("bad-browser-recipe", browser_bad, "--action", "smoke")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((output / "compose.yaml").exists())
        self.assertFalse((output / "Dockerfile").exists())

        for version in ("18", "21", "22.0", "latest"):
            with self.subTest(node_version=version):
                bad = self.project / f"bad-node-{version}.toml"
                bad.write_text(
                    FIXTURE.replace(
                        'source = "biodome/node@22"',
                        f'source = "biodome/node@{version}"',
                        1,
                    ),
                    encoding="utf-8",
                )
                plan = self.resolve(bad, "--action", "smoke")
                self.assertEqual(plan["recipes"]["node"]["source"], f"biodome/node@{version}")
                result, _, output = self.render(f"bad-node-{version}", bad, "--action", "smoke")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((output / "compose.yaml").exists())
                self.assertFalse((output / "Dockerfile").exists())


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
