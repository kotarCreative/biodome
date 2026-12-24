#!/usr/bin/env python3
"""Local fake-guest regression tests for the Blood client pull hardening.

Run with:
    python3 blood/client/tests/test_client.py blood/bin/biodome-client
"""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

BINARY = Path(sys.argv[1] if len(sys.argv) > 1 else "../bin/biodome-client").resolve()


def put_octal(block, off, width, value):
    raw = format(value, "o").encode("ascii")
    if len(raw) > width - 1:
        raw = raw[-(width - 1):]
    block[off:off + width] = raw.rjust(width - 1, b"0") + b"\0"


def tar_header(name, size=0, typeflag=b"0", mode=0o644, linkname=b"", *,
               size_field=None):
    if isinstance(name, str):
        name = name.encode("utf-8")
    if isinstance(linkname, str):
        linkname = linkname.encode("utf-8")
    block = bytearray(512)
    block[0:min(100, len(name))] = name[:100]
    put_octal(block, 100, 8, mode)
    put_octal(block, 108, 8, 0)
    put_octal(block, 116, 8, 0)
    if size_field is not None:
        block[124:136] = size_field
    else:
        put_octal(block, 124, 12, size)
    put_octal(block, 136, 12, 0)
    block[148:156] = b" " * 8
    block[156:157] = typeflag
    block[157:157 + min(100, len(linkname))] = linkname[:100]
    block[257:263] = b"ustar\0"
    block[263:265] = b"00"
    block[265:269] = b"root"
    block[297:301] = b"root"
    put_octal(block, 329, 8, 0)
    put_octal(block, 337, 8, 0)
    checksum = sum(block)
    block[148:156] = f"{checksum:06o}\0 ".encode("ascii")
    return bytes(block)


def pad(data):
    rem = len(data) % 512
    return data if rem == 0 else data + b"\0" * (512 - rem)


def tar_file(name, data=b"", mode=0o644):
    return tar_header(name, size=len(data), typeflag=b"0", mode=mode) + pad(data)


def tar_dir(name, mode=0o755):
    if not name.endswith("/"):
        name += "/"
    return tar_header(name, size=0, typeflag=b"5", mode=mode)


def tar_symlink(name, target):
    return tar_header(name, size=0, typeflag=b"2", mode=0o777, linkname=target)


def tar_hardlink(name, target):
    return tar_header(name, size=0, typeflag=b"1", mode=0o644, linkname=target)


def tar_gnu_long(name):
    data = name.encode("utf-8") + b"\0"
    return tar_header(b"././@LongLink", size=len(data), typeflag=b"L") + pad(data)


def pax_record(key, value):
    body = b" " + key.encode("ascii") + b"=" + value.encode("utf-8") + b"\n"
    total = len(body) + 1
    while len(str(total)) + len(body) != total:
        total = len(str(total)) + len(body)
    return str(total).encode("ascii") + body


def tar_pax(records):
    data = b"".join(records)
    return tar_header(b"././@PaxHeader", size=len(data), typeflag=b"x") + pad(data)


def make_tar(*chunks, end=True):
    return b"".join(chunks) + (b"\0" * 1024 if end else b"")


class FakeGuest:
    """A minimal newline-JSON guest agent on a local Unix-domain socket."""

    def __init__(self, response_tar, response=None, socket_path=None):
        self.response_tar = response_tar
        self.response = response
        self.tmp = tempfile.TemporaryDirectory(prefix="blood-fake-guest-")
        if socket_path is None:
            self.socket_path = str(Path(self.tmp.name) / "vsock.sock")
        else:
            self.socket_path = str(socket_path)
            Path(self.socket_path).parent.mkdir(parents=True, exist_ok=True)
        self.requests = []
        self.hello = None
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.socket_path)
        self.server.listen(4)
        self.server.settimeout(10)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            hello = b""
            while not hello.endswith(b"\n"):
                chunk = conn.recv(1)
                if not chunk:
                    return
                hello += chunk
            self.hello = hello
            if hello != b"CONNECT 5000\n":
                conn.sendall(b"ERR bad handshake\n")
                return
            conn.sendall(b"OK 12345\n")
            line = b""
            while not line.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                line += chunk
            req = json.loads(line)
            self.requests.append(req)
            if callable(self.response):
                resp = self.response(req)
            elif self.response is not None:
                resp = dict(self.response)
                resp.setdefault("id", req.get("id", 0))
            else:
                resp = {
                    "id": req.get("id", 0),
                    "exit": 0,
                    "tar": base64.b64encode(self.response_tar).decode("ascii"),
                    "dur_ms": 0,
                }
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def close(self):
        try:
            self.server.close()
        except OSError:
            pass
        self.thread.join(timeout=2)
        self.tmp.cleanup()


def pull_with_fake(tar_bytes, dest, extra=()):
    guest = FakeGuest(tar_bytes)
    try:
        result = subprocess.run(
            [str(BINARY), "pull", "fake", "remote", str(dest), "--socket", guest.socket_path, *extra],
            capture_output=True, text=True, timeout=20,
        )
        return result, guest
    finally:
        guest.close()


class PullHardeningTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="blood-client-test-")))

    def assert_failed_clean(self, result, dest_parent, extra_pattern=None):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 1, f"client crashed/trapped: rc={result.returncode}\n{result.stderr}")
        self.assertIn("error:", result.stderr)
        leftovers = list(dest_parent.glob(".biodome-client-pull-*"))
        self.assertEqual(leftovers, [], f"staging directories left behind: {leftovers}")
        if extra_pattern:
            self.assertEqual(list(dest_parent.glob(extra_pattern)), [])

    def test_positive_extract_and_safe_hardlink(self):
        dest = self.tmp / "out"
        tar = make_tar(
            tar_dir("sub"),
            tar_file("a.txt", b"alpha\n", 0o644),
            tar_file("sub/run.sh", b"#!/bin/sh\necho ok\n", 0o755),
            tar_symlink("sub/link", "../a.txt"),
            tar_hardlink("copy.txt", "a.txt"),
        )
        result, guest = pull_with_fake(tar, dest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((dest / "a.txt").read_bytes(), b"alpha\n")
        self.assertEqual((dest / "copy.txt").read_bytes(), b"alpha\n")
        self.assertEqual((dest / "sub" / "run.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual(os.readlink(dest / "sub" / "link"), "../a.txt")
        self.assertEqual(guest.hello, b"CONNECT 5000\n")
        self.assertEqual(guest.requests[0]["op"], "get")
        self.assertEqual(guest.requests[0]["cwd"], "/workspace")
        self.assertEqual(guest.requests[0]["paths"], ["remote"])
        self.assertEqual(list(self.tmp.glob(".biodome-client-pull-*")), [])

    def test_pull_accepts_uid_gid_flags_in_request(self):
        dest = self.tmp / "out"
        tar = make_tar(tar_file("a.txt", b"alpha\n"))
        result, guest = pull_with_fake(
            tar, dest, ("--cwd", "/workspace", "--uid", "123", "--gid", "456")
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        req = guest.requests[0]
        self.assertEqual(req["op"], "get")
        self.assertEqual(req["uid"], 123)
        self.assertEqual(req["gid"], 456)

    def test_positive_merge_preserves_unrelated_files(self):
        dest = self.tmp / "out"
        dest.mkdir()
        (dest / "unrelated.txt").write_text("keep", encoding="utf-8")
        (dest / "a.txt").write_text("old", encoding="utf-8")
        tar = make_tar(tar_file("a.txt", b"new"), tar_dir("dir"), tar_file("dir/f", b"x"))
        result, _ = pull_with_fake(tar, dest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((dest / "unrelated.txt").read_text(), "keep")
        self.assertEqual((dest / "a.txt").read_bytes(), b"new")
        self.assertEqual((dest / "dir" / "f").read_bytes(), b"x")

    def test_rejects_absolute_and_parent_entry_paths(self):
        outside = self.tmp / "escape.txt"
        for label, tar in [
            ("absolute", make_tar(tar_file(str(outside), b"bad"))),
            ("parent", make_tar(tar_file("../escape.txt", b"bad"))),
            ("nested-parent", make_tar(tar_file("a/../../escape.txt", b"bad"))),
            ("pax-absolute", make_tar(tar_pax([pax_record("path", str(outside))]), tar_file("placeholder", b"bad"))),
            ("gnu-parent", make_tar(tar_gnu_long("../escape.txt"), tar_file("placeholder", b"bad"))),
        ]:
            with self.subTest(label):
                dest_parent = self.tmp / f"abs-{label}"
                dest_parent.mkdir()
                dest = dest_parent / "out"
                result, _ = pull_with_fake(tar, dest)
                self.assert_failed_clean(result, dest_parent)
                self.assertFalse(dest.exists())
                self.assertFalse(outside.exists())

    def test_rejects_unsafe_symlink_targets(self):
        for label, target in [
            ("absolute", "/etc/passwd"),
            ("parent-escape", "../outside"),
            ("nested-escape", "sub/../../outside"),
            ("dot", "."),
            ("empty", ""),
        ]:
            with self.subTest(label):
                parent = self.tmp / f"sym-{label}"
                parent.mkdir()
                dest = parent / "out"
                tar = make_tar(tar_symlink("link", target))
                result, _ = pull_with_fake(tar, dest)
                self.assert_failed_clean(result, parent)
                self.assertFalse(dest.exists())

    def test_rejects_writing_through_archive_symlink_parent(self):
        parent = self.tmp / "archive-symlink"
        parent.mkdir()
        dest = parent / "out"
        tar = make_tar(
            tar_dir("target"),
            tar_symlink("dir", "target"),
            tar_file("dir/pwned.txt", b"bad"),
        )
        result, _ = pull_with_fake(tar, dest)
        self.assert_failed_clean(result, parent)
        self.assertFalse(dest.exists())

    def test_rejects_existing_destination_symlink_parent(self):
        parent = self.tmp / "dest-symlink-parent"
        parent.mkdir()
        dest = parent / "out"
        dest.mkdir()
        outside = self.tmp / "outside-dir"
        outside.mkdir()
        os.symlink(outside, dest / "link")
        (dest / "unrelated.txt").write_text("keep", encoding="utf-8")
        tar = make_tar(tar_dir("link"), tar_file("link/pwned.txt", b"bad"))
        result, _ = pull_with_fake(tar, dest)
        self.assert_failed_clean(result, parent)
        self.assertFalse((outside / "pwned.txt").exists())
        self.assertEqual((dest / "unrelated.txt").read_text(), "keep")
        self.assertTrue((dest / "link").is_symlink())

    def test_rejects_existing_destination_symlink_target(self):
        parent = self.tmp / "dest-symlink-target"
        parent.mkdir()
        dest = parent / "out"
        dest.mkdir()
        victim = self.tmp / "victim.txt"
        victim.write_text("untouched", encoding="utf-8")
        os.symlink(victim, dest / "a.txt")
        tar = make_tar(tar_file("a.txt", b"overwritten"))
        result, _ = pull_with_fake(tar, dest)
        self.assert_failed_clean(result, parent)
        self.assertEqual(victim.read_text(), "untouched")
        self.assertTrue((dest / "a.txt").is_symlink())

    def test_rejects_symlink_existing_destination_root_and_parent(self):
        real_parent = self.tmp / "real-parent"
        real_parent.mkdir()
        link_parent = self.tmp / "link-parent"
        os.symlink(real_parent, link_parent)
        parent_dest = link_parent / "out"
        tar = make_tar(tar_file("a.txt", b"x"))
        result, _ = pull_with_fake(tar, parent_dest)
        self.assert_failed_clean(result, real_parent)
        self.assertFalse((real_parent / "out").exists())

        real_dest = self.tmp / "real-dest"
        real_dest.mkdir()
        link_dest = self.tmp / "link-dest"
        os.symlink(real_dest, link_dest)
        result, _ = pull_with_fake(tar, link_dest)
        self.assert_failed_clean(result, real_dest)
        self.assertEqual(list(real_dest.iterdir()), [])

    def test_rejects_type_conflicts_without_partial_install(self):
        parent = self.tmp / "conflicts"
        parent.mkdir()
        dest = parent / "out"
        dest.mkdir()
        (dest / "block").write_text("file", encoding="utf-8")
        (dest / "folder").mkdir()
        (dest / "folder" / "keep.txt").write_text("keep", encoding="utf-8")
        tar = make_tar(
            tar_file("new.txt", b"should-not-install"),
            tar_dir("block"),
            tar_file("folder", b"cannot-replace-dir"),
        )
        result, _ = pull_with_fake(tar, dest)
        self.assert_failed_clean(result, parent)
        self.assertFalse((dest / "new.txt").exists())
        self.assertEqual((dest / "block").read_text(), "file")
        self.assertEqual((dest / "folder" / "keep.txt").read_text(), "keep")

    def test_rejects_unsafe_hardlinks(self):
        parent = self.tmp / "hardlinks"
        parent.mkdir()
        dest = parent / "out"
        for label, chunks in [
            ("absolute", (tar_file("a"), tar_hardlink("h", "/etc/passwd"))),
            ("parent", (tar_file("a"), tar_hardlink("h", "../secret"))),
            (
                "source-symlink",
                (tar_file("a", b"data"), tar_symlink("s", "a"), tar_hardlink("h", "s")),
            ),
            (
                "source-missing",
                (tar_hardlink("h", "missing"),),
            ),
        ]:
            with self.subTest(label):
                result, _ = pull_with_fake(make_tar(*chunks), dest)
                self.assert_failed_clean(result, parent)
                self.assertFalse(dest.exists())

    def test_bounded_malformed_and_unsupported_tar_entries(self):
        big_path = "x" * 4100
        huge_pax = pax_record("path", "y" * (1024 * 1024 + 16))
        huge_pax_tar = tar_pax([huge_pax]) + tar_file("placeholder", b"z")
        malformed_pax = (
            tar_header(b"././@PaxHeader", size=len(b"999999999999999999999999 x=y\n"), typeflag=b"x")
            + pad(b"999999999999999999999999 x=y\n")
            + tar_file("placeholder", b"z")
        )
        oversized_size_field = tar_header(
            "huge", typeflag=b"0", size_field=b"777777777777"
        )
        cases = [
            ("pax-oversized-path", make_tar(tar_pax([pax_record("path", big_path)]), tar_file("placeholder")), "path"),
            ("pax-oversized-header", make_tar(huge_pax_tar), "PAX"),
            ("pax-malformed-length", make_tar(malformed_pax), "malformed"),
            ("oversized-entry-size", make_tar(oversized_size_field), "size"),
            ("truncated-entry-data", tar_header("a", size=100) + b"short", None),
            ("unsupported-fifo", make_tar(tar_header("fifo", typeflag=b"6")), "unsupported"),
            ("unsupported-char", make_tar(tar_header("dev", typeflag=b"3")), "unsupported"),
            (
                "dangling-longname",
                make_tar(tar_gnu_long("long-name-without-entry")),
                "dangling",
            ),
            (
                "duplicate-file",
                make_tar(tar_file("dup", b"one"), tar_file("dup", b"two")),
                "",
            ),
            ("missing-end-marker", make_tar(tar_file("a", b"x"), end=False), "end-of-archive"),
        ]
        for label, tar, needle in cases:
            with self.subTest(label):
                parent = self.tmp / f"bounded-{label}"
                parent.mkdir()
                dest = parent / "out"
                result, _ = pull_with_fake(tar, dest)
                self.assert_failed_clean(result, parent)
                if needle:
                    self.assertIn(needle, result.stderr)
                self.assertFalse(dest.exists())
                if label == "truncated-entry-data":
                    self.assertIn("truncated", result.stderr)


def tar_names_from_bytes(data):
    names = []
    offset = 0
    pending = None
    while offset + 512 <= len(data):
        header = data[offset:offset + 512]
        if header == b"\0" * 512:
            break
        raw_name = header[0:100].split(b"\0", 1)[0].decode("utf-8")
        raw_link = header[157:257].split(b"\0", 1)[0].decode("utf-8")
        size = int(header[124:136].split(b"\0", 1)[0].strip() or b"0", 8)
        typeflag = header[156:157]
        name = pending if pending is not None else raw_name
        pending = None
        if typeflag == b"L":
            pending = data[offset + 512:offset + 512 + size].split(b"\0", 1)[0].decode("utf-8")
        else:
            names.append(name.rstrip("/"))
        offset += 512 + ((size + 511) // 512) * 512
    return names


class PushExcludeTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="blood-push-test-")))
        self.src = self.tmp / "src"
        for rel, content in {
            "keep.txt": "keep",
            "root.log": "log",
            "node_modules/a.js": "a",
            "sub/node_modules/b.js": "b",
            "sub/keep.txt": "subkeep",
            "packages/app/dist/x.js": "x",
            "packages/lib/dist/y.js": "y",
            "logs/a.log": "log2",
        }.items():
            path = self.src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def push_request(self, *extra):
        guest = FakeGuest(b"")
        try:
            result = subprocess.run(
                [str(BINARY), "push", "fake", str(self.src), "--socket", guest.socket_path,
                 "--dest", "/workspace", *extra],
                capture_output=True, text=True, timeout=20,
            )
            return result, guest
        finally:
            guest.close()

    def test_push_uid_gid_chown_and_excludes_fields(self):
        result, guest = self.push_request(
            "--chown", "biodome",
            "--uid", "1000",
            "--gid", "2000",
            "--exclude", "*.log",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        req = guest.requests[0]
        self.assertEqual(req["op"], "put")
        self.assertEqual(req["dest"], "/workspace")
        self.assertEqual(req["chown"], "biodome")
        self.assertEqual(req["uid"], 1000)
        self.assertEqual(req["gid"], 2000)
        names = set(tar_names_from_bytes(base64.b64decode(req["tar"])))
        self.assertNotIn("root.log", names)
        self.assertIn("keep.txt", names)

    def test_push_rejects_invalid_uid_gid(self):
        for flag in ["--uid", "--gid"]:
            for bad in ["-1", "abc", ""]:
                with self.subTest(flag=flag, bad=bad):
                    result = subprocess.run(
                        [
                            str(BINARY), "push", "fake", str(self.src),
                            "--socket", "/nonexistent", flag, bad,
                        ],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("error:", result.stderr)
                    self.assertNotIn("cannot connect", result.stderr)

    def test_exclude_basename_and_globs(self):
        result, guest = self.push_request(
            "--exclude", "node_modules",
            "--exclude", "packages/*/dist",
            "--exclude", "*.log",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        req = guest.requests[0]
        self.assertEqual(req["op"], "put")
        names = set(tar_names_from_bytes(base64.b64decode(req["tar"])))
        self.assertIn("keep.txt", names)
        self.assertIn("sub", names)
        self.assertIn("sub/keep.txt", names)
        self.assertIn("packages", names)
        self.assertIn("packages/app", names)
        self.assertIn("packages/lib", names)
        self.assertNotIn("node_modules", names)
        self.assertNotIn("sub/node_modules", names)
        self.assertNotIn("packages/app/dist", names)
        self.assertNotIn("packages/lib/dist", names)
        self.assertNotIn("root.log", names)
        self.assertNotIn("logs/a.log", names)
        self.assertIn("logs", names)

    def test_exclude_double_star_and_classes(self):
        result, guest = self.push_request(
            "--exclude", "**/dist",
            "--exclude", "sub/keep.[t]xt",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        names = set(tar_names_from_bytes(base64.b64decode(guest.requests[0]["tar"])))
        self.assertNotIn("packages/app/dist", names)
        self.assertNotIn("packages/lib/dist", names)
        self.assertNotIn("sub/keep.txt", names)
        self.assertIn("keep.txt", names)

    def test_rejects_invalid_exclude_patterns(self):
        for bad in [
            "", ".", "./", "..", "../secret", "a/../b", "foo/..",
            "/abs", "//host/share", "logs/[", "[]", "[^]", "[a-]", "[-a]",
            "a\\", "[abc",
        ]:
            with self.subTest(bad=bad):
                result = subprocess.run(
                    [str(BINARY), "push", "fake", str(self.src), "--socket", "/nonexistent",
                     "--exclude", bad],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)

    def test_exclude_normalizes_dot_segments_and_duplicate_slashes(self):
        result, guest = self.push_request(
            "--exclude", "./node_modules/",
            "--exclude", "logs/./a.log",
            "--exclude", "packages//lib/dist",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        names = set(tar_names_from_bytes(base64.b64decode(guest.requests[0]["tar"])))
        self.assertNotIn("node_modules", names)
        self.assertNotIn("sub/node_modules", names)
        self.assertNotIn("logs/a.log", names)
        self.assertIn("logs", names)
        self.assertNotIn("packages/lib/dist", names)
        self.assertIn("packages/app/dist", names)

    def test_exclude_matches_directory_only_and_unaligned_double_star(self):
        root = self.tmp / "matrix"
        for rel, content in {
            "dist/root.js": "root",
            "packages/a/dist/a.js": "a",
            "packages/a/dist/sub/b.js": "b",
            "packages/b/nested/dist/c.js": "c",
            "packages/a/src/main.go": "main",
            "logs/app.log": "log",
            "logs/sub/deep.log": "deep",
            "logs/keep.txt": "keep",
            "cache/root.txt": "cache",
            "packages/a/cache/a.txt": "cachea",
            "only": "file-only",
            "sub/only/file.txt": "dir-only",
        }.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        guest = FakeGuest(b"")
        try:
            result = subprocess.run(
                [
                    str(BINARY), "push", "fake", str(root),
                    "--socket", guest.socket_path,
                    "--exclude", "packages/*/dist",
                    "--exclude", "*.log",
                    "--exclude", "**/cache",
                    "--exclude", "only/",
                    "--exclude", "packages/**/dist",
                ],
                capture_output=True, text=True, timeout=20,
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        names = set(tar_names_from_bytes(base64.b64decode(guest.requests[0]["tar"])))
        for absent in [
            "packages/a/dist",
            "packages/a/dist/a.js",
            "packages/a/dist/sub",
            "packages/a/dist/sub/b.js",
            "packages/b/nested/dist",
            "packages/b/nested/dist/c.js",
            "logs/app.log",
            "logs/sub/deep.log",
            "cache",
            "cache/root.txt",
            "packages/a/cache",
            "packages/a/cache/a.txt",
            "sub/only",
            "sub/only/file.txt",
        ]:
            self.assertNotIn(absent, names)
        for present in ["dist/root.js", "packages/a/src/main.go", "logs/keep.txt", "only"]:
            self.assertIn(present, names)

    def test_exclude_prunes_unreadable_matched_directory(self):
        root = self.tmp / "prune"
        (root / "node_modules" / "pkg").mkdir(parents=True)
        (root / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
        (root / "keep").mkdir()
        (root / "keep" / "file.txt").write_text("ok", encoding="utf-8")
        os.chmod(root / "node_modules", 0)
        try:
            guest = FakeGuest(b"")
            try:
                result = subprocess.run(
                    [
                        str(BINARY), "push", "fake", str(root),
                        "--socket", guest.socket_path,
                        "--exclude", "node_modules",
                    ],
                    capture_output=True, text=True, timeout=20,
                )
            finally:
                guest.close()
        finally:
            os.chmod(root / "node_modules", 0o755)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = set(tar_names_from_bytes(base64.b64decode(guest.requests[0]["tar"])))
        self.assertEqual(names, {"keep", "keep/file.txt"})


class ExecEnvTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="blood-exec-env-test-")))

    def run_exec(self, extra, env_overrides=None, *, bytes_mode=False):
        if bytes_mode:
            env = {b"PATH": os.fsencode(os.environ.get("PATH", "/usr/bin:/bin"))}
            for key, value in (env_overrides or {}).items():
                env[os.fsencode(key)] = value
            return subprocess.run(
                [os.fsencode(str(BINARY)), b"exec", b"fake", *[os.fsencode(a) for a in extra]],
                capture_output=True, env=env, timeout=20,
            )
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [str(BINARY), "exec", "fake", *extra],
            capture_output=True, text=True, env=env, timeout=20,
        )

    def missing_socket(self):
        path = self.tmp / "no-such.sock"
        self.assertFalse(path.exists())
        return str(path)

    def test_env_from_host_preserves_exact_values(self):
        values = {
            "SPECIAL_CHARS": 'quote" slash\\ backtab\t $HOME ${PATH} $(id) `id`; & | < >',
            "MULTILINE": "line one\nline two\r\nline three\n",
            "DOLLAR": "$HOME ${PATH} $$ $1 $(printf pwn) `printf pwn`",
            "UNICODE": "h\u00e9llo \u4e16\u754c \U0001f680 caf\u00e9",
            "KEY_2": "digits-after-first",
            "_UNDERSCORE": "leading_underscore_ok",
        }
        guest = FakeGuest(b"")
        try:
            args = ["--socket", guest.socket_path]
            for key in values:
                args.extend(["--env-from-host", key])
            args.extend(["--", "true"])
            result = self.run_exec(args, values)
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(guest.requests), 1)
        req = guest.requests[0]
        self.assertEqual(req["cmd"], ["true"])
        self.assertEqual(req["env"], values)

    def test_env_from_host_combines_with_explicit_env(self):
        guest = FakeGuest(b"")
        try:
            result = self.run_exec(
                [
                    "--socket", guest.socket_path,
                    "--env", "EXPLICIT_1=explicit value with = and $HOME",
                    "--env-from-host", "HOST_VALUE",
                    "--env", "_OTHER=other",
                    "--", "true",
                ],
                {"HOST_VALUE": "host\nvalue \u2603"},
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            guest.requests[0]["env"],
            {
                "EXPLICIT_1": "explicit value with = and $HOME",
                "HOST_VALUE": "host\nvalue \u2603",
                "_OTHER": "other",
            },
        )

    def test_explicit_env_preserves_lowercase_names(self):
        guest = FakeGuest(b"")
        try:
            result = self.run_exec(
                [
                    "--socket", guest.socket_path,
                    "--env", "http_proxy=http://proxy.example:8080",
                    "--env", "npm_config_foo=bar",
                    "--env", "_mixedCase9=ok",
                    "--env-from-host", "UPPER_ONLY_2",
                    "--", "true",
                ],
                {"UPPER_ONLY_2": "host"},
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            guest.requests[0]["env"],
            {
                "http_proxy": "http://proxy.example:8080",
                "npm_config_foo": "bar",
                "_mixedCase9": "ok",
                "UPPER_ONLY_2": "host",
            },
        )

    def test_malformed_args_do_not_leak_value_diagnostics(self):
        cases = [
            ["--env", "SECRET_VALUE_WITHOUT_EQUALS"],
            ["--env", "=SECRET_EMPTY_KEY_VALUE"],
            ["--env", "BAD-NAME=SECRET_INVALID_NAME_VALUE"],
            ["--env-from-host", "=SECRET_EMPTY_ALIAS_VALUE"],
            ["--env-from-host", "LOWER-DASH=SECRET_ALIAS_VALUE"],
            ["--env-from-host", "GUEST=HOST=SECRET_EXTRA_VALUE"],
            ["--env-from-host", "UPPER-DASH=SECRET_DASH_VALUE"],
        ]
        for env_args in cases:
            with self.subTest(env_args=env_args):
                result = self.run_exec(
                    ["--socket", self.missing_socket(), *env_args, "--", "true"],
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)
                for secret in [
                    "SECRET_VALUE_WITHOUT_EQUALS",
                    "SECRET_EMPTY_KEY_VALUE",
                    "SECRET_INVALID_NAME_VALUE",
                    "SECRET_EMPTY_ALIAS_VALUE",
                    "SECRET_ALIAS_VALUE",
                    "SECRET_EXTRA_VALUE",
                    "SECRET_DASH_VALUE",
                ]:
                    self.assertNotIn(secret, result.stderr)
                    self.assertNotIn(secret, result.stdout)

    def test_missing_and_empty_host_values_fail_before_socket(self):
        for label, key, overrides in [
            ("missing", "MISSING_KEY", {"OTHER_SECRET": "do-not-print-other"}),
            ("empty", "EMPTY_KEY", {"EMPTY_KEY": ""}),
        ]:
            with self.subTest(label):
                result = self.run_exec(
                    ["--socket", self.missing_socket(), "--env-from-host", key, "--", "true"],
                    overrides,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn(key, result.stderr)
                self.assertIn("not set" if label == "missing" else "empty", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)
                self.assertNotIn("do-not-print-other", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_rejects_duplicate_and_colliding_env_keys(self):
        cases = [
            (
                "duplicate-explicit",
                ["--env", "DUP_KEY=explicit_one", "--env", "DUP_KEY=explicit_two"],
                {},
            ),
            (
                "duplicate-from-host",
                ["--env-from-host", "DUP_KEY", "--env-from-host", "DUP_KEY"],
                {"DUP_KEY": "host_secret_value"},
            ),
            (
                "explicit-then-host",
                ["--env", "DUP_KEY=explicit_one", "--env-from-host", "DUP_KEY"],
                {"DUP_KEY": "host_secret_value"},
            ),
            (
                "host-then-explicit",
                ["--env-from-host", "DUP_KEY", "--env", "DUP_KEY=explicit_one"],
                {"DUP_KEY": "host_secret_value"},
            ),
        ]
        for label, env_args, overrides in cases:
            with self.subTest(label):
                result = self.run_exec(
                    ["--socket", self.missing_socket(), *env_args, "--", "true"],
                    overrides,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn("DUP_KEY", result.stderr)
                self.assertIn("duplicate", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)
                for secret in ["explicit_one", "explicit_two", "host_secret_value"]:
                    self.assertNotIn(secret, result.stderr)
                    self.assertNotIn(secret, result.stdout)

    def test_rejects_invalid_env_from_host_names(self):
        for bad in [
            "lower", "Mixed", "1ABC", "BAD-NAME", "BAD.NAME", "BAD NAME", "OK?",
            "=HOST", "GUEST=", "A=B=C", "A=B C", "A B=C", "1A=HOST", "GUEST=1HOST",
            "A-B=HOST", "GUEST=A-B",
        ]:
            with self.subTest(bad=bad):
                result = self.run_exec(
                    ["--socket", self.missing_socket(), "--env-from-host", bad, "--", "true"],
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn("invalid", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)

    def test_rejects_invalid_explicit_env_names_without_leaking_value(self):
        for key in ["1BAD", "BAD-NAME", "BAD.NAME", "A B"]:
            with self.subTest(key=key):
                secret = f"secret_value_for_{key}"
                result = self.run_exec(
                    ["--socket", self.missing_socket(), "--env", f"{key}={secret}", "--", "true"],
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn("invalid", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn(secret, result.stdout)

        result = self.run_exec(
            ["--socket", self.missing_socket(), "--env", "=secret_blank_key", "--", "true"],
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("error:", result.stderr)
        self.assertNotIn("cannot connect", result.stderr)
        self.assertNotIn("secret_blank_key", result.stderr)

    def test_env_from_host_alias_allows_lowercase_and_distinct_source(self):
        guest = FakeGuest(b"")
        try:
            result = self.run_exec(
                [
                    "--socket", guest.socket_path,
                    "--env-from-host", "http_proxy=HOST_PROXY",
                    "--env-from-host", "npm_config_foo=lower_case_source",
                    "--env-from-host", "UPPER_GUEST_2=upper_source_2",
                    "--user", "biodome",
                    "--cwd", "/workspace",
                    "--env", "HOME=/home/biodome",
                    "--timeout-ms", "5000",
                    "--", "node", "check.mjs", "--flag", "value with spaces",
                ],
                {
                    "HOST_PROXY": "http://proxy.example:8080",
                    "lower_case_source": "line1\nline2=$HOME \u2603",
                    "upper_source_2": 'a"b\\c',
                },
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        req = guest.requests[0]
        self.assertEqual(req["user"], "biodome")
        self.assertEqual(req["cwd"], "/workspace")
        self.assertEqual(req["timeout_ms"], 5000)
        self.assertEqual(req["cmd"], ["node", "check.mjs", "--flag", "value with spaces"])
        self.assertEqual(
            req["env"],
            {
                "HOME": "/home/biodome",
                "http_proxy": "http://proxy.example:8080",
                "npm_config_foo": "line1\nline2=$HOME \u2603",
                "UPPER_GUEST_2": 'a"b\\c',
            },
        )

    def test_exec_accepts_positional_command_without_dash_dash(self):
        guest = FakeGuest(b"")
        try:
            result = subprocess.run(
                [str(BINARY), "exec", "fake", "--socket", guest.socket_path, "echo", "hello", "--flag"],
                capture_output=True, text=True, timeout=20,
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(guest.requests[0]["cmd"], ["echo", "hello", "--flag"])

        guest = FakeGuest(b"")
        try:
            result = subprocess.run(
                [
                    str(BINARY), "exec", "fake",
                    "--socket", guest.socket_path,
                    "--cwd", "/tmp",
                    "--env", "http_proxy=http://proxy",
                    "sh", "-c", "printf ok",
                ],
                capture_output=True, text=True, timeout=20,
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(guest.requests[0]["cwd"], "/tmp")
        self.assertEqual(guest.requests[0]["env"], {"http_proxy": "http://proxy"})
        self.assertEqual(guest.requests[0]["cmd"], ["sh", "-c", "printf ok"])

    def test_alias_missing_empty_and_collision_fail_before_socket(self):
        for label, env_args, overrides in [
            ("missing-source", ["--env-from-host", "GUEST_OK=MISSING_SOURCE"], {}),
            ("empty-source", ["--env-from-host", "guest_ok=EMPTY_SOURCE"], {"EMPTY_SOURCE": ""}),
            (
                "collision",
                [
                    "--env-from-host", "DUP_ALIAS=SOURCE_ONE",
                    "--env-from-host", "DUP_ALIAS=SOURCE_TWO",
                ],
                {"SOURCE_ONE": "secret_one", "SOURCE_TWO": "secret_two"},
            ),
            (
                "explicit-collision",
                ["--env", "DUP_ALIAS=explicit_secret", "--env-from-host", "DUP_ALIAS=SOURCE_ONE"],
                {"SOURCE_ONE": "host_secret"},
            ),
        ]:
            with self.subTest(label):
                result = self.run_exec(
                    ["--socket", self.missing_socket(), *env_args, "--", "true"],
                    overrides,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)
                for secret in ["secret_one", "secret_two", "explicit_secret", "host_secret"]:
                    self.assertNotIn(secret, result.stderr)
                    self.assertNotIn(secret, result.stdout)

    def test_invalid_utf8_host_value_fails_before_socket(self):
        result = self.run_exec(
            ["--socket", self.missing_socket(), "--env-from-host", "INVALID_UTF8", "--", "true"],
            {"INVALID_UTF8": b"abc\xffdef"},
            bytes_mode=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"error:", result.stderr)
        self.assertIn(b"INVALID_UTF8", result.stderr)
        self.assertNotIn(b"cannot connect", result.stderr)
        self.assertNotIn(b"abc\xffdef", result.stderr)
        self.assertNotIn(b"abc\xffdef", result.stdout)

class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="blood-probe-test-")))

    def run_probe(self, args):
        return subprocess.run(
            [str(BINARY), "probe", *args],
            capture_output=True, text=True, timeout=20,
        )

    def test_probe_success_sends_guest_probe_and_exits_zero(self):
        guest = FakeGuest(b"", response={"exit": 0, "dur_ms": 0})
        try:
            result = self.run_probe(["fake", "--socket", guest.socket_path, "--port", "8080"])
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            guest.requests[0],
            {"id": 1, "op": "probe", "port": 8080},
        )

    def test_probe_not_ready_exits_one(self):
        guest = FakeGuest(b"", response={"exit": 1, "dur_ms": 0})
        try:
            result = self.run_probe(["fake", "--socket", guest.socket_path, "--port", "3000"])
        finally:
            guest.close()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("error:", result.stderr)
        self.assertIn("3000", result.stderr)
        self.assertIn("not ready", result.stderr)
        self.assertEqual(guest.requests[0]["op"], "probe")
        self.assertEqual(guest.requests[0]["port"], 3000)

    def test_probe_rejects_invalid_or_missing_ports_before_socket(self):
        missing = str(self.tmp / "none.sock")
        for args in [
            ["fake", "--socket", missing],
            ["fake", "--socket", missing, "--port"],
            ["fake", "--socket", missing, "--port", "0"],
            ["fake", "--socket", missing, "--port", "65536"],
            ["fake", "--socket", missing, "--port", "abc"],
            ["fake", "--socket", missing, "--port=-1"],
        ]:
            with self.subTest(args=args):
                result = self.run_probe(args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertNotIn("cannot connect", result.stderr)


class HomeDefaultTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BINARY.is_file(), f"missing binary: {BINARY}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="blood-home-test-")))

    def test_home_default_matches_runtime_layout(self):
        home = self.tmp / "home"
        socket_path = home / ".local" / "state" / "microvm" / "sandboxes" / "fake" / "vsock.sock"
        guest = FakeGuest(b"", socket_path=socket_path)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)}
        try:
            result = subprocess.run(
                [str(BINARY), "ping", "fake"],
                capture_output=True, text=True, env=env, timeout=20,
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pong\n")

    def test_missing_or_empty_home_without_microvm_home_fails(self):
        for label, env in [
            ("missing", {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}),
            ("empty", {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": ""}),
        ]:
            with self.subTest(label):
                result = subprocess.run(
                    [str(BINARY), "ping", "fake"],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn("HOME is not set", result.stderr)

    def test_microvm_home_overrides_home(self):
        microvm_home = self.tmp / "mvhome"
        socket_path = microvm_home / "sandboxes" / "fake" / "vsock.sock"
        guest = FakeGuest(b"", socket_path=socket_path)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.tmp / "other-home"),
            "MICROVM_HOME": str(microvm_home),
        }
        try:
            result = subprocess.run(
                [str(BINARY), "ping", "fake"],
                capture_output=True, text=True, env=env, timeout=20,
            )
        finally:
            guest.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pong\n")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
