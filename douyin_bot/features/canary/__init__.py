#!/usr/bin/env python3
"""douyin_bot.features.canary — Read-only frontend/protocol canary probe and sanitized fixture dumper."""
from __future__ import annotations

from .runner import (
    CanaryCheckResult,
    cmd_canary,
    dump_canary_fixtures,
    evaluate_canary_status,
    extract_video_ids_from_hrefs,
    register_canary_subparser,
    run_canary,
    sanitize_captured_snapshot,
)

__all__ = [
    "CanaryCheckResult",
    "evaluate_canary_status",
    "extract_video_ids_from_hrefs",
    "sanitize_captured_snapshot",
    "dump_canary_fixtures",
    "run_canary",
    "register_canary_subparser",
    "cmd_canary",
]
