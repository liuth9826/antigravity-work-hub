#!/usr/bin/env python3
"""Scan the repository for personal paths, internal names, and secret patterns."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {".git", "node_modules", "__pycache__", "vendor", ".pytest_cache", "data"}
SELF_REL = Path("scripts/check_desensitized.py")

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("personal-path", re.compile(r"(?:/Users/|/home/|/opt/anaconda3)")),
    (
        "internal-identifier",
        re.compile(
            r"(?i)(?:liuth|wdweidian|magilink|weidian|fde-ccj|fde_algo|oneband|"
            r"chaochaojia|y4c-wbs|wbs_open_api|ecc-stop-quality-gate|mtop|"
            r"双十一|飞书|微店|吵吵家|土豆|婆媳)"
        ),
    ),
    ("openai-like-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github-oauth-token", re.compile(r"\bgho_[A-Za-z0-9]{20,}\b")),
    ("github-pat", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("private-key-header", re.compile(r"BEGIN [A-Z ]+ PRIVATE KEY")),
]


def iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_DIRS)
        cur = Path(dirpath)
        for fname in sorted(filenames):
            p = cur / fname
            rel = p.relative_to(root)
            if rel == SELF_REL:
                continue
            files.append(p)
    return files


def scan_repo(root: Path = ROOT) -> tuple[int, list[str]]:
    findings: list[str] = []
    scanned = 0
    for path in iter_files(root):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        rel = path.relative_to(root).as_posix()
        scanned += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_name, pat in RULES:
                if pat.search(line):
                    findings.append(f"{rel}:{lineno}:{rule_name}")
    return scanned, findings


def main() -> int:
    scanned, findings = scan_repo()
    if findings:
        for item in findings:
            print(item)
        print(f"FAIL: scanned {scanned} files, {len(findings)} findings", file=sys.stderr)
        return 1
    print(f"OK: scanned {scanned} files, 0 findings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
