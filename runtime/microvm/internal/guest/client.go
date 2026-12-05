// Package guest is the host-side client for the in-VM agent. It speaks
// newline-delimited JSON over virtio-vsock.
package guest

import (
	"bufio"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"strings"
	"sync"
	"time"
)

// Port is the vsock port the in-VM agent listens on.
const Port = 5000

type req struct {
	ID           int               `json:"id"`
	Op           string            `json:"op,omitempty"`
	Cmd          []string          `json:"cmd,omitempty"`
	Cwd          string            `json:"cwd,omitempty"`
	Env          map[string]string `json:"env,omitempty"`
	User         string            `json:"user,omitempty"`
	TimeoutMS    int               `json:"timeout_ms,omitempty"`
	Dest         string            `json:"dest,omitempty"`
	Paths        []string          `json:"paths,omitempty"`
	Tar          string            `json:"tar,omitempty"`
	UID          int               `json:"uid,omitempty"`
	GID          int               `json:"gid,omitempty"`
	Chown        string            `json:"chown,omitempty"`
	Egress       bool              `json:"egress,omitempty"`
	IngressPorts []int             `json:"ingress_ports,omitempty"`
	Port         int               `json:"port,omitempty"`
}

type resp struct {
	ID     int    `json:"id"`
	Stdout string `json:"stdout,omitempty"`
	Stderr string `json:"stderr,omitempty"`
	Exit   int    `json:"exit"`
	Err    string `json:"err,omitempty"`
	DurMS  int64  `json:"dur_ms"`
	Tar    string `json:"tar,omitempty"`
}

// Client is a vsock connection to one guest agent. A Client is safe for
// sequential use; each sandbox operation creates its own Client.
type Client struct {
	vsock string

	mu   sync.Mutex
	conn net.Conn
	rd   *bufio.Reader
	seq  int
}

func New(vsock string) *Client { return &Client{vsock: vsock} }

func (c *Client) Close() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.closeConn()
}

func (c *Client) closeConn() {
	if c.conn != nil {
		_ = c.conn.Close()
	}
	c.conn, c.rd = nil, nil
}

// WaitReady retries until the guest agent answers a noop exec.
func (c *Client) WaitReady(timeout time.Duration) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	deadline := time.Now().Add(timeout)
	for {
		if c.conn == nil {
			if err := c.dial(); err != nil {
				if time.Now().After(deadline) {
					return err
				}
				time.Sleep(3 * time.Millisecond)
				continue
			}
		}
		if _, _, _, err := c.execOnce([]string{"true"}, "", nil, "", 5*time.Second); err == nil {
			return nil
		}
		c.closeConn()
		if time.Now().After(deadline) {
			return fmt.Errorf("guest agent did not answer within %s", timeout)
		}
		time.Sleep(3 * time.Millisecond)
	}
}

func (c *Client) dial() error {
	conn, err := net.DialTimeout("unix", c.vsock, 250*time.Millisecond)
	if err != nil {
		return err
	}
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))
	if _, err := fmt.Fprintf(conn, "CONNECT %d\n", Port); err != nil {
		conn.Close()
		return err
	}
	rd := bufio.NewReader(conn)
	line, err := rd.ReadString('\n')
	if err != nil {
		conn.Close()
		return err
	}
	if !strings.HasPrefix(line, "OK ") {
		conn.Close()
		return fmt.Errorf("vsock handshake: %q", strings.TrimSpace(line))
	}
	_ = conn.SetDeadline(time.Time{})
	c.conn, c.rd = conn, rd
	return nil
}

// Exec runs argv inside the guest and returns stdout, stderr, and the exit code.
func (c *Client) Exec(argv []string, cwd string, env map[string]string, user string, timeout time.Duration) (string, string, int, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.conn == nil {
		if err := c.dial(); err != nil {
			return "", "", -1, err
		}
	}
	out, errb, code, err := c.execOnce(argv, cwd, env, user, timeout)
	if err != nil {
		c.closeConn()
		if derr := c.dial(); derr != nil {
			return "", "", -1, err
		}
		out, errb, code, err = c.execOnce(argv, cwd, env, user, timeout)
	}
	return out, errb, code, err
}

func (c *Client) execOnce(argv []string, cwd string, env map[string]string, user string, timeout time.Duration) (string, string, int, error) {
	c.seq++
	r := req{ID: c.seq, Cmd: argv, Cwd: cwd, Env: env, User: user, TimeoutMS: int(timeout.Milliseconds())}
	line, err := c.roundTrip(r, timeout+5*time.Second)
	if err != nil {
		return "", "", -1, err
	}
	out, _ := base64.StdEncoding.DecodeString(line.Stdout)
	errb, _ := base64.StdEncoding.DecodeString(line.Stderr)
	if line.Err != "" && line.Exit == -1 {
		return string(out), string(errb), line.Exit, errors.New(line.Err)
	}
	return string(out), string(errb), line.Exit, nil
}

func (c *Client) roundTrip(r req, timeout time.Duration) (*resp, error) {
	b, _ := json.Marshal(r)
	if _, err := c.conn.Write(append(b, '\n')); err != nil {
		return nil, err
	}
	_ = c.conn.SetReadDeadline(time.Now().Add(timeout))
	line, err := c.rd.ReadBytes('\n')
	if err != nil {
		return nil, err
	}
	var out resp
	if err := json.Unmarshal(line, &out); err != nil {
		return nil, fmt.Errorf("decode response: %w", err)
	}
	return &out, nil
}

// Configure enables the guest network shims for this sandbox.
func (c *Client) Configure(egress bool, ports []int) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ensure(); err != nil {
		return err
	}
	c.seq++
	out, err := c.roundTrip(req{ID: c.seq, Op: "configure", Egress: egress, IngressPorts: ports}, 10*time.Second)
	if err != nil {
		return err
	}
	if out.Err != "" {
		return errors.New(out.Err)
	}
	return nil
}

// Probe checks the guest service, not the host proxy's always-open listener.
func (c *Client) Probe(port int) error {
	if port < 1 || port > 65535 {
		return fmt.Errorf("invalid guest TCP port")
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ensure(); err != nil {
		return err
	}
	c.seq++
	out, err := c.roundTrip(req{ID: c.seq, Op: "probe", Port: port}, 2*time.Second)
	if err != nil {
		return err
	}
	if out.Exit != 0 {
		return fmt.Errorf("guest TCP port %d is not ready", port)
	}
	return nil
}

// Put uploads a local directory into the guest.
func (c *Client) Put(dest, localDir, chown string) error {
	data, err := tarDir(localDir)
	if err != nil {
		return err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ensure(); err != nil {
		return err
	}
	c.seq++
	out, err := c.roundTrip(req{ID: c.seq, Op: "put", Dest: dest, Chown: chown, Tar: base64.StdEncoding.EncodeToString(data)}, 5*time.Minute)
	if err != nil {
		return err
	}
	if out.Err != "" {
		return errors.New(out.Err)
	}
	return nil
}

// Get downloads guest paths (relative to cwd) and extracts them locally.
func (c *Client) Get(cwd string, paths []string, localDir string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ensure(); err != nil {
		return err
	}
	c.seq++
	out, err := c.roundTrip(req{ID: c.seq, Op: "get", Cwd: cwd, Paths: paths}, 5*time.Minute)
	if err != nil {
		return err
	}
	if out.Err != "" {
		return errors.New(out.Err)
	}
	data, err := base64.StdEncoding.DecodeString(out.Tar)
	if err != nil {
		return err
	}
	return extractTarBytes(data, localDir)
}

func (c *Client) ensure() error {
	if c.conn == nil {
		return c.dial()
	}
	return nil
}
