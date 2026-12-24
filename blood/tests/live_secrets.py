#!/usr/bin/env python3
"""Opt-in live action-secret test for the native Blood CLI.

Without --live this exits 0 and touches nothing. A live run stages a tiny
Node 20 project in a disposable directory and exercises:

    python3 tests/live_secrets.py bin/biodome --live

It checks worker-side opt-in, action-only secret injection from the host
environment, SHA-256 and server-startup checks without writing the secret,
missing/empty failures before project artifacts, clean teardown, and cleanup
of only owned image tags.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_BINARY = Path(__file__).resolve().parent.parent / "bin" / "biodome"
TARGET, PROFILE, PORT, SECRET_NAME, RESULT_REL = "local", "qa", 4327, "QA_TEST_TOKEN", "qa/result.json"
ALLOW_KEY = "BIODOME_ALLOW_DIRECT_SECRETS"
IMAGE = "node:20-slim"

CONFIG = """\
schema = 1
[project]
name = "live-secrets"
[defaults]
target = "local"
profile = "qa"
[targets.local]
runtime = "docker-compose"
[profiles.qa.env]
QA_MODE = "live"
[recipes.node]
source = "biodome/node@20"
[processes.web]
command = ["node", "server.mjs"]
port = %PORT%
health = "http://127.0.0.1:%PORT%/health"
[actions.check]
command = ["node", "check.mjs"]
secrets = ["QA_TEST_TOKEN"]
requires = ["web"]
intent = "Verify action-only secret injection without leaking the secret"
result = "qa/result.json"
timeout = "2m"
cleanup = "always"
"""

SERVER_MJS = """\
import http from "node:http";
if (Object.prototype.hasOwnProperty.call(process.env, "QA_TEST_TOKEN")) {
  console.error("QA_TEST_TOKEN must not be present in web startup environment");
  process.exit(1);
}
const port = %PORT%;
const server = http.createServer((req, res) => {
  if (req.url === "/health") {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ ok: true, secretAbsent: !("QA_TEST_TOKEN" in process.env) }));
    return;
  }
  res.writeHead(404, { "content-type": "text/plain" });
  res.end("not found");
});
server.listen(port, "127.0.0.1", () => console.log(`web ready on ${port}`));
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => server.close(() => process.exit(0)));
}
"""

CHECK_MJS = """\
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
const token = process.env.QA_TEST_TOKEN;
if (typeof token !== "string" || token.length === 0 || !token.includes("\\n")) {
  throw new Error("QA_TEST_TOKEN is missing, empty, or lost its multiline value");
}
const expected = readFileSync("/workspace/expected.sha256", "utf8").trim();
const sha256 = createHash("sha256").update(token, "utf8").digest("hex");
if (sha256 !== expected) throw new Error("QA_TEST_TOKEN SHA-256 mismatch");
const response = await fetch("http://127.0.0.1:%PORT%/health");
if (!response.ok) throw new Error(`web health returned ${response.status}`);
const health = await response.json();
if (health.ok !== true || health.secretAbsent !== true) {
  throw new Error("web process saw QA_TEST_TOKEN in its startup environment");
}
const resultPath = process.env.BIODOME_ACTION_RESULT;
if (!resultPath) throw new Error("BIODOME_ACTION_RESULT is not set");
mkdirSync(dirname(resultPath), { recursive: true });
writeFileSync(resultPath, JSON.stringify({
  runId: process.env.BIODOME_RUN_ID,
  result: { verified: true, sha256, serverSecretAbsent: true },
}) + "\\n");
"""


def secret_forms(token: str | None) -> list[str]:
    if not token:
        return []
    forms = {token}
    for ensure_ascii in (False, True):
        quoted = json.dumps(token, ensure_ascii=ensure_ascii)
        forms.update((quoted, quoted[1:-1]))
    return sorted((form for form in forms if form), key=len, reverse=True)


def redact(value: object, token: str | None) -> str:
    text = str(value)
    for form in secret_forms(token):
        text = text.replace(form, f"<redacted {SECRET_NAME}>")
    return text


def make_token() -> str:
    fake = "BIODOME_FAKE_SENTINEL_" + secrets.token_hex(12)
    return (
        f'{fake} "double" \'single\' $SHOULD_NOT_EXPAND '
        f'${{QA_LITERAL_{secrets.token_hex(3)}}} \\ 雪☃🔒\n'
        f'second-line-{secrets.token_hex(10)}\n'
        f'third-line-{secrets.token_hex(6)}'
    )


def write_fixture(project: Path, digest: str) -> None:
    pkg = {"name": "live-secrets", "version": "1.0.0", "private": True, "scripts": {"start": "node server.mjs"}}
    lock = {
        "name": "live-secrets", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
        "packages": {"": {"name": "live-secrets", "version": "1.0.0"}},
    }
    files = {
        ".biodome/biodome.toml": CONFIG.replace("%PORT%", str(PORT)),
        "package.json": json.dumps(pkg, indent=2) + "\n",
        "package-lock.json": json.dumps(lock, indent=2) + "\n",
        "server.mjs": SERVER_MJS.replace("%PORT%", str(PORT)),
        "check.mjs": CHECK_MJS.replace("%PORT%", str(PORT)),
        "expected.sha256": digest + "\n",
    }
    for relative, content in files.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def docker_run(argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


def docker_tags() -> set[str]:
    result = docker_run(["image", "ls", "--format", "{{.Repository}}:{{.Tag}}"])
    if result.returncode != 0:
        raise AssertionError(f"docker image ls failed: {result.stderr.strip()}")
    return {line.strip() for line in result.stdout.splitlines() if line.strip() and "<none>" not in line}


def compose_resource_ids(kind: str, project: str) -> list[str]:
    label = f"label=com.docker.compose.project={project}"
    args = {
        "container": ["ps", "-aq", "--filter", label],
        "network": ["network", "ls", "-q", "--filter", label],
        "volume": ["volume", "ls", "-q", "--filter", label],
    }[kind]
    result = docker_run(args)
    if result.returncode != 0:
        raise AssertionError(f"docker {kind} lookup failed: {result.stderr.strip()}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def owned_project(root: Path, run_id: str) -> str:
    digest = hashlib.sha256()
    for part in ("biodome-engine-run-project-v1", str(root.resolve()), TARGET, PROFILE, run_id):
        digest.update(part.encode("utf-8"))
        digest.update(b"|")
    return f"biodome-r-{digest.hexdigest()[:32]}"


def tree_snapshot(root: Path) -> dict[str, bytes | None]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def preflight(binary: Path) -> None:
    if sys.platform != "linux":
        raise AssertionError("live secrets test requires Linux")
    required = {binary, binary.parent / "biodome", binary.parent / "biodome-engine", binary.parent / "biodome-render"}
    for path in sorted(required):
        if not path.is_file() or not os.access(path, os.X_OK):
            raise AssertionError(f"required binary missing or not executable: {path}")
    for args in (["info", "--format", "{{.ServerVersion}}"], ["compose", "version"]):
        result = docker_run(args, timeout=60)
        if result.returncode != 0:
            raise AssertionError(f"docker {' '.join(args)} failed: {result.stderr.strip()}")
    image = docker_run(["image", "inspect", "--format", "{{.Id}}", IMAGE], timeout=60)
    if image.returncode != 0 or not image.stdout.strip():
        raise AssertionError(
            f"required local Docker image {IMAGE} not found (no pull attempted): "
            f"{image.stderr.strip() or image.stdout.strip()}"
        )


class LiveSecrets:
    def __init__(self, binary: Path):
        self.binary = binary
        self.root: Path | None = None
        self.root_parent: Path | None = None
        self.project: Path | None = None
        self.tmp: Path | None = None
        self.token: str | None = None
        self.digest = ""
        self.before_tags: set[str] | None = None

    def need(self, condition: bool, message: object) -> None:
        if not condition:
            raise AssertionError(redact(message, self.token))

    def child_env(self) -> dict[str, str]:
        assert self.tmp is not None
        env = {
            key: value for key, value in os.environ.items()
            if key != SECRET_NAME and not key.startswith(("BIODOME_", "COMPOSE_"))
        }
        env.update(TMPDIR=str(self.tmp), DOCKER_CLI_HINTS="false")
        return env

    def cli(self, env: dict[str, str], timeout: int = 1200) -> subprocess.CompletedProcess[str]:
        assert self.project is not None
        argv = [str(self.binary), "run", "check", "--target", TARGET]
        self.need(not self.token or all(self.token not in arg for arg in argv), "token in CLI arguments")
        return subprocess.run(
            argv, cwd=self.project, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout,
        )

    def assert_clean_text(self, text: str, label: str) -> None:
        self.need(not any(form in text for form in secret_forms(self.token)), f"{SECRET_NAME} leaked into {label}")

    def assert_clean_tree(self, root: Path, label: str) -> None:
        self.need(root.exists(), f"missing {label}: {root}")
        forms = secret_forms(self.token)
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root).as_posix()
            self.need(not any(form in rel for form in forms), f"{SECRET_NAME} leaked into a path under {label}")
            if path.is_symlink():
                self.assert_clean_text(os.readlink(path), f"symlink target in {label}")
            elif path.is_file():
                data = path.read_bytes()
                self.need(
                    not any(form.encode("utf-8") in data for form in forms),
                    f"{SECRET_NAME} leaked into {label}: {rel}",
                )

    def assert_no_new_owned_tags(self, label: str) -> None:
        assert self.before_tags is not None
        current = docker_tags()
        new_owned = sorted(tag for tag in current - self.before_tags if tag.startswith("biodome-native-"))
        self.need(not new_owned, f"{label} left owned Docker tags: {new_owned}")
        missing = sorted(self.before_tags - current)
        self.need(not missing, f"{label} removed pre-existing Docker tags: {missing}")

    def assert_rejected_before_artifacts(self, env: dict[str, str], label: str, before: dict[str, bytes | None]) -> None:
        result = self.cli(env, timeout=180)
        self.need(result.returncode != 0, f"{label} unexpectedly succeeded: {result.stdout[-2000:]}")
        self.assert_clean_text(result.stdout + result.stderr, f"{label} output")
        assert self.project is not None
        self.need(not (self.project / ".biodome-build").exists(), f"{label} created .biodome-build before failing")
        self.need(tree_snapshot(self.project) == before, f"{label} changed project files before failing")
        self.assert_no_new_owned_tags(label)

    def owned_projects(self) -> set[str]:
        if self.project is None:
            return set()
        build = self.project / ".biodome-build"
        if not build.is_dir():
            return set()
        run_ids = {path.stem for path in build.rglob("receipts/*.json") if path.is_file()}
        for kind in ("runs", "artifacts"):
            for base in build.glob(f"targets/*/{kind}"):
                if base.is_dir():
                    run_ids.update(p.name for p in base.iterdir() if p.is_dir())
        return {owned_project(self.project, run_id) for run_id in run_ids if run_id}

    def run_live(self) -> None:
        preflight(self.binary)
        self.before_tags = docker_tags()
        self.root_parent = Path(tempfile.gettempdir()).resolve()
        self.root = Path(tempfile.mkdtemp(prefix="biodome-live-secrets-", dir=self.root_parent))
        os.chmod(self.root, 0o700)
        self.project, self.tmp = self.root / "project", self.root / "tmp"
        self.project.mkdir(mode=0o700)
        self.tmp.mkdir(mode=0o700)

        self.token = make_token()
        self.need(self.token.count("\n") >= 2 and all(c in self.token for c in "\"'$雪"), "weak token")
        self.digest = hashlib.sha256(self.token.encode("utf-8")).hexdigest()
        write_fixture(self.project, self.digest)
        self.assert_clean_tree(self.project, "staged fixture")
        staged = tree_snapshot(self.project)

        base_env = self.child_env()
        host_marker = dict(base_env, **{SECRET_NAME: self.token})
        self.assert_rejected_before_artifacts(host_marker, "marker without permission", staged)
        for label, permission in (
            ("prefix permission", "QA_TEST"),
            ("wildcard permission", "*"),
            ("wildcard pattern permission", "QA_TEST_*"),
        ):
            denied = dict(host_marker, **{ALLOW_KEY: permission})
            self.assert_rejected_before_artifacts(denied, label, staged)

        allowed_env = dict(base_env, **{ALLOW_KEY: SECRET_NAME})
        self.assert_rejected_before_artifacts(allowed_env, "missing secret", staged)
        empty_env = dict(allowed_env, **{SECRET_NAME: ""})
        self.assert_rejected_before_artifacts(empty_env, "empty secret", staged)

        result = self.cli(dict(allowed_env, **{SECRET_NAME: self.token}))
        output = result.stdout + result.stderr
        self.need(result.returncode == 0, f"live action failed with exit {result.returncode}:\n{output[-6000:]}")
        self.assert_clean_text(output, "CLI output")

        build = self.project / ".biodome-build"
        self.need(build.is_dir(), "successful run did not create .biodome-build")
        receipts = sorted(build.rglob("receipts/*.json"))
        self.need(len(receipts) == 1, f"expected one engine receipt, found {[str(p) for p in receipts]}")
        self.assert_clean_tree(build, ".biodome-build tree (outputs, receipts, logs)")
        self.assert_clean_tree(self.project, "project tree")

        receipt_path = receipts[0]
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.need(False, f"invalid engine receipt: {exc}")
        self.need(isinstance(receipt, dict), "engine receipt is not a JSON object")
        run_id = receipt.get("runId")
        self.need(isinstance(run_id, str) and run_id and run_id == receipt_path.stem, f"invalid receipt runId: {run_id!r}")
        self.need(
            (receipt.get("action"), receipt.get("target"), receipt.get("profile")) == ("check", TARGET, PROFILE),
            f"unexpected receipt identity: {receipt}",
        )
        self.need(receipt.get("exitCode") == 0 and "resultError" not in receipt, f"unclean action receipt: {receipt}")
        self.need(isinstance(receipt.get("durationMs"), int) and receipt["durationMs"] >= 0, "invalid receipt durationMs")

        artifact_dir = Path(str(receipt.get("artifactDir", "")))
        self.need(artifact_dir.is_dir() and not artifact_dir.is_symlink(), f"missing artifactDir: {artifact_dir}")
        self.need(artifact_dir.resolve().is_relative_to(build.resolve()), f"artifactDir escaped build tree: {artifact_dir}")
        result_path = artifact_dir / RESULT_REL
        self.need(result_path.is_file() and not result_path.is_symlink(), f"missing collected result: {RESULT_REL}")
        expected_result = {"verified": True, "sha256": self.digest, "serverSecretAbsent": True}
        expected_doc = {"runId": run_id, "result": expected_result}
        try:
            result_doc = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.need(False, f"invalid action result JSON: {exc}")
        self.need(result_doc == expected_doc, f"action result mismatch: {result_doc}")
        self.need(receipt.get("result") == expected_result, f"receipt result mismatch: {receipt.get('result')}")
        outputs = {item.get("path"): item for item in receipt.get("outputs", []) if isinstance(item, dict)}
        self.need(outputs.get(RESULT_REL, {}).get("collected") is True, "receipt did not record collected result")

        self.assert_no_new_owned_tags("successful run")
        project_name = owned_project(self.project, run_id)
        owned_tag = f"biodome-native-{project_name}:latest"
        self.need(owned_tag not in docker_tags(), f"leftover owned image tag: {owned_tag}")
        for kind in ("container", "network", "volume"):
            ids = compose_resource_ids(kind, project_name)
            self.need(not ids, f"leftover {kind}(s) for {project_name}: {ids}")
        for runs in build.rglob("runs"):
            self.need(not runs.is_dir() or not any(runs.iterdir()), f"leftover run directory content under {runs}")
        self.need(not any(self.tmp.iterdir()), f"leftover temporary files in {self.tmp}")

    def cleanup(self) -> list[str]:
        problems: list[str] = []
        projects = self.owned_projects()
        for project in sorted(projects):
            for kind, command in (("container", ["rm", "-f"]), ("network", ["network", "rm"]), ("volume", ["volume", "rm"])):
                try:
                    for resource_id in compose_resource_ids(kind, project):
                        removed = docker_run([*command, resource_id])
                        if removed.returncode != 0:
                            problems.append(
                                f"cleanup {kind} {resource_id}: {removed.stderr.strip() or removed.stdout.strip()}"
                            )
                except Exception as exc:  # noqa: BLE001
                    problems.append(str(exc))

        try:
            current = docker_tags()
            owned_tags = {
                tag for tag in current - self.before_tags
                if tag.startswith("biodome-native-")
            } if self.before_tags is not None else set()
            for project in projects:
                tag = f"biodome-native-{project}:latest"
                if tag in current and (self.before_tags is None or tag not in self.before_tags):
                    owned_tags.add(tag)
            for tag in sorted(owned_tags):
                removed = docker_run(["image", "rm", tag])
                if removed.returncode != 0:
                    problems.append(f"cleanup image {tag}: {removed.stderr.strip() or removed.stdout.strip()}")
            remaining = sorted(owned_tags & docker_tags())
            if remaining:
                problems.append(f"owned image tags remain: {', '.join(remaining)}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"owned tag cleanup failed: {exc}")

        if self.root is not None and self.root.exists():
            if problems:
                problems.append(f"preserved test root for inspection: {self.root}")
            elif (
                self.root.is_symlink() or not self.root.is_dir()
                or self.root.parent != self.root_parent
                or not self.root.name.startswith("biodome-live-secrets-")
            ):
                problems.append(f"refusing unsafe cleanup of unexpected root: {self.root}")
            else:
                shutil.rmtree(self.root)
                if self.root.exists():
                    problems.append(f"test root still exists after cleanup: {self.root}")
        return [redact(problem, self.token) for problem in problems]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="?", default=str(DEFAULT_BINARY))
    parser.add_argument("--live", action="store_true", help="run the real Docker/action test")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.live:
        print("skip: opt-in live test; pass --live")
        return 0
    test = LiveSecrets(Path(args.binary).expanduser().resolve())
    error: Exception | None = None
    try:
        test.run_live()
    except Exception as exc:  # noqa: BLE001
        error = exc
    finally:
        problems = test.cleanup()
    if error is not None:
        if problems:
            print("cleanup problems: " + "; ".join(problems), file=sys.stderr)
        raise AssertionError(redact(str(error), test.token))
    if problems:
        raise AssertionError(redact("cleanup failed: " + "; ".join(problems), test.token))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"live secrets test failed: {exc}", file=sys.stderr)
        sys.exit(1)
