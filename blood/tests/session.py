#!/usr/bin/env python3
import base64
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "bin/biodome").resolve()

HELPER_BODY = """
import json
import os
import sys

args = sys.argv[1:]
log = os.environ.get("SESSION_HELPER_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"helper": os.path.basename(sys.argv[0]), "argv": args}) + "\\n")
if len(args) == 0:
    sys.stderr.write("missing command\\n")
    sys.exit(64)
command = args[0]
if command == "ls":
    sys.stdout.write("host-ls\\n")
    sys.exit(0)
if command == "ping":
    sys.stdout.write("pong\\n")
    sys.exit(0)
if command == "ready":
    sys.stdout.write("ready\\n")
    sys.exit(0)
if command == "exec":
    if "--bytes" in args:
        sys.stdout.buffer.write(bytes(range(256)) * 1024)
        sys.stderr.buffer.write(b"\\x00\\xffstderr\\n")
        sys.exit(37)
    if "--fail" in args:
        sys.stderr.write("exec failed\\n")
        sys.exit(42)
    if "--echo" in args:
        sys.stdout.write(json.dumps(args))
        sys.exit(0)
    sys.exit(0)
sys.stdout.write(json.dumps({"helper": os.path.basename(sys.argv[0]), "argv": args}))
sys.exit(0)
"""


class SessionAcceptance(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.real = self.tmp / "real"
        self.real.mkdir()
        self.binary = self.real / "biodome"
        shutil.copy2(BINARY, self.binary)
        self.binary.chmod(0o755)
        self.log = self.tmp / "helper.log"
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

    def write_helper(self, name):
        path = self.real / name
        path.write_text(f"#!{sys.executable}\n" + HELPER_BODY, encoding="utf-8")
        path.chmod(0o755)
        return path

    def install_helpers(self, host=True, client=True):
        if host:
            self.write_helper("biodome-host")
        if client:
            self.write_helper("biodome-client")

    def env(self, **extra):
        values = os.environ.copy()
        values["SESSION_HELPER_LOG"] = str(self.log)
        values.update({key: str(value) for key, value in extra.items()})
        return values

    def entries(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def start_session(self, *extra_args, env=None, cwd=None):
        proc = subprocess.Popen(
            [str(self.binary), "vm", "session", *map(str, extra_args)],
            cwd=cwd or self.tmp,
            env=env or self.env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.processes.append(proc)
        return proc

    def send_line(self, proc, line):
        proc.stdin.write(line + b"\n")
        proc.stdin.flush()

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

    def read_response(self, proc):
        raw = self.read_line(proc)
        response = json.loads(raw.decode("utf-8"))
        self.assertEqual(set(response.keys()), {"exit", "stdout", "stderr"})
        self.assertIsInstance(response["exit"], int)
        self.assertIsInstance(response["stdout"], str)
        self.assertIsInstance(response["stderr"], str)
        stdout = base64.b64decode(response["stdout"], validate=True)
        stderr = base64.b64decode(response["stderr"], validate=True)
        return response, stdout, stderr

    def request(self, proc, argv):
        self.send_line(proc, json.dumps({"argv": argv}).encode("utf-8"))
        return self.read_response(proc)

    def finish(self, proc, expected_code=0):
        proc.stdin.close()
        code = proc.wait(timeout=10)
        self.assertEqual(code, expected_code)
        self.assertEqual(self.buffers.get(proc, b""), b"")
        stderr = proc.stderr.read()
        self.assertEqual(stderr, b"")
        return code

    def test_multiple_requests_and_eof(self):
        self.install_helpers()
        proc = self.start_session()

        response, stdout, stderr = self.request(proc, ["ping"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"pong\n")
        self.assertEqual(stderr, b"")

        response, stdout, stderr = self.request(proc, ["ready", "box"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"ready\n")
        self.assertEqual(stderr, b"")

        response, stdout, stderr = self.request(proc, ["exec", "box", "--", "true"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")

        response, stdout, stderr = self.request(proc, ["ls", "--json"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"host-ls\n")
        self.assertEqual(stderr, b"")

        self.assertIsNone(proc.poll(), "session exited before EOF")
        entries = self.entries()
        self.assertEqual([entry["helper"] for entry in entries], ["biodome-client", "biodome-client", "biodome-client", "biodome-host"])
        self.assertEqual([entry["argv"] for entry in entries], [["ping"], ["ready", "box"], ["exec", "box", "--", "true"], ["ls", "--json"]])
        self.finish(proc)

    def test_bad_requests_return_nonzero_json_and_continue(self):
        self.install_helpers()
        proc = self.start_session()
        bad_lines = [
            b"not json",
            b"",
            b"{}",
            b'{"argv":"exec"}',
            b'{"argv":[]}',
            b'{"argv":[1,2]}',
            b'{"argv":["session"]}',
            b'{"argv":["session","box"]}',
            b'{"argv":["unknown"]}',
            b'{"argv":["exec","box"]} trailing',
        ]
        for line in bad_lines:
            with self.subTest(line=line):
                self.send_line(proc, line)
                response, stdout, stderr = self.read_response(proc)
                self.assertNotEqual(response["exit"], 0, line)
                self.assertIsNone(proc.poll(), "session exited on malformed input")
                self.assertEqual(stdout, b"")
                self.assertNotEqual(stderr, b"", "malformed request should include an error message")
        self.assertEqual(self.entries(), [], "malformed or disallowed requests invoked a helper")

        response, stdout, stderr = self.request(proc, ["exec", "box", "--", "true"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")
        self.finish(proc)

    def test_binary_output_and_exit_code(self):
        self.install_helpers()
        proc = self.start_session()
        expected_stdout = bytes(range(256)) * 1024
        expected_stderr = b"\x00\xffstderr\n"

        response, stdout, stderr = self.request(proc, ["exec", "box", "--bytes"])
        self.assertEqual(response["exit"], 37)
        self.assertEqual(stdout, expected_stdout)
        self.assertEqual(stderr, expected_stderr)

        response, stdout, stderr = self.request(proc, ["exec", "box", "--fail"])
        self.assertEqual(response["exit"], 42)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"exec failed\n")

        response, stdout, stderr = self.request(proc, ["ping"])
        self.assertEqual(response["exit"], 0)
        self.assertEqual(stdout, b"pong\n")
        self.assertEqual(stderr, b"")
        self.finish(proc)

    def test_preserves_arguments_separator_and_avoids_shell(self):
        self.install_helpers()
        proc = self.start_session()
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
        response, stdout, stderr = self.request(proc, argv)
        self.assertEqual(response["exit"], 0, stderr)
        self.assertEqual(json.loads(stdout.decode("utf-8")), argv)
        self.assertEqual(stderr, b"")
        self.assertFalse(marker.exists(), "session request was interpreted by a shell")
        self.finish(proc)

    def test_missing_helper_returns_error_and_continues(self):
        proc = self.start_session()

        response, stdout, stderr = self.request(proc, ["ping"])
        self.assertNotEqual(response["exit"], 0)
        self.assertEqual(stdout, b"")
        self.assertIn(b"biodome-client", stderr)

        response, stdout, stderr = self.request(proc, ["ls"])
        self.assertNotEqual(response["exit"], 0)
        self.assertEqual(stdout, b"")
        self.assertIn(b"biodome-host", stderr)

        self.assertIsNone(proc.poll(), "session exited on missing helper")
        self.finish(proc)

    def test_session_rejects_extra_arguments(self):
        self.install_helpers()
        proc = self.start_session("extra")
        code = proc.wait(timeout=10)
        self.assertNotEqual(code, 0)
        self.assertIn(b"vm session takes no arguments", proc.stderr.read())


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
