#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()

HOST_COMMANDS = ("create", "snapshot", "fork", "rm", "ls")
CLIENT_COMMANDS = ("ping", "probe", "exec", "ready", "push", "pull")

HELPER_SCRIPT = f"""#!{sys.executable}
import json
import os
import sys

log = os.environ.get("VM_DISPATCH_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{
            "program": sys.argv[0],
            "helper": os.path.basename(sys.argv[0]),
            "argv": sys.argv[1:],
            "cwd": os.getcwd(),
        }}) + "\\n")
if os.environ.get("VM_DISPATCH_ECHO_STDIN") == "1":
    sys.stdout.buffer.write(sys.stdin.buffer.read())
out = os.environ.get("VM_DISPATCH_OUT")
if out is not None:
    sys.stdout.write(out)
err = os.environ.get("VM_DISPATCH_ERR")
if err is not None:
    sys.stderr.write(err)
sys.exit(int(os.environ.get("VM_DISPATCH_EXIT", "0")))
"""


class DispatchAcceptance(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.real = self.tmp / "real"
        self.real.mkdir()
        self.binary = self.real / "biodome"
        shutil.copy2(BINARY, self.binary)
        self.binary.chmod(0o755)
        self.log = self.tmp / "dispatch.log"

    def write_helper(self, directory, name):
        path = directory / name
        path.write_text(HELPER_SCRIPT, encoding="utf-8")
        path.chmod(0o755)
        return path

    def write_decoy(self, directory, name, marker):
        path = directory / name
        path.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def install_helpers(self, host=True, client=True):
        if host:
            self.write_helper(self.real, "biodome-host")
        if client:
            self.write_helper(self.real, "biodome-client")

    def env(self, **extra):
        values = os.environ.copy()
        values["VM_DISPATCH_LOG"] = str(self.log)
        for key in ("VM_DISPATCH_EXIT", "VM_DISPATCH_OUT", "VM_DISPATCH_ERR", "VM_DISPATCH_ECHO_STDIN"):
            values.pop(key, None)
        values.update({key: str(value) for key, value in extra.items()})
        return values

    def entries(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def clear_log(self):
        self.log.unlink(missing_ok=True)

    def cli(self, *args, env=None, cwd=None, input=None):
        return subprocess.run(
            [str(self.binary), *map(str, args)],
            cwd=cwd or self.tmp,
            env=env or self.env(),
            input=input,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def assert_forwarded(self, command, helper, extra_args):
        self.clear_log()
        result = self.cli("vm", command, *extra_args)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["helper"], helper)
        self.assertEqual(Path(entry["program"]), self.real / helper)
        self.assertEqual(entry["argv"], [command, *extra_args])

    def test_routes_host_commands_to_host_helper(self):
        self.install_helpers()
        for command in HOST_COMMANDS:
            with self.subTest(command=command):
                self.assert_forwarded(command, "biodome-host", ["name", "--flag"])

    def test_routes_client_commands_to_client_helper(self):
        self.install_helpers()
        for command in CLIENT_COMMANDS:
            with self.subTest(command=command):
                self.assert_forwarded(command, "biodome-client", ["box-1", "--", "run"])

    def test_usage_documents_ready_push_pull(self):
        result = self.cli("help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("biodome vm <command> [ARGS...]", result.stdout)
        for command in ("ready", "probe", "push", "pull"):
            with self.subTest(command=command):
                self.assertIn(f"biodome vm {command}", result.stdout)

    def test_preserves_arguments_separator_and_avoids_shell(self):
        self.install_helpers()
        marker = self.tmp / "shell-marker"
        args = [
            "box-1",
            "--",
            "echo",
            "-n",
            "two  spaces",
            "",
            "line\nbreak",
            f"; touch {marker}",
            f"$(touch {marker})",
            "*",
            "quote'\"$HOME",
            "--target=value",
        ]
        self.clear_log()
        result = self.cli("vm", "exec", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["helper"], "biodome-client")
        self.assertEqual(entries[0]["argv"], ["exec", *args])
        self.assertFalse(marker.exists(), "arguments were interpreted by a shell")

    def test_preserves_helper_exit_code_and_streams(self):
        self.install_helpers()
        result = self.cli(
            "vm",
            "ls",
            env=self.env(
                VM_DISPATCH_EXIT=42,
                VM_DISPATCH_OUT="helper stdout\n",
                VM_DISPATCH_ERR="helper stderr\n",
            ),
        )
        self.assertEqual(result.returncode, 42)
        self.assertEqual(result.stdout, "helper stdout\n")
        self.assertEqual(result.stderr, "helper stderr\n")

        result = self.cli(
            "vm",
            "ping",
            env=self.env(VM_DISPATCH_EXIT=7, VM_DISPATCH_ERR="ping failed\n"),
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "ping failed\n")

    def test_preserves_stdin_for_helpers(self):
        self.install_helpers()
        result = self.cli("vm", "exec", "box", "--", "cat", env=self.env(VM_DISPATCH_ECHO_STDIN=1), input="stdin data\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "stdin data\n")
        self.assertEqual(result.stderr, "")

    def test_missing_helpers_fail_without_cwd_or_path_fallback(self):
        # No helpers next to the actual binary. Decoys in CWD and PATH must never run.
        decoy_marker = self.tmp / "decoy-called"
        cwd = self.tmp / "cwd"
        path_dir = self.tmp / "path"
        cwd.mkdir()
        path_dir.mkdir()
        for command in HOST_COMMANDS:
            self.write_decoy(cwd, "biodome-host", decoy_marker)
            self.write_decoy(path_dir, "biodome-host", decoy_marker)
        for command in CLIENT_COMMANDS:
            self.write_decoy(cwd, "biodome-client", decoy_marker)
            self.write_decoy(path_dir, "biodome-client", decoy_marker)
        path_env = self.env(PATH=str(path_dir))
        result = self.cli("vm", "ls", env=path_env, cwd=cwd)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("biodome-host", result.stderr)
        result = self.cli("vm", "ping", env=path_env, cwd=cwd)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("biodome-client", result.stderr)
        self.assertFalse(decoy_marker.exists(), "helper came from CWD or PATH")

    def test_no_accidental_host_or_client_fallback(self):
        self.install_helpers(host=True, client=False)
        for command in CLIENT_COMMANDS:
            with self.subTest(helper="client", command=command):
                self.clear_log()
                result = self.cli("vm", command, "box")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("biodome-client", result.stderr)
                self.assertEqual(self.entries(), [], "host helper ran for a client command")

        self.install_helpers(host=False, client=True)
        (self.real / "biodome-host").unlink()
        for command in HOST_COMMANDS:
            with self.subTest(helper="host", command=command):
                self.clear_log()
                result = self.cli("vm", command, "name")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("biodome-host", result.stderr)
                self.assertEqual(self.entries(), [], "client helper ran for a host command")

    def test_rejects_missing_and_unknown_vm_commands(self):
        self.install_helpers()
        result = self.cli("vm")
        self.assertNotEqual(result.returncode, 0)
        result = self.cli("vm", "unknown")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown vm command", result.stderr)
        self.assertEqual(self.entries(), [])

    def test_cache_dispatch_forwards_raw_argv_streams_and_exit(self):
        self.write_helper(self.real, "biodome-images")
        self.clear_log()
        marker = self.tmp / "cache-shell-marker"
        args = ["cache", "prune", "--dry-run", f"; touch {marker}", f"$(touch {marker})", "", "--flag"]
        result = self.cli(
            *args,
            env=self.env(VM_DISPATCH_EXIT="43", VM_DISPATCH_OUT="cache out\n", VM_DISPATCH_ERR="cache err\n"),
        )
        self.assertEqual(result.returncode, 43, result.stderr or result.stdout)
        self.assertEqual(result.stdout, "cache out\n")
        self.assertEqual(result.stderr, "cache err\n")
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["helper"], "biodome-images")
        self.assertEqual(Path(entries[0]["program"]), self.real / "biodome-images")
        self.assertEqual(entries[0]["argv"], args)
        self.assertEqual(entries[0]["cwd"], str(self.tmp))
        self.assertFalse(marker.exists(), "cache arguments were interpreted by a shell")

        self.clear_log()
        result = self.cli("cache", "ls", "--json", env=self.env(VM_DISPATCH_ECHO_STDIN="1"), input="cache stdin\n")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout, "cache stdin\n")
        self.assertEqual(self.entries()[0]["argv"], ["cache", "ls", "--json"])

        help_result = self.cli("help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("biodome cache ls|prune [args...]", help_result.stdout)

        (self.real / "biodome-images").unlink()
        decoy_marker = self.tmp / "cache-decoy-called"
        cwd_dir = self.tmp / "cache-cwd"
        path_dir = self.tmp / "cache-path"
        cwd_dir.mkdir()
        path_dir.mkdir()
        self.write_decoy(cwd_dir, "biodome-images", decoy_marker)
        self.write_decoy(path_dir, "biodome-images", decoy_marker)
        result = self.cli("cache", "ls", env=self.env(PATH=str(path_dir)), cwd=cwd_dir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("biodome-images", result.stderr)
        self.assertFalse(decoy_marker.exists(), "cache helper came from CWD or PATH")

    def test_resolves_sibling_of_actual_executable_not_invocation_path(self):
        self.install_helpers()
        decoy_marker = self.tmp / "decoy-called"
        link_dir = self.tmp / "link"
        cwd_dir = self.tmp / "cwd"
        path_dir = self.tmp / "path"
        link_dir.mkdir()
        cwd_dir.mkdir()
        path_dir.mkdir()
        symlink = link_dir / "biodome"
        symlink.symlink_to(self.binary)
        self.write_decoy(link_dir, "biodome-host", decoy_marker)
        self.write_decoy(cwd_dir, "biodome-host", decoy_marker)
        self.write_decoy(path_dir, "biodome-host", decoy_marker)

        result = subprocess.run(
            [str(symlink), "vm", "ls", "--", "name"],
            cwd=cwd_dir,
            env=self.env(PATH=str(path_dir)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        entries = self.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["helper"], "biodome-host")
        self.assertEqual(Path(entries[0]["program"]), self.real / "biodome-host")
        self.assertEqual(entries[0]["argv"], ["ls", "--", "name"])
        self.assertFalse(decoy_marker.exists(), "helper came from symlink directory, CWD, or PATH")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
