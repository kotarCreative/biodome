package sandbox

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
)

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
