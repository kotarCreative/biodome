#!/bin/sh
# PID 1 inside every sandbox: set up a writable, private filesystem view and
# start the guest agent. The image's own entrypoint (supervisord etc.) runs in
# the background so the driver's exec channel stays independent of it.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

mkdir -p /proc /sys /dev /dev/pts /run /tmp /var/tmp /var/log /workspace
mount -t proc     proc   /proc     2>/dev/null
mount -t sysfs    sys    /sys      2>/dev/null
mount -t devtmpfs dev    /dev      2>/dev/null
mkdir -p /dev/pts
mount -t devpts   devpts /dev/pts  2>/dev/null

# Everything mutable is tmpfs, so each fork starts from the snapshot state and
# diverges privately without touching the shared read-only root image.
for d in /run /tmp /var/tmp /var/log /workspace /root; do
  mount -t tmpfs tmpfs "$d" 2>/dev/null
done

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
        mount -t tmpfs tmpfs "$home" 2>/dev/null
        chown -R "$uid:$gid" "$home" 2>/dev/null
      fi
      chown "$uid:$gid" /workspace 2>/dev/null
      ;;
  esac
fi

# The image entrypoint (supervisord etc.) is started by the runtime after the
# workspace is uploaded, so services never boot against an empty /workspace.

/usr/local/bin/guest-agent 5000 >/tmp/agent.log 2>&1 &
while true; do sleep 3600; done
