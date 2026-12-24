#!/usr/bin/env python3
"""Regression tests for `biodome-images cache ls/prune`.

Uses only an isolated temporary TMPDIR/cache root and synthetic validated
templates. No Docker, KVM, global state, or real cache paths are touched.
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
BINARY = Path(os.environ.get("BIODOME_IMAGES_BIN", str(ROOT / "bin" / "biodome-images")))


def canonical_identity(identity):
    return (
        "biodome-images-identity-v1\n"
        f"format_version={identity['format_version']}\n"
        f"snapshot_format={identity['snapshot_format']}\n"
        f"digest={identity['digest']}\n"
        f"mem_mib={identity['mem_mib']}\n"
        f"vcpus={identity['vcpus']}\n"
        f"agent_sha256={identity['agent_sha256']}\n"
        f"init_sha256={identity['init_sha256']}\n"
        f"loader_sha256={identity['loader_sha256']}\n"
        f"libc_sha256={identity['libc_sha256']}\n"
        f"kernel_sha256={identity['kernel_sha256']}\n"
        f"firecracker_sha256={identity['firecracker_sha256']}\n"
    )


class CacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BINARY.is_file() or not os.access(BINARY, os.X_OK):
            raise AssertionError(f"biodome-images binary not built: {BINARY}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="biodome-cache-test-"))
        self.addCleanup(self.cleanup)
        self.procs = []
        self.env = os.environ.copy()
        self.env["TMPDIR"] = str(self.tmp)
        self.cache = self.tmp / f"biodome-sandbox-{os.geteuid()}"
        self.cache.mkdir(mode=0o700)
        os.chmod(self.cache, 0o700)

    def cleanup(self):
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cache(self, *args, env=None, timeout=30):
        return subprocess.run(
            [str(BINARY), "cache", *map(str, args)],
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def make_template(
        self,
        name=None,
        *,
        age_seconds=0,
        with_metadata=False,
        rootfs_size=4096,
        vmstate_size=128,
        mem_size=8192,
    ):
        if name is None:
            name = "tpl-" + hashlib.sha256(os.urandom(16)).hexdigest()[:32]
        template = self.cache / name
        template.mkdir(mode=0o700)
        digest = "sha256:" + "a" * 64
        identity = {
            "format_version": 1,
            "snapshot_format": "firecracker-full-v1",
            "digest": digest,
            "mem_mib": 4096,
            "vcpus": 2,
            "agent_sha256": "1" * 64,
            "init_sha256": "2" * 64,
            "loader_sha256": "3" * 64,
            "libc_sha256": "4" * 64,
            "kernel_sha256": "5" * 64,
            "firecracker_sha256": "6" * 64,
            "identity_sha256": "",
        }
        identity["identity_sha256"] = hashlib.sha256(
            canonical_identity(identity).encode("utf-8")
        ).hexdigest()
        stored = dict(identity)
        stored["rootfs_bytes"] = rootfs_size
        stored["snapshot_vmstate_bytes"] = vmstate_size
        stored["snapshot_mem_bytes"] = mem_size
        (template / "identity.json").write_text(json.dumps(stored) + "\n", encoding="utf-8")
        os.chmod(template / "identity.json", 0o644)
        rootfs = template / "rootfs.ext4"
        rootfs.write_bytes(b"r" * rootfs_size)
        os.chmod(rootfs, 0o644)
        assets = template / "assets"
        assets.mkdir(mode=0o700)
        os.chmod(assets, 0o700)
        os.link(rootfs, assets / "rootfs-base.ext4")
        (assets / "vmlinux-6.1.102").write_bytes(b"k" * 256)
        os.chmod(assets / "vmlinux-6.1.102", 0o644)
        snap = template / "snapshot"
        snap.mkdir(mode=0o700)
        os.chmod(snap, 0o700)
        (snap / "snapshot.vmstate").write_bytes(b"v" * vmstate_size)
        os.chmod(snap / "snapshot.vmstate", 0o644)
        (snap / "snapshot.mem").write_bytes(b"m" * mem_size)
        os.chmod(snap / "snapshot.mem", 0o644)
        if with_metadata:
            key = "b" * 32
            meta = {
                "format_version": 1,
                "project": "fixture",
                "target": "sandbox",
                "runtime": "firecracker",
                "profile": "qa",
                "project_root": "/tmp/fixture-project",
                "config_key": key,
                "image_id": digest,
                "mem_mib": identity["mem_mib"],
                "vcpus": identity["vcpus"],
            }
            meta_path = template / f".biodome-sandbox-config-{key}.json"
            meta_path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
            os.chmod(meta_path, 0o600)
        if age_seconds:
            old = time.time() - age_seconds
            for path in [template, assets, snap]:
                os.utime(path, (old, old))
            for path in template.rglob("*"):
                if not path.is_symlink():
                    os.utime(path, (old, old), follow_symlinks=False)
        return template

    def start_holder(self, code, extra_env=None):
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.procs.append(proc)
        line = proc.stdout.readline().strip()
        if line != "ready":
            err = proc.stderr.read()
            proc.kill()
            raise AssertionError(f"holder failed to become ready: {line!r} {err!r}")
        return proc

    def stop_holder(self, proc):
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def test_ls_validates_layout_metadata_and_symlinks(self):
        valid = self.make_template(with_metadata=True)
        plain = self.make_template()

        # Unknown directory names are ignored.
        (self.cache / "other-dir").mkdir(mode=0o700)
        # Symlinked template name is ignored and link followed.
        symlink_name = self.cache / ("tpl-" + "c" * 32)
        os.symlink(valid, symlink_name)
        # Arbitrary contents under a valid-looking name are skipped.
        junk = self.cache / ("tpl-" + "d" * 32)
        junk.mkdir(mode=0o700)
        (junk / "file").write_text("junk", encoding="utf-8")
        # Extra unknown file in an otherwise genuine template skips it.
        extra = self.make_template()
        (extra / "unknown.txt").write_text("no", encoding="utf-8")
        # Symlinked snapshot artifact skips it.
        bad_snap = self.make_template()
        (bad_snap / "snapshot" / "snapshot.mem").unlink()
        os.symlink("/etc/hostname", bad_snap / "snapshot" / "snapshot.mem")
        # A metadata-named file with arbitrary contents skips it.
        bad_meta = self.make_template(with_metadata=True)
        meta_path = next(bad_meta.glob(".biodome-sandbox-config-*.json"))
        meta_path.write_text('{"format_version":1}\n', encoding="utf-8")
        # Non-private template mode skips it.
        public = self.make_template()
        os.chmod(public, 0o755)

        result = self.run_cache("ls", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        by_path = {row["path"]: row for row in rows}
        self.assertEqual(set(by_path), {str(valid), str(plain)})
        self.assertIn(str(valid), by_path)
        self.assertIn(str(plain), by_path)
        for row in rows:
            self.assertGreater(row["size_bytes"], 0)
            self.assertGreaterEqual(row["age_seconds"], 0)
            self.assertFalse(row["in_use"])
            self.assertEqual(row["mem_mib"], 4096)
            self.assertEqual(row["vcpus"], 2)
        # Valid metadata is accepted and its size is counted.
        self.assertGreater(by_path[str(valid)]["size_bytes"], by_path[str(plain)]["size_bytes"])
        # Text mode works too and never mentions skipped entries.
        text = self.run_cache("ls")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn(str(valid), text.stdout)
        self.assertNotIn(str(junk), text.stdout)
        self.assertNotIn(str(symlink_name), text.stdout)

    def test_prune_dry_run_stale_and_age_zero(self):
        old = self.make_template(age_seconds=7200, with_metadata=True)
        fresh = self.make_template()

        dry = self.run_cache("prune", "--older-than", "1", "--json")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        data = json.loads(dry.stdout)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["removed"], [])
        self.assertEqual(data["would_remove"], [str(old)])
        self.assertEqual(data["kept"], [str(fresh)])
        self.assertTrue(old.is_dir())
        self.assertTrue(fresh.is_dir())

        # --older-than 0 treats both fresh and old free templates as eligible.
        zero = self.run_cache("prune", "--older-than", "0", "--json")
        self.assertEqual(zero.returncode, 0, zero.stderr)
        zdata = json.loads(zero.stdout)
        self.assertTrue(zdata["dry_run"])
        self.assertEqual(set(zdata["would_remove"]), {str(old), str(fresh)})
        rows = {row["path"]: row for row in zdata["templates"]}
        self.assertTrue(all(row["old_enough"] for row in rows.values()))
        self.assertTrue(old.is_dir() and fresh.is_dir())

        applied = self.run_cache("prune", "--older-than", "1", "--apply", "--json")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        adata = json.loads(applied.stdout)
        self.assertFalse(adata["dry_run"])
        self.assertEqual(adata["removed"], [str(old)])
        self.assertFalse(old.exists())
        self.assertTrue(fresh.is_dir())

        applied0 = self.run_cache("prune", "--older-than=0", "--apply", "--json")
        self.assertEqual(applied0.returncode, 0, applied0.stderr)
        self.assertEqual(json.loads(applied0.stdout)["removed"], [str(fresh)])
        self.assertFalse(fresh.exists())

    def test_newest_mtime_and_missing_older_than(self):
        template = self.make_template(age_seconds=0)
        # One old artifact must not age-out a new template (e.g. copied kernel).
        old = time.time() - 72 * 3600
        os.utime(template / "assets" / "vmlinux-6.1.102", (old, old))

        missing = self.run_cache("prune", "--apply", "--json")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--older-than", missing.stderr)
        self.assertTrue(template.is_dir())

        result = self.run_cache("prune", "--older-than", "24", "--apply", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["removed"], [])
        self.assertTrue(template.is_dir())
        row = next(r for r in data["templates"] if r["path"] == str(template))
        self.assertFalse(row["old_enough"])
        self.assertEqual(row["action"], "kept")
        self.assertLess(row["age_seconds"], 24 * 3600)

        # Once the template itself and remaining newest artifacts are old, it
        # becomes eligible (strictly older than the threshold).
        old_all = time.time() - 48 * 3600
        for path in [template, template / "assets", template / "snapshot"]:
            os.utime(path, (old_all, old_all))
        for path in template.rglob("*"):
            if not path.is_symlink():
                os.utime(path, (old_all, old_all), follow_symlinks=False)
        result = self.run_cache("prune", "--older-than", "24", "--apply", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["removed"], [str(template)])
        self.assertFalse(template.exists())

    def test_prune_never_deletes_unknown_symlinks_or_extra_contents(self):
        sentinel = self.tmp / "sentinel"
        sentinel.mkdir()
        (sentinel / "keep").write_text("keep", encoding="utf-8")
        link = self.cache / ("tpl-" + "e" * 32)
        os.symlink(sentinel, link)
        junk = self.cache / ("tpl-" + "f" * 32)
        junk.mkdir(mode=0o700)
        (junk / "keep").write_text("junk", encoding="utf-8")
        extra = self.make_template(age_seconds=7200)
        (extra / "keep").write_text("extra", encoding="utf-8")
        symlinked = self.make_template(age_seconds=7200)
        (symlinked / "snapshot" / "snapshot.vmstate").unlink()
        (sentinel / "vmstate-target").write_text("target", encoding="utf-8")
        os.symlink(sentinel / "vmstate-target", symlinked / "snapshot" / "snapshot.vmstate")

        result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["removed"], [])
        self.assertTrue(sentinel.is_dir())
        self.assertTrue((sentinel / "keep").is_file())
        self.assertTrue((sentinel / "vmstate-target").is_file())
        self.assertTrue(link.is_symlink())
        self.assertTrue(junk.is_dir())
        self.assertTrue((junk / "keep").is_file())
        self.assertTrue(extra.is_dir())
        self.assertTrue((extra / "keep").is_file())
        self.assertTrue(symlinked.is_dir())

    def test_in_use_shared_flock_image_lock_and_live_references(self):
        # Shared flock on the template directory (host/sandbox worker lock).
        t1 = self.make_template(age_seconds=7200)
        def holder_with(path, body):
            script = (
                "import fcntl, os, sys, time\n"
                "path=os.environ['HOLDER_PATH']\n"
                f"{body}\n"
                "print('ready', flush=True)\n"
                "try:\n"
                " time.sleep(60)\n"
                "except KeyboardInterrupt:\n"
                " pass\n"
            )
            return self.start_holder(script, {"HOLDER_PATH": path})

        holder = holder_with(
            str(t1),
            "fd=os.open(path, os.O_RDONLY|getattr(os,'O_DIRECTORY',0))\n"
            "fcntl.flock(fd, fcntl.LOCK_SH)",
        )
        try:
            dry = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            rows = json.loads(dry.stdout)["templates"]
            row = next(r for r in rows if r["path"] == str(t1))
            self.assertTrue(row["in_use"])
            self.assertEqual(row["reason"], "template-lock")
            self.assertTrue(t1.is_dir())
        finally:
            self.stop_holder(holder)
        applied = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["removed"], [str(t1)])

        # Exclusive sibling image lock (coordinate with prepare).
        t2 = self.make_template(age_seconds=7200)
        lock_name = ".biodome-images-lock-" + hashlib.sha256(str(t2).encode()).hexdigest()[:16]
        lock_path = self.cache / lock_name
        holder = holder_with(
            str(lock_path),
            "fd=os.open(path, os.O_RDWR|os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)",
        )
        try:
            result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            row = next(r for r in json.loads(result.stdout)["templates"] if r["path"] == str(t2))
            self.assertTrue(row["in_use"])
            self.assertEqual(row["reason"], "image-lock")
            self.assertTrue(t2.is_dir())
        finally:
            self.stop_holder(holder)
        result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["removed"], [str(t2)])

        # Hardlinked rootfs opened through an external alias: dev/ino match.
        t3 = self.make_template(age_seconds=7200)
        alias = self.tmp / "external-rootfs-alias"
        os.link(t3 / "rootfs.ext4", alias)
        holder = holder_with(
            str(alias),
            "fd=os.open(path, os.O_RDONLY)",
        )
        try:
            result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            row = next(r for r in json.loads(result.stdout)["templates"] if r["path"] == str(t3))
            self.assertTrue(row["in_use"])
            self.assertEqual(row["reason"], "live-reference-fd")
            self.assertTrue(t3.is_dir())
        finally:
            self.stop_holder(holder)
        # Snapshot memory reference is detected too.
        holder = holder_with(
            str(t3 / "snapshot" / "snapshot.mem"),
            "fd=os.open(path, os.O_RDONLY)",
        )
        try:
            result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            row = next(r for r in json.loads(result.stdout)["templates"] if r["path"] == str(t3))
            self.assertTrue(row["in_use"])
            self.assertEqual(row["reason"], "live-reference-fd")
            self.assertTrue(t3.is_dir())
        finally:
            self.stop_holder(holder)
        # After holders exit, the stale template is removable.
        result = self.run_cache("prune", "--older-than", "0", "--apply", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["removed"], [str(t3)])
        self.assertFalse(t3.exists())


    def test_key_matches_identity_and_changes_with_assets(self):
        staged = self.tmp / "staged-key"
        staged.mkdir(mode=0o700)
        os.chmod(staged, 0o700)

        def fixture(rel, content, mode=0o644):
            path = staged / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            os.chmod(path, mode)
            return path

        staged_bin = staged / "blood/bin/biodome-images"
        staged_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(BINARY, staged_bin)
        os.chmod(staged_bin, 0o755)
        agent = fixture("blood/guest/bin/guest-agent", b"synthetic-agent\n", 0o755)
        init = fixture("blood/guest/sbx-init.sh", b"#!/bin/sh\nexit 0\n", 0o755)
        fixture("blood/guest/bin/rootfs-base.ext4", b"synthetic-loader\n")
        fixture("blood/guest/bin/vmlinux-6.1.102", b"synthetic-kernel\n")
        fixture(
            "packages/core/runtime/microvm/bin/firecracker",
            b"synthetic-firecracker\n",
            0o755,
        )

        image = "synthetic-key-image:latest"
        digest = "sha256:" + "1" * 64
        stub_bin = self.tmp / "stub-bin"
        stub_bin.mkdir(mode=0o700)
        docker_stub = stub_bin / "docker"
        docker_stub.write_text(
            """#!/bin/sh
if [ "$1" = "image" ] && [ "$2" = "inspect" ] && [ "$3" = "--format" ]; then
  if [ "$4" = "{{.Id}}" ] && { [ "$5" = "@IMAGE@" ] || [ "$5" = "@DIGEST@" ]; }; then
    printf '%s\n' '@DIGEST@'
    exit 0
  fi
  if [ "$4" = "{{json .Config}}" ] && [ "$5" = "@DIGEST@" ]; then
    printf '{}\n'
    exit 0
  fi
fi
exit 1
""".replace("@IMAGE@", image).replace("@DIGEST@", digest),
            encoding="utf-8",
        )
        os.chmod(docker_stub, 0o755)
        debugfs_stub = stub_bin / "debugfs"
        debugfs_stub.write_text(
            """#!/bin/sh
if [ "$1" = "-R" ] && [ -n "$2" ]; then
  set -- $2
  if [ "$1" = "dump" ] && [ -n "$2" ] && [ -n "$3" ]; then
    printf 'synthetic:%s\n' "$2" > "$3"
    exit 0
  fi
fi
exit 1
""",
            encoding="utf-8",
        )
        os.chmod(debugfs_stub, 0o755)

        key_env = self.env.copy()
        key_env.pop("MICROVM_FIRECRACKER", None)
        key_env["PATH"] = str(stub_bin)

        def key(ref=image, mem="256", vcpu="1"):
            r = subprocess.run(
                [
                    str(staged_bin),
                    "key",
                    str(ref),
                    "--mem",
                    mem,
                    "--vcpu",
                    vcpu,
                ],
                env=key_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            return r

        first = key()
        self.assertEqual(first.returncode, 0, first.stderr)
        base_key = first.stdout.strip()
        self.assertEqual(len(base_key), 32)
        self.assertRegex(base_key, r"^[0-9a-f]{32}$")
        self.assertEqual(key().stdout.strip(), base_key)
        self.assertEqual(key(ref=digest).stdout.strip(), base_key)
        self.assertNotEqual(key(mem="257").stdout.strip(), base_key)
        self.assertNotEqual(key(vcpu="2").stdout.strip(), base_key)

        missing = key(ref="definitely-not-a-local-image-key-test:tag")
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, "")

        with open(agent, "ab") as f:
            f.write(b"\0synthetic-agent-change")
        agent_key = key()
        self.assertEqual(agent_key.returncode, 0, agent_key.stderr)
        self.assertNotEqual(agent_key.stdout.strip(), base_key)

        with open(init, "ab") as f:
            f.write(b"\n# synthetic init change\n")
        init_key = key()
        self.assertEqual(init_key.returncode, 0, init_key.stderr)
        self.assertNotEqual(init_key.stdout.strip(), agent_key.stdout.strip())
        self.assertNotEqual(init_key.stdout.strip(), base_key)
        self.assertEqual(key(ref=digest).stdout.strip(), init_key.stdout.strip())

if __name__ == "__main__":
    unittest.main(verbosity=2)
