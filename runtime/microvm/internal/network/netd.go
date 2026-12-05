package network

import (
	"bufio"
	"encoding/binary"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
)

// Serve is the long-lived per-sandbox network process. It owns the host-side
// egress proxy listeners and the ingress forwards until it receives SIGTERM.
func Serve(sandbox, dir, vsock string, cfg host.NetworkConfig) error {
	var resolved []host.ResolvedIngress
	for _, rule := range cfg.Ingress {
		bind := rule.Bind
		if bind == "" {
			bind = "127.0.0.1"
		}
		ln, err := net.Listen("tcp", net.JoinHostPort(bind, strconv.Itoa(rule.HostPort)))
		if err != nil {
			return fmt.Errorf("ingress %d: %w", rule.Port, err)
		}
		actual := ln.Addr().(*net.TCPAddr).Port
		resolved = append(resolved, host.ResolvedIngress{GuestPort: rule.Port, HostPort: actual, Bind: bind})
		go serveIngressHost(ln, rule.Port, vsock)
	}

	if len(cfg.Egress) > 0 {
		p, err := parsePolicy(cfg.Egress, filepath.Join(dir, "egress.jsonl"))
		if err != nil {
			return err
		}
		go serveProxy(p, vsock+"_5001")
		go serveDNSHost(vsock + "_5002")
	}

	if err := host.WriteJSON(filepath.Join(dir, "netd.json"), host.NetdInfo{PID: os.Getpid(), Ingress: resolved}); err != nil {
		return err
	}
	log.Printf("netd ready for %s: ingress=%d egress=%d", sandbox, len(resolved), len(cfg.Egress))

	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
	<-ch
	return nil
}

func serveProxy(p *policy, path string) {
	_ = os.Remove(path)
	ln, err := net.Listen("unix", path)
	if err != nil {
		log.Printf("egress listen %s: %v", path, err)
		return
	}
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		go handleProxyConn(p, conn)
	}
}

func handleProxyConn(p *policy, conn net.Conn) {
	defer conn.Close()
	br := bufio.NewReader(conn)
	line, err := br.ReadString('\n')
	if err != nil {
		return
	}
	fields := strings.Fields(line)
	if len(fields) != 2 || fields[0] != "CONNECT" {
		fmt.Fprint(conn, "DENY bad request\n")
		return
	}
	host, portStr, err := net.SplitHostPort(fields[1])
	if err != nil {
		fmt.Fprint(conn, "DENY bad target\n")
		return
	}
	port, err := strconv.Atoi(portStr)
	if err != nil {
		fmt.Fprint(conn, "DENY bad port\n")
		return
	}
	upstream, err := p.dial(host, port)
	if err != nil {
		fmt.Fprintf(conn, "DENY %s\n", err)
		return
	}
	defer upstream.Close()
	fmt.Fprint(conn, "OK\n")
	go io.Copy(upstream, br)
	io.Copy(conn, upstream)
}

func serveDNSHost(path string) {
	_ = os.Remove(path)
	ln, err := net.Listen("unix", path)
	if err != nil {
		log.Printf("dns listen %s: %v", path, err)
		return
	}
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		go func(c net.Conn) {
			defer c.Close()
			var size [2]byte
			if _, err := io.ReadFull(c, size[:]); err != nil {
				return
			}
			query := make([]byte, binary.BigEndian.Uint16(size[:]))
			if _, err := io.ReadFull(c, query); err != nil {
				return
			}
			resp := forwardDNS(query)
			if resp == nil {
				return
			}
			binary.BigEndian.PutUint16(size[:], uint16(len(resp)))
			_, _ = c.Write(size[:])
			_, _ = c.Write(resp)
		}(conn)
	}
}

func forwardDNS(query []byte) []byte {
	for _, server := range resolvers() {
		conn, err := net.DialTimeout("udp", server, 2*time.Second)
		if err != nil {
			continue
		}
		_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
		if _, err := conn.Write(query); err != nil {
			conn.Close()
			continue
		}
		buf := make([]byte, 4096)
		n, err := conn.Read(buf)
		conn.Close()
		if err == nil {
			return buf[:n]
		}
	}
	return nil
}

func resolvers() []string {
	var out []string
	if b, err := os.ReadFile("/etc/resolv.conf"); err == nil {
		for _, line := range strings.Split(string(b), "\n") {
			fields := strings.Fields(line)
			if len(fields) == 2 && fields[0] == "nameserver" {
				out = append(out, net.JoinHostPort(fields[1], "53"))
			}
		}
	}
	if len(out) == 0 {
		out = []string{"1.1.1.1:53"}
	}
	return out
}

func serveIngressHost(ln net.Listener, guestPort int, vsock string) {
	for {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		go func(c net.Conn) {
			upstream, err := net.DialTimeout("unix", vsock, 2*time.Second)
			if err != nil {
				c.Close()
				return
			}
			_ = upstream.SetDeadline(time.Now().Add(5 * time.Second))
			if _, err := fmt.Fprintf(upstream, "CONNECT %d\n", guestPort); err != nil {
				upstream.Close()
				c.Close()
				return
			}
			br := bufio.NewReader(upstream)
			line, err := br.ReadString('\n')
			if err != nil || !strings.HasPrefix(line, "OK") {
				upstream.Close()
				c.Close()
				return
			}
			_ = upstream.SetDeadline(time.Time{})
			go io.Copy(upstream, c)
			io.Copy(c, br)
			upstream.Close()
			c.Close()
		}(conn)
	}
}
