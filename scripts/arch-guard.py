#!/usr/bin/env python3
"""Static architecture, anti-detection, security & anti-abuse redline guard for douyin-bot.

Enforces non-negotiable repository invariants in CI and pre-commit:
  1. Anti-detection JS redlines:
     - Zero `Runtime.enable` calls (except the explicit guard in `douyin_bot/runtime/cdp.py`)
     - Zero `Page.addScriptToEvaluateOnNewDocument` calls
     - Zero `window.__` global property injections in `douyin_bot/js/*.js` or Python code
     - Zero dynamic `eval_js(f"...")` / `%` / `.format()` string interpolation inside `douyin_bot/`
  2. Subprocess & network security redlines:
     - Zero `shell=True` in `subprocess.*` calls across `douyin_bot/`, `bin/`, `scripts/`
     - Zero `--remote-debugging-address=0.0.0.0` active flags in `config/`, `bin/`, `scripts/`
     - `config/send.env.example` must default to `DOUYIN_BOT_ALLOW_SEND=0`
  3. Dependency & anti-abuse redlines:
     - `pyproject.toml` and `requirements.txt` must keep `websocket-client` as sole runtime dependency
       (forbids Playwright, Selenium, Puppeteer, captcha-solver SDKs, or signature-cracking packages)
  4. Executable script permission redlines:
     - All scripts in `bin/` and `scripts/` (`.py`, `.sh`, or shebang executables) must keep `+x` (`100755`)
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Set

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PACKAGES = (
    "playwright",
    "selenium",
    "pyppeteer",
    "puppeteer",
    "undetected-chromedriver",
    "drissionpage",
    "ddddocr",
    "2captcha",
    "twocaptcha",
    "capsolver",
    "yescaptcha",
)

FORBIDDEN_ABUSE_IDENTIFIERS_RE = re.compile(
    r"\b(?:ddddocr|capsolver|twocaptcha|yescaptcha|bypass_captcha|crack_slider|sign_a_bogus|sign_x_bogus)\b",
    re.IGNORECASE,
)


def _strip_js_comments(src: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)//[^\n]*$", "", no_block)


def _collect_docstring_node_ids(tree: ast.AST) -> Set[int]:
    doc_ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_ids.add(id(node.body[0].value))
    return doc_ids


def _check_python_ast(path: Path, rel: str) -> List[str]:
    errors: List[str] = []
    src = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno}: Python syntax error: {exc.msg}"]

    is_pkg = rel.startswith("douyin_bot/")
    is_cdp_core = rel == "douyin_bot/runtime/cdp.py"
    docstring_ids = _collect_docstring_node_ids(tree)
    lines = src.splitlines()

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_ids:
            val = node.value
            if "Page.addScriptToEvaluateOnNewDocument" in val:
                errors.append(
                    f"{rel}:{node.lineno}: [anti-detection] forbidden CDP method Page.addScriptToEvaluateOnNewDocument"
                )
            if "Runtime.enable" in val:
                src_line = lines[node.lineno - 1] if 1 <= node.lineno <= len(lines) else ""
                allowed_guard = is_cdp_core and (
                    'method == "Runtime.enable"' in src_line or "Forbidden CDP call" in src_line
                )
                if not allowed_guard:
                    errors.append(
                        f"{rel}:{node.lineno}: [anti-detection] forbidden CDP method Runtime.enable"
                    )
            if re.search(r"\bwindow\.__[A-Za-z0-9_]+", val):
                errors.append(
                    f"{rel}:{node.lineno}: [anti-detection] forbidden window.__ global property injection"
                )
            if FORBIDDEN_ABUSE_IDENTIFIERS_RE.search(val):
                errors.append(
                    f"{rel}:{node.lineno}: [anti-abuse] forbidden captcha-bypass / signature-crack identifier"
                )

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mod_names: List[str] = []
            if isinstance(node, ast.Import):
                mod_names.extend(alias.name.split(".")[0].lower() for alias in node.names)
            elif node.module:
                mod_names.append(node.module.split(".")[0].lower())
            for mname in mod_names:
                if mname in FORBIDDEN_PACKAGES:
                    errors.append(
                        f"{rel}:{node.lineno}: [dependency/anti-abuse] forbidden import '{mname}'"
                    )

        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    errors.append(f"{rel}:{node.lineno}: [security] forbidden shell=True in subprocess call")

            if is_pkg and isinstance(node.func, ast.Attribute) and node.func.attr == "eval_js" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.JoinedStr):
                    errors.append(
                        f"{rel}:{node.lineno}: [anti-detection] forbidden eval_js(f'...') dynamic f-string; "
                        "use call_js_fn / call_js_file with structured JSON args"
                    )
                elif isinstance(arg0, ast.BinOp) and isinstance(arg0.op, ast.Mod):
                    errors.append(
                        f"{rel}:{node.lineno}: [anti-detection] forbidden eval_js('...' % ...) interpolation"
                    )
                elif (
                    isinstance(arg0, ast.Call)
                    and isinstance(arg0.func, ast.Attribute)
                    and arg0.func.attr == "format"
                ):
                    errors.append(
                        f"{rel}:{node.lineno}: [anti-detection] forbidden eval_js('...'.format(...)) interpolation"
                    )

    return errors


def _check_js_probes() -> List[str]:
    errors: List[str] = []
    js_dir = REPO_ROOT / "douyin_bot" / "js"
    for path in sorted(js_dir.glob("*.js")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        raw = path.read_text(encoding="utf-8")
        clean = _strip_js_comments(raw)
        if re.search(r"\bwindow\.__[A-Za-z0-9_]+", clean):
            errors.append(f"{rel}: [anti-detection] forbidden window.__ global mutation in JS probe")
        if "Runtime.enable" in clean or "addScriptToEvaluateOnNewDocument" in clean:
            errors.append(f"{rel}: [anti-detection] forbidden CDP runtime/preload reference in JS probe")
        stripped = clean.strip().rstrip(";").strip()
        if not (stripped.startswith("(function") or stripped.startswith("function")):
            errors.append(f"{rel}: [contract] JS probe must be a pure anonymous function expression")
    return errors


def _check_configs_and_dependencies() -> List[str]:
    errors: List[str] = []

    send_example = REPO_ROOT / "config" / "send.env.example"
    if not send_example.is_file():
        errors.append("config/send.env.example: missing template file")
    else:
        txt = send_example.read_text(encoding="utf-8")
        active_lines = [
            ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
        ]
        if "DOUYIN_BOT_ALLOW_SEND=0" not in active_lines:
            errors.append(
                "config/send.env.example: [safety] must explicitly set DOUYIN_BOT_ALLOW_SEND=0 by default"
            )
        if any(ln.startswith("DOUYIN_BOT_ALLOW_SEND=1") for ln in active_lines):
            errors.append(
                "config/send.env.example: [safety] must never ship with DOUYIN_BOT_ALLOW_SEND=1 enabled"
            )

    for folder in ("config", "bin", "scripts"):
        d = REPO_ROOT / folder
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file() or p.name == "arch-guard.py":
                continue
            rel = p.relative_to(REPO_ROOT).as_posix()
            try:
                content = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for idx, ln in enumerate(content.splitlines(), 1):
                if ln.lstrip().startswith("#"):
                    continue
                if re.search(r"--remote-debugging-address\s*=\s*0\.0\.0\.0", ln):
                    errors.append(
                        f"{rel}:{idx}: [security] forbidden --remote-debugging-address=0.0.0.0 (RCE exposure)"
                    )

    req_file = REPO_ROOT / "requirements.txt"
    if req_file.is_file():
        reqs = [
            ln.strip()
            for ln in req_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        for r in reqs:
            pkg = re.split(r"[<>=!~\[\s]", r, maxsplit=1)[0].strip().lower()
            if pkg != "websocket-client":
                errors.append(
                    f"requirements.txt: [dependency] unexpected runtime dependency '{r}' "
                    "(core runtime allows only websocket-client)"
                )

    pyproj = REPO_ROOT / "pyproject.toml"
    if pyproj.is_file():
        try:
            import tomllib

            data = tomllib.loads(pyproj.read_text(encoding="utf-8"))
            deps = (data.get("project") or {}).get("dependencies") or []
            for dep in deps:
                pkg = re.split(r"[<>=!~\[\s]", str(dep), maxsplit=1)[0].strip().lower()
                if pkg != "websocket-client":
                    errors.append(
                        f"pyproject.toml: [dependency] unexpected project.dependencies entry '{dep}' "
                        "(core runtime allows only websocket-client)"
                    )
        except Exception as exc:
            errors.append(f"pyproject.toml: failed to parse TOML: {exc}")

    return errors


def _is_script_candidate(path: Path) -> bool:
    if not path.is_file() or "__pycache__" in path.parts:
        return False
    if path.name.startswith(".") or path.suffix.lower() in {".pyc", ".pyo"}:
        return False
    if path.suffix.lower() in {".py", ".sh"}:
        return True
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def _check_executable_permissions(repo_root: Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    for folder in ("bin", "scripts"):
        d = repo_root / folder
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not _is_script_candidate(p):
                continue
            rel = p.relative_to(repo_root).as_posix()
            if not os.access(p, os.X_OK):
                errors.append(
                    f"{rel}: [permissions] missing executable bit (+x); run `chmod +x {rel}`"
                )

    if (repo_root / ".git").exists() and shutil.which("git"):
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-s", "--", "bin", "scripts"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) != 2:
                    continue
                mode = parts[0].split()[0]
                rel = parts[1].strip()
                p = repo_root / rel
                if not p.exists() or not _is_script_candidate(p):
                    continue
                if mode not in ("100755", "120000"):
                    errors.append(
                        f"{rel}: [permissions] git index mode is {mode} (expected 100755); "
                        f"run `chmod +x {rel}` or `git update-index --chmod=+x {rel}`"
                    )
    return errors


def run_arch_guard() -> List[str]:
    findings: List[str] = []
    py_targets: List[Path] = []
    for sub in ("douyin_bot", "bin", "scripts"):
        base = REPO_ROOT / sub
        if base.is_dir():
            py_targets.extend(sorted(base.rglob("*.py")))

    for path in py_targets:
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel == "scripts/arch-guard.py":
            continue
        findings.extend(_check_python_ast(path, rel))

    findings.extend(_check_js_probes())
    findings.extend(_check_configs_and_dependencies())
    findings.extend(_check_executable_permissions())
    return findings


def main() -> int:
    findings = run_arch_guard()
    if findings:
        print(f"[arch-guard] FAILED — {len(findings)} redline violation(s):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(
        "[arch-guard] PASS — all architecture, anti-detection, security, dependency & permission redlines verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
