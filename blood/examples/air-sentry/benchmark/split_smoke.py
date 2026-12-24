#!/usr/bin/env python3
"""Split Air Sentry's smoke action into disjoint benchmark groups.

This module transforms a staged copy of `.biodome/scripts/smoke.mjs`; it never
touches the original Air Sentry checkout. The generated scripts keep the
original preamble, report/event helpers and failure handling, but each runs a
disjoint subset of the original `await check(...)` statements:

* typecheck: the `TypeScript` check
* unit: the `unit tests` check
* browser: every remaining check, in the original order

The original sequential `smoke.mjs` is left byte-for-byte unchanged.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from pathlib import Path

GROUPS = ("typecheck", "unit", "browser")
ACTION_NAMES = {
    "typecheck": "bench-typecheck",
    "unit": "bench-unit",
    "browser": "bench-browser",
}
SCRIPT_PATHS = {
    "typecheck": ".biodome/scripts/bench-typecheck.mjs",
    "unit": ".biodome/scripts/bench-unit.mjs",
    "browser": ".biodome/scripts/bench-browser.mjs",
}
REPORT_PATH = ".biodome-build/qa/report.json"
DESKTOP_PATH = ".biodome-build/qa/desktop.png"
MOBILE_PATH = ".biodome-build/qa/mobile.png"
GROUP_OUTPUTS = {
    "typecheck": [REPORT_PATH],
    "unit": [REPORT_PATH],
    "browser": [REPORT_PATH, DESKTOP_PATH, MOBILE_PATH],
}
TYPECHECK_CHECK = "TypeScript"
UNIT_CHECK = "unit tests"

ORIGINAL_OUTPUT_ASSERT = """\
assert.equal(
  outputs.length,
  3,
  "Smoke needs report, desktop screenshot, and mobile screenshot paths",
);
"""
GROUP_OUTPUT_ASSERT = """\
assert.ok(
  outputs.length >= 1,
  "Benchmark group needs a report output path",
);
"""


class SplitError(ValueError):
    """The source smoke script no longer matches the supported split shape."""


def _skip_string(text: str, index: int) -> int:
    quote = text[index]
    index += 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if quote == "`" and char == "$" and index + 1 < len(text) and text[index + 1] == "{":
            index += 2
            depth = 1
            while index < len(text) and depth > 0:
                current = text[index]
                if current in ('"', "'", "`"):
                    index = _skip_string(text, index)
                    continue
                if current == "/" and index + 1 < len(text) and text[index + 1] in ("/", "*"):
                    index = _skip_comment(text, index)
                    continue
                if current == "{":
                    depth += 1
                elif current == "}":
                    depth -= 1
                index += 1
            continue
        if char == quote:
            return index + 1
        index += 1
    raise SplitError(f"unterminated {quote} string literal")


def _skip_comment(text: str, index: int) -> int:
    if text.startswith("//", index):
        newline = text.find("\n", index + 2)
        return len(text) if newline == -1 else newline + 1
    if text.startswith("/*", index):
        end = text.find("*/", index + 2)
        if end == -1:
            raise SplitError("unterminated block comment")
        return end + 2
    return index


def _find_matching_paren(text: str, open_index: int) -> int:
    depth = 0
    index = open_index
    while index < len(text):
        char = text[index]
        if char in ('"', "'", "`"):
            index = _skip_string(text, index)
            continue
        if char == "/" and index + 1 < len(text):
            if text[index + 1] in ("/", "*"):
                index = _skip_comment(text, index)
                continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise SplitError("unterminated await check(...) call")


def _check_name(text: str, start: int, end: int) -> str:
    expression = text[start:end]
    match = re.match(r"\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')", expression)
    if not match:
        raise SplitError("check call does not start with a string literal name")
    try:
        value = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError) as error:
        raise SplitError(f"invalid check name literal: {match.group(1)!r}") from error
    if not isinstance(value, str) or not value:
        raise SplitError("check name must be a non-empty string")
    return value


def split_source(source: str) -> dict:
    """Return generated scripts and a deterministic manifest for smoke source."""
    matches = list(re.finditer(r"(?m)^[ \t]*await\s+check\s*\(", source))
    if not matches:
        raise SplitError("smoke script has no await check(...) statements")

    checks: list[tuple[str, str]] = []
    previous_end = None
    for match in matches:
        open_paren = match.end() - 1
        close_paren = _find_matching_paren(source, open_paren)
        name = _check_name(source, match.end(), close_paren)
        cursor = close_paren + 1
        while cursor < len(source) and source[cursor] in " \t":
            cursor += 1
        if cursor >= len(source) or source[cursor] != ";":
            raise SplitError(f"check {name!r} is not a single terminated statement")
        end = cursor + 1
        if end < len(source) and source[end] == "\n":
            end += 1
        if previous_end is not None:
            gap = source[previous_end : match.start()]
            if gap.strip():
                raise SplitError(f"unexpected source between check statements: {gap[:80]!r}")
        previous_end = end
        checks.append((name, source[match.start() : end]))

    names = [name for name, _ in checks]
    if len(set(names)) != len(names):
        raise SplitError(f"duplicate check names in smoke script: {names}")
    if TYPECHECK_CHECK not in names:
        raise SplitError(f"missing typecheck group check {TYPECHECK_CHECK!r}")
    if UNIT_CHECK not in names:
        raise SplitError(f"missing unit group check {UNIT_CHECK!r}")

    first_start = matches[0].start()
    last_end = previous_end
    prefix = source[:first_start]
    suffix = source[last_end:]
    if not prefix.rstrip().endswith("try {"):
        raise SplitError("smoke script check block is not inside the expected try block")
    if not suffix.lstrip().startswith('report.status = "passed";') or "} catch (error)" not in suffix:
        raise SplitError("smoke script check block does not end before the expected result tail")
    if prefix.count(ORIGINAL_OUTPUT_ASSERT) != 1:
        raise SplitError("smoke output assertion no longer matches the supported benchmark fixture")

    assigned = {
        "typecheck": [TYPECHECK_CHECK],
        "unit": [UNIT_CHECK],
        "browser": [
            name for name in names if name not in (TYPECHECK_CHECK, UNIT_CHECK)
        ],
    }
    all_assigned = [name for group in GROUPS for name in assigned[group]]
    if sorted(all_assigned) != sorted(names):
        raise SplitError("split groups are not an exact disjoint partition of smoke checks")

    chunks = {name: chunk for name, chunk in checks}
    scripts: dict[str, str] = {}
    groups_manifest = []
    for group in GROUPS:
        group_prefix = prefix
        if group != "browser":
            group_prefix = prefix.replace(ORIGINAL_OUTPUT_ASSERT, GROUP_OUTPUT_ASSERT, 1)
        header = (
            "// Benchmark-only copy of .biodome/scripts/smoke.mjs. "
            f"Disjoint check group: {group}.\n"
        )
        body = header + group_prefix
        for name in assigned[group]:
            body += chunks[name]
        body += suffix
        scripts[SCRIPT_PATHS[group]] = body
        groups_manifest.append(
            {
                "name": group,
                "action": ACTION_NAMES[group],
                "script": SCRIPT_PATHS[group],
                "check_names": assigned[group],
                "outputs": GROUP_OUTPUTS[group],
            }
        )

    manifest = {
        "schema": 1,
        "smoke_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "checks": names,
        "groups": groups_manifest,
    }
    return {"scripts": scripts, "manifest": manifest}


def write_generated(checkout: Path, generated: dict) -> None:
    checkout = Path(checkout)
    for relative, content in generated["scripts"].items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    manifest_path = checkout / ".biodome" / "benchmark-manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(generated["manifest"], indent=2) + "\n", encoding="utf-8"
    )


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", required=True, help="path to smoke.mjs")
    parser.add_argument(
        "--out-dir", required=True, help="directory that receives generated scripts"
    )
    args = parser.parse_args(argv)
    smoke = Path(args.smoke)
    out_dir = Path(args.out_dir)
    generated = split_source(smoke.read_text(encoding="utf-8"))
    for relative, content in generated["scripts"].items():
        path = out_dir / Path(relative).name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (out_dir / "manifest.json").write_text(
        json.dumps(generated["manifest"], indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(generated["manifest"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
