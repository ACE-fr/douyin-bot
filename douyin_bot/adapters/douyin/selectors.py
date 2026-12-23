#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.selectors — Declarative SelectorSpec registry for Douyin Web.

Design invariants (verified against live Pi 5 Chromium DOM):
  - ZERO Webpack obfuscated hash classes (no `.zO7imT_G`, no `.dGX2pCQi`).
  - ZERO hardcoded 1280x720 absolute pixel coordinates (all geometry bounds are viewport ratios
    or dynamic element measurements).
  - ZERO Draft.js hard-locks (Slate / ByteDance editor-kit `[data-slate-editor="true"]` primary,
    with universal Lexical/ARIA/contenteditable/textarea/legacy fallbacks).
  - `/chat` primary paths anchored on live-verified native `[data-e2e]` attributes:
    `conversation-item`, `msg-item-content`, `msg-item-reference`, `msg-input`.
  - Standalone `/video/<id>` supports both `[data-e2e="video-player-digg|collect"]` (Tier B/C
    state anchor even when 0x0) and `[data-e2e="detail-video-info"]` scoped visible action bar.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class SelectorSpec:
    """Declarative, versionable DOM locator specification consumable by `douyin_bot/js/locator.js`."""

    name: str
    domain: str  # "work" | "chat" | "shared"
    selectors: Tuple[str, ...]
    scope_selectors: Tuple[str, ...] = ()
    scope_attr_name: Optional[str] = None
    min_width: float = 1.0
    min_height: float = 1.0
    max_width: Optional[float] = None
    max_height: Optional[float] = None
    min_left_ratio: Optional[float] = None
    max_left_ratio: Optional[float] = None
    min_right_ratio: Optional[float] = None
    max_right_ratio: Optional[float] = None
    min_top_ratio: Optional[float] = None
    max_top_ratio: Optional[float] = None
    text_regex: Optional[str] = None
    exclude_text_regex: Optional[str] = None
    exclude_closest: Optional[str] = None
    allow_hidden_state: bool = False
    notes: str = ""

    def to_locator_args(self, **overrides: Any) -> Dict[str, Any]:
        """Serialize this spec into structured JSON arguments for `locator.js`."""
        payload: Dict[str, Any] = {
            "action": "locate",
            "selectors": list(self.selectors),
            "min_width": self.min_width,
            "min_height": self.min_height,
            "include_hidden": self.allow_hidden_state,
        }
        if self.scope_selectors:
            payload["scope_selectors"] = list(self.scope_selectors)
        if self.scope_attr_name:
            payload["scope_attr_name"] = self.scope_attr_name
        for field_name in (
            "max_width",
            "max_height",
            "min_left_ratio",
            "max_left_ratio",
            "min_right_ratio",
            "max_right_ratio",
            "min_top_ratio",
            "max_top_ratio",
            "text_regex",
            "exclude_text_regex",
            "exclude_closest",
        ):
            val = getattr(self, field_name)
            if val is not None:
                payload[field_name] = val
        payload.update(overrides)
        return payload


def compute_popover_upward_safe_top(viewport_height: float, ratio: float = 0.75) -> float:
    """
    Compute dynamic vertical threshold above which share popovers can expand downward safely.
    Replaces legacy hardcoded `POPOVER_UPWARD_SAFE_TOP = 540.0` (which assumed 720p viewport).
    """
    vh = max(320.0, float(viewport_height or 720.0))
    clamped_ratio = max(0.45, min(0.90, float(ratio)))
    return round(vh * clamped_ratio, 1)


SELECTORS: Dict[str, SelectorSpec] = {
    # ------------------------------------------------------------------
    # Shared Navigation & Header
    # ------------------------------------------------------------------
    "header_bar": SelectorSpec(
        name="header_bar",
        domain="work",
        selectors=("#douyin-header", "header"),
        min_width=200.0,
        min_height=24.0,
        max_top_ratio=0.25,
        notes="Live work Tab header bottom=56px; absent on /chat Tab (Deviation 7).",
    ),
    "side_navigation": SelectorSpec(
        name="side_navigation",
        domain="work",
        selectors=('[data-e2e="douyin-navigation"]', "nav"),
        min_width=40.0,
        min_height=120.0,
        max_left_ratio=0.25,
        notes="Left navigation rail on work Tab (x=0..160 on 1280px).",
    ),
    # ------------------------------------------------------------------
    # Work Tab: Video / Note / Article Action Bar & Player
    # ------------------------------------------------------------------
    "work_like_state": SelectorSpec(
        name="work_like_state",
        domain="work",
        selectors=('[data-e2e="video-player-digg"]',),
        allow_hidden_state=True,
        notes="Live Deviation 5: may be 0x0 on standalone /video/<id>, still valid Tier B/C state anchor.",
    ),
    "work_collect_state": SelectorSpec(
        name="work_collect_state",
        domain="work",
        selectors=('[data-e2e="video-player-collect"]',),
        allow_hidden_state=True,
        notes="Live Deviation 5: may be 0x0 on standalone /video/<id>, still valid Tier B/C state anchor.",
    ),
    "detail_video_info": SelectorSpec(
        name="detail_video_info",
        domain="work",
        selectors=('[data-e2e="detail-video-info"]',),
        scope_attr_name="data-e2e-aweme-id",
        min_width=120.0,
        min_height=24.0,
        notes="Visible action bar container on standalone /video/<id> carrying data-e2e-aweme-id.",
    ),
    "work_share_trigger": SelectorSpec(
        name="work_share_trigger",
        domain="work",
        selectors=(
            '[data-e2e="video-player-share"]',
            '[data-e2e="video-share-icon-container"]',
            '[data-e2e="video-share-container"]',
        ),
        min_width=16.0,
        min_height=16.0,
        notes="Prefer visible player share button; fallback to detail-video-info share icon container.",
    ),
    "player_play_btn": SelectorSpec(
        name="player_play_btn",
        domain="work",
        selectors=("xg-icon.xgplayer-play",),
        allow_hidden_state=True,
        notes="xgplayer play/pause icon (data-state='play'|'pause').",
    ),
    "player_autoplay_switch": SelectorSpec(
        name="player_autoplay_switch",
        domain="work",
        selectors=('[data-e2e="video-player-auto-play"]',),
        allow_hidden_state=True,
        notes="Live Deviation 6: NEVER trust button.xg-switch aria-checked; only data-e2e-state or .xg-switch-checked.",
    ),
    "profile_follow_btn": SelectorSpec(
        name="profile_follow_btn",
        domain="work",
        selectors=(
            '[data-e2e="user-info-follow-btn"]',
            '[data-e2e="user-info"] button.semi-button',
            '[data-e2e="user-info"] button',
        ),
        min_width=36.0,
        min_height=20.0,
        text_regex=r"^(?:关注|已关注|互相关注|回关)$",
        notes="Live Deviation 5: on /video/<id> author follow button is button.semi-button inside [data-e2e='user-info'].",
    ),
    "profile_dm_btn": SelectorSpec(
        name="profile_dm_btn",
        domain="work",
        selectors=(
            '[data-e2e="user-info"] button.semi-button-secondary',
            "button.semi-button-secondary",
            'button, a, [role="button"]',
        ),
        min_width=36.0,
        min_height=22.0,
        text_regex=r"^(?:私信|发私信)$",
        notes="Profile page DM trigger; requires SSR hydration check (__reactProps.onClick).",
    ),
    # ------------------------------------------------------------------
    # Work Tab: Comments & Universal Rich-Text Composer (Slate / editor-kit)
    # ------------------------------------------------------------------
    "comment_list": SelectorSpec(
        name="comment_list",
        domain="work",
        selectors=('[data-e2e="comment-list"]',),
        min_width=100.0,
        min_height=60.0,
    ),
    "comment_item": SelectorSpec(
        name="comment_item",
        domain="work",
        scope_selectors=('[data-e2e="comment-list"]',),
        selectors=('[data-e2e="comment-item"]',),
        min_width=100.0,
        min_height=24.0,
        exclude_closest=".comment-input-container, .comment-input-inner-container",
    ),
    "comment_like_btn": SelectorSpec(
        name="comment_like_btn",
        domain="work",
        scope_selectors=('[data-e2e="comment-item"]',),
        selectors=(
            '[data-e2e="comment-item-like"]',
            '[aria-label*="赞"]',
            "p:has(svg)",
            "p",
        ),
        min_width=12.0,
        min_height=12.0,
        notes="Scoped strictly inside target [data-e2e='comment-item']; first p with svg is like, second is dislike.",
    ),
    "comment_composer_trigger": SelectorSpec(
        name="comment_composer_trigger",
        domain="work",
        scope_selectors=(
            '[data-e2e="feed-active-video"] #merge-all-comment-container',
            "#merge-all-comment-container",
            "#comment-input-container",
            ".comment-input-container",
        ),
        selectors=(
            ".comment-input-inner-container",
            '[contenteditable="true"]',
            "textarea",
        ),
        min_width=120.0,
        min_height=24.0,
        max_height=200.0,
        notes="Live Deviation 1: comment editor lazy-mounts after clicking .comment-input-inner-container left text zone.",
    ),
    "comment_composer_editor": SelectorSpec(
        name="comment_composer_editor",
        domain="work",
        scope_selectors=(
            '[data-e2e="feed-active-video"] #merge-all-comment-container',
            "#merge-all-comment-container",
            "#comment-input-container",
            ".comment-input-container",
        ),
        selectors=(
            '[data-slate-editor="true"][contenteditable="true"]',
            '[data-lexical-editor="true"][contenteditable="true"]',
            '[role="textbox"][contenteditable="true"]',
            '.editor-kit-container[contenteditable="true"]',
            '.public-DraftEditor-content[contenteditable="true"]',
            '[contenteditable="true"]',
            "textarea",
        ),
        min_width=80.0,
        min_height=18.0,
        max_height=220.0,
        notes="Live Deviation 1: Draft.js retired; supports Slate/editor-kit/Lexical/ARIA/contenteditable universally.",
    ),
    "comment_reply_expand_btn": SelectorSpec(
        name="comment_reply_expand_btn",
        domain="work",
        scope_selectors=('[data-e2e="comment-item"]',),
        selectors=(
            "button.comment-reply-expand-btn",
            'button, [role="button"], span',
        ),
        min_width=24.0,
        min_height=14.0,
        text_regex=r"^展开(?:\d+条回复|更多(?:回复)?)$",
    ),
    # ------------------------------------------------------------------
    # Work Tab: Feed, Hotboard & Notifications (ZERO Obfuscated Hashes!)
    # ------------------------------------------------------------------
    "feed_active_video": SelectorSpec(
        name="feed_active_video",
        domain="work",
        selectors=(
            '[data-e2e="feed-active-video"]',
            ".swiper-slide-active",
        ),
        min_width=100.0,
        min_height=100.0,
    ),
    "feed_live": SelectorSpec(
        name="feed_live",
        domain="work",
        selectors=('[data-e2e="feed-live"]', '[data-e2e="live-room-entry"]'),
        min_width=60.0,
        min_height=60.0,
    ),
    "hot_video_links": SelectorSpec(
        name="hot_video_links",
        domain="work",
        selectors=('a[data-e2e="alink-item"][href*="/video/"]', 'a[href*="/video/"]', 'a[href*="/note/"]'),
        min_width=0.0,
        min_height=0.0,
        allow_hidden_state=True,
        notes="Live Deviation 8: /hot mounts 0x0 hidden <a data-e2e='alink-item' href='/video/7...'>; canary samples real video aweme_id from href, NEVER hot/search/list group_id.",
    ),
    "header_notice_entry": SelectorSpec(
        name="header_notice_entry",
        domain="work",
        scope_selectors=("#douyin-header", "header"),
        selectors=(
            '[data-e2e="douyin-header-notice"]',
            '[data-e2e="header-notice"]',
            '[aria-label*="通知"]',
        ),
        min_width=16.0,
        min_height=16.0,
        min_left_ratio=0.50,
    ),
    "notice_list": SelectorSpec(
        name="notice_list",
        domain="work",
        selectors=('[data-e2e="notice-list"]', '[role="dialog"] [role="list"]'),
        min_width=160.0,
        min_height=120.0,
        notes="Zero obfuscated hashes (retired legacy .dGX2pCQi).",
    ),
    "notice_filter_trigger": SelectorSpec(
        name="notice_filter_trigger",
        domain="work",
        selectors=('[data-e2e="cur-filter"]',),
        min_width=24.0,
        min_height=16.0,
    ),
    "notice_filter_option": SelectorSpec(
        name="notice_filter_option",
        domain="work",
        selectors=('[role="option"]', '[role="menuitem"]', "li", "div, span"),
        min_width=20.0,
        min_height=14.0,
        notes="Zero obfuscated hashes (retired legacy .zO7imT_G).",
    ),
    # ------------------------------------------------------------------
    # Chat Tab (/chat): 4 Native [data-e2e] Anchors + Slate Composer
    # ------------------------------------------------------------------
    "chat_conversation_item": SelectorSpec(
        name="chat_conversation_item",
        domain="chat",
        selectors=('[data-e2e="conversation-item"]',),
        min_width=120.0,
        min_height=36.0,
        max_left_ratio=0.45,
        notes="Live Discovery 2: native [data-e2e='conversation-item'] anchor; 3rd ancestor is left scroller.",
    ),
    "chat_msg_item_content": SelectorSpec(
        name="chat_msg_item_content",
        domain="chat",
        selectors=('[data-e2e="msg-item-content"]',),
        min_width=8.0,
        min_height=14.0,
        min_left_ratio=0.20,
        notes="Live Discovery 2: native [data-e2e='msg-item-content'] message bubble click area.",
    ),
    "chat_msg_item_reference": SelectorSpec(
        name="chat_msg_item_reference",
        domain="chat",
        selectors=('[data-e2e="msg-item-reference"]',),
        min_width=12.0,
        min_height=12.0,
        notes="Live Discovery 2: native [data-e2e='msg-item-reference'] quoted message block.",
    ),
    "chat_msg_input_container": SelectorSpec(
        name="chat_msg_input_container",
        domain="chat",
        selectors=('[data-e2e="msg-input"]',),
        min_width=180.0,
        min_height=40.0,
        min_top_ratio=0.55,
        notes="Live Discovery 2: native [data-e2e='msg-input'] bottom composer container.",
    ),
    "chat_composer_editor": SelectorSpec(
        name="chat_composer_editor",
        domain="chat",
        scope_selectors=('[data-e2e="msg-input"]',),
        selectors=(
            '[data-slate-editor="true"][contenteditable="true"]',
            '[data-lexical-editor="true"][contenteditable="true"]',
            '[role="textbox"][contenteditable="true"]',
            '.editor-kit-container[contenteditable="true"]',
            '[contenteditable="true"]',
            "textarea",
        ),
        min_width=80.0,
        min_height=20.0,
        notes="Live Deviation 1: /chat editor is Slate editor-kit [data-slate-editor='true'][contenteditable='true'] without role='textbox'.",
    ),
    "chat_image_file_input": SelectorSpec(
        name="chat_image_file_input",
        domain="chat",
        scope_selectors=('[data-e2e="msg-input"]',),
        selectors=(
            'input[type="file"][accept*="image"]',
            'input[type="file"]',
        ),
        allow_hidden_state=True,
        notes="Hidden file input scoped inside [data-e2e='msg-input'] for DOM.setFileInputFiles.",
    ),
    "chat_search_input": SelectorSpec(
        name="chat_search_input",
        domain="chat",
        selectors=(
            'input.semi-input[placeholder="搜索"]',
            'input[placeholder*="搜索"]',
            '[role="searchbox"]',
        ),
        min_width=60.0,
        min_height=16.0,
        max_left_ratio=0.45,
        max_top_ratio=0.25,
    ),
}


def get_selector_spec(name: str) -> SelectorSpec:
    """Lookup a registered `SelectorSpec` by key, raising KeyError with helpful diagnostics."""
    if name not in SELECTORS:
        raise KeyError(f"Unknown SelectorSpec: {name!r} (available: {sorted(SELECTORS)})")
    return SELECTORS[name]


__all__ = [
    "SelectorSpec",
    "SELECTORS",
    "get_selector_spec",
    "compute_popover_upward_safe_top",
]
