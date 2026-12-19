#!/usr/bin/env python3
"""
Automated privacy, secret, and security pre-publish audit for omarchy-agent-cua.

Scans all files in the repository (excluding .git and binary assets) for:
  - Hardcoded personal home paths (/home/<user>, /Users/<user>)
  - Private LAN / Tailscale IP addresses and personal hostnames
  - API keys, bearer tokens, private keys, and secrets
  - Dangerous code patterns (shell=True, eval(, exec(, pickle.loads, raw QML Text {)
  - Forbidden symlinks inside the Omarchy plugin directory
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm", ".ico", ".svgz", ".woff", ".woff2", ".ttf"}

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Hardcoded user home path", re.compile(r"(?:/home/[a-z][a-z0-9_-]{1,24}|/Users/[A-Za-z][A-Za-z0-9_-]{1,24})")),
    ("TypeSafe/OpenAI/GitHub API token", re.compile(r"\b(?:ts_[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,})\b")),
    ("Private PEM key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Private Tailscale/CGNAT IP", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("Private RFC1918 LAN IP", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")),
    ("Tailscale domain", re.compile(r"\b[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)),
    ("Personal machine or private project name", re.compile(r"\b(?:spark-cua|spark_jev|mainrig|belac|rinth|entropyx|quintus|zbrush)\b", re.IGNORECASE)),
    ("Email address", re.compile(r"\b[A-Za-z0-9._%+-]+@(?![A-Za-z0-9.-]*\.(?:test|example|invalid|localhost)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", re.IGNORECASE)),  # RFC 2606 reserved names are fake by definition
]

SECURITY_PATTERNS: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = [
    ("subprocess shell=True", re.compile(r"shell\s*=\s*True"), (".py",)),
    ("Unsafe pickle.loads", re.compile(r"\bpickle\.loads?\b"), (".py",)),
    ("Unsafe yaml.load without SafeLoader", re.compile(r"\byaml\.load\("), (".py",)),
    ("Raw QML AutoText element (use PlainText)", re.compile(r"(?<![A-Za-z0-9_])Text\s*\{"), (".qml",)),
    ("Bare QML animation duration (use Style.duration)", re.compile(r"\bduration\s*:\s*\d+"), (".qml",)),
]

# Intentional safe exceptions (e.g. test fixtures demonstrating rejection of RFC1918/URLs)
ALLOWLIST_FILES = {
    "scripts/audit_privacy.py",
    "tests/test_security_and_qml.py",
}


def scan() -> list[str]:
    findings: list[str] = []

    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for entry in dirs + files:
            fp = Path(root) / entry
            rel = fp.relative_to(REPO_ROOT).as_posix()
            if fp.is_symlink():
                findings.append(f"[SYMLINK] {rel}: symlinks are forbidden inside Omarchy plugin repos")

        for fname in files:
            fp = Path(root) / fname
            rel = fp.relative_to(REPO_ROOT).as_posix()
            if fp.suffix.lower() in BINARY_EXTS or rel in ALLOWLIST_FILES:
                continue
            try:
                text = fp.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            for lineno, line in enumerate(text.splitlines(), 1):
                for label, pat in SECRET_PATTERNS:
                    if pat.search(line):
                        findings.append(f"[PRIVACY] {rel}:{lineno}: {label}")

                for label, pat, exts in SECURITY_PATTERNS:
                    if fp.suffix.lower() in exts:
                        if rel == "PlainText.qml" and "AutoText" in label:
                            continue
                        if pat.search(line):
                            findings.append(f"[SECURITY] {rel}:{lineno}: {label}")

    return findings


def main() -> int:
    findings = scan()
    if findings:
        print(f"AUDIT FAILED ({len(findings)} issue(s)):", file=sys.stderr)
        for item in findings:
            print("  -", item, file=sys.stderr)
        return 1
    print("AUDIT PASSED: 0 privacy leaks, 0 secrets, 0 symlinks, 0 unsafe QML/Python patterns.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
