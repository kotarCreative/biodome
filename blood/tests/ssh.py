#!/usr/bin/env python3
import base64
import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()

SSH_SCRIPT = f"#!{sys.executable}\n" + r"""
import base64
import json
import os
import sys

args = sys.argv[1:]
log = os.environ.get("SSH_FAKE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": args}) + "\n")

request_log = os.environ.get("SSH_FAKE_REQUEST_LOG")

def record(raw):
    if request_log:
        with open(request_log, "ab") as handle:
            handle.write(raw)

mode = os.environ.get("SSH_FAKE_MODE", "echo")
if mode in ("transport", "malformed", "eof"):
    raw = sys.stdin.buffer.readline()
    if raw:
        record(raw)
    if mode == "transport":
        sys.stderr.write("ssh: connect to host worker: Connection refused\n")
        sys.stderr.flush()
        sys.exit(255)
    if mode == "malformed":
        kind = os.environ.get("SSH_FAKE_KIND", "json")
        outputs = {
            "json": b"not json\n",
            "missing": b'{"exit":7,"stdout":""}\n',
            "base64": b'{"exit":7,"stdout":"%%%","stderr":""}\n',
            "exit": b'{"exit":"7","stdout":"","stderr":""}\n',
            "no-newline": b'{"exit":7,"stdout":"","stderr":""}',
        }
        sys.stdout.buffer.write(outputs[kind])
        sys.stdout.buffer.flush()
        sys.exit(0)
    sys.exit(0)

for raw in sys.stdin.buffer:
    record(raw)
    try:
        marker = json.loads(raw)["argv"][-1].encode("utf-8")
    except Exception:
        marker = b"?invalid"
    stdout = b"\x00\xff" + marker + b"\xfe"
    stderr = b"err\x00" + marker
    reply = {
        "exit": 7,
        "stdout": base64.b64encode(stdout).decode("ascii"),
        "stderr": base64.b64encode(stderr).decode("ascii"),
    }
    sys.stdout.buffer.write(json.dumps(reply, separators=(",", ":")).encode("ascii") + b"\n")
    sys.stdout.buffer.flush()
sys.exit(0)
"""


class SshAcceptance(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake_bin = self.tmp / "fake-bin"
        self.fake_bin.mkdir()
        ssh = self.fake_bin / "ssh"
        ssh.write_text(SSH_SCRIPT, encoding="utf-8")
        ssh.chmod(0o755)
        self.log = self.tmp / "ssh.log"
        self.requests = self.tmp / "requests.log"
        self.processes = []
        self.buffers = {}
        self.addCleanup(self.kill_processes)

    def kill_processes(self):
        for proc in self.processes:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def env(self, **extra):
        values = os.environ.copy()
        values["PATH"] = str(self.fake_bin) + os.pathsep + values.get("PATH", "")
        values["SSH_FAKE_LOG"] = str(self.log)
        values["SSH_FAKE_REQUEST_LOG"] = str(self.requests)
        for key in ("SSH_FAKE_MODE", "SSH_FAKE_KIND"):
            values.pop(key, None)
        values.update({key: str(value) for key, value in extra.items()})
        return values

    def clear_logs(self):
        self.log.unlink(missing_ok=True)
        self.requests.unlink(missing_ok=True)

    def ssh_entries(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def raw_requests(self):
        if not self.requests.exists():
            return []
        return self.requests.read_bytes().splitlines(keepends=True)

    def cli(self, *args, env=None, input=None):
        return subprocess.run(
            [str(BINARY), *map(str, args)],
            cwd=self.tmp,
            env=env or self.env(),
            input=input,
            capture_output=True,
            timeout=10,
        )

    def read_line(self, proc, timeout=10):
        fd = proc.stdout.fileno()
        buf = self.buffers.get(proc, b"")
        while b"\n" not in buf:
            ready, _, _ = select.select([fd], [], [], timeout)
            self.assertTrue(ready, "timed out waiting for session response")
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk
        line, sep, rest = buf.partition(b"\n")
        self.buffers[proc] = rest
        self.assertTrue(sep, f"session response was not newline-delimited: {line!r}")
        return line

    def decode_reply(self, line):
        response = json.loads(line.decode("utf-8"))
        self.assertEqual(set(response), {"exit", "stdout", "stderr"})
        self.assertIsInstance(response["exit"], int)
        stdout = base64.b64decode(response["stdout"], validate=True)
        stderr = base64.b64decode(response["stderr"], validate=True)
        return response["exit"], stdout, stderr

    def assert_fixed_ssh_argv(self, alias="worker"):
        entries = self.ssh_entries()
        self.assertEqual(
            [entry["argv"] for entry in entries],
            [["-T", "--", alias, "biodome", "vm", "session"]],
        )

    def test_one_shot_sends_ndjson_and_preserves_binary_reply(self):
        argv = ["exec", "box", "--bytes", "héllo\n"]
        result = self.cli("vm", "--ssh", "worker", *argv)
        self.assertEqual(result.returncode, 7, result.stderr)
        marker = argv[-1].encode("utf-8")
        self.assertEqual(result.stdout, b"\x00\xff" + marker + b"\xfe")
        self.assertEqual(result.stderr, b"err\x00" + marker)
        self.assert_fixed_ssh_argv()
        lines = self.raw_requests()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(b"\n"))
        self.assertEqual(json.loads(lines[0]), {"argv": argv})

    def test_one_shot_preserves_arguments_without_shell_leak(self):
        marker = self.tmp / "shell-marker"
        argv = [
            "exec",
            "box-1",
            "--echo",
            "--",
            "two  spaces",
            "",
            "line\nbreak",
            f"; touch {marker}",
            f"$(touch {marker})",
            "*",
            "quote'\"$HOME",
            "--flag=value",
        ]
        result = self.cli("vm", "--ssh", "worker", *argv)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertFalse(marker.exists(), "SSH arguments were interpreted by a shell")
        self.assert_fixed_ssh_argv()
        lines = self.raw_requests()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {"argv": argv})
        self.assertEqual(result.stdout, b"\x00\xff" + argv[-1].encode("utf-8") + b"\xfe")

    def test_accepts_bare_aliases_and_rejects_unsafe_ones(self):
        for alias in ("worker", "kvm-01", "build.example_1", "A"):
            with self.subTest(alias=alias):
                self.clear_logs()
                result = self.cli("vm", "--ssh", alias, "ping")
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assert_fixed_ssh_argv(alias)

        bad_aliases = [
            "",
            "-oProxyCommand=id",
            "--",
            "-T",
            "--host",
            "user@host",
            "host:22",
            "host name",
            "host\nother",
            "host;rm -rf /",
            "host$(id)",
            "host`id`",
            "host/path",
            'host"quote',
            "host'quote",
            "host%h",
            "host\\path",
            "\thost",
            "h" * 254,
            "hé",
        ]
        for alias in bad_aliases:
            with self.subTest(bad_alias=alias):
                for command in (
                    ("vm", "--ssh", alias, "exec", "vm", "--", "true"),
                    ("vm", "--ssh", alias, "session"),
                ):
                    self.clear_logs()
                    result = self.cli(*command, input=b"")
                    self.assertNotEqual(result.returncode, 0, command)
                    self.assertNotEqual(result.stderr, b"", command)
                    self.assertEqual(self.ssh_entries(), [], "ssh ran for an invalid alias")
                    self.assertEqual(self.raw_requests(), [])

        self.clear_logs()
        result = self.cli("vm", "--ssh", input=b"")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(result.stderr, b"")
        self.assertEqual(self.ssh_entries(), [])

    def test_rejects_malformed_responses(self):
        for kind in ("json", "missing", "base64", "exit", "no-newline"):
            with self.subTest(kind=kind):
                self.clear_logs()
                result = self.cli(
                    "vm", "--ssh", "worker", "ping",
                    env=self.env(SSH_FAKE_MODE="malformed", SSH_FAKE_KIND=kind),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotEqual(result.stderr, b"")
                self.assert_fixed_ssh_argv()
                self.assertEqual(len(self.raw_requests()), 1)

    def test_reports_transport_failure(self):
        for mode in ("transport", "eof"):
            with self.subTest(mode=mode):
                self.clear_logs()
                result = self.cli(
                    "vm", "--ssh", "worker", "ping",
                    env=self.env(SSH_FAKE_MODE=mode),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertNotEqual(result.stderr, b"")
                self.assertEqual(result.stdout, b"")
                self.assert_fixed_ssh_argv()
                if mode == "transport":
                    self.assertIn(b"Connection refused", result.stderr)

    def test_persistent_session_uses_one_ssh_connection(self):
        proc = subprocess.Popen(
            [str(BINARY), "vm", "--ssh", "worker", "session"],
            cwd=self.tmp,
            env=self.env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.processes.append(proc)
        first = ["exec", "box", "--", "first"]
        second = ["exec", "box", "--", "héllo\n"]
        for argv in (first, second):
            proc.stdin.write(json.dumps({"argv": argv}).encode("utf-8") + b"\n")
            proc.stdin.flush()
            code, stdout, stderr = self.decode_reply(self.read_line(proc))
            marker = argv[-1].encode("utf-8")
            self.assertEqual(code, 7)
            self.assertEqual(stdout, b"\x00\xff" + marker + b"\xfe")
            self.assertEqual(stderr, b"err\x00" + marker)
            self.assertIsNone(proc.poll(), "session exited before EOF")
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(proc.stderr.read(), b"")
        self.assert_fixed_ssh_argv()
        lines = self.raw_requests()
        self.assertEqual(len(lines), 2)
        self.assertEqual([json.loads(line) for line in lines], [{"argv": first}, {"argv": second}])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
