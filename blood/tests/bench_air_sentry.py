#!/usr/bin/env python3
"""Air Sentry QA benchmark: untouched sequential smoke vs three forks.

Stages a fresh disposable checkout with `stage_project`, generates disjoint
benchmark copies of the real smoke script and three staged actions, validates
plans, prepares once via `BIODOME_TEMPLATE=...`, then alternates sequential and
parallel trials with report/PNG equality checks. Fresh private state lives under
--work-parent ($HOME); TMPDIR stays <=20 chars and /tmp is never assumed.
"""
from __future__ import annotations
import argparse, hashlib, importlib.util, json, os, re, secrets, shutil, signal
import stat, statistics, struct, subprocess, sys, threading, time, tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "examples/air-sentry/biodome.toml"
BENCHMARK_DIR = ROOT / "examples/air-sentry/benchmark"
AIR_SENTRY_TEST = ROOT / "tests/air_sentry.py"
DEFAULT_BINARY = ROOT / "bin/biodome"
TARGET, PROFILE, BASE_URL = "sandbox", "qa", "http://localhost:5173"
OUTPUTS = [".biodome-build/qa/report.json", ".biodome-build/qa/desktop.png", ".biodome-build/qa/mobile.png"]
ARTIFACTS = {"report.json", "desktop.png", "mobile.png"}
PNG_SIZE = {"desktop.png": (1440, 844), "mobile.png": (390, 844)}
SMOKE = {"command": ["node", ".biodome/scripts/smoke.mjs"], "profile": PROFILE, "baseUrl": BASE_URL,
         "outputs": OUTPUTS, "requires": ["web"], "timeout": "10m", "cleanup": "always"}
REFERENCE_DEFAULT = "/tmp/opencode/ts-go-airsentry/results/warm1"
class BenchmarkError(RuntimeError):
    pass
def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
def _load_stage_project():
    old, sys.argv = sys.argv, [str(AIR_SENTRY_TEST)]  # air_sentry parses argv at import
    try:
        return _module("air_sentry_bench_helpers", AIR_SENTRY_TEST).stage_project
    finally:
        sys.argv = old
SPLIT = _module("air_sentry_bench_split", BENCHMARK_DIR / "split_smoke.py")
STAGE_PROJECT = _load_stage_project()
def _run(command, cwd, env, timeout, label):
    started = time.perf_counter()
    proc = subprocess.Popen([str(x) for x in command], cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        out, err = proc.communicate()
        raise BenchmarkError(f"{label} timed out after {timeout}s\n{out[-2000:]}\n{err[-2000:]}")
    if proc.returncode != 0:
        raise BenchmarkError(f"{label} exited {proc.returncode}\ncmd: {' '.join(map(str, command))}\n{out[-4000:]}\n{err[-4000:]}")
    return {"command": [str(x) for x in command], "exit": proc.returncode, "wall_ms": (time.perf_counter() - started) * 1000.0, "stdout": out, "stderr": err}
def _work_root(parent):
    parent = Path(parent).expanduser().resolve()
    if not parent.is_dir() or not os.access(parent, os.W_OK): raise BenchmarkError(f"--work-parent is not writable: {parent}")
    room = 20 - len(str(parent)) - 1  # biodome-images requires TMPDIR <= 20 chars
    if room < 4: raise BenchmarkError(f"--work-parent is too long for TMPDIR <= 20: {parent}")
    size = min(8, room)
    for _ in range(128):
        root = parent / ("bd" + secrets.token_hex(4)[: size - 2])
        try: root.mkdir(mode=0o700)
        except FileExistsError: continue
        os.chmod(root, 0o700)
        (root / "m").mkdir(mode=0o700)
        return root
    raise BenchmarkError("cannot allocate fresh work directory")
def _env_for(root):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("BIODOME_", "CONVEX_")) or key in {"VITE_CONVEX_URL", "VITE_APP_ENV"}:
            env.pop(key, None)  # removes any inherited BIODOME_TEMPLATE
    env.update(TMPDIR=str(root), MICROVM_HOME=str(root / "m"))
    return env
def _add_actions(text):
    if any(f"[actions.{SPLIT.ACTION_NAMES[g]}]" in text for g in SPLIT.GROUPS):
        raise BenchmarkError("staged TOML already contains benchmark actions")
    blocks = []
    for g in SPLIT.GROUPS:
        a, s, o = SPLIT.ACTION_NAMES[g], SPLIT.SCRIPT_PATHS[g], SPLIT.GROUP_OUTPUTS[g]
        blocks.append(f'[actions.{a}]\ncommand = ["node", "{s}"]\nprofile = "{PROFILE}"\n'
                      f'baseUrl = "{BASE_URL}"\noutputs = {json.dumps(o)}\nrequires = ["web"]\n'
                      f'timeout = "10m"\ncleanup = "always"\n')
    combined = text.rstrip("\n") + "\n\n" + "\n".join(blocks) + "\n"
    if any(tomllib.loads(combined)["actions"]["smoke"].get(k) != v for k, v in SMOKE.items()):
        raise BenchmarkError("base smoke action differs from fixture")
    return combined
def _stage(source, root):
    checkout = root / "c"
    STAGE_PROJECT(source, FIXTURE, checkout)
    smoke = checkout / ".biodome/scripts/smoke.mjs"
    if smoke.read_bytes() != (source / ".biodome/scripts/smoke.mjs").read_bytes():
        raise BenchmarkError("staged smoke.mjs was modified")
    source_text = smoke.read_text(encoding="utf-8")
    gen = SPLIT.split_source(source_text)
    manifest = gen["manifest"]
    for rel, content in gen["scripts"].items():
        path = checkout / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if path.read_text(encoding="utf-8") != content:
            raise BenchmarkError(f"generated script mismatch: {rel}")
    (checkout / ".biodome/benchmark-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    toml_path = checkout / ".biodome/biodome.toml"
    toml_path.write_text(_add_actions(toml_path.read_text(encoding="utf-8")))
    doc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    if any(doc["actions"]["smoke"].get(k) != v for k, v in SMOKE.items()):
        raise BenchmarkError("staged smoke action differs from fixture")
    for g in SPLIT.GROUPS:
        a = SPLIT.ACTION_NAMES[g]
        expected = {"command": ["node", SPLIT.SCRIPT_PATHS[g]], "profile": PROFILE, "baseUrl": BASE_URL,
                    "outputs": SPLIT.GROUP_OUTPUTS[g], "requires": ["web"], "timeout": "10m", "cleanup": "always"}
        if any(doc["actions"][a].get(k) != v for k, v in expected.items()):
            raise BenchmarkError(f"staged action {a} differs from fixture")
    node = shutil.which("node")
    if node:
        for rel in [".biodome/scripts/smoke.mjs", *SPLIT.SCRIPT_PATHS.values()]:
            check = subprocess.run([node, "--check", str(checkout / rel)], cwd=str(checkout), capture_output=True, text=True, timeout=30)
            if check.returncode: raise BenchmarkError(f"JS syntax error in {rel}: {check.stderr.strip()}")
    return checkout, manifest
def _validate_plans(binary, checkout, env, timeout):
    _run([binary, "validate", ".biodome/biodome.toml"], checkout, env, timeout, "validate")
    for action in ["smoke", *(SPLIT.ACTION_NAMES[g] for g in SPLIT.GROUPS)]:
        plan = json.loads(_run([binary, "resolve", ".biodome/biodome.toml", "--target", TARGET, "--action", action], checkout, env, timeout, f"resolve {action}")["stdout"])
        expected = OUTPUTS if action == "smoke" else SPLIT.GROUP_OUTPUTS[next(g for g in SPLIT.GROUPS if SPLIT.ACTION_NAMES[g] == action)]
        if (plan.get("target"), plan.get("runtime"), plan.get("profile"), plan.get("outputs"), plan.get("requires")) != (TARGET, "firecracker", PROFILE, expected, ["web"]):
            raise BenchmarkError(f"unexpected resolved plan for {action}: {plan}")
def _prepare(binary, checkout, env, root, timeout):
    res = _run([binary, "prepare", TARGET, "--profile", PROFILE], checkout, env, timeout, "prepare")
    lines = [line.strip() for line in res["stdout"].splitlines() if line.strip()]
    if not lines or not lines[-1].startswith("BIODOME_TEMPLATE="):
        raise BenchmarkError("prepare did not end with BIODOME_TEMPLATE=/absolute/path\n"
                             f"{res['stdout'][-3000:]}\n{res['stderr'][-3000:]}")
    template = lines[-1].split("=", 1)[1]
    path = Path(template)
    if not template.startswith("/") or not path.is_dir() or not path.resolve().is_relative_to(root.resolve()):
        raise BenchmarkError(f"invalid or inherited BIODOME_TEMPLATE path: {template!r}")
    identity = json.loads((path / "identity.json").read_text(encoding="utf-8"))
    resources = {"mem_mib": identity.get("mem_mib"), "vcpus": identity.get("vcpus"), "image_id": identity.get("digest")}
    return template, res["wall_ms"], resources
def _snapshot(checkout):
    found, base = {}, checkout / ".biodome-build"
    if base.is_dir():
        for dirpath, _dirs, names in os.walk(base):
            for name in names:
                if name in ARTIFACTS:
                    path = Path(dirpath) / name
                    try: st = path.lstat()
                    except FileNotFoundError: continue
                    if stat.S_ISREG(st.st_mode): found[str(path)] = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return found
def _changed(checkout, before):
    after = _snapshot(checkout)
    return sorted(Path(p) for p, fp in after.items() if before.get(p) != fp)
def _report(path, names, label, counts=None):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkError(f"{label}: cannot read report: {exc}") from exc
    if data.get("status") != "passed" or not isinstance(data.get("checks"), list):
        raise BenchmarkError(f"{label}: report failed/invalid")
    pairs = []
    for check in data["checks"]:
        if not isinstance(check, dict) or not isinstance(check.get("name"), str) or check.get("status") != "passed":
            raise BenchmarkError(f"{label}: failed/invalid check: {check!r}")
        if counts and check["name"] == "unit tests":
            m = re.search(r"Tests\s+(\d+)\s+passed", str(check.get("evidence", "")))
            if not m or int(m.group(1)) != counts["unit_tests_passed"]:
                raise BenchmarkError(f"{label}: unit test count mismatch: {m.group(0) if m else 'missing'}")
        if counts and check["name"] == "auth-page large-font regression":
            m = re.search(r'"cases":\s*(\d+)', str(check.get("evidence", "")))
            if not m or int(m.group(1)) != counts["large_font_cases"]:
                raise BenchmarkError(f"{label}: large-font case count mismatch: {m.group(0) if m else 'missing'}")
        pairs.append((check["name"], check["status"]))
    if [n for n, _ in pairs] != list(names):
        raise BenchmarkError(f"{label}: check names differ: {[n for n, _ in pairs]} != {list(names)}")
    try:
        start = datetime.fromisoformat(data["startedAt"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(data["finishedAt"].replace("Z", "+00:00"))
        ms = round((end - start).total_seconds() * 1000, 2)
    except (KeyError, TypeError, ValueError): ms = None
    return pairs, ms
def _png(path):
    data = path.read_bytes()
    if len(data) < 1024 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR" \
            or int.from_bytes(data[8:12], "big") != 13:
        raise BenchmarkError(f"{path}: invalid PNG header")
    width, height = struct.unpack(">II", data[16:24])
    if (width, height) != PNG_SIZE[path.name]:
        raise BenchmarkError(f"{path}: unexpected PNG size {width}x{height}")
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "width": width, "height": height, "_data": data}
def _pngs(files, label):
    if len(files) != 2 or {p.name for p in files} != set(PNG_SIZE): raise BenchmarkError(f"{label}: expected desktop.png and mobile.png, got {[p.name for p in files]}")
    return {name: _png(next(p for p in files if p.name == name)) for name in PNG_SIZE}
def _artifacts(mode, checkout, before, manifest, label, counts):
    changed = _changed(checkout, before)
    reports = [p for p in changed if p.name == "report.json"]
    pngs = [p for p in changed if p.name in PNG_SIZE]
    expected_reports = 1 if mode == "sequential" else len(SPLIT.GROUPS)
    if len(reports) != expected_reports or len(pngs) != 2:
        raise BenchmarkError(f"{label}: expected {expected_reports} report(s)/2 PNGs; reports={reports}, pngs={pngs}")
    if mode == "sequential":
        pairs, ms = _report(reports[0], manifest["checks"], label, counts)
        return {"checks": pairs, "script_ms": ms, "pngs": _pngs(pngs, label)}
    groups = {g["name"]: g for g in manifest["groups"]}
    found, by_name = {}, {}
    for path in reports:
        data = json.loads(path.read_text(encoding="utf-8"))
        names = [c.get("name") if isinstance(c, dict) else None for c in data.get("checks", [])]
        matches = [g for g, entry in groups.items() if names == entry["check_names"]]
        if len(matches) != 1 or matches[0] in found: raise BenchmarkError(f"{label}: report does not match one group: {names}")
        group = matches[0]
        pairs, ms = _report(path, groups[group]["check_names"], f"{label}/{group}", counts)
        if any(name in by_name for name, _ in pairs): raise BenchmarkError(f"{label}: duplicate check across groups")
        found[group] = {"checks": pairs, "script_ms": ms}
        by_name.update(pairs)
    if set(found) != set(groups): raise BenchmarkError(f"{label}: missing groups {sorted(set(groups) - set(found))}")
    aggregate = [(name, by_name.get(name)) for name in manifest["checks"]]
    if any(status is None for _, status in aggregate): raise BenchmarkError(f"{label}: incomplete parallel check coverage")
    return {"checks": aggregate, "groups": found, "pngs": _pngs(pngs, label)}
def _assert_same(seq, par, baseline, label):
    if seq["checks"] != par["checks"]: raise BenchmarkError(f"{label}: sequential/parallel checks differ")
    if baseline and seq["checks"] != baseline["checks"]: raise BenchmarkError(f"{label}: checks differ from baseline")
    for name in PNG_SIZE:
        if seq["pngs"][name]["_data"] != par["pngs"][name]["_data"]:
            raise BenchmarkError(f"{label}: {name} differs between sequential and parallel")
        if baseline and seq["pngs"][name]["_data"] != baseline["pngs"][name]["_data"]:
            raise BenchmarkError(f"{label}: {name} differs from baseline")
    return baseline or {"checks": seq["checks"], "pngs": seq["pngs"]}
def _reference(path, manifest):
    path = Path(path)
    if not (path / "report.json").is_file() and (path / "artifacts/report.json").is_file():
        path = path / "artifacts"
    report_path = path / "report.json"
    if not report_path.is_file(): raise BenchmarkError(f"missing reference report: {report_path}")
    data = json.loads(report_path.read_text(encoding="utf-8"))
    unit = font = None
    for check in data.get("checks", []):
        ev = check.get("evidence", "") if isinstance(check, dict) else ""
        if not isinstance(ev, str): continue
        if check.get("name") == "unit tests" and (m := re.search(r"Tests\s+(\d+)\s+passed", ev)): unit = int(m.group(1))
        if check.get("name") == "auth-page large-font regression" and (m := re.search(r'"cases":\s*(\d+)', ev)): font = int(m.group(1))
    if unit is None or font is None: raise BenchmarkError("reference report lacks unit-test/font-case counts")
    counts = {"unit_tests_passed": unit, "large_font_cases": font}
    pairs, _ = _report(report_path, manifest["checks"], "reference", counts)
    pngs = {name: _png(path / name) for name in PNG_SIZE}
    return {"path": str(path.resolve()), "checks": pairs, "counts": counts, "pngs": pngs}
def _assert_reference(sequential, reference, label):
    if sequential["checks"] != reference["checks"]:
        raise BenchmarkError(f"{label}: checks differ from reference evidence")
    for name in PNG_SIZE:
        if sequential["pngs"][name]["_data"] != reference["pngs"][name]["_data"]:
            raise BenchmarkError(f"{label}: {name} differs from reference evidence")
def _trial(mode, binary, checkout, env, timeout, manifest, native, actions, counts):
    before = _snapshot(checkout)
    if mode == "sequential":
        res = _run([binary, "run", "smoke", "--target", TARGET, "--profile", PROFILE],
                   checkout, env, timeout, "run smoke")
        art = _artifacts("sequential", checkout, before, manifest, "sequential", counts)
        script = art["script_ms"]
        return {"kind": "sequential", "exit_code": res["exit"], "wall_ms": round(res["wall_ms"], 2),
                "script_ms": script, "non_script_ms": round(res["wall_ms"] - script, 2) if script is not None else None,
                "checks": art["checks"], "pngs": art["pngs"]}
    if native:
        cmd = [binary, "parallel", *actions, "--target", TARGET, "--profile", PROFILE, "--jobs", "3"]
        res = _run(cmd, checkout, env, timeout, "biodome parallel")
        run = {"kind": "native-parallel", "wall_ms": res["wall_ms"], "actions": {}, "command": cmd}
        try:
            native_result = json.loads(res["stdout"])
            for item in native_result.get("results", []):
                if isinstance(item, dict) and isinstance(item.get("action"), str):
                    run["actions"][item["action"]] = {"wall_ms": float(item.get("durationMs", 0))}
            run["native_result"] = native_result
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise BenchmarkError(f"biodome parallel returned invalid JSON: {res['stdout'][-1000:]}") from exc
    else:
        barrier = threading.Barrier(len(actions))
        def one(action):
            barrier.wait()
            return _run([binary, "run", action, "--target", TARGET, "--profile", PROFILE],
                        checkout, env, timeout, f"run {action}")
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=len(actions)) as pool:
            futures = {a: pool.submit(one, a) for a in actions}
            results, errors = {}, []
            for action, future in futures.items():
                try: results[action] = future.result()
                except Exception as exc: errors.append(str(exc))  # noqa: BLE001
        if errors:
            raise BenchmarkError("parallel subprocesses failed:\n" + "\n---\n".join(errors))
        run = {"kind": "subprocess-concurrent", "wall_ms": (time.perf_counter() - started) * 1000, "actions": results}
    art = _artifacts("parallel", checkout, before, manifest, f"parallel {run['kind']}", counts)
    stages = {}
    for g in SPLIT.GROUPS:
        entry = {"script_ms": art["groups"][g]["script_ms"]}
        if SPLIT.ACTION_NAMES[g] in run["actions"]:
            entry["process_wall_ms"] = round(run["actions"][SPLIT.ACTION_NAMES[g]]["wall_ms"], 2)
        stages[g] = entry
    proc = [e["process_wall_ms"] for e in stages.values() if "process_wall_ms" in e]
    script = [e["script_ms"] for e in stages.values() if e["script_ms"] is not None]
    max_proc, max_script = (max(proc) if proc else None), (max(script) if script else None)
    wall = round(run["wall_ms"], 2)
    ref = max_proc if max_proc is not None else max_script
    out = {"kind": f"parallel:{run['kind']}", "exit_code": 0, "wall_ms": wall, "stages": stages,
           "max_process_wall_ms": max_proc, "max_script_ms": max_script,
           "overhead_ms": round(wall - ref, 2) if ref is not None else None,
           "checks": art["checks"], "pngs": art["pngs"]}
    if native:
        out["native_command"] = [str(x) for x in run["command"]]
        out["native_results"] = run.get("native_result", {}).get("results")
    return out
def _clean_trial(result):
    out = dict(result)
    out["checks"] = [{"name": n, "status": s} for n, s in result["checks"]]
    out["pngs"] = {n: {k: v for k, v in info.items() if k != "_data"} for n, info in result["pngs"].items()}
    return out
def _stats(values):
    o = sorted(float(v) for v in values)
    pos = (len(o) - 1) * 0.95
    lo, hi = int(pos), min(int(pos) + 1, len(o) - 1)
    return {"count": len(o), "min_ms": round(o[0], 2), "median_ms": round(statistics.median(o), 2), "p95_ms": round(o[lo] + (o[hi] - o[lo]) * (pos - lo), 2), "max_ms": round(o[-1], 2)}
def _summary(trials, prepare_ms):
    seq = [t["sequential"]["wall_ms"] for t in trials]
    par = [t["parallel"]["wall_ms"] for t in trials]
    groups = {}
    for g in SPLIT.GROUPS:
        script = [v for v in (t["parallel"]["stages"][g]["script_ms"] for t in trials) if v is not None]
        proc = [v for v in (t["parallel"]["stages"][g].get("process_wall_ms") for t in trials) if v is not None]
        groups[g] = {"script_ms": _stats(script) if script else None,
                     "process_wall_ms": _stats(proc) if proc else None}
    seq_s = [v for v in (t["sequential"]["script_ms"] for t in trials) if v is not None]
    seq_o = [v for v in (t["sequential"]["non_script_ms"] for t in trials) if v is not None]
    par_o = [v for v in (t["parallel"]["overhead_ms"] for t in trials) if v is not None]
    return {"prepare_ms": round(prepare_ms, 2), "sequential_wall_ms": _stats(seq),
            "parallel_wall_ms": _stats(par), "paired_speedup": _stats([s / p for s, p in zip(seq, par)]),
            "sequential_script_ms": _stats(seq_s) if seq_s else None,
            "sequential_non_script_ms": _stats(seq_o) if seq_o else None,
            "parallel_overhead_ms": _stats(par_o) if par_o else None, "parallel_groups": groups}
def _docker_tags():
    res = subprocess.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                         capture_output=True, text=True, timeout=60)
    if res.returncode != 0: raise BenchmarkError(f"docker image ls failed: {res.stderr.strip()}")
    return {line.strip() for line in res.stdout.splitlines() if line.strip() and "<none>" not in line}
def _cleanup_docker(before):
    if before is None: return {"checked": False, "problems": []}
    info = {"checked": True, "owned_tags": [], "removed_tags": [], "remaining_tags": [], "problems": []}
    try: current = _docker_tags()
    except Exception as exc: info["problems"].append(str(exc)); return info
    owned = sorted(tag for tag in current - before if tag.startswith("biodome-native-"))
    info["owned_tags"] = owned
    for tag in owned:
        res = subprocess.run(["docker", "image", "rm", tag], capture_output=True, text=True, timeout=120)
        if res.returncode: info["problems"].append(f"docker image rm {tag}: {res.stderr.strip() or res.stdout.strip()}")
        else: info["removed_tags"].append(tag)
    try: remaining = sorted(tag for tag in _docker_tags() if tag in owned)
    except Exception as exc: info["problems"].append(str(exc)); remaining = owned
    info["remaining_tags"] = remaining
    if remaining: info["problems"].append(f"owned Docker tag(s) remain: {', '.join(remaining)}")
    return info
def _teardown(root, parent, template_path, keep, docker_before):
    docker = _cleanup_docker(docker_before)
    problems = list(docker.get("problems", []))
    if keep:
        out = {"verified": not problems, "retained": True, "work_root": str(root), "docker": docker}
        if problems: out["problems"] = problems
        return out
    if root.is_symlink() or root.parent != parent.resolve():
        problems.append("unsafe work-root path")
        return {"verified": False, "retained": True, "work_root": str(root), "docker": docker, "problems": problems}
    sandbox_dir = root / "m/sandboxes"
    vms = sorted(p.name for p in sandbox_dir.iterdir()) if sandbox_dir.is_dir() else []
    templates = sorted(str(p.relative_to(root)) for p in root.glob("biodome-sandbox-*/tpl-*"))
    if vms: problems.append(f"leftover VMs: {', '.join(vms)}")
    if problems:
        return {"verified": False, "retained": True, "work_root": str(root), "vms_remaining": len(vms),
                "templates_found": templates, "docker": docker, "problems": problems}
    try: shutil.rmtree(root)
    except OSError as exc:
        return {"verified": False, "retained": True, "work_root": str(root), "docker": docker, "problems": [str(exc)]}
    if root.exists() or (template_path and Path(template_path).exists()):
        return {"verified": False, "retained": root.exists(), "work_root": str(root), "docker": docker, "problems": ["owned work/template paths remain"]}
    return {"verified": True, "retained": False, "work_root": str(root), "vms_remaining": 0,
            "templates_removed": templates, "docker": docker}
def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("binary_positional", nargs="?", default=None); p.add_argument("--binary", default=None); p.add_argument("--source", default=None)
    p.add_argument("--work-parent", default=str(Path.home())); p.add_argument("--trials", type=int, default=1)
    p.add_argument("--stage-only", action="store_true"); p.add_argument("--native-parallel", action="store_true")
    p.add_argument("--reference", default=REFERENCE_DEFAULT); p.add_argument("--keep", action="store_true")
    p.add_argument("--timeout", type=float, default=1800.0); p.add_argument("--output", default=None)
    a = p.parse_args(argv)
    if a.trials < 1 or (a.binary_positional and a.binary):
        p.error("invalid --trials or duplicate binary")
    a.binary = Path(a.binary or a.binary_positional or DEFAULT_BINARY).expanduser().resolve()
    if not a.binary.is_file() or not os.access(a.binary, os.X_OK):
        p.error(f"not executable: {a.binary}")
    default_source = ROOT.parent.parent / "air-sentry"
    a.source = Path(a.source or os.environ.get("AIR_SENTRY_DIR", default_source)).expanduser().resolve()
    if not a.source.is_dir():
        p.error(f"missing Air Sentry checkout: {a.source}")
    a.output = Path(a.output).expanduser().resolve() if a.output else None
    return a
def main(argv=None):
    a = parse_args(argv)
    root = parent = template = cleanup = failure = result = None
    docker_before = reference = resources = None
    try:
        parent = Path(a.work_parent).expanduser().resolve()
        root = _work_root(parent)
        print(f"[bench] work root: {root}", file=sys.stderr, flush=True)
        checkout, manifest = _stage(a.source, root)
        env = _env_for(root)
        _validate_plans(a.binary, checkout, env, a.timeout)
        if a.stage_only:
            result = {"config": {"binary": str(a.binary), "source": str(a.source), "work_root": str(root)},
                      "fixtures": manifest, "validation": {"stage_only": True, "plans": True}}
        else:
            reference = _reference(a.reference, manifest)
            counts = reference["counts"]
            print(f"[bench] reference: {reference['counts']} {reference['path']}", file=sys.stderr, flush=True)
            print("[bench] preparing once...", file=sys.stderr, flush=True)
            docker_before = _docker_tags()
            template, prepare_ms, resources = _prepare(a.binary, checkout, env, root, a.timeout)
            print(f"[bench] template prepared in {prepare_ms:.1f} ms: {template} {resources}", file=sys.stderr, flush=True)
            run_env = dict(env, BIODOME_TEMPLATE=template)
            actions = [SPLIT.ACTION_NAMES[g] for g in SPLIT.GROUPS]
            trials, baseline, canonical_pngs = [], None, None
            for i in range(a.trials):
                order = ("sequential", "parallel") if i % 2 == 0 else ("parallel", "sequential")
                record, raw = {"trial": i + 1, "order": list(order)}, {}
                for mode in order:
                    print(f"[bench] trial {i + 1}/{a.trials} {mode}...", file=sys.stderr, flush=True)
                    raw[mode] = _trial(mode, a.binary, checkout, run_env, a.timeout, manifest,
                                       a.native_parallel, actions, counts)
                baseline = _assert_same(raw["sequential"], raw["parallel"], baseline, f"trial {i + 1}")
                _assert_reference(raw["sequential"], reference, f"trial {i + 1}")
                if canonical_pngs is None:
                    canonical_pngs = {n: {k: v for k, v in info.items() if k != "_data"}
                                      for n, info in raw["sequential"]["pngs"].items()}
                record["sequential"], record["parallel"] = _clean_trial(raw["sequential"]), _clean_trial(raw["parallel"])
                trials.append(record)
            result = {
                "config": {"binary": str(a.binary), "source": str(a.source), "work_root": str(root),
                           "template": template, "trials": a.trials, "order": "alternating",
                           "parallel_mode": "native-parallel" if a.native_parallel else "subprocess-concurrent",
                           "target": TARGET, "profile": PROFILE, "reference": reference["path"]},
                "fixtures": manifest,
                "prepare": {"ms": round(prepare_ms, 2), "template": template, "resources": resources},
                "trials": trials, "summary": _summary(trials, prepare_ms),
                "validation": {"sequential_vs_parallel_identical": True, "cross_trial_identical": True,
                               "trials_validated": len(trials), "check_count": len(manifest["checks"]),
                               "checks": [{"name": n, "status": s} for n, s in baseline["checks"]],
                               "pngs": canonical_pngs,
                               "reference": {"path": reference["path"], "counts": reference["counts"],
                                             "checks_match": True, "pngs_match": True,
                                             "pngs": {n: {k: v for k, v in info.items() if k != "_data"}
                                                      for n, info in reference["pngs"].items()}}},
            }
    except Exception as exc:  # noqa: BLE001
        failure = exc
    finally:
        if root is not None:
            cleanup = _teardown(root, parent, template, a.keep, docker_before)
    if cleanup and cleanup.get("problems"):
        msg = f"cleanup failed: {'; '.join(cleanup['problems'])}"
        if cleanup.get("work_root"): msg += f" (preserved {cleanup['work_root']})"
        failure = BenchmarkError(f"{failure}; {msg}" if failure else msg)
    if failure:
        print(f"error: {failure}", file=sys.stderr)
        return 1
    if result is not None and cleanup is not None: result["cleanup"] = cleanup
    text = json.dumps(result, indent=2) + "\n"
    if a.output:
        a.output.parent.mkdir(parents=True, exist_ok=True)
        a.output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0
if __name__ == "__main__":
    sys.exit(main())
