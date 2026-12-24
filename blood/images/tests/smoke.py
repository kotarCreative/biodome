#!/usr/bin/env python3
"""Opt-in live KVM + local Docker fixture test for biodome-images.

Disabled unless --live or BIODOME_IMAGES_LIVE=1 is supplied. It builds a
disposable local fixture image from a locally cached base image, prepares a
template twice (checking reuse), verifies any image-owned glibc loader/libc was
preserved, forks through blood/bin/biodome-host, execs in the guest through
blood/bin/biodome-client, and removes every disposable artifact.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


REPO = Path(__file__).resolve().parents[3]
BLOOD = REPO / "blood"
HELPER = BLOOD / "bin" / "biodome-images"
HOST = BLOOD / "bin" / "biodome-host"
CLIENT = BLOOD / "bin" / "biodome-client"
DEFAULT_FIRECRACKER = REPO / "packages" / "core" / "runtime" / "microvm" / "bin" / "firecracker"

BASE_CANDIDATES = (
    "node:22-slim",
    "node:22-bookworm-slim",
    "node:22",
    "node:20-slim",
    "debian:bookworm-slim",
    "ubuntu:24.04",
    "alpine:latest",
)

GLIBC_PATHS = (
    "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    "/lib/x86_64-linux-gnu/libc.so.6",
    "/lib64/ld-linux-x86-64.so.2",
)


def temp_parent():
    candidates = []
    tmpdir = os.environ.get("TMPDIR", "")
    if tmpdir.startswith("/"):
        candidates.append(tmpdir)
    candidates.append("/tmp")
    candidates.append(tempfile.gettempdir())
    for candidate in candidates:
        p = Path(candidate)
        if p.is_dir() and os.access(p, os.W_OK):
            return str(p)
    raise RuntimeError("no writable temporary directory")


def run(argv, *, env=None, timeout=180, check=True, cwd=None):
    result = subprocess.run(
        [str(a) for a in argv],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"command failed ({result.returncode}): {' '.join(map(str, argv))}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def first_local_image(explicit):
    candidates = (explicit,) if explicit else BASE_CANDIDATES
    for image in candidates:
        if not image:
            continue
        r = run(["docker", "image", "inspect", "--format", "{{.Id}}", image], check=False, timeout=30)
        if r.returncode == 0 and r.stdout.strip():
            return image
    if explicit:
        raise AssertionError(f"locally present Docker image not found: {explicit}")
    raise AssertionError(
        "no local base image found; expected one of "
        + ", ".join(BASE_CANDIDATES)
        + " (or set BIODOME_IMAGES_TEST_IMAGE)"
    )


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def debugfs_hash(rootfs, guest_path, scratch):
    out = scratch / "dump.bin"
    try:
        if out.exists():
            out.unlink()
        r = subprocess.run(
            ["debugfs", "-R", f"dump {guest_path} {out}", str(rootfs)],
            cwd=str(scratch),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            return None
        return sha256_file(out)
    finally:
        if out.exists():
            out.unlink()


def verify_image_glibc_preserved(image_digest, template_rootfs, scratch):
    if shutil.which("debugfs") is None:
        print("glibc preservation check skipped: debugfs not found")
        return 0
    cid = run(["docker", "create", image_digest], timeout=60).stdout.strip()
    if not cid:
        raise AssertionError("docker create returned no container id")
    checked = 0
    try:
        for guest_path in GLIBC_PATHS:
            src = scratch / "source-lib"
            if src.exists():
                src.unlink()
            cp = run(["docker", "cp", f"{cid}:{guest_path}", str(src)], check=False, timeout=60)
            if cp.returncode != 0 or not src.is_file() or src.stat().st_size == 0:
                continue
            source_hash = sha256_file(src)
            candidates = [guest_path]
            if guest_path.startswith("/lib/"):
                candidates.append("/usr" + guest_path)
            template_hashes = []
            for candidate in candidates:
                h = debugfs_hash(template_rootfs, candidate, scratch)
                if h is not None:
                    template_hashes.append((candidate, h))
            if not template_hashes:
                raise AssertionError(
                    f"image library {guest_path} is missing from prepared rootfs "
                    f"(checked {candidates})"
                )
            if not any(h == source_hash for _, h in template_hashes):
                raise AssertionError(
                    f"prepared rootfs overwrote image library {guest_path}: "
                    f"source={source_hash}, template={template_hashes}"
                )
            checked += 1
            print(f"preserved image library {guest_path} ({source_hash[:12]}...)")
    finally:
        run(["docker", "rm", "-f", cid], check=False, timeout=60)
        if (scratch / "source-lib").exists():
            (scratch / "source-lib").unlink()
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="run the real KVM/Docker test")
    parser.add_argument("--image", default="", help="local base image override")
    args = parser.parse_args()

    live = args.live or os.environ.get("BIODOME_IMAGES_LIVE") == "1"
    if not live:
        print("skip: opt-in live test; set BIODOME_IMAGES_LIVE=1 or pass --live")
        return 0

    if sys.platform != "linux":
        raise AssertionError("live test requires Linux with /dev/kvm")
    if not Path("/dev/kvm").exists():
        raise AssertionError("/dev/kvm is not available")
    for tool in ("docker", "mkfs.ext4"):
        if shutil.which(tool) is None:
            raise AssertionError(f"required tool not found: {tool}")
    for binary in (HELPER, HOST, CLIENT):
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise AssertionError(f"required binary not built/executable: {binary}")

    base = first_local_image(args.image or os.environ.get("BIODOME_IMAGES_TEST_IMAGE", ""))
    firecracker = Path(os.environ.get("MICROVM_FIRECRACKER", "") or DEFAULT_FIRECRACKER)
    if not firecracker.is_file() or not os.access(firecracker, os.X_OK):
        raise AssertionError(
            f"firecracker binary not found/executable: {firecracker} "
            "(set MICROVM_FIRECRACKER)"
        )

    work = Path(tempfile.mkdtemp(prefix="imgsmoke-", dir=temp_parent()))
    tag = f"biodome-images-smoke-{os.getpid()}-{int(time.time())}:local"
    template = work / "template"
    home = work / "home"
    fork_name = "smoke-fork"
    fork_created = False
    fixture_built = False
    try:
        # Build a small local fixture from the locally cached base image only.
        (work / ".dockerignore").write_text("", encoding="utf-8")
        (work / "Dockerfile").write_text(
            f"FROM {base}\n"
            "ENV BIODOME_IMAGES_SMOKE=ok\n"
            "WORKDIR /workspace\n"
            "RUN mkdir -p /workspace /home/smoke && "
            "printf 'workspace-seed\\n' > /workspace/seed.txt && "
            "printf 'home-seed\\n' > /home/smoke/seed.txt\n",
            encoding="utf-8",
        )
        build = run(
            ["docker", "build", "--network", "none", "--pull=false", "-t", tag, str(work)],
            timeout=300,
            check=False,
        )
        if build.returncode != 0:
            raise AssertionError(
                f"docker fixture build failed\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}"
            )
        fixture_built = True
        digest = run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout=30).stdout.strip()
        print(f"fixture image: {tag} ({digest})")

        prepare = [HELPER, "prepare", tag, template, "--mem", "256", "--vcpu", "1"]
        r1 = run(prepare, timeout=300)
        if "prepared template" not in r1.stdout:
            raise AssertionError(f"unexpected first prepare output: {r1.stdout!r}")
        if not (template / "identity.json").is_file():
            raise AssertionError("identity.json missing after prepare")
        identity = json.loads((template / "identity.json").read_text(encoding="utf-8"))
        key_ref = run(
            [HELPER, "key", tag, "--mem", "256", "--vcpu", "1"],
            timeout=120,
        ).stdout.strip()
        key_digest = run(
            [HELPER, "key", digest, "--mem", "256", "--vcpu", "1"],
            timeout=120,
        ).stdout.strip()
        expected_key = identity["identity_sha256"][:32]
        if key_ref != expected_key or key_digest != expected_key:
            raise AssertionError(
                f"key mismatch: ref={key_ref!r}, digest={key_digest!r}, "
                f"identity prefix={expected_key!r}"
            )
        print("key matches identity prefix:", key_ref)
        rootfs = template / "rootfs.ext4"
        snap = template / "snapshot"
        for path in (rootfs, snap / "snapshot.vmstate", snap / "snapshot.mem"):
            if not path.is_file() or path.stat().st_size <= 0:
                raise AssertionError(f"missing or empty template artifact: {path}")

        checked_libs = verify_image_glibc_preserved(digest, rootfs, work)
        if base not in ("alpine:latest",) and checked_libs == 0:
            raise AssertionError(f"no glibc loader/libc found to verify for base {base}")

        # Reuse must return success without replacing the snapshot.
        before = {
            "identity": (template / "identity.json").read_bytes(),
            "vmstate": (snap / "snapshot.vmstate").stat().st_mtime_ns,
            "mem": (snap / "snapshot.mem").stat().st_mtime_ns,
            "mem_size": (snap / "snapshot.mem").stat().st_size,
        }
        r2 = run(prepare, timeout=120)
        if "reusing template" not in r2.stdout:
            raise AssertionError(f"second prepare did not reuse template: {r2.stdout!r}")
        after = {
            "identity": (template / "identity.json").read_bytes(),
            "vmstate": (snap / "snapshot.vmstate").stat().st_mtime_ns,
            "mem": (snap / "snapshot.mem").stat().st_mtime_ns,
            "mem_size": (snap / "snapshot.mem").stat().st_size,
        }
        if before != after:
            raise AssertionError("template artifacts changed during reuse")
        print("reuse: unchanged template artifacts")

        # Fork and execute in the guest.
        home.mkdir(mode=0o700)
        env = os.environ.copy()
        env["MICROVM_HOME"] = str(home)
        env["MICROVM_FIRECRACKER"] = str(firecracker)
        fork = run(
            [HOST, "fork", fork_name, "--snapshot", snap],
            env=env,
            timeout=120,
            check=False,
        )
        if fork.returncode != 0:
            raise AssertionError(
                f"biodome-host fork failed\nstdout:\n{fork.stdout}\nstderr:\n{fork.stderr}"
            )
        fork_created = True
        script = (
            "cat /workspace/seed.txt && "
            "cat /home/smoke/seed.txt && "
            "printf '%s\\n' \"$BIODOME_IMAGES_SMOKE\" && "
            "if command -v node >/dev/null 2>&1; then node --version; fi"
        )
        exec_result = run(
            [CLIENT, "exec", fork_name, "--", "/bin/sh", "-c", script],
            env=env,
            timeout=120,
        )
        expected = ["workspace-seed", "home-seed", "ok"]
        lines = [line.strip() for line in exec_result.stdout.splitlines() if line.strip()]
        for want in expected:
            if want not in lines:
                raise AssertionError(f"guest exec output missing {want!r}: {lines!r}")
        if any(line.startswith("v") for line in lines):
            print("guest node:", next(line for line in lines if line.startswith("v")))
        print("fork/exec: workspace, home, and image environment verified")
    finally:
        cleanup_errors = []
        if fork_created:
            try:
                env = os.environ.copy()
                env["MICROVM_HOME"] = str(home)
                env["MICROVM_FIRECRACKER"] = str(firecracker)
                r = run([HOST, "rm", fork_name], env=env, timeout=60, check=False)
                if r.returncode != 0:
                    cleanup_errors.append(f"host rm {fork_name} failed: {r.stderr.strip()}")
                # Also attempt idempotent cleanup if the fork call partially succeeded.
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(f"host rm {fork_name} raised: {exc}")
        else:
            try:
                env = os.environ.copy()
                env["MICROVM_HOME"] = str(home)
                env["MICROVM_FIRECRACKER"] = str(firecracker)
                run([HOST, "rm", fork_name], env=env, timeout=60, check=False)
            except Exception:
                pass
        if fixture_built:
            r = run(["docker", "rmi", "-f", tag], timeout=120, check=False)
            if r.returncode != 0:
                cleanup_errors.append(f"docker rmi {tag} failed: {r.stderr.strip()}")
        shutil.rmtree(work, ignore_errors=True)
        if cleanup_errors:
            for item in cleanup_errors:
                print(f"cleanup warning: {item}", file=sys.stderr)
            if sys.exc_info()[0] is None:
                raise AssertionError("; ".join(cleanup_errors))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"live smoke failed: {exc}", file=sys.stderr)
        sys.exit(1)
