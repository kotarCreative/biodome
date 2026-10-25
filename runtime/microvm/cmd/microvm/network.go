package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// ---------------------------------------------------------------- config

type IngressRule struct {
	Port     int    `json:"port"`
	HostPort int    `json:"host_port,omitempty"`
	Bind     string `json:"bind,omitempty"`
	Wait     bool   `json:"wait,omitempty"`
}

type NetworkConfig struct {
	Egress  []string      `json:"egress,omitempty"`
	Ingress []IngressRule `json:"ingress,omitempty"`
}

type ResolvedIngress struct {
	GuestPort int    `json:"guest_port"`
	HostPort  int    `json:"host_port"`
	Bind      string `json:"bind"`
}

type netdInfo struct {
	PID     int               `json:"pid"`
	Ingress []ResolvedIngress `json:"ingress"`
}

func (n NetworkConfig) empty() bool { return len(n.Egress) == 0 && len(n.Ingress) == 0 }

func loadNetworkFile(path string) (NetworkConfig, error) {
	var cfg NetworkConfig
	if path == "" {
		return cfg, nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return cfg, err
	}
	if err := json.Unmarshal(b, &cfg); err != nil {
		return cfg, fmt.Errorf("parse network policy: %w", err)
	}
	for i, rule := range cfg.Ingress {
		if rule.Port <= 0 || rule.Port > 65535 {
			return cfg, fmt.Errorf("ingress[%d]: invalid guest port %d", i, rule.Port)
		}
	}
	return cfg, nil
}

// ---------------------------------------------------------------- policy

type egressRule struct {
	host string
	port int
	ip   net.IP
	cidr *net.IPNet
}

type egressPolicy struct {
	allowAll bool
	rules    []egressRule
	logPath  string
	mu       sync.Mutex
}

type egressEvent struct {
	TS      string `json:"ts"`
	Host    string `json:"host"`
	Port    int    `json:"port"`
	Allowed bool   `json:"allowed"`
	Reason  string `json:"reason,omitempty"`
}

func parseEgress(entries []string, logPath string) (*egressPolicy, error) {
	p := &egressPolicy{logPath: logPath}
	for _, raw := range entries {
		entry := strings.TrimSpace(raw)
		if entry == "" {
			continue
		}
		host, port := splitRule(entry)
		switch {
		case host == "*":
			p.allowAll = true
		case strings.Contains(host, "/"):
			_, network, err := net.ParseCIDR(host)
			if err != nil {
				return nil, fmt.Errorf("invalid CIDR in egress rule %q: %w", entry, err)
			}
			p.rules = append(p.rules, egressRule{cidr: network, port: port})
		case net.ParseIP(host) != nil:
			p.rules = append(p.rules, egressRule{ip: net.ParseIP(host), port: port})
		default:
			p.rules = append(p.rules, egressRule{host: strings.ToLower(host), port: port})
		}
	}
	return p, nil
}

func splitRule(entry string) (string, int) {
	if host, portStr, err := net.SplitHostPort(entry); err == nil {
		port, err := strconv.Atoi(portStr)
		if err == nil {
			return host, port
		}
	}
	return entry, 0
}

func matchHostPattern(pattern, host string) bool {
	host = strings.ToLower(host)
	if pattern == host {
		return true
	}
	if strings.HasPrefix(pattern, "*.") {
		suffix := pattern[1:] // ".example.com"
		return strings.HasSuffix(host, suffix) && host != suffix[1:]
	}
	return false
}

func isMetadataIP(ip net.IP) bool {
	return ip.Equal(net.ParseIP("169.254.169.254")) || ip.Equal(net.ParseIP("fd00:ec2::254"))
}

func isPublicIP(ip net.IP) bool {
	if ip.IsLoopback() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() ||
		ip.IsMulticast() || ip.IsUnspecified() {
		return false
	}
	if v4 := ip.To4(); v4 != nil {
		switch {
		case v4[0] == 10:
			return false
		case v4[0] == 172 && v4[1] >= 16 && v4[1] <= 31:
			return false
		case v4[0] == 192 && v4[1] == 168:
			return false
		case v4[0] == 100 && v4[1] >= 64 && v4[1] <= 127:
			return false
		}
		return true
	}
	// fc00::/7 unique local
	return ip[0]&0xfe != 0xfc
}

// decide returns the addresses that may be dialled, or a denial reason.
func (p *egressPolicy) decide(host string, port int) ([]net.IP, string) {
	var resolved []net.IP
	if ip := net.ParseIP(host); ip != nil {
		resolved = []net.IP{ip}
	} else {
		ips, err := net.LookupIP(host)
		if err != nil || len(ips) == 0 {
			return nil, "dns resolution failed"
		}
		resolved = ips
	}

	hostnameAllowed := p.allowAll
	for _, rule := range p.rules {
		if rule.host != "" && matchHostPattern(rule.host, host) && (rule.port == 0 || rule.port == port) {
			hostnameAllowed = true
		}
	}

	var allowed []net.IP
	for _, ip := range resolved {
		if isMetadataIP(ip) {
			continue
		}
		explicit := false
		for _, rule := range p.rules {
			if rule.port != 0 && rule.port != port {
				continue
			}
			if rule.ip != nil && rule.ip.Equal(ip) {
				explicit = true
			}
			if rule.cidr != nil && rule.cidr.Contains(ip) {
				explicit = true
			}
		}
		if explicit {
			allowed = append(allowed, ip)
			continue
		}
		if hostnameAllowed && isPublicIP(ip) {
			allowed = append(allowed, ip)
		}
	}
	if len(allowed) == 0 {
		return nil, "destination not allowed"
	}
	return allowed, ""
}

func (p *egressPolicy) dial(host string, port int) (net.Conn, error) {
	ips, reason := p.decide(host, port)
	if len(ips) == 0 {
		p.record(host, port, false, reason)
		return nil, fmt.Errorf("egress denied: %s:%d (%s)", host, port, reason)
	}
	var lastErr error
	for _, ip := range ips {
		conn, err := net.DialTimeout("tcp", net.JoinHostPort(ip.String(), strconv.Itoa(port)), 5*time.Second)
		if err == nil {
			p.record(host, port, true, "")
			return conn, nil
		}
		lastErr = err
	}
	p.record(host, port, false, lastErr.Error())
	return nil, lastErr
}

func (p *egressPolicy) record(host string, port int, allowed bool, reason string) {
	if p.logPath == "" {
		return
	}
	event, _ := json.Marshal(egressEvent{
		TS: time.Now().UTC().Format(time.RFC3339Nano), Host: host, Port: port,
		Allowed: allowed, Reason: reason,
	})
	p.mu.Lock()
	defer p.mu.Unlock()
	f, err := os.OpenFile(p.logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.Write(append(event, '\n'))
}

// ---------------------------------------------------------------- netd

// cmdNetd is the long-lived per-sandbox network process. It owns the host-side
// egress proxy listeners and the ingress forwards.
func cmdNetd(sandbox string) error {
	meta, err := loadMeta(sandbox)
	if err != nil {
		return err
	}
	dir := vmDir(sandbox)
	vsock := meta.Vsock

	var resolved []ResolvedIngress
	for _, rule := range meta.Network.Ingress {
		bind := rule.Bind
		if bind == "" {
			bind = "127.0.0.1"
		}
		ln, err := net.Listen("tcp", net.JoinHostPort(bind, strconv.Itoa(rule.HostPort)))
		if err != nil {
			return fmt.Errorf("ingress %d: %w", rule.Port, err)
		}
		actual := ln.Addr().(*net.TCPAddr).Port
		resolved = append(resolved, ResolvedIngress{GuestPort: rule.Port, HostPort: actual, Bind: bind})
		go serveIngressHost(ln, rule.Port, vsock)
	}

	if len(meta.Network.Egress) > 0 {
		policy, err := parseEgress(meta.Network.Egress, filepath.Join(dir, "egress.jsonl"))
		if err != nil {
			return err
		}
		go serveProxy(policy, vsock+"_5001")
		go serveDNSHost(vsock + "_5002")
	}

	if err := writeJSON(filepath.Join(dir, "netd.json"), netdInfo{PID: os.Getpid(), Ingress: resolved}); err != nil {
		return err
	}
	log.Printf("netd ready for %s: ingress=%d egress=%d", sandbox, len(resolved), len(meta.Network.Egress))

	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
	<-ch
	return nil
}

func serveProxy(policy *egressPolicy, path string) {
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
		go handleProxyConn(policy, conn)
	}
}

func handleProxyConn(policy *egressPolicy, conn net.Conn) {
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
	upstream, err := policy.dial(host, port)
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

// ---------------------------------------------------------------- lifecycle

// applyNetwork configures the guest shims, starts netd, and records the
// resolved ingress ports on the sandbox.
func applyNetwork(name string, cfg NetworkConfig) ([]ResolvedIngress, error) {
	if cfg.empty() {
		return nil, nil
	}
	meta, err := loadMeta(name)
	if err != nil {
		return nil, err
	}
	meta.Network = cfg
	if err := saveMeta(meta); err != nil {
		return nil, err
	}
	v := &vm{Name: name, Dir: vmDir(name), API: meta.API, Vsock: meta.Vsock, PID: meta.PID}

	// Start netd first: the guest connects out to its unix sockets as soon as
	// the shims are configured.
	self, err := os.Executable()
	if err != nil {
		return nil, err
	}
	logFile, err := os.Create(filepath.Join(v.Dir, "netd.log"))
	if err != nil {
		return nil, err
	}
	defer logFile.Close()
	cmd := exec.Command(self, "netd", "--sandbox", name)
	cmd.Stdout, cmd.Stderr = logFile, logFile
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	infoPath := filepath.Join(v.Dir, "netd.json")
	_ = os.Remove(infoPath)
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start netd: %w", err)
	}
	go cmd.Wait()
	// Separate ownership from readiness, which netd publishes itself. If the
	// short-lived CLI is interrupted while waiting, rm still knows what to stop.
	if err := writeJSON(filepath.Join(v.Dir, "netd-process.json"), netdInfo{PID: cmd.Process.Pid}); err != nil {
		_ = killProcess(cmd.Process.Pid)
		return nil, err
	}
	// Own the child immediately, even if it fails before publishing readiness.
	ready := false
	defer func() {
		if !ready {
			_ = killProcess(cmd.Process.Pid)
		}
	}()

	deadline := time.Now().Add(5 * time.Second)
	var info netdInfo
	for time.Now().Before(deadline) {
		b, err := os.ReadFile(infoPath)
		if err == nil {
			if err := json.Unmarshal(b, &info); err == nil {
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if info.PID == 0 {
		return nil, fmt.Errorf("netd did not become ready")
	}

	ports := make([]int, 0, len(cfg.Ingress))
	for _, rule := range cfg.Ingress {
		ports = append(ports, rule.Port)
	}
	if err := v.Configure(len(cfg.Egress) > 0, ports); err != nil {
		return nil, fmt.Errorf("configure guest network: %w", err)
	}

	// Optionally wait for the guest service to accept through the forward.
	for _, rule := range cfg.Ingress {
		if !rule.Wait {
			continue
		}
		var hostPort int
		for _, r := range info.Ingress {
			if r.GuestPort == rule.Port {
				hostPort = r.HostPort
			}
		}
		if hostPort == 0 {
			continue
		}
		waitDeadline := time.Now().Add(30 * time.Second)
		for time.Now().Before(waitDeadline) {
			c, err := net.DialTimeout("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(hostPort)), 500*time.Millisecond)
			if err == nil {
				c.Close()
				break
			}
			time.Sleep(50 * time.Millisecond)
		}
	}

	meta, _ = loadMeta(name)
	meta.Ingress = info.Ingress
	_ = saveMeta(meta)
	ready = true
	return info.Ingress, nil
}

func stopNetd(name string) error {
	ownerPath := filepath.Join(vmDir(name), "netd-process.json")
	b, err := os.ReadFile(ownerPath)
	if os.IsNotExist(err) {
		b, err = os.ReadFile(filepath.Join(vmDir(name), "netd.json"))
	}
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	var info netdInfo
	if err := json.Unmarshal(b, &info); err != nil {
		return fmt.Errorf("read netd state: %w", err)
	}
	if err := signalProcess(info.PID, syscall.SIGTERM); err != nil {
		return fmt.Errorf("stop netd: %w", err)
	}
	if !waitStopped(info.PID, time.Second) {
		if err := killProcess(info.PID); err != nil {
			return fmt.Errorf("kill netd: %w", err)
		}
	}
	if err := os.Remove(filepath.Join(vmDir(name), "netd.json")); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := os.Remove(ownerPath); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}
