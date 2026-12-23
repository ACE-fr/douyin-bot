#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.canary_spec — Read-only canary probe suites and tiered assertions.

Defines what `douyin-ctl.py canary --suite core|chat|work|all` checks without performing ANY
write action, and maps each contract check to `required` (failure -> `broken`, exit 4) vs
`optional` (failure -> `degraded`, exit 0 with warning).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class CanaryCheckSpec:
    """Single read-only contract check within a canary suite."""

    check_id: str
    domain: str  # "chat" | "hot" | "work"
    description: str
    severity: str  # "required" -> broken | "degraded" -> degraded
    selector_key: str = ""
    endpoint_key: str = ""
    fiber_kind: str = ""


@dataclass(frozen=True)
class CanarySuiteSpec:
    """Named collection of read-only canary checks."""

    name: str
    description: str
    domains: Tuple[str, ...]
    checks: Tuple[CanaryCheckSpec, ...]


CHAT_CHECKS: Tuple[CanaryCheckSpec, ...] = (
    CanaryCheckSpec(
        check_id="chat.safety_clear",
        domain="chat",
        description="/chat Tab is logged in with zero captcha/login modal",
        severity="required",
    ),
    CanaryCheckSpec(
        check_id="chat.conversation_item_anchor",
        domain="chat",
        description="Native [data-e2e='conversation-item'] anchors visible in /chat sidebar",
        severity="required",
        selector_key="chat_conversation_item",
    ),
    CanaryCheckSpec(
        check_id="chat.conversation_fiber_proto",
        domain="chat",
        description="fiber_reader extracts prototype-chained conversation props (id/bizType/unreadCount/isMuted)",
        severity="degraded",
        selector_key="chat_conversation_item",
        fiber_kind="conversation",
    ),
    CanaryCheckSpec(
        check_id="chat.msg_input_slate",
        domain="chat",
        description="Native [data-e2e='msg-input'] contains Slate/editor-kit contenteditable composer",
        severity="degraded",
        selector_key="chat_composer_editor",
    ),
    CanaryCheckSpec(
        check_id="chat.msg_item_content_anchor",
        domain="chat",
        description="Native [data-e2e='msg-item-content'] bubble anchors present when conversation is open",
        severity="degraded",
        selector_key="chat_msg_item_content",
        fiber_kind="message",
    ),
)

HOT_CHECKS: Tuple[CanaryCheckSpec, ...] = (
    CanaryCheckSpec(
        check_id="hot.safety_clear",
        domain="hot",
        description="/hot page has zero captcha or blocking login modal",
        severity="required",
    ),
    CanaryCheckSpec(
        check_id="hot.xhr_hot_search_list",
        domain="hot",
        description="/aweme/v1/web/hot/search/list/ captured (www or www-hj subdomain)",
        severity="required",
        endpoint_key="hot_search_list",
    ),
    CanaryCheckSpec(
        check_id="hot.header_measured",
        domain="hot",
        description="#douyin-header / header dynamic height measurable on work Tab",
        severity="degraded",
        selector_key="header_bar",
    ),
    CanaryCheckSpec(
        check_id="hot.sample_video_discovered",
        domain="hot",
        description="Public non-live video aweme_id discovered via /hot links or tab/feed (never hot group_id)",
        severity="degraded",
        selector_key="hot_video_links",
    ),
)

WORK_CHECKS: Tuple[CanaryCheckSpec, ...] = (
    CanaryCheckSpec(
        check_id="work.safety_clear",
        domain="work",
        description="Sample work page has zero captcha/login modal and is available",
        severity="required",
    ),
    CanaryCheckSpec(
        check_id="work.xhr_aweme_detail",
        domain="work",
        description="Passive /aweme/v1/web/aweme/detail/ JSON parsed with aweme_id & user_digged/collect_stat",
        severity="required",
        endpoint_key="aweme_detail",
    ),
    CanaryCheckSpec(
        check_id="work.action_bar_state_and_target",
        domain="work",
        description="Tier B/C state anchor ([data-e2e='video-player-digg|collect']) and visible click target ([data-e2e='detail-video-info'] or player)",
        severity="required",
        selector_key="detail_video_info",
    ),
    CanaryCheckSpec(
        check_id="work.autoplay_switch_contract",
        domain="work",
        description="media_probe reads autoplay state safely without trusting static aria-checked='true'",
        severity="degraded",
        selector_key="player_autoplay_switch",
    ),
    CanaryCheckSpec(
        check_id="work.comment_list_and_trigger",
        domain="work",
        description="[data-e2e='comment-list'] and lazy comment composer trigger present",
        severity="degraded",
        selector_key="comment_list",
    ),
)

CANARY_SUITES: Dict[str, CanarySuiteSpec] = {
    "chat": CanarySuiteSpec(
        name="chat",
        description="Read-only /chat Tab contract verification (never reloads /chat)",
        domains=("chat",),
        checks=CHAT_CHECKS,
    ),
    "work": CanarySuiteSpec(
        name="work",
        description="Read-only /hot and public sample work page contract verification (parks work Tab on exit)",
        domains=("hot", "work"),
        checks=HOT_CHECKS + WORK_CHECKS,
    ),
    "core": CanarySuiteSpec(
        name="core",
        description="Fast daily read-only core canary (/chat + /hot)",
        domains=("chat", "hot"),
        checks=CHAT_CHECKS + HOT_CHECKS,
    ),
    "all": CanarySuiteSpec(
        name="all",
        description="Full read-only canary across /chat, /hot, and a public sample work page",
        domains=("chat", "hot", "work"),
        checks=CHAT_CHECKS + HOT_CHECKS + WORK_CHECKS,
    ),
}


def get_canary_suite(name: str = "core") -> CanarySuiteSpec:
    key = str(name or "core").strip().lower()
    if key not in CANARY_SUITES:
        raise ValueError(f"Unknown canary suite: {name!r} (expected one of {sorted(CANARY_SUITES)})")
    return CANARY_SUITES[key]


__all__ = [
    "CanaryCheckSpec",
    "CanarySuiteSpec",
    "CHAT_CHECKS",
    "HOT_CHECKS",
    "WORK_CHECKS",
    "CANARY_SUITES",
    "get_canary_suite",
]
