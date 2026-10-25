package main

import (
	"log"
	"unsafe"

	"golang.org/x/sys/unix"
)

// bringUpLoopback enables lo directly through ioctl. Imported images often
// lack ip/ifconfig, but local services and the network shims need loopback.
func bringUpLoopback() {
	fd, err := unix.Socket(unix.AF_INET, unix.SOCK_DGRAM|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		log.Printf("loopback socket: %v", err)
		return
	}
	defer unix.Close(fd)

	var ifr [40]byte
	copy(ifr[:unix.IFNAMSIZ], "lo")
	if _, _, errno := unix.Syscall(unix.SYS_IOCTL, uintptr(fd), unix.SIOCGIFFLAGS, uintptr(unsafe.Pointer(&ifr[0]))); errno != 0 {
		log.Printf("loopback get flags: %v", errno)
		return
	}
	flags := (*uint16)(unsafe.Pointer(&ifr[unix.IFNAMSIZ]))
	*flags |= unix.IFF_UP | unix.IFF_RUNNING
	if _, _, errno := unix.Syscall(unix.SYS_IOCTL, uintptr(fd), unix.SIOCSIFFLAGS, uintptr(unsafe.Pointer(&ifr[0]))); errno != 0 {
		log.Printf("loopback set flags: %v", errno)
	}
}
