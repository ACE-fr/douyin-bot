#!/usr/bin/env python3
"""
douyin_bot.js — Pure anonymous JS function asset loader and contract helpers.

Every `.js` file in this directory is a standalone anonymous function expression:
  `(function(args) { "use strict"; ... })`
with NO trailing semicolon, ZERO `window.__` global mutations, ZERO `Runtime.enable`,
ZERO Webpack obfuscated hash classes, and ZERO hardcoded 1280x720 viewport coordinates.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

JS_DIR: Path = Path(__file__).resolve().parent

JS_MODULES: Tuple[str, ...] = (
    "locator.js",
    "fiber_reader.js",
    "composer.js",
    "safety.js",
    "chat_probe.js",
    "media_probe.js",
)


def list_js_files() -> List[Path]:
    """Return sorted paths to all `.js` function assets in `douyin_bot/js/`."""
    return sorted(p for p in JS_DIR.glob("*.js") if p.is_file())


def load_js_source(name: str) -> str:
    """
    Read a JS function expression from `douyin_bot/js/<name>` via `runtime.cdp.load_js_fn`
    when available, falling back to direct file read.
    """
    try:
        from douyin_bot.runtime.cdp import load_js_fn

        return load_js_fn(name, js_dir=JS_DIR)
    except Exception:
        fname = name if name.endswith(".js") else f"{name}.js"
        if "/" in fname or "\\" in fname or ".." in fname:
            raise ValueError(f"Invalid JS asset name: {name!r}")
        target = (JS_DIR / fname).resolve()
        if target.parent != JS_DIR.resolve() or not target.is_file():
            raise FileNotFoundError(f"JS asset not found: {target}")
        return target.read_text(encoding="utf-8").strip().rstrip(";").strip()


def validate_js_wrapper(source: str) -> Optional[str]:
    """
    Verify that `source` is wrapped as `(function(args) { "use strict"; ... })`
    with no trailing semicolon. Returns an error message or None when valid.
    """
    stripped = (source or "").strip()
    if not stripped:
        return "empty_js_source"
    if stripped.endswith(";"):
        return "trailing_semicolon_forbidden"
    if not stripped.startswith("(function(") or not stripped.endswith("})"):
        return "must_be_parenthesized_anonymous_function_expression"
    if '"use strict";' not in stripped[:120] and "'use strict';" not in stripped[:120]:
        return "missing_use_strict_directive"
    return None


__all__ = [
    "JS_DIR",
    "JS_MODULES",
    "list_js_files",
    "load_js_source",
    "validate_js_wrapper",
]
