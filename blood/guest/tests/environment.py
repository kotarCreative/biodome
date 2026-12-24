#!/usr/bin/env python3
"""Verify /etc/sbx/environment.json is loaded verbatim into guest exec env."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parents[1]
sys.path.insert(0, str(HERE))
import smoke  # noqa: E402


def main():
    agent = ROOT / "bin/guest-agent"
    if not agent.exists():
        raise SystemExit(f"missing agent: {agent}; run scripts/build.sh first")
    kernel = REPO / "packages/core/runtime/microvm/assets/vmlinux-6.1.102"
    firecracker = REPO / "packages/core/runtime/microvm/bin/firecracker"
    work_base = Path(os.environ.get("TMPDIR", "/tmp"))
    if Path("/tmp/opencode").is_dir():
        work_base = Path("/tmp/opencode")
    work_base.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="blood-guest-envtest-", dir=str(work_base)))
    fc = None
    guest = None
    try:
        rootfs = stage / "rootfs-env.ext4"
        env_json = json.dumps([
            "IMAGE_FIXTURE=value=with\nnewline",
            "EXTRA=works",
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        ])
        env = dict(os.environ)
        env.update({
            "ROOTFS_OUT": str(rootfs),
            "IMAGE_ENV_JSON": env_json,
            "TMPDIR": str(work_base),
        })
        subprocess.run([str(ROOT / "scripts/build-rootfs.sh")], check=True, env=env)
        vsock = stage / "vsock.sock"
        api = stage / "api.sock"
        serial = open(stage / "serial.log", "wb")
        fc = subprocess.Popen(
            [
                str(firecracker), "--api-sock", str(api), "--id", "guest-env",
                "--log-path", str(stage / "firecracker.log"), "--level", "Warning",
            ],
            stdout=serial, stderr=serial, start_new_session=True,
        )
        smoke.wait_file(api)
        smoke.api_call(api, "PUT", "/boot-source", {
            "kernel_image_path": str(kernel),
            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro init=/sbx-init",
        })
        smoke.api_call(api, "PUT", "/drives/rootfs", {
            "drive_id": "rootfs", "path_on_host": str(rootfs),
            "is_root_device": True, "is_read_only": True, "cache_type": "Unsafe",
        })
        smoke.api_call(api, "PUT", "/machine-config", {
            "vcpu_count": 2, "mem_size_mib": 384, "smt": False, "track_dirty_pages": True,
        })
        smoke.api_call(api, "PUT", "/vsock", {"guest_cid": 3, "uds_path": str(vsock)})
        smoke.api_call(api, "PUT", "/actions", {"action_type": "InstanceStart"})
        smoke.wait_file(vsock, timeout=10)
        guest = smoke.Guest(vsock)
        guest.wait_ready(timeout=12)
        out, err, code, error, _ = guest.exec(
            ["sh", "-c", 'printf "%s|%s" "$IMAGE_FIXTURE" "$EXTRA"']
        )
        assert (out, err, code, error) == (b"value=with\nnewline|works", b"", 0, ""), (out, err, code, error)
        print("ok: image environment loaded verbatim")
    finally:
        if guest is not None:
            guest.close()
        if fc is not None:
            fc.terminate()
            try:
                fc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                fc.kill()
                fc.wait()
        shutil.rmtree(stage, ignore_errors=True)


if __name__ == "__main__":
    main()
