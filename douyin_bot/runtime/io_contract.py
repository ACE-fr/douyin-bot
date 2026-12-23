#!/usr/bin/env python3
"""
douyin_bot.runtime.io_contract — CLI output contract, exit codes, TaskBudget, and stderr heartbeat.

Invariants:
  - stdout is ALWAYS a single clean JSON object (sanitized of lone UTF-16 surrogates).
  - Progress heartbeats and diagnostic warnings go ONLY to stderr.
  - Standard exit codes: 0 / 1 / 2 / 3 / 4 / 5 / 6 / 75.
"""
from __future__ import annotations

import json
import random
import sys
import time
from typing import Any, Callable, Optional

EXIT_OK = 0
EXIT_RUNTIME_ERR = 1
EXIT_INVALID_ARG = 2
EXIT_CAPTCHA_OR_AUTH = 3
EXIT_FAILED_DEFINITE = 4
EXIT_BLOCKED_GATE = 5
EXIT_UNKNOWN_AUDIT = 6
EXIT_LOCK_BUSY = 75


def sanitize_surrogates(obj: Any) -> Any:
    """Recursively strip/replace lone UTF-16 surrogates so JSON/stdout UTF-8 never crashes."""
    if isinstance(obj, str):
        return obj.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(obj, list):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, dict):
        return {sanitize_surrogates(k): sanitize_surrogates(v) for k, v in obj.items()}
    return obj


def out_json(obj: Any, code: int = EXIT_OK) -> None:
    """Print single sanitized JSON object to stdout and exit with the specified code."""
    print(json.dumps(sanitize_surrogates(obj), ensure_ascii=False))
    sys.exit(code)


def emit_heartbeat(
    stage: str,
    elapsed_s: float,
    detail: str = "",
    enabled: bool = True,
) -> None:
    """Write a progress heartbeat line to stderr only (never stdout)."""
    if not enabled:
        return
    clean_stage = str(sanitize_surrogates(stage or "")).strip()
    clean_detail = str(sanitize_surrogates(detail or "")).strip()
    try:
        elapsed_val = float(elapsed_s)
    except (ValueError, TypeError):
        elapsed_val = 0.0
    line = f"[douyin-ctl] {elapsed_val:.1f}s {clean_stage}"
    if clean_detail:
        line = f"{line} {clean_detail}"
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:
        pass


def human_pause(min_s: float = 0.45, max_s: float = 1.25) -> float:
    """Sleep for a uniform human-like duration and return the actual sleep seconds."""
    dur = random.uniform(min_s, max_s)
    time.sleep(dur)
    return dur


class TaskBudget:
    """Unified timeout + stderr-only heartbeat budget (replaces ReadBudget / ActionBudget)."""

    def __init__(
        self,
        timeout_s: float = 45.0,
        heartbeat_s: float = 5.0,
        cleanup_buffer_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        unlimited_remaining_is_none: bool = False,
    ) -> None:
        self.timeout_s = max(0.0, float(timeout_s or 0.0))
        self.heartbeat_s = max(0.0, float(heartbeat_s or 0.0))
        self.clock = clock
        self.started_at = self.clock()
        self.last_heartbeat_at = self.started_at
        self.heartbeat_count = 0
        self.timed_out = False
        self._unlimited_remaining_is_none = bool(unlimited_remaining_is_none)
        if self.timeout_s > 0.0:
            raw_buf = float(cleanup_buffer_s)
            eff_buf = min(raw_buf, self.timeout_s * 0.25) if self.timeout_s < 8.0 else raw_buf
            self.cleanup_buffer_s = max(0.0, eff_buf)
        else:
            self.cleanup_buffer_s = 0.0

    @property
    def deadline(self) -> Optional[float]:
        if self.timeout_s <= 0.0:
            return None
        return self.started_at + max(0.0, self.timeout_s - self.cleanup_buffer_s)

    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started_at)

    def remaining(self) -> Optional[float]:
        dl = self.deadline
        if dl is None:
            return None if self._unlimited_remaining_is_none else float("inf")
        return max(0.0, dl - self.clock())

    def expired(self) -> bool:
        dl = self.deadline
        if dl is not None and self.clock() >= dl:
            self.timed_out = True
            return True
        return False

    def cap_timeout(self, desired_s: float, floor_s: float = 0.0) -> float:
        dl = self.deadline
        if dl is None:
            return float(desired_s)
        rem = max(0.0, dl - self.clock())
        if rem <= 0.0:
            self.timed_out = True
            return 0.0
        return max(float(floor_s), min(float(desired_s), rem))

    def beat(self, stage: str, detail: str = "", force: bool = False) -> bool:
        if self.heartbeat_s <= 0.0:
            return False
        now = self.clock()
        if not force and (now - self.last_heartbeat_at) < self.heartbeat_s:
            return False
        self.last_heartbeat_at = now
        self.heartbeat_count += 1
        emit_heartbeat(stage, max(0.0, now - self.started_at), detail=detail, enabled=True)
        return True

    def maybe_heartbeat(self, stage: str, detail: str = "", force: bool = False) -> bool:
        return self.beat(stage, detail=detail, force=force)


__all__ = [
    "EXIT_OK",
    "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG",
    "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE",
    "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT",
    "EXIT_LOCK_BUSY",
    "sanitize_surrogates",
    "out_json",
    "emit_heartbeat",
    "human_pause",
    "TaskBudget",
]
