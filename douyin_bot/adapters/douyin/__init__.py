#!/usr/bin/env python3
"""douyin_bot.adapters.douyin — Single source of truth for Douyin selectors, APIs, errors, evidence, and canary specs."""
from __future__ import annotations

from . import canary_spec, endpoints, errors, evidence, selectors
from .canary_spec import CANARY_SUITES, CanaryCheckSpec, CanarySuiteSpec, get_canary_suite
from .endpoints import ENDPOINTS, classify_work_type, extract_feed_sample_aweme_ids, match_endpoint
from .errors import (
    AUTH_ERROR_CODES,
    CHAT_REJECT_TOAST_RE,
    DOUYIN_ERROR_MAP,
    RATE_LIMIT_ERROR_CODES,
    RESTRICTED_COMMENT_CODES,
    classify_toast,
    translate_douyin_error,
)
from .evidence import (
    EvidenceSignal,
    arbitrate_binary_state,
    arbitrate_chat_send,
    arbitrate_comment_like_state,
    arbitrate_work_react_state,
)
from .selectors import SELECTORS, SelectorSpec, compute_popover_upward_safe_top, get_selector_spec

__all__ = [
    "selectors",
    "endpoints",
    "errors",
    "evidence",
    "canary_spec",
    "SelectorSpec",
    "SELECTORS",
    "get_selector_spec",
    "compute_popover_upward_safe_top",
    "ENDPOINTS",
    "match_endpoint",
    "classify_work_type",
    "extract_feed_sample_aweme_ids",
    "DOUYIN_ERROR_MAP",
    "AUTH_ERROR_CODES",
    "RATE_LIMIT_ERROR_CODES",
    "RESTRICTED_COMMENT_CODES",
    "CHAT_REJECT_TOAST_RE",
    "translate_douyin_error",
    "classify_toast",
    "EvidenceSignal",
    "arbitrate_binary_state",
    "arbitrate_work_react_state",
    "arbitrate_comment_like_state",
    "arbitrate_chat_send",
    "CanaryCheckSpec",
    "CanarySuiteSpec",
    "CANARY_SUITES",
    "get_canary_suite",
]
