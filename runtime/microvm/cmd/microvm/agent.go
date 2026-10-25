package main

import (
	"bufio"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"time"
)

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

func fcAPI(sock string) *http.Client {
	tr := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: 2 * time.Second}).DialContext(ctx, "unix", sock)
		},
		MaxIdleConns: 2,
	}
	return &http.Client{Transport: tr, Timeout: 20 * time.Second}
}

func apiDo(c *http.Client, method, path string, body any) error {
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return err
		}
		rdr = strings.NewReader(string(b))
	}
	httpReq, err := http.NewRequest(method, "http://localhost"+path, rdr)
	if err != nil {
		return err
	}
	if body != nil {
		httpReq.Header.Set("Content-Type", "application/json")
	}
	res, err := c.Do(httpReq)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode >= 300 {
		b, _ := io.ReadAll(io.LimitReader(res.Body, 4096))
		return fmt.Errorf("%s %s: %s: %s", method, path, res.Status, strings.TrimSpace(string(b)))
	}
	return nil
}

func (v *vm) dial() error {
	c, err := net.DialTimeout("unix", v.Vsock, 250*time.Millisecond)
	if err != nil {
		return err
	}
	_ = c.SetDeadline(time.Now().Add(2 * time.Second))
	if _, err := fmt.Fprintf(c, "CONNECT %d\n", guestPort); err != nil {
		c.Close()
		return err
	}
	rd := bufio.NewReader(c)
	line, err := rd.ReadString('\n')
	if err != nil {
		c.Close()
		return err
	}
	if !strings.HasPrefix(line, "OK ") {
		c.Close()
		return fmt.Errorf("vsock handshake: %q", strings.TrimSpace(line))
	}
	_ = c.SetDeadline(time.Time{})
	v.conn, v.rd = c, rd
	return nil
}

func (v *vm) ping(timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for {
		if v.conn == nil {
			if err := v.dial(); err != nil {
				if time.Now().After(deadline) {
					return err
				}
				time.Sleep(3 * time.Millisecond)
				continue
			}
		}
		if _, _, _, err := v.execOnce([]string{"true"}, "", nil, "", 5*time.Second); err == nil {
			return nil
		}
		v.conn.Close()
		v.conn = nil
		if time.Now().After(deadline) {
			return fmt.Errorf("guest agent did not answer within %s", timeout)
		}
		time.Sleep(3 * time.Millisecond)
	}
}

func (v *vm) Exec(argv []string, cwd string, env map[string]string, user string, timeout time.Duration) (string, string, int, error) {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.conn == nil {
		if err := v.dial(); err != nil {
			return "", "", -1, err
		}
	}
	out, errb, code, err := v.execOnce(argv, cwd, env, user, timeout)
	if err != nil {
		v.conn.Close()
		v.conn = nil
		if derr := v.dial(); derr != nil {
			return "", "", -1, err
		}
		out, errb, code, err = v.execOnce(argv, cwd, env, user, timeout)
	}
	return out, errb, code, err
}

func (v *vm) execOnce(argv []string, cwd string, env map[string]string, user string, timeout time.Duration) (string, string, int, error) {
	v.seq++
	r := req{ID: v.seq, Cmd: argv, Cwd: cwd, Env: env, User: user, TimeoutMS: int(timeout.Milliseconds())}
	line, err := v.roundTrip(r, timeout+5*time.Second)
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

func (v *vm) roundTrip(r req, timeout time.Duration) (*resp, error) {
	b, _ := json.Marshal(r)
	if _, err := v.conn.Write(append(b, '\n')); err != nil {
		return nil, err
	}
	_ = v.conn.SetReadDeadline(time.Now().Add(timeout))
	line, err := v.rd.ReadBytes('\n')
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
func (v *vm) Configure(egress bool, ports []int) error {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.conn == nil {
		if err := v.dial(); err != nil {
			return err
		}
	}
	v.seq++
	r := req{ID: v.seq, Op: "configure", Egress: egress, IngressPorts: ports}
	out, err := v.roundTrip(r, 10*time.Second)
	if err != nil {
		return err
	}
	if out.Err != "" {
		return errors.New(out.Err)
	}
	return nil
}

// Probe checks the guest service, not the host proxy's always-open listener.
func (v *vm) Probe(port int) error {
	if port < 1 || port > 65535 {
		return fmt.Errorf("invalid guest TCP port")
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.conn == nil {
		if err := v.dial(); err != nil {
			return err
		}
	}
	v.seq++
	out, err := v.roundTrip(req{ID: v.seq, Op: "probe", Port: port}, 2*time.Second)
	if err != nil {
		return err
	}
	if out.Exit != 0 {
		return fmt.Errorf("guest TCP port %d is not ready", port)
	}
	return nil
}

// Put uploads a local directory into the guest.
func (v *vm) Put(dest, localDir, chown string) error {
	data, err := tarDir(localDir)
	if err != nil {
		return err
	}
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.conn == nil {
		if err := v.dial(); err != nil {
			return err
		}
	}
	v.seq++
	r := req{ID: v.seq, Op: "put", Dest: dest, Chown: chown, Tar: base64.StdEncoding.EncodeToString(data)}
	out, err := v.roundTrip(r, 5*time.Minute)
	if err != nil {
		return err
	}
	if out.Err != "" {
		return errors.New(out.Err)
	}
	return nil
}

// Get downloads guest paths (relative to cwd) and extracts them locally.
func (v *vm) Get(cwd string, paths []string, localDir string) error {
	v.mu.Lock()
	defer v.mu.Unlock()
	if v.conn == nil {
		if err := v.dial(); err != nil {
			return err
		}
	}
	v.seq++
	r := req{ID: v.seq, Op: "get", Cwd: cwd, Paths: paths}
	out, err := v.roundTrip(r, 5*time.Minute)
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
