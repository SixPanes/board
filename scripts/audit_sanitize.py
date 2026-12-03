#!/usr/bin/env python3
"""Pre-push sanitization and leak audit for SixPanes/board.

Scans repository files for hardcoded workstation paths, private/Tailscale IPs,
private keys, API tokens, and optional local denylist rules loaded from
--denylist, BOARD_AUDIT_DENYLIST, dev/denylist.txt, or ../dev/denylist.txt.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    "dev",
    "__pycache__",
    ".venv",
    ".venv-ci",
    "venv",
    "dist",
    "build",
    ".pytest_cache",
    ".ruff_cache",
}

SKIP_SUFFIXES = {".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".ico"}

GENERIC_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "hardcoded-home-path",
        re.compile(
            r"/(?:home|Users)/(?!(?:user|username|alice|bob|you|youruser|runner|example|agent|worker)\b)[A-Za-z0-9._-]+(?:/|\b)"
        ),
    ),
    (
        "tailscale-cgnat-ip",
        re.compile(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    ),
    ("lan-192-168-ip", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("github-token", re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api-sk-token", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
]


def load_extra_rules(explicit: str | None) -> tuple[list[tuple[str, re.Pattern[str]]], list[pathlib.Path]]:
    candidates: list[pathlib.Path] = []
    if explicit:
        candidates.append(pathlib.Path(explicit).expanduser())
    env_val = os.environ.get("BOARD_AUDIT_DENYLIST", "").strip()
    if env_val:
        for item in env_val.split(os.pathsep):
            if item.strip():
                candidates.append(pathlib.Path(item.strip()).expanduser())
    for default_path in (ROOT / "dev" / "denylist.txt", ROOT.parent / "dev" / "denylist.txt"):
        if default_path.is_file():
            candidates.append(default_path)

    rules: list[tuple[str, re.Pattern[str]]] = []
    loaded: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not resolved.is_file():
            if explicit and pathlib.Path(explicit).expanduser().resolve() == resolved:
                raise FileNotFoundError(f"Denylist file not found: {resolved}")
            continue
        loaded.append(resolved)
        for lineno, raw in enumerate(resolved.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" in line:
                name, expr = line.split("\t", 1)
            elif ":" in line:
                name, expr = line.split(":", 1)
            else:
                name, expr = f"custom-{lineno}", line
            rules.append((name.strip(), re.compile(expr.strip(), re.IGNORECASE)))
    return rules, loaded


def iter_files(root: pathlib.Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        if rel.suffix == ".egg-info" or any(p.endswith(".egg-info") for p in rel.parts):
            continue
        yield path, rel


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sanitization and secret-leak audit")
    ap.add_argument("--denylist", help="Optional path to extra tab-separated name<TAB>regex rules")
    args = ap.parse_args(argv)

    extra_rules, loaded = load_extra_rules(args.denylist)
    rules = GENERIC_RULES + extra_rules

    findings: list[str] = []
    scanned = 0
    for path, rel in iter_files(ROOT):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            for name, pattern in rules:
                if pattern.search(line):
                    findings.append(f"{rel.as_posix()}:{lineno}: [{name}] {line.strip()[:120]}")

    if findings:
        print(f"AUDIT FAILED ({len(findings)} finding(s) across {scanned} file(s)):", file=sys.stderr)
        for item in findings:
            print(f"  {item}", file=sys.stderr)
        return 1

    extra_note = f", +{len(extra_rules)} local rule(s)" if extra_rules else ""
    print(f"AUDIT CLEAN ({scanned} file(s) scanned{extra_note})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
