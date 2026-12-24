#!/bin/sh
# PID 1 inside every sandbox: set up a writable, private filesystem view and
# start the native Blood guest agent. The image's own entrypoint (supervisord
# etc.) runs in the background so the driver's exec channel stays independent.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

mkdir -p /proc /sys /dev /dev/pts /run /tmp /var/tmp /var/log /workspace
mount -t proc     proc   /proc     2>/dev/null
mount -t sysfs    sys    /sys      2>/dev/null
mount -t devtmpfs dev    /dev      2>/dev/null
mkdir -p /dev/pts /dev/shm
mount -t devpts   devpts /dev/pts  2>/dev/null
mount -t tmpfs -o mode=1777 tmpfs /dev/shm || exit 1

# Everything mutable is tmpfs, so each fork starts from the snapshot state and
# diverges privately without touching the shared read-only root image.
for d in /run /tmp /var/tmp /var/log /workspace /root /home; do
  mount -t tmpfs tmpfs "$d" || exit 1
done
chmod 1777 /tmp /var/tmp

# Dependencies and home contents were moved out of the mountpoints at import.
# Populate private memory before snapshotting, not on each action/fork. Preserve
# ownership, permissions and symlinks so package caches remain non-root writable.
for name in workspace home root; do
  if [ -d "/etc/sbx/seed/$name" ]; then
    cp -a "/etc/sbx/seed/$name/." "/$name/" || exit 1
  fi
done

# Rootless image extraction cannot retain passwd ownership on the host. Restore
# user-home ownership in the guest before baking, including root-started images
# whose actual workloads use a different account.
while IFS=: read -r user password uid gid comment home shell; do
  case "$home" in
    /home/*) [ ! -d "$home" ] || chown -R "$uid:$gid" "$home" || exit 1 ;;
  esac
done </etc/passwd

# There is no NIC, but loopback is needed for local services and the shims.
ip link set lo up 2>/dev/null || ifconfig lo up 2>/dev/null || true

hostname sandbox
dmesg -n 1 2>/dev/null
echo 1 > /proc/sys/kernel/printk 2>/dev/null

if [ -f /etc/sbx/runtime-user ]; then
  ru=$(cat /etc/sbx/runtime-user 2>/dev/null)
  uid=${ru%%:*}
  gid=${ru##*:}
  case "$uid" in
    ''|*[!0-9]*) ;;
    *)
      home=$(awk -F: -v u="$uid" '$3==u {print $6}' /etc/passwd 2>/dev/null)
      if [ -n "$home" ] && [ "$home" != "/" ]; then
        mkdir -p "$home"
        # /home already has a seeded writable view; don't hide its contents.
        chown -R "$uid:$gid" "$home" 2>/dev/null
      fi
      chown "$uid:$gid" /workspace 2>/dev/null
      ;;
  esac
fi

# The image entrypoint (supervisord etc.) is started by the runtime after the
# workspace is uploaded, so services never boot against an empty /workspace.

# Imported images keep their own system glibc/loader. Prefer the dedicated
# Blood agent loader+libc pair when present; the base Alpine rootfs keeps its
# existing system-loader fallback.
if [ -x /opt/biodome/agent/ld-linux-x86-64.so.2 ] && [ -x /opt/biodome/agent/guest-agent ]; then
  /opt/biodome/agent/ld-linux-x86-64.so.2 --library-path /opt/biodome/agent /opt/biodome/agent/guest-agent 5000 >/tmp/agent.log 2>&1 &
elif [ -x /usr/local/bin/guest-agent ]; then
  /usr/local/bin/guest-agent 5000 >/tmp/agent.log 2>&1 &
else
  echo "guest-agent missing" >/tmp/agent.log
fi
while true; do sleep 3600; done
