// Command microvm is a thin CLI over the sandbox runtime.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/kotarCreative/biodome/runtime/microvm/internal/host"
	"github.com/kotarCreative/biodome/runtime/microvm/internal/sandbox"
)

func die(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintf(os.Stderr, `microvm - Firecracker sandbox runtime

usage:
  microvm create <name> [--mem MiB] [--vcpu N] [--network policy.json]
  microvm create <name> --image <image>          fork from a baked image
  microvm exec <name> [--user U] [--cwd DIR] [--env K=V] [--env-from-host K=VAR] -- <cmd...>
  microvm probe <name> --port P                check guest TCP readiness
  microvm shell <name>
  microvm snapshot <name> [--out DIR]
  microvm fork <name> --snapshot DIR
  microvm push <name> <localDir> [--dest DIR] [--chown USER]
  microvm pull <name> <remotePath> <localDir>
  microvm image import --docker <ref> [--name N] [--mem MiB] [--vcpu N]
  microvm image ls
  microvm image rm <name>
  microvm ports <name> [--json]
  microvm policy <name>
  microvm agent-hash
  microvm ls [--json]
  microvm rm <name>
`)
}

// arg parsing helpers -------------------------------------------------------

func takeFlag(args []string, name string) (string, bool) {
	for i, a := range args {
		if a == name && i+1 < len(args) {
			return args[i+1], true
		}
	}
	return "", false
}

func allFlags(args []string, name string) []string {
	var out []string
	for i, a := range args {
		if a == name && i+1 < len(args) {
			out = append(out, args[i+1])
		}
	}
	return out
}

func positional(args []string) []string {
	var out []string
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--" {
			break
		}
		if strings.HasPrefix(a, "--") {
			i++ // skip value
			continue
		}
		out = append(out, a)
	}
	return out
}

func hasFlag(args []string, name string) bool {
	for _, a := range args {
		if a == name {
			return true
		}
	}
	return false
}

func intFlag(args []string, name string, def int) int {
	if s, ok := takeFlag(args, name); ok {
		if n, err := strconv.Atoi(s); err == nil {
			return n
		}
	}
	return def
}

var environmentName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

func envPairs(args []string) (map[string]string, error) {
	// Guest command flags after -- are never runtime options.
	for i, arg := range args {
		if arg == "--" {
			args = args[:i]
			break
		}
	}
	env := map[string]string{}
	for _, kv := range allFlags(args, "--env") {
		if i := strings.IndexByte(kv, '='); i > 0 {
			env[kv[:i]] = kv[i+1:]
		}
	}
	for _, ref := range allFlags(args, "--env-from-host") {
		key, source, ok := strings.Cut(ref, "=")
		if !ok {
			source = key
		}
		if !environmentName.MatchString(key) || !environmentName.MatchString(source) {
			return nil, fmt.Errorf("invalid environment reference name")
		}
		value, exists := os.LookupEnv(source)
		if !exists {
			return nil, fmt.Errorf("environment reference %q is not set", source)
		}
		env[key] = value
	}
	return env, nil
}

func commandAfterDash(args []string) []string {
	for i, a := range args {
		if a == "--" {
			return args[i+1:]
		}
	}
	return nil
}

// output helpers ------------------------------------------------------------

func printJSON(v any) {
	b, err := json.Marshal(v)
	if err != nil {
		die(err)
	}
	fmt.Println(string(b))
}

// commands ------------------------------------------------------------------

func cmdShell(rt *sandbox.Runtime, name string) error {
	if _, _, _, err := rt.Exec(name, []string{"true"}, "", "", nil, 5*time.Second); err != nil {
		return err
	}
	fmt.Printf("connected to %s; Ctrl-D to exit\n", name)
	for {
		fmt.Print("$ ")
		var line string
		if _, err := fmt.Scanln(&line); err != nil {
			return nil
		}
		out, errb, _, err := rt.Exec(name, []string{"sh", "-c", line}, "", "/workspace", nil, 5*time.Minute)
		if err != nil {
			fmt.Println(err)
			continue
		}
		fmt.Print(out)
		fmt.Print(errb)
	}
}

func main() {
	cfg := host.FromEnv()
	rt := sandbox.New(cfg)

	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	cmd, args := os.Args[1], os.Args[2:]

	switch cmd {
	case "create":
		p := positional(args)
		if len(p) < 1 {
			usage()
			os.Exit(2)
		}
		image, _ := takeFlag(args, "--image")
		network, _ := takeFlag(args, "--network")
		res, err := rt.Create(p[0], intFlag(args, "--mem", 0), intFlag(args, "--vcpu", 0), image, network)
		die(err)
		printJSON(res)
	case "exec":
		p := positional(args)
		if len(p) < 1 || commandAfterDash(args) == nil {
			usage()
			os.Exit(2)
		}
		user, _ := takeFlag(args, "--user")
		cwd, _ := takeFlag(args, "--cwd")
		ms, _ := takeFlag(args, "--timeout-ms")
		timeout := 30 * time.Minute
		if ms != "" {
			if n, err := strconv.Atoi(ms); err == nil {
				timeout = time.Duration(n) * time.Millisecond
			}
		}
		env, err := envPairs(args)
		die(err)
		out, errb, code, err := rt.Exec(p[0], commandAfterDash(args), user, cwd, env, timeout)
		die(err)
		fmt.Print(out)
		if errb != "" {
			fmt.Fprint(os.Stderr, errb)
		}
		if code != 0 {
			os.Exit(code)
		}
	case "probe":
		p := positional(args)
		if len(p) < 1 {
			die(fmt.Errorf("probe requires a sandbox"))
		}
		die(rt.Probe(p[0], intFlag(args, "--port", 0)))
	case "shell":
		p := positional(args)
		die(cmdShell(rt, p[0]))
	case "snapshot":
		p := positional(args)
		out, _ := takeFlag(args, "--out")
		res, err := rt.Snapshot(p[0], out)
		die(err)
		printJSON(res)
	case "fork":
		p := positional(args)
		snap, ok := takeFlag(args, "--snapshot")
		if !ok {
			die(fmt.Errorf("fork requires --snapshot DIR"))
		}
		res, err := rt.Fork(p[0], snap)
		die(err)
		printJSON(res)
	case "push":
		p := positional(args)
		if len(p) < 2 {
			usage()
			os.Exit(2)
		}
		dest, _ := takeFlag(args, "--dest")
		chown, _ := takeFlag(args, "--chown")
		die(rt.Push(p[0], p[1], dest, chown))
		if dest == "" {
			dest = "/workspace"
		}
		printJSON(struct {
			Pushed string `json:"pushed"`
			Dest   string `json:"dest"`
		}{p[1], dest})
	case "pull":
		p := positional(args)
		if len(p) < 3 {
			usage()
			os.Exit(2)
		}
		die(rt.Pull(p[0], p[1], p[2]))
		printJSON(struct {
			Pulled string `json:"pulled"`
			Local  string `json:"local"`
		}{p[1], p[2]})
	case "image":
		if len(args) < 1 {
			usage()
			os.Exit(2)
		}
		rest := args[1:]
		switch args[0] {
		case "import":
			ref, ok := takeFlag(rest, "--docker")
			if !ok {
				die(fmt.Errorf("image import requires --docker <ref>"))
			}
			name, _ := takeFlag(rest, "--name")
			die(rt.ImageImport(ref, name, intFlag(rest, "--mem", 0), intFlag(rest, "--vcpu", 2)))
		case "ls":
			images, err := rt.Images()
			die(err)
			for _, m := range images {
				fmt.Printf("%-28s %6d MiB  %s\n", m.Name, m.MemMiB, m.Docker)
			}
		case "rm":
			if len(rest) < 1 {
				die(fmt.Errorf("image rm requires a name"))
			}
			die(rt.ImageRemove(rest[0]))
		default:
			usage()
			os.Exit(2)
		}
	case "ports":
		p := positional(args)
		ingress, err := rt.Ports(p[0])
		die(err)
		if hasFlag(args, "--json") {
			printJSON(ingress)
			return
		}
		for _, r := range ingress {
			fmt.Printf("%s:%d -> guest:%d\n", r.Bind, r.HostPort, r.GuestPort)
		}
	case "policy":
		p := positional(args)
		network, err := rt.Policy(p[0])
		die(err)
		b, err := json.MarshalIndent(network, "", "  ")
		die(err)
		fmt.Println(string(b))
	case "netd":
		sandboxName, _ := takeFlag(args, "--sandbox")
		die(rt.ServeNetd(sandboxName))
	case "ls":
		entries, err := rt.Ls()
		die(err)
		if entries == nil {
			entries = []sandbox.SandboxInfo{}
		}
		if hasFlag(args, "--json") {
			printJSON(entries)
			return
		}
		for _, m := range entries {
			fmt.Printf("%-28s %-8s %4d MiB  %2d vcpu  ready=%dms  %s\n", m.Name, m.Status, m.MemMiB, m.VCPUs, m.ReadyMs, m.Image)
		}
	case "rm":
		p := positional(args)
		die(rt.Remove(p[0]))
	case "version":
		fmt.Println("microvm 0.1.0")
	case "agent-hash":
		hash, err := sandbox.AgentHash(cfg)
		die(err)
		fmt.Println(hash)
	case "stat":
		stat, err := rt.Stat()
		die(err)
		printJSON(stat)
	case "bench-exec":
		p := positional(args)
		res, err := rt.BenchExec(p[0], intFlag(args, "--n", 200))
		die(err)
		printJSON(res)
	default:
		usage()
		os.Exit(2)
	}
}
