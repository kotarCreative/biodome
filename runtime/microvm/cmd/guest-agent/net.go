package main

import (
	"bufio"
	"encoding/binary"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/unix"
)

// Network shims live inside the guest. They never touch a NIC: every byte goes
// over virtio-vsock to the host-side netd, which enforces policy.
const (
	hostCID       = 2
	proxyPort     = 5001
	dnsPort       = 5002
	httpProxyAddr = "127.0.0.1:3128"
	socksAddr     = "127.0.0.1:1080"
	dnsAddr       = "127.0.0.1:53"
)

var (
	netMu          sync.Mutex
	egressEnabled  bool
	shimsStarted   bool
	ingressStarted = map[int]bool{}
)

func configureNetwork(egress bool, ports []int) {
	netMu.Lock()
	egressEnabled = egress
	startShims := egress && !shimsStarted
	if startShims {
		shimsStarted = true
	}
	netMu.Unlock()

	if startShims {
		go listenAndServe(httpProxyAddr, handleHTTPProxy)
		go listenAndServe(socksAddr, handleSOCKS)
		go serveDNS(dnsAddr)
		log.Printf("egress shims enabled")
	}
	for _, port := range ports {
		netMu.Lock()
		started := ingressStarted[port]
		ingressStarted[port] = true
		netMu.Unlock()
		if !started {
			go serveIngress(port)
			log.Printf("ingress forward enabled for guest port %d", port)
		}
	}
}

func egressEnv() []string {
	netMu.Lock()
	on := egressEnabled
	netMu.Unlock()
	if !on {
		return nil
	}
	return []string{
		"HTTP_PROXY=http://" + httpProxyAddr,
		"HTTPS_PROXY=http://" + httpProxyAddr,
		"ALL_PROXY=socks5h://" + socksAddr,
		"NO_PROXY=localhost,127.0.0.1",
		"http_proxy=http://" + httpProxyAddr,
		"https_proxy=http://" + httpProxyAddr,
		"all_proxy=socks5h://" + socksAddr,
		"no_proxy=localhost,127.0.0.1",
	}
}

func listenAndServe(addr string, handle func(net.Conn)) {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		log.Printf("listen %s: %v", addr, err)
		return
	}
	for {
		c, err := ln.Accept()
		if err != nil {
			return
		}
		go handle(c)
	}
}

// vsockDial opens a guest-initiated connection to the host-side netd. The
// result is a raw file: net.FileConn does not understand AF_VSOCK.
func vsockDial(port uint32) (*os.File, error) {
	fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	sa := &unix.SockaddrVM{CID: hostCID, Port: port}
	if err := unix.Connect(fd, sa); err != nil {
		unix.Close(fd)
		return nil, err
	}
	return os.NewFile(uintptr(fd), "vsock"), nil
}

type bufferedConn struct {
	*os.File
	r *bufio.Reader
}

func (b *bufferedConn) Read(p []byte) (int, error) { return b.r.Read(p) }

// tunnel asks the host to connect to host:port and returns the raw stream.
func tunnel(host string, port int) (*bufferedConn, error) {
	c, err := vsockDial(proxyPort)
	if err != nil {
		return nil, err
	}
	_ = c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := fmt.Fprintf(c, "CONNECT %s:%d\n", host, port); err != nil {
		c.Close()
		return nil, err
	}
	br := bufio.NewReader(c)
	line, err := br.ReadString('\n')
	if err != nil {
		c.Close()
		return nil, err
	}
	if !strings.HasPrefix(line, "OK") {
		c.Close()
		return nil, fmt.Errorf("%s", strings.TrimSpace(line))
	}
	_ = c.SetDeadline(time.Time{})
	return &bufferedConn{File: c, r: br}, nil
}

func splitTarget(target string, defaultPort int) (string, int, error) {
	if host, port, err := net.SplitHostPort(target); err == nil {
		var p int
		fmt.Sscanf(port, "%d", &p)
		return host, p, nil
	}
	return target, defaultPort, nil
}

func handleHTTPProxy(c net.Conn) {
	defer c.Close()
	br := bufio.NewReader(c)
	peek, err := br.Peek(8)
	if err != nil {
		return
	}
	if string(peek) == "CONNECT " {
		line, err := br.ReadString('\n')
		if err != nil {
			return
		}
		target := strings.Fields(strings.TrimSpace(line))
		if len(target) < 2 {
			return
		}
		host, port, _ := splitTarget(target[1], 443)
		up, err := tunnel(host, port)
		if err != nil {
			fmt.Fprintf(c, "HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", len(err.Error())+1, err.Error()+"\n")
			return
		}
		defer up.Close()
		// Drain the rest of the CONNECT headers before tunnelling.
		for {
			l, err := br.ReadString('\n')
			if err != nil || l == "\r\n" || l == "\n" {
				break
			}
		}
		fmt.Fprint(c, "HTTP/1.1 200 Connection Established\r\n\r\n")
		go io.Copy(up, br)
		io.Copy(c, up)
		return
	}

	req, err := http.ReadRequest(br)
	if err != nil {
		return
	}
	host, port, _ := splitTarget(req.Host, 80)
	up, err := tunnel(host, port)
	if err != nil {
		fmt.Fprintf(c, "HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s", len(err.Error())+1, err.Error()+"\n")
		return
	}
	defer up.Close()
	req.RequestURI = ""
	req.Header.Del("Proxy-Connection")
	if err := req.Write(up); err != nil {
		return
	}
	io.Copy(c, up)
}

func handleSOCKS(c net.Conn) {
	defer c.Close()
	br := bufio.NewReader(c)
	head := make([]byte, 2)
	if _, err := io.ReadFull(br, head); err != nil || head[0] != 5 {
		return
	}
	methods := make([]byte, int(head[1]))
	if _, err := io.ReadFull(br, methods); err != nil {
		return
	}
	if _, err := c.Write([]byte{5, 0}); err != nil {
		return
	}
	req := make([]byte, 4)
	if _, err := io.ReadFull(br, req); err != nil || req[1] != 1 {
		return
	}
	var host string
	switch req[3] {
	case 1:
		ip := make([]byte, 4)
		if _, err := io.ReadFull(br, ip); err != nil {
			return
		}
		host = net.IP(ip).String()
	case 3:
		l, err := br.ReadByte()
		if err != nil {
			return
		}
		name := make([]byte, int(l))
		if _, err := io.ReadFull(br, name); err != nil {
			return
		}
		host = string(name)
	case 4:
		ip := make([]byte, 16)
		if _, err := io.ReadFull(br, ip); err != nil {
			return
		}
		host = net.IP(ip).String()
	default:
		return
	}
	pb := make([]byte, 2)
	if _, err := io.ReadFull(br, pb); err != nil {
		return
	}
	port := int(binary.BigEndian.Uint16(pb))

	up, err := tunnel(host, port)
	if err != nil {
		_, _ = c.Write([]byte{5, 2, 0, 1, 0, 0, 0, 0, 0, 0})
		return
	}
	defer up.Close()
	_, _ = c.Write([]byte{5, 0, 0, 1, 0, 0, 0, 0, 0, 0})
	go io.Copy(up, br)
	io.Copy(c, up)
}

func serveDNS(addr string) {
	pc, err := net.ListenPacket("udp", addr)
	if err != nil {
		log.Printf("dns listen %s: %v", addr, err)
		return
	}
	buf := make([]byte, 1500)
	for {
		n, raddr, err := pc.ReadFrom(buf)
		if err != nil {
			return
		}
		go func(query []byte, to net.Addr) {
			resp, err := forwardDNS(query)
			if err != nil {
				return
			}
			_, _ = pc.WriteTo(resp, to)
		}(append([]byte(nil), buf[:n]...), raddr)
	}
}

func forwardDNS(query []byte) ([]byte, error) {
	c, err := vsockDial(dnsPort)
	if err != nil {
		return nil, err
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(5 * time.Second))
	var l [2]byte
	binary.BigEndian.PutUint16(l[:], uint16(len(query)))
	if _, err := c.Write(l[:]); err != nil {
		return nil, err
	}
	if _, err := c.Write(query); err != nil {
		return nil, err
	}
	if _, err := io.ReadFull(c, l[:]); err != nil {
		return nil, err
	}
	resp := make([]byte, binary.BigEndian.Uint16(l[:]))
	if _, err := io.ReadFull(c, resp); err != nil {
		return nil, err
	}
	return resp, nil
}

// serveIngress accepts a host-initiated vsock connection and forwards it to
// the guest service listening on the same TCP port.
func serveIngress(port int) {
	fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		log.Printf("ingress socket: %v", err)
		return
	}
	if err := unix.Bind(fd, &unix.SockaddrVM{CID: unix.VMADDR_CID_ANY, Port: uint32(port)}); err != nil {
		log.Printf("ingress bind %d: %v", port, err)
		unix.Close(fd)
		return
	}
	if err := unix.Listen(fd, 32); err != nil {
		log.Printf("ingress listen %d: %v", port, err)
		unix.Close(fd)
		return
	}
	for {
		nfd, _, err := unix.Accept(fd)
		if err != nil {
			return
		}
		go func() {
			conn := os.NewFile(uintptr(nfd), "ingress")
			defer conn.Close()
			local, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
			if err != nil {
				return
			}
			defer local.Close()
			go io.Copy(local, conn)
			io.Copy(conn, local)
		}()
	}
}
