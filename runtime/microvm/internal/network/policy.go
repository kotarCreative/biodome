// Package network implements the per-sandbox egress policy and the netd
// process that owns the host-side listeners.
package network

import (
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

type egressRule struct {
	host string
	port int
	ip   net.IP
	cidr *net.IPNet
}

type policy struct {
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

func parsePolicy(entries []string, logPath string) (*policy, error) {
	p := &policy{logPath: logPath}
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
func (p *policy) decide(host string, port int) ([]net.IP, string) {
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

func (p *policy) dial(host string, port int) (net.Conn, error) {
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

func (p *policy) record(host string, port int, allowed bool, reason string) {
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
