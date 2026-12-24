#!/usr/bin/env python3
"""Opt-in integration tests for the native Blood runner against Air Sentry.

The harness stages a disposable, non-secret copy of the local Air Sentry
checkout, installs the Blood fixture at `.biodome/biodome.toml`, and runs the
smoke and negative actions from that staged working directory.

The test is intentionally opt-in because it needs the native execution engine,
Docker, Node/Chromium and the local Air Sentry checkout. Enable it with
`--run` or `BIODOME_AIR_SENTRY=1`:

    BIODOME_AIR_SENTRY=1 python3 tests/air_sentry.py bin/biodome

Set `AIR_SENTRY_DIR` to override the default sibling checkout,
`AIR_SENTRY_TARGET=sandbox` for the Firecracker provider, and
`BIODOME_AIR_SENTRY_TIMEOUT` to adjust the smoke timeout in seconds.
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
FIXTURE = ROOT / "examples" / "air-sentry" / "biodome.toml"
TARGET = os.environ.get("AIR_SENTRY_TARGET", "local")

SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".biodome",
    ".biodome-build",
    ".convex",
    "coverage",
    "dist",
    "dev-dist",
    "example-data",
    ".agents",
    ".toolchain",
    ".build",
    "secrets",
    "keys",
    ".ssh",
    ".aws",
    ".gnupg",
}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".secret")
SECRET_NAMES = {
    ".npmrc",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    ".yarnrc.yml",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials.json",
    "secrets.json",
    "secrets.toml",
    "secrets.env",
}
TRUTHY = {"1", "true", "yes", "on"}


def _parse_args(argv):
    run_flag = False
    source = None
    binary = "bin/biodome"
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--run":
            run_flag = True
        elif arg == "--source":
            index += 1
            if index >= len(argv):
                raise SystemExit("--source requires a path")
            source = argv[index]
        elif arg.startswith("--source="):
            source = arg.split("=", 1)[1]
        elif arg.startswith("-"):
            pass
        else:
            binary = arg
        index += 1
    if source is None:
        source = os.environ.get("AIR_SENTRY_DIR")
    if not source:
        source = str(ROOT.parent.parent / "air-sentry")
    return binary, Path(source).expanduser().resolve(), run_flag


BINARY_ARG, SOURCE, RUN_FLAG = _parse_args(sys.argv[1:])
BINARY = Path(BINARY_ARG).resolve()
OPT_IN = RUN_FLAG or any(
    os.environ.get(name, "").lower() in TRUTHY
    for name in (
        "BIODOME_AIR_SENTRY",
        "BIODOME_AIR_SENTRY_INTEGRATION",
        "AIR_SENTRY_INTEGRATION",
        "RUN_AIR_SENTRY",
    )
)


def is_secret_name(name):
    lower = name.lower()
    if lower.startswith(".env"):
        return True
    if lower.endswith(SECRET_SUFFIXES):
        return True
    if lower in SECRET_NAMES:
        return True
    return lower.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))


def _ignore(directory, names):
    ignored = set()
    parent = Path(directory)
    for name in names:
        path = parent / name
        if path.is_symlink() or is_secret_name(name):
            ignored.add(name)
        elif path.is_dir():
            if name in SKIP_DIR_NAMES:
                ignored.add(name)
            elif name == "_generated" and parent.name == "convex":
                ignored.add(name)
    return ignored


def _copy_tree(source, destination):
    shutil.copytree(source, destination, symlinks=False, ignore=_ignore)


def stage_project(source, fixture, destination):
    """Copy a non-secret checkout and install the Blood fixture and scripts."""
    source = Path(source)
    destination = Path(destination)
    if not source.is_dir():
        raise AssertionError(f"missing Air Sentry checkout: {source}")
    if not Path(fixture).is_file():
        raise AssertionError(f"missing fixture: {fixture}")
    if destination.exists():
        raise AssertionError(f"staging destination already exists: {destination}")

    _copy_tree(source, destination)

    generated = source / "convex" / "_generated"
    if not generated.is_dir():
        raise AssertionError(f"missing generated Convex bindings: {generated}")
    _copy_tree(generated, destination / "convex" / "_generated")
    if not (destination / "convex" / "_generated" / "api.js").is_file():
        raise AssertionError("staged checkout is missing convex/_generated/api.js")

    for relative in (".biodome/scripts", ".biodome/lib"):
        origin = source / relative
        if not origin.is_dir():
            raise AssertionError(f"missing Air Sentry script directory: {origin}")
        _copy_tree(origin, destination / relative)
    for relative in (".biodome/scripts/smoke.mjs", ".biodome/scripts/negative.mjs"):
        if not (destination / relative).is_file():
            raise AssertionError(f"staged checkout is missing {relative}")

    target = destination / ".biodome" / "biodome.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fixture, target)

    for path in destination.rglob("*"):
        if path.is_symlink():
            raise AssertionError(f"staged checkout contains symlink: {path}")
        if path.name == "node_modules" or path.name == ".git":
            raise AssertionError(f"staged checkout contains ignored path: {path}")
        if is_secret_name(path.name):
            raise AssertionError(f"staged checkout contains secret-like path: {path}")
    return destination


@unittest.skipUnless(
    OPT_IN,
    "opt-in integration test; pass --run or set BIODOME_AIR_SENTRY=1",
)
class AirSentryIntegration(unittest.TestCase):
    def setUp(self):
        self.assertIn(TARGET, ("local", "sandbox"))
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.assertTrue(SOURCE.is_dir(), f"missing Air Sentry checkout: {SOURCE}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = stage_project(SOURCE, FIXTURE, self.tmp / "air-sentry")
        self.build = self.checkout / ".biodome-build"

    def cli(self, *args, timeout=900):
        env = os.environ.copy()
        for key in list(env):
            if key.startswith(("BIODOME_", "CONVEX_")) or key in {"VITE_CONVEX_URL", "VITE_APP_ENV"}:
                env.pop(key, None)
        result = subprocess.run(
            [str(BINARY), *map(str, args)],
            cwd=self.checkout,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result

    def assert_exit(self, result, expected):
        self.assertEqual(
            result.returncode,
            expected,
            f"exit {result.returncode}, expected {expected}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )

    def evidence(self, name):
        self.assertTrue(self.build.is_dir(), f"missing evidence directory: {self.build}")
        matches = sorted(
            path for path in self.build.rglob(name) if path.is_file() and path.stat().st_size > 0
        )
        self.assertTrue(matches, f"missing non-empty evidence {name} under {self.build}")
        return matches[-1]

    def test_smoke_action_passes_and_writes_evidence(self):
        timeout = int(os.environ.get("BIODOME_AIR_SENTRY_TIMEOUT", "900"))
        result = self.cli("run", "smoke", "--target", TARGET, timeout=timeout)
        self.assert_exit(result, 0)
        report = json.loads(self.evidence("report.json").read_text(encoding="utf-8"))
        self.assertEqual(report.get("status"), "passed")
        checks = {check.get("name") for check in report.get("checks", [])}
        self.assertIn("safe QA profile", checks)
        for name in ("desktop.png", "mobile.png"):
            self.assertTrue(
                self.evidence(name).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"),
                f"{name} is not a PNG",
            )

    def test_application_checks(self):
        for action in ("typecheck", "test"):
            with self.subTest(action=action):
                self.assert_exit(self.cli("run", action, "--target", TARGET, "--profile", "qa"), 0)

    def test_negative_action_preserves_failure_and_evidence(self):
        result = self.cli("run", "negative", "--target", TARGET)
        self.assert_exit(result, 17)
        evidence = json.loads(self.evidence("negative.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence.get("expectedFailure"), True)
        self.assertEqual(evidence.get("exitCode"), 17)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
