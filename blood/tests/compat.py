#!/usr/bin/env python3
"""Offline compatibility tests for the native Blood microvm executable.

The real `blood/bin/microvm` binary is copied into a disposable Blood runtime
tree next to Python mock sibling helpers (`biodome-host`, `biodome-client`,
`biodome-images`, `biodome-network`). No KVM, Docker, Firecracker, Go code,
or real runtime state is touched.

Usage:
    python3 blood/tests/compat.py [PATH_TO_MICROVM]
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    BINARY = Path(sys.argv[1]).resolve()
    del sys.argv[1]
else:
    BINARY = Path(os.environ.get("BLOOD_MICROVM_BIN", str(ROOT / "bin" / "microvm"))).resolve()

MOCK_HELPER = r'''#!/usr/bin/env python3
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

helper = Path(sys.argv[0]).name
args = sys.argv[1:]
log = os.environ.get("COMPAT_LOG")
entry = {"helper": helper, "argv": args, "cwd": os.getcwd()}
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")

def env_int(name, default=0):
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default

def emit_env(prefix):
    out = os.environ.get(prefix + "_OUT")
    err = os.environ.get(prefix + "_ERR")
    if out is not None:
        sys.stdout.write(out)
    if err is not None:
        sys.stderr.write(err)
    return env_int(prefix + "_EXIT", 0)

home = Path(os.environ.get("MICROVM_HOME", "/tmp/compat-microvm-home"))
sandboxes = home / "sandboxes"

if helper == "biodome-client":
    if os.environ.get("COMPAT_ECHO_STDIN") == "1":
        sys.stdout.buffer.write(sys.stdin.buffer.read())
        sys.exit(env_int("COMPAT_CLIENT_EXIT", 0))
    sys.exit(emit_env("COMPAT_CLIENT"))

if helper == "biodome-network":
    if args and args[0] == "validate":
        if os.environ.get("COMPAT_VALIDATE_WRITE"):
            Path(os.environ["COMPAT_VALIDATE_WRITE"]).write_text("validate\n")
        sys.exit(emit_env("COMPAT_VALIDATE"))
    if args and args[0] == "start":
        out = os.environ.get("COMPAT_START_OUT")
        if out is not None:
            sys.stdout.write(out)
        err = os.environ.get("COMPAT_START_ERR")
        if err is not None:
            sys.stderr.write(err)
        rc = env_int("COMPAT_START_EXIT", 0)
        if rc == 0 and os.environ.get("COMPAT_NETD_JSON") and len(args) >= 2:
            d = sandboxes / args[1]
            if d.is_dir():
                (d / "netd.json").write_text(os.environ["COMPAT_NETD_JSON"], encoding="utf-8")
        sys.exit(rc)
    # ports / egress / policy pass-through: configurable echo and exit
    sys.exit(emit_env("COMPAT_NETWORK"))

if helper == "biodome-images":
    if args and args[0] == "prepare" and len(args) >= 3:
        rc = env_int("COMPAT_IMAGES_EXIT", 0)
        if rc == 0 and os.environ.get("COMPAT_IMAGES_CREATE") == "1":
            target = Path(args[2])
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o700)
            snap = target / "snapshot"
            snap.mkdir(exist_ok=True)
            os.chmod(snap, 0o700)
            rootfs = target / "rootfs.ext4"
            vmstate = snap / "snapshot.vmstate"
            mem = snap / "snapshot.mem"
            rootfs.write_bytes(b"rootfs image\n")
            vmstate.write_bytes(b"vmstate\n")
            mem.write_bytes(b"memory\n")
            digest = args[1] if args[1].startswith("sha256:") else "sha256:" + "a" * 64
            fields = {
                "format_version": 1,
                "snapshot_format": "firecracker-full-v1",
                "digest": digest,
                "image_ref": args[1],
                "mem_mib": int(args[args.index("--mem") + 1]) if "--mem" in args else 2048,
                "vcpus": int(args[args.index("--vcpu") + 1]) if "--vcpu" in args else 2,
                "agent_sha256": "1" * 64,
                "init_sha256": "2" * 64,
                "loader_sha256": "3" * 64,
                "libc_sha256": "4" * 64,
                "kernel_sha256": "5" * 64,
                "firecracker_sha256": "6" * 64,
                "rootfs_bytes": len(b"rootfs image\n"),
                "snapshot_vmstate_bytes": len(b"vmstate\n"),
                "snapshot_mem_bytes": len(b"memory\n"),
            }
            canon = (
                "biodome-images-identity-v1\n"
                f"format_version={fields['format_version']}\n"
                f"snapshot_format={fields['snapshot_format']}\n"
                f"digest={fields['digest']}\n"
                f"mem_mib={fields['mem_mib']}\n"
                f"vcpus={fields['vcpus']}\n"
                f"agent_sha256={fields['agent_sha256']}\n"
                f"init_sha256={fields['init_sha256']}\n"
                f"loader_sha256={fields['loader_sha256']}\n"
                f"libc_sha256={fields['libc_sha256']}\n"
                f"kernel_sha256={fields['kernel_sha256']}\n"
                f"firecracker_sha256={fields['firecracker_sha256']}\n"
            ).encode("utf-8")
            fields["identity_sha256"] = hashlib.sha256(canon).hexdigest()
            (target / "identity.json").write_text(json.dumps(fields), encoding="utf-8")
        sys.exit(emit_env("COMPAT_IMAGES"))
    sys.exit(emit_env("COMPAT_IMAGES"))

if helper == "biodome-host":
    cmd = args[0] if args else ""
    if env_int("COMPAT_HOST_EXIT", 0) != 0:
        sys.exit(emit_env("COMPAT_HOST"))
    if cmd in ("fork", "create"):
        name = args[1] if len(args) > 1 else ""
        rc = env_int("COMPAT_HOST_EXIT", 0)
        if rc != 0:
            sys.exit(emit_env("COMPAT_HOST"))
        d = sandboxes / name
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(sandboxes, 0o700)
        os.chmod(d, 0o700)
        snap = ""
        if cmd == "fork" and "--snapshot" in args:
            snap = args[args.index("--snapshot") + 1]
        mem = 256
        vcpu = 2
        if cmd == "create":
            if "--mem" in args:
                mem = int(args[args.index("--mem") + 1])
            if "--vcpu" in args:
                vcpu = int(args[args.index("--vcpu") + 1])
        meta = {
            "name": name,
            "pid": 4242,
            "vsock": str(d / "vsock.sock"),
            "api": str(d / "api.sock"),
            "mem_mib": mem,
            "vcpus": vcpu,
            "image": "",
            "rootfs": "" if cmd == "fork" else "/assets/rootfs.ext4",
            "snapshot": snap,
            "ready_ms": 77,
            "created_at": "2026-12-23T00:00:00Z",
            "ingress": [],
        }
        (d / "vm.json").write_text(json.dumps(meta), encoding="utf-8")
        sys.stdout.write(json.dumps({"name": name, "ready_ms": 77, "pid": 4242}) + "\n")
        sys.exit(0)
    if cmd == "rm":
        name = args[1] if len(args) > 1 else ""
        rc = env_int("COMPAT_HOST_RM_EXIT", 0)
        if rc != 0:
            sys.exit(emit_env("COMPAT_HOST"))
        if name:
            shutil.rmtree(sandboxes / name, ignore_errors=True)
        sys.exit(0)
    if cmd == "ls":
        rows = []
        if sandboxes.is_dir():
            for child in sorted(sandboxes.iterdir()):
                meta_path = child / "vm.json"
                if not meta_path.is_file():
                    continue
                try:
                    m = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                rows.append({
                    "name": m.get("name", child.name),
                    "status": "running",
                    "pid": m.get("pid", 0),
                    "mem_mib": m.get("mem_mib", 0),
                    "vcpus": m.get("vcpus", 0),
                    "ready_ms": m.get("ready_ms", 0),
                    "image": m.get("image", ""),
                    "created_at": m.get("created_at", ""),
                    "ingress": [],
                })
        if "--json" in args:
            sys.stdout.write(json.dumps(rows) + "\n")
        sys.exit(0)
    if cmd == "snapshot":
        name = args[1] if len(args) > 1 else ""
        out = args[args.index("--out") + 1] if "--out" in args else ""
        sys.stdout.write(json.dumps({"name": name, "snapshot": out, "snapshot_ms": 12}) + "\n")
        sys.exit(0)
    sys.exit(emit_env("COMPAT_HOST"))

sys.exit(emit_env("COMPAT_OTHER"))
'''


def temp_parent():
    for candidate in ("/tmp/opencode", os.environ.get("TMPDIR"), tempfile.gettempdir()):
        if candidate and Path(candidate).is_dir() and os.access(candidate, os.W_OK):
            return candidate
    raise AssertionError("no writable temp directory")


def write_executable(path, source):
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


class CompatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BINARY.is_file():
            raise AssertionError(f"missing microvm binary: {BINARY}")
        if not os.access(BINARY, os.X_OK):
            raise AssertionError(f"microvm binary is not executable: {BINARY}")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bd-microvm-compat-", dir=temp_parent()))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.runtime = self.tmp / "blood"
        self.bin = self.runtime / "bin"
        self.bin.mkdir(parents=True)
        self.microvm = self.bin / "microvm"
        shutil.copy2(BINARY, self.microvm)
        self.microvm.chmod(0o755)
        for name in ("biodome-host", "biodome-client", "biodome-images", "biodome-network"):
            write_executable(self.bin / name, MOCK_HELPER)
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        os.chmod(self.home, 0o700)
        self.log = self.tmp / "calls.jsonl"
        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith("COMPAT_") or key.startswith("MICROVM_"):
                self.env.pop(key)
        self.env["MICROVM_HOME"] = str(self.home)
        self.env["COMPAT_LOG"] = str(self.log)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def clear_calls(self):
        self.log.unlink(missing_ok=True)

    def run_cli(self, *args, env=None, cwd=None, input=None):
        values = self.env.copy()
        if env:
            values.update({k: str(v) for k, v in env.items()})
        return subprocess.run(
            [str(self.microvm), *map(str, args)],
            cwd=str(cwd or self.tmp),
            env=values,
            input=input,
            capture_output=True,
            timeout=20,
        )

    def managed_identity(self, digest, ref, mem, vcpu, rootfs_bytes, vmstate_bytes, mem_bytes):
        fields = {
            "format_version": 1,
            "snapshot_format": "firecracker-full-v1",
            "digest": digest,
            "image_ref": ref,
            "mem_mib": mem,
            "vcpus": vcpu,
            "agent_sha256": "1" * 64,
            "init_sha256": "2" * 64,
            "loader_sha256": "3" * 64,
            "libc_sha256": "4" * 64,
            "kernel_sha256": "5" * 64,
            "firecracker_sha256": "6" * 64,
            "rootfs_bytes": rootfs_bytes,
            "snapshot_vmstate_bytes": vmstate_bytes,
            "snapshot_mem_bytes": mem_bytes,
        }
        canon = (
            "biodome-images-identity-v1\n"
            f"format_version={fields['format_version']}\n"
            f"snapshot_format={fields['snapshot_format']}\n"
            f"digest={fields['digest']}\n"
            f"mem_mib={fields['mem_mib']}\n"
            f"vcpus={fields['vcpus']}\n"
            f"agent_sha256={fields['agent_sha256']}\n"
            f"init_sha256={fields['init_sha256']}\n"
            f"loader_sha256={fields['loader_sha256']}\n"
            f"libc_sha256={fields['libc_sha256']}\n"
            f"kernel_sha256={fields['kernel_sha256']}\n"
            f"firecracker_sha256={fields['firecracker_sha256']}\n"
        ).encode("utf-8")
        fields["identity_sha256"] = hashlib.sha256(canon).hexdigest()
        return fields

    def make_image(self, name, mem=256, vcpu=2, digest=None, ref="sha256:" + "a" * 64, assets=False):
        d = self.home / "images" / name
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        rootfs = b"rootfs-" + name.encode("utf-8") + b"\n"
        vmstate = b"vmstate-" + name.encode("utf-8") + b"\n"
        memory = b"memory-" + name.encode("utf-8") + b"\n"
        (d / "rootfs.ext4").write_bytes(rootfs)
        snap = d / "snapshot"
        snap.mkdir(exist_ok=True)
        os.chmod(snap, 0o700)
        (snap / "snapshot.vmstate").write_bytes(vmstate)
        (snap / "snapshot.mem").write_bytes(memory)
        if assets:
            ad = d / "assets"
            ad.mkdir(exist_ok=True)
            os.chmod(ad, 0o700)
            os.link(d / "rootfs.ext4", ad / "rootfs-base.ext4")
            (ad / "vmlinux-6.1.102").write_bytes(b"kernel\n")
        fields = self.managed_identity(
            digest or "sha256:" + "b" * 64, ref, mem, vcpu, len(rootfs), len(vmstate), len(memory)
        )
        (d / "identity.json").write_text(json.dumps(fields), encoding="utf-8")
        return d

    def test_version_help_and_missing_command(self):
        r = self.run_cli("version")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.decode(), "microvm 0.1.0\n")
        r = self.run_cli("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn(b"microvm create", r.stdout)
        r = self.run_cli()
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"usage:", r.stderr)
        r = self.run_cli("no-such-command")
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"unknown command", r.stderr)

    def test_agent_hash_stable_and_tracks_all_runtime_assets(self):
        assets = self.runtime / "guest" / "bin"
        assets.mkdir(parents=True)
        guest = self.runtime / "guest"
        (guest / "sbx-init.sh").write_text("#!/bin/sh\ninit-v1\n")
        (assets / "guest-agent").write_text("agent-v1\n")
        (assets / "vmlinux-6.1.102").write_bytes(b"kernel-v1\n")
        (assets / "rootfs-base.ext4").write_bytes(b"rootfs-v1\n")
        fc = self.tmp / "firecracker"
        fc.write_bytes(b"firecracker-v1\n")
        fc.chmod(0o755)
        env = {"MICROVM_FIRECRACKER": str(fc)}

        def digest():
            r = self.run_cli("agent-hash", env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = r.stdout.decode().strip()
            self.assertRegex(out, r"^[0-9a-f]{64}$")
            return out

        base = digest()
        self.assertEqual(base, digest())
        changes = [
            (assets / "guest-agent", b"agent-v2\n"),
            (guest / "sbx-init.sh", b"init-v2\n"),
            (assets / "vmlinux-6.1.102", b"kernel-v2\n"),
            (fc, b"firecracker-v2\n"),
            (assets / "rootfs-base.ext4", b"rootfs-v2\n"),
        ]
        for path, replacement in changes:
            with self.subTest(path=path.name):
                old = path.read_bytes()
                path.write_bytes(replacement)
                self.assertNotEqual(digest(), base)
                path.write_bytes(old)

        # MICROVM_ASSETS override changes the hashed asset set.
        alt = self.tmp / "alt-assets"
        alt.mkdir()
        shutil.copy2(assets / "vmlinux-6.1.102", alt / "vmlinux-6.1.102")
        (alt / "guest-agent").write_bytes(b"agent-v1\n")
        (alt / "rootfs-base.ext4").write_bytes(b"rootfs-v1\n")
        (alt / "sbx-init.sh").write_bytes(b"#!/bin/sh\ninit-v1\n")
        env_alt = {"MICROVM_FIRECRACKER": str(fc), "MICROVM_ASSETS": str(alt)}
        r = self.run_cli("agent-hash", env=env_alt)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Same bytes through an override at a different path hash identically.
        self.assertEqual(r.stdout.decode().strip(), base)

    def test_direct_helper_routes_preserve_args_streams_stdin_and_exit(self):
        weird = ["name", "--", "echo", "-n", "two  spaces", "", "line\nbreak", "--target=value", "$(touch /no)"]
        for cmd, helper in [
            ("exec", "biodome-client"),
            ("probe", "biodome-client"),
            ("push", "biodome-client"),
            ("pull", "biodome-client"),
            ("snapshot", "biodome-host"),
            ("fork", "biodome-host"),
            ("ls", "biodome-host"),
            ("rm", "biodome-host"),
            ("ports", "biodome-network"),
            ("egress", "biodome-network"),
        ]:
            with self.subTest(command=cmd):
                self.clear_calls()
                prefix = {
                    "biodome-client": "COMPAT_CLIENT",
                    "biodome-host": "COMPAT_HOST",
                    "biodome-network": "COMPAT_NETWORK",
                }[helper]
                # snapshot has special mock behavior; use flags that still log
                args = weird
                env = {prefix + "_EXIT": "42", prefix + "_OUT": "helper stdout\n", prefix + "_ERR": "helper stderr\n"}
                r = self.run_cli(cmd, *args, env=env, input=b"stdin payload\n")
                self.assertEqual(r.returncode, 42, (cmd, r.stdout, r.stderr))
                self.assertEqual(r.stdout, b"helper stdout\n")
                self.assertEqual(r.stderr, b"helper stderr\n")
                entries = self.calls()
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["helper"], helper)
                self.assertEqual(entries[0]["argv"], [cmd, *args])

        # stdin is inherited for client commands.
        self.clear_calls()
        r = self.run_cli("exec", "box", "--", "cat", env={"COMPAT_ECHO_STDIN": "1"}, input=b"stdin data\n")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, b"stdin data\n")

    def test_missing_sibling_never_falls_back_to_cwd_or_path(self):
        (self.bin / "biodome-host").unlink()
        marker = self.tmp / "decoy-called"
        decoy = self.tmp / "biodome-host"
        write_executable(decoy, f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('x')\n")
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        write_executable(cwd / "biodome-host", decoy.read_text())
        path_dir = self.tmp / "path"
        path_dir.mkdir()
        write_executable(path_dir / "biodome-host", decoy.read_text())
        env = {"PATH": str(path_dir)}
        r = self.run_cli("ls", "--json", cwd=cwd, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"biodome-host", r.stderr)
        self.assertFalse(marker.exists())

    def test_image_import_invokes_images_prepare_and_preserves_result(self):
        ref = "sha256:" + "a" * 64
        r = self.run_cli(
            "image", "import", "--docker", ref, "--name", "img1", "--mem", "512", "--vcpu", "4",
            env={"COMPAT_IMAGES_CREATE": "1"},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        entries = self.calls()
        self.assertEqual([e["helper"] for e in entries], ["biodome-images"])
        target = str(self.home / "images" / "img1")
        self.assertEqual(entries[0]["argv"], ["prepare", ref, target, "--mem", "512", "--vcpu", "4"])
        self.assertTrue((self.home / "images").is_dir())
        self.assertEqual(stat.S_IMODE((self.home / "images").stat().st_mode) & 0o077, 0)

        # Repeating the same immutable digest reuses the same template path.
        self.clear_calls()
        r2 = self.run_cli(
            "image", "import", "--docker", ref, "--name", "img1", "--mem", "512", "--vcpu", "4",
            env={"COMPAT_IMAGES_CREATE": "1", "COMPAT_IMAGES_OUT": "reusing template\n"},
        )
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout, b"reusing template\n")
        self.assertEqual(self.calls()[0]["argv"], entries[0]["argv"])

        # Defaults and default name sanitization.
        self.clear_calls()
        r3 = self.run_cli("image", "import", "--docker", "registry.example:5000/a/b@sha256:" + "c" * 64)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        args = self.calls()[0]["argv"]
        self.assertEqual(args[0], "prepare")
        self.assertTrue(args[2].startswith(str(self.home / "images") + "/"))
        self.assertEqual(args[3:], ["--mem", "2048", "--vcpu", "2"])

        # Failure stream and exit code preservation.
        r4 = self.run_cli(
            "image", "import", "--docker", ref, "--name", "bad",
            env={"COMPAT_IMAGES_EXIT": "23", "COMPAT_IMAGES_OUT": "out\n", "COMPAT_IMAGES_ERR": "err\n"},
        )
        self.assertEqual(r4.returncode, 23)
        self.assertEqual(r4.stdout, b"out\n")
        self.assertEqual(r4.stderr, b"err\n")

        # Validation failures never invoke the helper.
        self.clear_calls()
        for bad in (
            ("image", "import", "--name", "x"),
            ("image", "import", "--docker", ref, "--name", "../escape"),
            ("image", "import", "--docker", ref, "--name", "x", "--mem", "0"),
        ):
            r = self.run_cli(*bad)
            self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_image_ls_and_rm(self):
        self.make_image("beta", mem=256, vcpu=2, ref="beta-ref")
        self.make_image("alpha", mem=1024, vcpu=4, ref="alpha-ref")
        (self.home / "images" / ".hidden").mkdir()
        r = self.run_cli("image", "ls")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.decode().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("alpha"))
        self.assertIn("1024 MiB  alpha-ref", lines[0])
        self.assertTrue(lines[1].startswith("beta"))
        self.assertIn("  256 MiB  beta-ref", lines[1])

        # Symlink removal is refused, real directories are removed, missing is idempotent.
        link = self.home / "images" / "linked"
        link.symlink_to(self.home / "images" / "alpha", target_is_directory=True)
        r = self.run_cli("image", "rm", "linked")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(link.is_symlink())
        r = self.run_cli("image", "rm", "beta")
        self.assertEqual(r.returncode, 0)
        self.assertFalse((self.home / "images" / "beta").exists())
        r = self.run_cli("image", "rm", "missing")
        self.assertEqual(r.returncode, 0)

    def test_image_rm_requires_valid_managed_identity_and_refuses_unsafe_paths(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)

        # Missing identity.json.
        noid = images / "noid"
        (noid / "snapshot").mkdir(parents=True)
        (noid / "rootfs.ext4").write_bytes(b"rootfs\n")
        (noid / "snapshot" / "snapshot.vmstate").write_bytes(b"vmstate\n")
        (noid / "snapshot" / "snapshot.mem").write_bytes(b"mem\n")

        # Bad checksum.
        badsum = self.make_image("badsum")
        doc = json.loads((badsum / "identity.json").read_text())
        doc["identity_sha256"] = "0" * 64
        (badsum / "identity.json").write_text(json.dumps(doc), encoding="utf-8")

        # Unknown extra entry.
        extra = self.make_image("extra")
        (extra / "stray").write_text("x", encoding="utf-8")

        # Wrong artifact size.
        wrong = self.make_image("wrongsize")
        with (wrong / "snapshot" / "snapshot.mem").open("ab") as handle:
            handle.write(b"extra")

        # Symlinked rootfs artifact.
        symroot = self.make_image("symroot")
        outside = self.tmp / "outside-rootfs"
        outside.write_bytes((symroot / "rootfs.ext4").read_bytes())
        (symroot / "rootfs.ext4").unlink()
        (symroot / "rootfs.ext4").symlink_to(outside)

        # Symlinked snapshot directory.
        symsnap = self.make_image("symsnap")
        snap_out = self.tmp / "outside-snap"
        shutil.move(str(symsnap / "snapshot"), str(snap_out))
        (symsnap / "snapshot").symlink_to(snap_out, target_is_directory=True)

        # Symlinked identity file.
        symid = self.make_image("symid")
        id_out = self.tmp / "outside-identity.json"
        shutil.move(str(symid / "identity.json"), str(id_out))
        (symid / "identity.json").symlink_to(id_out)

        for name in ("noid", "badsum", "extra", "wrongsize", "symroot", "symsnap", "symid"):
            with self.subTest(image=name):
                r = self.run_cli("image", "rm", name)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertTrue((images / name).exists(), f"{name} was removed")

        # A recognized managed image (with optional assets) is removed.
        good = self.make_image("good", assets=True)
        r = self.run_cli("image", "rm", "good")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(good.exists())

    def spawn_lock_holder(self, path, kind, mode):
        script = r"""
import fcntl, os, sys, time
path, kind, mode = sys.argv[1] if False else sys.argv[1], sys.argv[2], sys.argv[3]
if kind == "dir":
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
else:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
flag = fcntl.LOCK_SH if mode == "SH" else fcntl.LOCK_EX
fcntl.flock(fd, flag)
print("ready", flush=True)
time.sleep(60)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script.replace('sys.argv[1] if False else sys.argv[1]', 'sys.argv[1]'), str(path), kind, mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        line = proc.stdout.readline().strip() if proc.stdout else ""
        if line != "ready":
            proc.kill()
            raise AssertionError(f"lock holder failed to start: {line!r} {proc.stderr.read() if proc.stderr else ''}")
        return proc

    def stop_lock_holder(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def test_image_rm_coordinates_directory_and_prepare_locks(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        image = self.make_image("locked")

        # Shared directory flock (host fork) makes removal fail closed.
        holder = self.spawn_lock_holder(image, "dir", "SH")
        try:
            r = self.run_cli("image", "rm", "locked")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"busy", r.stderr)
            self.assertTrue(image.exists())
        finally:
            self.stop_lock_holder(holder)

        # Exclusive prepare lock (biodome-images prepare) makes removal fail closed.
        lock_path = images / (
            ".biodome-images-lock-"
            + hashlib.sha256(str(image).encode("utf-8")).hexdigest()[:16]
        )
        holder = self.spawn_lock_holder(lock_path, "file", "EX")
        try:
            r = self.run_cli("image", "rm", "locked")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"busy", r.stderr)
            self.assertTrue(image.exists())
        finally:
            self.stop_lock_holder(holder)

        # A symlinked prepare lock path is refused without touching the image.
        lock_path.unlink(missing_ok=True)
        decoy = self.tmp / "decoy-lock"
        decoy.write_text("x", encoding="utf-8")
        lock_path.symlink_to(decoy)
        try:
            r = self.run_cli("image", "rm", "locked")
            self.assertNotEqual(r.returncode, 0)
            self.assertTrue(image.exists())
        finally:
            lock_path.unlink(missing_ok=True)

        # With no active locks/references the valid image is removed.
        r = self.run_cli("image", "rm", "locked")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(image.exists())

    def test_image_rm_refuses_active_live_prepared_and_open_file_references(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        image = self.make_image("active")

        # Live/stopped sandbox metadata referencing the image snapshot.
        sandbox = self.home / "sandboxes" / "live1"
        sandbox.mkdir(parents=True, mode=0o700)
        (sandbox / "vm.json").write_text(json.dumps({
            "name": "live1",
            "snapshot": str(image / "snapshot"),
            "rootfs": "",
            "image": "active",
        }), encoding="utf-8")
        r = self.run_cli("image", "rm", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"sandbox", r.stderr)
        self.assertTrue(image.exists())
        shutil.rmtree(sandbox)

        # Malformed sandbox metadata makes safety uncertain and is refused.
        broken = self.home / "sandboxes" / "broken"
        broken.mkdir(parents=True, mode=0o700)
        (broken / "vm.json").write_text("{", encoding="utf-8")
        r = self.run_cli("image", "rm", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(image.exists())
        shutil.rmtree(broken)

        # Prepared snapshot whose vmstate mentions image backing paths.
        prepared = self.home / "prepared" / "abc"
        prepared.mkdir(parents=True, mode=0o700)
        (prepared / "snapshot.vmstate").write_bytes(
            b"prefix " + str(image / "rootfs.ext4").encode("utf-8") + b" suffix"
        )
        r = self.run_cli("image", "rm", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"prepared", r.stderr)
        self.assertTrue(image.exists())
        shutil.rmtree(prepared)

        # Prepared snapshot holding an external hardlink to a backing file.
        prepared = self.home / "prepared" / "def"
        prepared.mkdir(parents=True, mode=0o700)
        os.link(image / "snapshot" / "snapshot.mem", prepared / "held.mem")
        r = self.run_cli("image", "rm", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"active backing file", r.stderr)
        self.assertTrue(image.exists())
        shutil.rmtree(prepared)

        # A live process holding an open descriptor to a backing file.
        open_script = r"""
import sys, time
handle = open(sys.argv[1], "rb")
print("ready", flush=True)
time.sleep(60)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", open_script, str(image / "rootfs.ext4")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip() if proc.stdout else ""
            self.assertEqual(line, "ready")
            r = self.run_cli("image", "rm", "active")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"process", r.stderr)
            self.assertTrue(image.exists())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        # Once all references are gone, removal succeeds.
        r = self.run_cli("image", "rm", "active")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(image.exists())

    def image_snapshot(self, root):
        entries = {}
        for path in sorted(root.rglob("*")):
            rel = str(path.relative_to(root))
            st = path.lstat()
            if stat.S_ISREG(st.st_mode):
                entries[rel] = ("file", st.st_ino, path.read_bytes())
            elif stat.S_ISDIR(st.st_mode):
                entries[rel] = ("dir", st.st_ino)
            elif stat.S_ISLNK(st.st_mode):
                entries[rel] = ("link", st.st_ino, os.readlink(path))
            else:
                entries[rel] = ("other", st.st_mode)
        return entries

    def prepare_lock_path(self, image):
        images = image.parent
        return images / (
            ".biodome-images-lock-"
            + hashlib.sha256(str(image).encode("utf-8")).hexdigest()[:16]
        )

    def test_image_check_unused_requires_existing_safe_image(self):
        r = self.run_cli("image", "check-unused", "missing")
        self.assertNotEqual(r.returncode, 0)

        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        r = self.run_cli("image", "check-unused", "missing")
        self.assertNotEqual(r.returncode, 0)

        for args in (
            ("image", "check-unused"),
            ("image", "check-unused", "a", "b"),
            ("image", "check-unused", "-x"),
            ("image", "check-unused", "../escape"),
            ("image", "check-unused", ".hidden"),
        ):
            with self.subTest(args=args):
                r = self.run_cli(*args)
                self.assertNotEqual(r.returncode, 0)
        self.assertEqual(list(images.iterdir()), [])

        # Incomplete/unrecognized image trees are not unused-eligible.
        bad = images / "bad"
        bad.mkdir(mode=0o700)
        r = self.run_cli("image", "check-unused", "bad")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(bad.is_dir())

        # Symlinked image paths are refused without being followed.
        image = self.make_image("good")
        link = images / "linked"
        link.symlink_to(image, target_is_directory=True)
        r = self.run_cli("image", "check-unused", "linked")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(link.is_symlink())
        self.assertTrue(image.is_dir())

    def test_image_check_unused_is_non_mutating_and_uses_managed_validation(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        good = self.make_image("unused", assets=True)
        before = self.image_snapshot(good)
        before_entries = sorted(p.name for p in images.iterdir())
        lock_path = self.prepare_lock_path(good)

        r = self.run_cli("image", "check-unused", "unused")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, b"")
        self.assertEqual(r.stderr, b"")
        self.assertEqual(self.image_snapshot(good), before)
        self.assertEqual(sorted(p.name for p in images.iterdir()), before_entries)
        self.assertFalse(lock_path.exists(), "probe created a prepare lock file")
        # Repeated probes remain non-mutating.
        r = self.run_cli("image", "check-unused", "unused")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.image_snapshot(good), before)
        self.assertFalse(lock_path.exists())

        # Same manifest/internal-path failures as image rm.
        noid = images / "noid"
        (noid / "snapshot").mkdir(parents=True)
        (noid / "rootfs.ext4").write_bytes(b"rootfs\n")
        (noid / "snapshot" / "snapshot.vmstate").write_bytes(b"vmstate\n")
        (noid / "snapshot" / "snapshot.mem").write_bytes(b"mem\n")

        badsum = self.make_image("badsum")
        doc = json.loads((badsum / "identity.json").read_text())
        doc["identity_sha256"] = "0" * 64
        (badsum / "identity.json").write_text(json.dumps(doc), encoding="utf-8")

        extra = self.make_image("extra")
        (extra / "stray").write_text("x", encoding="utf-8")

        wrong = self.make_image("wrongsize")
        with (wrong / "snapshot" / "snapshot.mem").open("ab") as handle:
            handle.write(b"extra")

        symroot = self.make_image("symroot")
        outside = self.tmp / "outside-rootfs"
        outside.write_bytes((symroot / "rootfs.ext4").read_bytes())
        (symroot / "rootfs.ext4").unlink()
        (symroot / "rootfs.ext4").symlink_to(outside)

        symsnap = self.make_image("symsnap")
        snap_out = self.tmp / "outside-snap"
        shutil.move(str(symsnap / "snapshot"), str(snap_out))
        (symsnap / "snapshot").symlink_to(snap_out, target_is_directory=True)

        symid = self.make_image("symid")
        id_out = self.tmp / "outside-identity.json"
        shutil.move(str(symid / "identity.json"), str(id_out))
        (symid / "identity.json").symlink_to(id_out)

        for name in ("noid", "badsum", "extra", "wrongsize", "symroot", "symsnap", "symid"):
            with self.subTest(image=name):
                before_bad = self.image_snapshot(images / name)
                r = self.run_cli("image", "check-unused", name)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertEqual(self.image_snapshot(images / name), before_bad)
                self.assertFalse(self.prepare_lock_path(images / name).exists())
        self.assertEqual(self.image_snapshot(good), before)
        self.assertFalse(lock_path.exists())

    def test_image_check_unused_refuses_active_references_without_mutating(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        image = self.make_image("active")
        before = self.image_snapshot(image)
        lock_path = self.prepare_lock_path(image)

        sandbox = self.home / "sandboxes" / "live1"
        sandbox.mkdir(parents=True, mode=0o700)
        (sandbox / "vm.json").write_text(json.dumps({
            "name": "live1",
            "snapshot": str(image / "snapshot"),
            "rootfs": "",
            "image": "active",
        }), encoding="utf-8")
        r = self.run_cli("image", "check-unused", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"sandbox", r.stderr)
        self.assertEqual(self.image_snapshot(image), before)
        shutil.rmtree(sandbox)

        broken = self.home / "sandboxes" / "broken"
        broken.mkdir(parents=True, mode=0o700)
        (broken / "vm.json").write_text("{", encoding="utf-8")
        r = self.run_cli("image", "check-unused", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.image_snapshot(image), before)
        shutil.rmtree(broken)

        prepared = self.home / "prepared" / "abc"
        prepared.mkdir(parents=True, mode=0o700)
        (prepared / "snapshot.vmstate").write_bytes(
            b"prefix " + str(image / "rootfs.ext4").encode("utf-8") + b" suffix"
        )
        r = self.run_cli("image", "check-unused", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"prepared", r.stderr)
        self.assertEqual(self.image_snapshot(image), before)
        shutil.rmtree(prepared)

        prepared = self.home / "prepared" / "def"
        prepared.mkdir(parents=True, mode=0o700)
        os.link(image / "snapshot" / "snapshot.mem", prepared / "held.mem")
        r = self.run_cli("image", "check-unused", "active")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"active backing file", r.stderr)
        self.assertEqual(self.image_snapshot(image), before)
        shutil.rmtree(prepared)

        open_script = r"""
import sys, time
handle = open(sys.argv[1], "rb")
print("ready", flush=True)
time.sleep(60)
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", open_script, str(image / "rootfs.ext4")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip() if proc.stdout else ""
            self.assertEqual(line, "ready")
            r = self.run_cli("image", "check-unused", "active")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"process", r.stderr)
            self.assertEqual(self.image_snapshot(image), before)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        r = self.run_cli("image", "check-unused", "active")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.image_snapshot(image), before)
        self.assertFalse(lock_path.exists())
        r = self.run_cli("image", "rm", "active")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(image.exists())

    def test_image_check_unused_coordinates_locks_without_creating_prepare_lock(self):
        images = self.home / "images"
        images.mkdir(mode=0o700, exist_ok=True)
        os.chmod(images, 0o700)
        image = self.make_image("locked")
        before = self.image_snapshot(image)
        lock_path = self.prepare_lock_path(image)

        # Shared directory flock (host fork) makes the probe fail closed.
        holder = self.spawn_lock_holder(image, "dir", "SH")
        try:
            r = self.run_cli("image", "check-unused", "locked")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"busy", r.stderr)
            self.assertEqual(self.image_snapshot(image), before)
            self.assertFalse(lock_path.exists())
        finally:
            self.stop_lock_holder(holder)

        # Without any prepare lock the probe succeeds and never creates one.
        r = self.run_cli("image", "check-unused", "locked")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.image_snapshot(image), before)
        self.assertFalse(lock_path.exists())

        # An existing idle prepare lock is accepted and left untouched.
        lock_path.write_text("owned-lock\n", encoding="utf-8")
        os.chmod(lock_path, 0o600)
        lock_inode = lock_path.stat().st_ino
        r = self.run_cli("image", "check-unused", "locked")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(lock_path.read_text(encoding="utf-8"), "owned-lock\n")
        self.assertEqual(lock_path.stat().st_ino, lock_inode)
        self.assertEqual(self.image_snapshot(image), before)

        # Exclusive prepare lock (biodome-images prepare) fails closed.
        holder = self.spawn_lock_holder(lock_path, "file", "EX")
        try:
            r = self.run_cli("image", "check-unused", "locked")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(b"busy", r.stderr)
            self.assertEqual(self.image_snapshot(image), before)
            self.assertTrue(lock_path.exists())
        finally:
            self.stop_lock_holder(holder)

        # Release leaves the lock file usable for later probes and rm.
        r = self.run_cli("image", "check-unused", "locked")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("image", "rm", "locked")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(image.exists())
        r = self.run_cli("image", "check-unused", "locked")
        self.assertNotEqual(r.returncode, 0)

        # A symlinked prepare lock path is refused without touching the image.
        image2 = self.make_image("symlock")
        before2 = self.image_snapshot(image2)
        lock2 = self.prepare_lock_path(image2)
        decoy = self.tmp / "decoy-lock"
        decoy.write_text("x", encoding="utf-8")
        lock2.symlink_to(decoy)
        r = self.run_cli("image", "check-unused", "symlock")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.image_snapshot(image2), before2)
        self.assertTrue(lock2.is_symlink())
        self.assertEqual(decoy.read_text(encoding="utf-8"), "x")
        lock2.unlink()
        r = self.run_cli("image", "rm", "symlock")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(image2.exists())

    def test_create_image_empty_policy_forks_patches_meta_and_lists(self):
        self.make_image("imgA", mem=256, vcpu=3)
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"egress": [], "ingress": []}), encoding="utf-8")
        r = self.run_cli("create", "box1", "--image", "imgA", "--network", str(policy))
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out, {"name": "box1", "ready_ms": 77, "pid": 4242, "image": "imgA", "ingress": []})
        entries = self.calls()
        self.assertEqual([(e["helper"], e["argv"]) for e in entries], [
            ("biodome-network", ["validate", str(policy)]),
            ("biodome-host", ["fork", "box1", "--snapshot", str(self.home / "images" / "imgA" / "snapshot")]),
        ])
        meta = json.loads((self.home / "sandboxes" / "box1" / "vm.json").read_text())
        self.assertEqual(meta["image"], "imgA")
        self.assertEqual(meta["mem_mib"], 256)
        self.assertEqual(meta["vcpus"], 3)
        self.assertEqual(meta["network"], {"egress": [], "ingress": []})

        # ls --json routes host and sees patched fields.
        self.clear_calls()
        r = self.run_cli("ls", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertEqual(rows[0]["name"], "box1")
        self.assertEqual(rows[0]["image"], "imgA")
        self.assertEqual(rows[0]["mem_mib"], 256)
        self.assertEqual(rows[0]["vcpus"], 3)
        for key in ("name", "status", "pid", "mem_mib", "vcpus", "ready_ms", "image", "created_at", "ingress"):
            self.assertIn(key, rows[0])
        self.assertEqual(self.calls()[0]["argv"], ["ls", "--json"])

        # policy prints the stored policy object.
        r = self.run_cli("policy", "box1")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), {"egress": [], "ingress": []})

    def test_create_image_nonempty_policy_validates_before_fork_and_starts_after(self):
        self.make_image("imgN", mem=512, vcpu=2)
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({
            "egress": ["example.com:443"],
            "ingress": [{"port": 3000, "hostPort": 0, "bind": "127.0.0.1"}],
        }), encoding="utf-8")
        ingress = [{"guest_port": 3000, "host_port": 40000, "bind": "127.0.0.1"}]
        r = self.run_cli(
            "create", "boxN", "--image", "imgN", "--network", str(policy),
            env={"COMPAT_START_OUT": json.dumps(ingress)},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["ingress"], ingress)
        self.assertEqual(out["image"], "imgN")
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["validate", str(policy)]),
            ("biodome-host", ["fork", "boxN", "--snapshot", str(self.home / "images" / "imgN" / "snapshot")]),
            ("biodome-network", ["start", "boxN", str(policy)]),
        ])
        meta = json.loads((self.home / "sandboxes" / "boxN" / "vm.json").read_text())
        self.assertEqual(meta["network"], {"egress": ["example.com:443"], "ingress": [{"port": 3000, "hostPort": 0, "bind": "127.0.0.1"}]})

    def test_create_failure_paths_and_rollback(self):
        self.make_image("imgF")
        # Invalid policy JSON is rejected before any fork (never bypassing validate).
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{", encoding="utf-8")
        r = self.run_cli("create", "boxX", "--image", "imgF", "--network", str(bad_json))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["validate", str(bad_json)]),
        ])

        # Policy validate failure aborts before fork.
        self.clear_calls()
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"egress": ["*"], "ingress": []}), encoding="utf-8")
        r = self.run_cli(
            "create", "boxX", "--image", "imgF", "--network", str(policy),
            env={"COMPAT_VALIDATE_EXIT": "31", "COMPAT_VALIDATE_ERR": "bad policy\n"},
        )
        self.assertEqual(r.returncode, 31)
        self.assertEqual(r.stderr, b"bad policy\n")
        self.assertEqual([e["helper"] for e in self.calls()], ["biodome-network"])

        # Invalid names never call helpers.
        self.clear_calls()
        for args in (
            ("create", "../escape", "--image", "imgF"),
            ("create", "boxX", "--image", "../escape"),
            ("create", "boxX", "--image", "missing"),
        ):
            r = self.run_cli(*args)
            self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), [])

        # Host fork failure preserves streams/exit and does not call rm.
        self.clear_calls()
        r = self.run_cli(
            "create", "boxH", "--image", "imgF",
            env={"COMPAT_HOST_EXIT": "19", "COMPAT_HOST_OUT": "host out\n", "COMPAT_HOST_ERR": "host err\n"},
        )
        self.assertEqual(r.returncode, 19)
        self.assertEqual(r.stdout, b"host out\n")
        self.assertEqual(r.stderr, b"host err\n")
        self.assertEqual([e["argv"][0] for e in self.calls()], ["fork"])

        # Network start failure removes the fresh fork and preserves its failure.
        self.clear_calls()
        r = self.run_cli(
            "create", "boxS", "--image", "imgF", "--network", str(policy),
            env={"COMPAT_START_EXIT": "27", "COMPAT_START_OUT": "start out\n", "COMPAT_START_ERR": "start err\n"},
        )
        self.assertEqual(r.returncode, 27)
        self.assertEqual(r.stdout, b"start out\n")
        self.assertEqual(r.stderr, b"start err\n")
        seen = [(e["helper"], e["argv"][0]) for e in self.calls()]
        self.assertEqual(seen, [
            ("biodome-network", "validate"),
            ("biodome-host", "fork"),
            ("biodome-network", "start"),
            ("biodome-host", "rm"),
        ])
        self.assertFalse((self.home / "sandboxes" / "boxS").exists())

    def test_create_ingress_from_netd_json_and_network_ports_egress_routes(self):
        self.make_image("imgD")
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"egress": ["*"], "ingress": [{"port": 8080}]}), encoding="utf-8")
        ingress = [{"guest_port": 8080, "host_port": 45000, "bind": "127.0.0.1"}]
        r = self.run_cli(
            "create", "boxD", "--image", "imgD", "--network", str(policy),
            env={"COMPAT_NETD_JSON": json.dumps({"pid": 99, "ingress": ingress})},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["ingress"], ingress)

        # ports / egress pass through unchanged, including --json ordering.
        self.clear_calls()
        r = self.run_cli("ports", "boxD", "--json", env={"COMPAT_NETWORK_OUT": json.dumps(ingress) + "\n"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), ingress)
        r = self.run_cli("egress", "boxD", env={"COMPAT_NETWORK_OUT": "egress log\n"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, b"egress log\n")
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["ports", "boxD", "--json"]),
            ("biodome-network", ["egress", "boxD"]),
        ])

    def test_create_ingress_falls_back_to_network_ports_query(self):
        self.make_image("imgQ")
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps({"egress": [], "ingress": [{"port": 3000}]}), encoding="utf-8")
        ingress = [{"guest_port": 3000, "host_port": 41000, "bind": "127.0.0.1"}]
        r = self.run_cli(
            "create", "boxQ", "--image", "imgQ", "--network", str(policy),
            env={"COMPAT_NETWORK_OUT": json.dumps(ingress) + "\n"},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["ingress"], ingress)
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["validate", str(policy)]),
            ("biodome-host", ["fork", "boxQ", "--snapshot", str(self.home / "images" / "imgQ" / "snapshot")]),
            ("biodome-network", ["start", "boxQ", str(policy)]),
            ("biodome-network", ["ports", "boxQ", "--json"]),
        ])

    def test_create_bare_route_and_policy_default(self):
        r = self.run_cli("create", "bare1", "--mem", "384", "--vcpu", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["name"], "bare1")
        self.assertNotIn("image", out)
        self.assertEqual(self.calls()[0]["argv"], ["create", "bare1", "--mem", "384", "--vcpu", "1"])
        r = self.run_cli("policy", "bare1")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), {})

    def test_empty_policy_still_validates_and_rejects_malformed_policies(self):
        self.make_image("imgV")
        policy = self.tmp / "empty.json"
        policy.write_text(json.dumps({"egress": [], "ingress": []}), encoding="utf-8")
        r = self.run_cli("create", "boxV", "--image", "imgV", "--network", str(policy))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["validate", str(policy)]),
            ("biodome-host", ["fork", "boxV", "--snapshot", str(self.home / "images" / "imgV" / "snapshot")]),
        ])

        # A policy with empty lists but malformed fields still goes through
        # biodome-network validate and must fail before any fork.
        self.clear_calls()
        malformed = self.tmp / "malformed-empty.json"
        malformed.write_text(json.dumps({"egress": [], "ingress": [], "unexpected": True}), encoding="utf-8")
        r = self.run_cli(
            "create", "boxBad", "--image", "imgV", "--network", str(malformed),
            env={"COMPAT_VALIDATE_EXIT": "29", "COMPAT_VALIDATE_ERR": "malformed policy\n"},
        )
        self.assertEqual(r.returncode, 29)
        self.assertEqual(r.stderr, b"malformed policy\n")
        self.assertEqual([(e["helper"], e["argv"]) for e in self.calls()], [
            ("biodome-network", ["validate", str(malformed)]),
        ])
        self.assertFalse((self.home / "sandboxes" / "boxBad").exists())

    def test_missing_network_helper_fails_for_any_policy(self):
        self.make_image("imgM")
        (self.bin / "biodome-network").unlink()
        policy = self.tmp / "empty.json"
        policy.write_text(json.dumps({"egress": [], "ingress": []}), encoding="utf-8")
        # Validation is required even for an empty policy.
        r = self.run_cli("create", "boxM", "--image", "imgM", "--network", str(policy))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"biodome-network", r.stderr)
        # Non-empty policy also needs the helper.
        policy.write_text(json.dumps({"egress": ["*"], "ingress": []}), encoding="utf-8")
        r = self.run_cli("create", "boxM2", "--image", "imgM", "--network", str(policy))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"biodome-network", r.stderr)
        # Direct ports route also reports the missing helper.
        r = self.run_cli("ports", "boxM", "--json")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"biodome-network", r.stderr)

    def test_exec_flags_are_forwarded_verbatim_in_order(self):
        args = [
            "exec", "boxE",
            "--user", "biodome",
            "--cwd", "/workspace",
            "--env", "HOME=/home/biodome",
            "--env-from-host", "TOKEN=BIODOME_MICROVM_ENV_TOKEN",
            "--timeout-ms", "5000",
            "--", "sh", "-c", "printf '%s' \"$TOKEN\"; exit 7",
        ]
        r = self.run_cli(*args, env={"COMPAT_CLIENT_EXIT": "7", "COMPAT_CLIENT_OUT": "ok", "COMPAT_CLIENT_ERR": "warn"})
        self.assertEqual(r.returncode, 7)
        self.assertEqual(r.stdout, b"ok")
        self.assertEqual(r.stderr, b"warn")
        entry = self.calls()[0]
        self.assertEqual(entry["helper"], "biodome-client")
        self.assertEqual(entry["argv"], args)

    def test_unsupported_commands_are_explicit(self):
        for cmd in ("shell", "stat", "bench-exec", "netd"):
            r = self.run_cli(cmd)
            self.assertEqual(r.returncode, 1)
            self.assertIn(b"not implemented", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
