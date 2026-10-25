package main

import (
	"bufio"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func processAlive(pid int) bool {
	if pid <= 1 || syscall.Kill(pid, 0) != nil {
		return false
	}
	// A child may be dead but not yet reaped by its parent.
	if stat, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat")); err == nil {
		if end := strings.LastIndexByte(string(stat), ')'); end >= 0 && len(stat) > end+2 && stat[end+2] == 'Z' {
			return false
		}
	}
	return true
}

func signalProcess(pid int, signal syscall.Signal) error {
	if pid <= 1 {
		return fmt.Errorf("refusing to signal invalid pid %d", pid)
	}
	err := syscall.Kill(pid, signal)
	if errors.Is(err, syscall.ESRCH) {
		return nil
	}
	return err
}

func waitStopped(pid int, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for processAlive(pid) {
		if time.Now().After(deadline) {
			return false
		}
		time.Sleep(5 * time.Millisecond)
	}
	return true
}

func killProcess(pid int) error {
	if err := signalProcess(pid, syscall.SIGKILL); err != nil {
		return err
	}
	if !waitStopped(pid, time.Second) {
		return fmt.Errorf("process %d did not stop", pid)
	}
	return nil
}

func percentiles(d []time.Duration) (min, p50, p95, max time.Duration) {
	if len(d) == 0 {
		return
	}
	sort.Slice(d, func(i, j int) bool { return d[i] < d[j] })
	at := func(q float64) time.Duration {
		return d[int(q*float64(len(d)-1))]
	}
	return d[0], at(0.50), at(0.95), d[len(d)-1]
}

func micros(d time.Duration) int64 { return d.Microseconds() }

func cmdBenchExec(name string, n int) error {
	v, err := attach(name)
	if err != nil {
		return err
	}
	if _, _, _, err := v.Exec([]string{"true"}, "", nil, "", 5*time.Second); err != nil {
		return err
	}
	noop := make([]time.Duration, n)
	write := make([]time.Duration, n)
	for i := 0; i < n; i++ {
		t0 := time.Now()
		if _, _, code, err := v.Exec([]string{"true"}, "", nil, "", 5*time.Second); err != nil || code != 0 {
			return fmt.Errorf("noop exec failed: %v", err)
		}
		noop[i] = time.Since(t0)

		t0 = time.Now()
		out, _, code, err := v.Exec([]string{"sh", "-c", fmt.Sprintf("echo %d > /workspace/f%d && cat /workspace/f%d", i, i%8, i%8)}, "/workspace", nil, "", 5*time.Second)
		if err != nil || code != 0 || out != strconv.Itoa(i)+"\n" {
			return fmt.Errorf("write exec failed: %v code=%d out=%q", err, code, out)
		}
		write[i] = time.Since(t0)
	}
	nmin, np50, np95, nmax := percentiles(noop)
	wmin, wp50, wp95, wmax := percentiles(write)
	fmt.Printf("{\"n\":%d,\"noop_us\":{\"min\":%d,\"p50\":%d,\"p95\":%d,\"max\":%d},\"write_us\":{\"min\":%d,\"p50\":%d,\"p95\":%d,\"max\":%d}}\n",
		n, micros(nmin), micros(np50), micros(np95), micros(nmax),
		micros(wmin), micros(wp50), micros(wp95), micros(wmax))
	return nil
}

func procRSS(pid int) (rssKB, pssKB int64) {
	f, err := os.Open(filepath.Join("/proc", strconv.Itoa(pid), "smaps_rollup"))
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := sc.Text()
		var v int64
		if _, err := fmt.Sscanf(line, "Rss: %d kB", &v); err == nil {
			rssKB = v
			continue
		}
		if _, err := fmt.Sscanf(line, "Pss: %d kB", &v); err == nil {
			pssKB = v
		}
	}
	return
}

func cmdStat() error {
	entries, err := os.ReadDir(cfg.home)
	if err != nil {
		return err
	}
	var totalRSS, totalPSS int64
	var running int
	rows := []string{}
	for _, e := range entries {
		if e.Name() == "images" {
			continue
		}
		m, err := loadMeta(e.Name())
		if err != nil || !processAlive(m.PID) {
			continue
		}
		rss, pss := procRSS(m.PID)
		totalRSS += rss
		totalPSS += pss
		running++
		rows = append(rows, fmt.Sprintf("{\"name\":%q,\"rss_kb\":%d,\"pss_kb\":%d}", m.Name, rss, pss))
	}
	fmt.Printf("{\"running\":%d,\"total_rss_kb\":%d,\"total_pss_kb\":%d,\"vms\":[%s]}\n",
		running, totalRSS, totalPSS, joinStrings(rows))
	return nil
}

func joinStrings(parts []string) string {
	out := ""
	for i, p := range parts {
		if i > 0 {
			out += ","
		}
		out += p
	}
	return out
}
