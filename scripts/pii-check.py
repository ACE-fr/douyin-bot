#!/usr/bin/env python3
"""Pre-commit / post-sync PII, secret, IP, and real-ID guard for douyin-bot.

Scans tracked & untracked non-ignored files (or specific paths) and fails with
exit code 1 if potential personal info or secrets are found.

Optional local blocklist (gitignored):
  Create `.pii-blocklist.local` in the repo root with one literal string per
  line (lines starting with `#` and blank lines are ignored; prefix `re:` for a
  regular expression) to block your own nicknames, group names, campus/home IP
  prefixes, or local usernames.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOCKLIST_FILE = REPO_ROOT / ".pii-blocklist.local"

# Lines in this file itself define detection patterns, so skip scanning self.
SELF_REL = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".pdf",
    ".mp4", ".mov", ".tar", ".gz", ".zip", ".db", ".sqlite", ".pyc",
}

ALLOWED_HOME_PLACEHOLDERS = {
    "user", "username", "youruser", "your_user", "alice", "bob",
    "pi", "seestars", "ubuntu", "debian", "runner", "root",
}

ALLOWED_IPV4_LITERALS = {
    "127.0.0.1", "0.0.0.0", "255.255.255.255",
}

ALLOWED_IPV4_NETS = [
    ipaddress.ip_network("192.0.2.0/24"),     # RFC 5737 TEST-NET-1
    ipaddress.ip_network("198.51.100.0/24"),  # RFC 5737 TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # RFC 5737 TEST-NET-3
]

# Synthetic 19-digit IDs allowed in unit tests (7000000000000000000..7000000000000009999)
SYNTHETIC_AWEME_MIN = 7000000000000000000
SYNTHETIC_AWEME_MAX = 7000000000000009999

SECRET_PATTERNS = [
    ("private_key_block", re.compile(r"BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE KEY")),
    ("ssh_public_key_blob", re.compile(r"\bssh-(?:ed25519|rsa)\s+AAAA[0-9A-Za-z+/=]{20,}")),
    ("tailscale_auth_key", re.compile(r"\btskey-(?:auth|api|client)-[0-9A-Za-z_-]{10,}")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[0-9A-Za-z_]{20,}\b")),
    ("openai_like_key", re.compile(r"\bsk-[0-9A-Za-z]{24,}\b")),
]

IPV4_RE = re.compile(r"(?<![0-9.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![0-9.])")
HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]{2,32})(?=[/\s\"'`):,]|$)")
AWEME_ID_RE = re.compile(r"(?<!\d)(7\d{18})(?!\d)")


def is_sensitive_ipv4(ip_str: str) -> bool:
    if ip_str in ALLOWED_IPV4_LITERALS:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if any(addr in net for net in ALLOWED_IPV4_NETS):
        return False
    # Tailscale CGNAT 100.64.0.0/10, RFC1918 private networks, or any non-doc public IP
    if addr in ipaddress.ip_network("100.64.0.0/10"):
        return True
    if addr.is_private or addr.is_global:
        return True
    return False


def load_local_blocklist() -> tuple[list[tuple[str, re.Pattern[str]]], bool]:
    rules: list[tuple[str, re.Pattern[str]]] = []
    if not BLOCKLIST_FILE.is_file():
        return rules, False
    for idx, raw in enumerate(BLOCKLIST_FILE.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            expr = line[3:].strip()
            if expr:
                rules.append((f"local_blocklist:L{idx}", re.compile(expr)))
        else:
            rules.append((f"local_blocklist:L{idx}", re.compile(re.escape(line), re.IGNORECASE)))
    return rules, True


def collect_files(explicit_paths: list[str], staged_only: bool) -> list[Path]:
    if explicit_paths:
        result: list[Path] = []
        for p in explicit_paths:
            path = (REPO_ROOT / p).resolve() if not os.path.isabs(p) else Path(p).resolve()
            if path.is_file():
                result.append(path)
            elif path.is_dir():
                for child in sorted(path.rglob("*")):
                    if child.is_file() and ".git" not in child.parts:
                        result.append(child)
        return result

    cmd = ["git", "-C", str(REPO_ROOT)]
    if staged_only:
        cmd += ["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"]
    else:
        cmd += ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        # Fallback if not a git repo
        return [
            p for p in sorted(REPO_ROOT.rglob("*"))
            if p.is_file() and ".git" not in p.parts
        ]
    rel_paths = [s for s in proc.stdout.decode("utf-8", errors="replace").split("\0") if s]
    return [REPO_ROOT / rel for rel in rel_paths if (REPO_ROOT / rel).is_file()]


def scan_file(path: Path, local_rules: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    try:
        rel = path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        rel = str(path)

    if rel == SELF_REL or path.suffix.lower() in BINARY_EXTS:
        return []
    if path.name in {".pii-blocklist.local", ".sync.env.local"}:
        return []

    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []

    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        # Allow explicit suppression comment only on regex-definition lines if needed
        if "pii-check: ignore" in line:
            continue

        for name, pat in SECRET_PATTERNS:
            if pat.search(line):
                findings.append(f"{rel}:{lineno}: [{name}] matched secret/key pattern")

        for m in IPV4_RE.finditer(line):
            ip_str = m.group(1)
            # Ignore obvious version strings like 1.2.3.4 inside User-Agent/Chrome/Chromium
            prefix = line[max(0, m.start() - 16):m.start()]
            if re.search(r"(?:Chrome|Chromium|Edg|Version|AppleWebKit|Safari|v)\/?$", prefix, re.IGNORECASE):
                continue
            # Ignore example subnet descriptions like 10.0.0.0/8 or 192.168.0.0/16 or 100.64.0.0/10
            after = line[m.end():m.end() + 4]
            if after.startswith("/") and ip_str.endswith(".0"):
                continue
            if is_sensitive_ipv4(ip_str):
                findings.append(f"{rel}:{lineno}: [ipv4] unexpected IP literal '{ip_str}'")

        for m in HOME_PATH_RE.finditer(line):
            user = m.group(1)
            if user.lower() not in ALLOWED_HOME_PLACEHOLDERS and not user.startswith("<"):
                findings.append(f"{rel}:{lineno}: [home_path] personal path user '{user}'")

        for m in AWEME_ID_RE.finditer(line):
            val = int(m.group(1))
            if not (SYNTHETIC_AWEME_MIN <= val <= SYNTHETIC_AWEME_MAX):
                findings.append(f"{rel}:{lineno}: [aweme_id] non-synthetic 19-digit ID '{m.group(1)}'")

        for name, pat in local_rules:
            if pat.search(line):
                findings.append(f"{rel}:{lineno}: [{name}] matched local blocklist entry")

    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan repository for PII, secrets, real IPs, and real Douyin IDs.")
    parser.add_argument("paths", nargs="*", help="Optional files or directories to scan (default: repo files).")
    parser.add_argument("--staged", action="store_true", help="Scan only git staged files.")
    args = parser.parse_args()

    local_rules, has_blocklist = load_local_blocklist()
    files = collect_files(args.paths, staged_only=args.staged)

    all_findings: list[str] = []
    for path in files:
        all_findings.extend(scan_file(path, local_rules))

    if not has_blocklist:
        print(
            "[pii-check] Note: .pii-blocklist.local not found (optional). "
            "Add your personal nicknames/chat names/campus IP prefix there for stricter checks.",
            file=sys.stderr,
        )

    if all_findings:
        print(f"[pii-check] FAILED — {len(all_findings)} issue(s) found:", file=sys.stderr)
        for item in all_findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"[pii-check] PASS — scanned {len(files)} file(s), 0 issues found (local rules: {len(local_rules)}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
