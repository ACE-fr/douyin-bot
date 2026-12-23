#!/usr/bin/env python3
"""
douyin_bot.features.share.helpers — Pure helpers, dynamic upward popover geometry,
outcome classifier, and CDPNetworkTap-backed ShareNetworkCapture.

Key v2.1 invariants:
  - Dynamic upward popover safe-top via `selectors.compute_popover_upward_safe_top(vh)`
    (scales smoothly to any viewport height).
  - `ShareNetworkCapture` backed by unified `CDPNetworkTap` (OPTIONS/Preflight suppression,
    binary Protobuf HTTP 200 & CDP evicted-body recovery).
  - ZERO dynamic JS string interpolation and ZERO CDP Runtime domain enable.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints, selectors
from douyin_bot.features.comment import helpers as comment_helpers
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, guards, ledger, lock, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap

STATE_DB = config.STATE_DB
SEND_ENV_FILE = config.SEND_ENV_FILE
LOCK_WRAPPER = config.LOCK_WRAPPER
DEFAULT_LOCKFILE = config.DEFAULT_LOCKFILE

DEFAULT_SHARE_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_NOTE_CHARS = 300
TRIGGER_MIN_SIZE = 16.0
POPOVER_MIN_WIDTH = 160.0
POPOVER_MIN_HEIGHT = 180.0
POPOVER_UPWARD_SAFE_TOP = selectors.compute_popover_upward_safe_top(720.0)
POPOVER_OPEN_TIMEOUT = 3.5
HEADER_SAFE_TOP = comment_helpers.HEADER_SAFE_TOP


def _default_dryrun_shot_path(filename: str) -> str:
    if config._read_env("DOUYIN_BOT_TMP_DIR", legacy="SEESTARS_TMP_DIR", default="").strip():
        return str(config.TMP_DIR / filename)
    return f"/tmp/{filename}"


DEFAULT_DRYRUN_SHOT = _default_dryrun_shot_path("douyin-share-dryrun.jpg")

AWEME_DETAIL_URL_RE = endpoints.AWEME_DETAIL_RE
SPOTLIGHT_RELATION_URL_RE = endpoints.SPOTLIGHT_RELATION_RE
WEB_SHORTEN_URL_RE = endpoints.WEB_SHORTEN_RE
SHARE_SEND_URL_RE = endpoints.SHARE_SEND_RE
SHARE_SEND_EXCLUDE_RE = endpoints.SHARE_SEND_EXCLUDE_RE

POSITIVE_SHARE_TOAST_RE = re.compile(r"已分享|分享成功|发送成功|已发送")
NEGATIVE_SHARE_TOAST_RE = re.compile(
    r"分享失败|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|频繁|太快|手速|稍后再试|"
    r"限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效|不存在|已删除"
)
GROUP_COUNT_SUFFIX_RE = re.compile(r"\s*[\(（]\d+[\)）]\s*$")

parse_target = comment_helpers.parse_target
extract_aweme_id = cdp_rt.extract_aweme_id
is_chat_url = cdp_rt.is_chat_url
CDPClient = cdp_rt.CDPClient


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Tab Helpers
# ---------------------------------------------------------------------------

def _already_under_lock(
    lockfile: Optional[str] = None,
    ancestor_pids: Optional[set] = None,
) -> bool:
    if (
        os.environ.get("DOUYIN_SHARE_LOCKED") == "1"
        or os.environ.get("DOUYIN_CTL_LOCKED") == "1"
    ):
        return True
    return lock.is_already_under_lock(
        lockfile=lockfile or config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE),
        env_flag="DOUYIN_SHARE_LOCKED",
        ancestor_pids=ancestor_pids,
    )


def _maybe_reexec_with_lock(
    lock_wait: float,
    lock_timeout: float,
    owner: str = "share",
) -> None:
    if _already_under_lock():
        return
    lock.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_SHARE_LOCKED",
        lockfile=config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE),
        lock_wrapper=LOCK_WRAPPER,
    )


def get_work_tab() -> Dict[str, Any]:
    return cdp_rt.get_work_tab()


def ensure_chat_tab(wait_hydrated: bool = True, timeout: float = 12.0) -> Dict[str, Any]:
    return cdp_rt.ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)


def get_chat_tab(create_if_missing: bool = False) -> Dict[str, Any]:
    return cdp_rt.get_chat_tab(create_if_missing=create_if_missing)


def park_work_and_refocus_chat(
    cdp: Any,
    work_target_id: str,
    db_path: Union[Path, str] = STATE_DB,
) -> Dict[str, Any]:
    return cdp_rt.park_work_and_refocus_chat(cdp, work_target_id, db_path=db_path)


def call_js_fn(cdp: Any, fn_decl: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    """Invoke a JS function declaration with structured JSON arguments (zero eval_js(f'...') interpolation)."""
    fn = getattr(cdp, "call_js_fn", None)
    if callable(fn):
        return fn(fn_decl, args=args, timeout=timeout)
    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        return eval_fn(fn_decl, timeout=timeout)
    return None


# ---------------------------------------------------------------------------
# Pure Helpers (Recipient, Note, Whitelist, Dynamic Upward Popover Geometry)
# ---------------------------------------------------------------------------

def normalize_recipient_name(name: str) -> str:
    """Normalize recipient display name (strip zero-width chars, collapse whitespace)."""
    if not name:
        return ""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(name))
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def resolve_share_ledger_key(aweme_id: str, recipient: str) -> str:
    """Deterministic douyin_actions target key: f'{aweme_id}:{normalize(to)}'."""
    aid = str(aweme_id or "").strip()
    norm_to = normalize_recipient_name(recipient)
    return f"{aid}:{norm_to}"


def validate_share_note(
    note: Optional[str],
    send_env_file: Optional[Union[Path, str]] = None,
) -> Tuple[bool, Optional[str]]:
    """Validate optional --note against length limit and guards.check_sensitive_text."""
    if not note:
        return True, None
    if len(note) > MAX_NOTE_CHARS:
        return False, f"share_note_too_long:{len(note)}>{MAX_NOTE_CHARS}"
    hit = guards.check_sensitive_text(note, send_env_file=send_env_file or SEND_ENV_FILE)
    if hit:
        return False, hit
    return True, None


def check_recipient_whitelist(
    recipient: str,
    db_path: Union[Path, str] = STATE_DB,
) -> Dict[str, Any]:
    """Read-only check against allowed_chats whitelist in state.db (exact match or '*')."""
    raw = (recipient or "").strip()
    norm = normalize_recipient_name(raw)
    resolved = Path(db_path)
    if not raw:
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "empty_recipient",
        }
    if not resolved.exists():
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "state_db_missing",
        }
    try:
        with db.open_db(resolved) as con:
            rows = con.execute(
                "SELECT chat_name FROM allowed_chats WHERE chat_name IN (?, ?, '*')",
                (raw, norm),
            ).fetchall()
    except sqlite3.OperationalError:
        return {
            "allowed": False,
            "recipient": raw,
            "matched_entry": None,
            "wildcard": False,
            "reason": "allowed_chats_table_missing",
        }

    names = [str(r["chat_name"]) for r in rows if r["chat_name"] is not None]
    for exact_cand in (raw, norm):
        if exact_cand in names:
            return {
                "allowed": True,
                "recipient": raw,
                "matched_entry": exact_cand,
                "wildcard": False,
                "reason": "exact_match",
            }
    if "*" in names:
        return {
            "allowed": True,
            "recipient": raw,
            "matched_entry": "*",
            "wildcard": True,
            "reason": "wildcard_match",
        }
    return {
        "allowed": False,
        "recipient": raw,
        "matched_entry": None,
        "wildcard": False,
        "reason": "not_in_whitelist",
    }


def _rect_is_visible(
    rect: Optional[Dict[str, Any]],
    min_w: float = TRIGGER_MIN_SIZE,
    min_h: float = TRIGGER_MIN_SIZE,
    display: str = "block",
    visibility: str = "visible",
    opacity: Any = 1.0,
    pointer_events: str = "auto",
) -> bool:
    if not isinstance(rect, dict):
        return False
    w = float(rect.get("width") or 0.0)
    h = float(rect.get("height") or 0.0)
    try:
        op = float(opacity)
    except Exception:
        op = 1.0
    return (
        w >= min_w
        and h >= min_h
        and (display or "").lower() != "none"
        and (visibility or "").lower() not in ("hidden", "collapse")
        and (pointer_events or "").lower() != "none"
        and op > 0.05
    )


def _rect_center(rect: Dict[str, Any]) -> Dict[str, float]:
    x = float(rect.get("x", rect.get("left", 0.0)))
    y = float(rect.get("y", rect.get("top", 0.0)))
    w = float(rect.get("width", 0.0))
    h = float(rect.get("height", 0.0))
    return {"x": round(x + w / 2.0, 1), "y": round(y + h / 2.0, 1)}


def evaluate_trigger_position_for_upward_popover(
    rect: Dict[str, Any],
    viewport: Optional[Dict[str, float]] = None,
    page_type: str = "video",
    min_safe_top: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Evaluate share trigger vertical placement for Douyin's UPWARD-opening ~468px share popover.

    Uses dynamic `selectors.compute_popover_upward_safe_top(vh)` (scales proportionally on
    any viewport height) instead of hardcoded 720p pixel constants.
    CRITICAL: NEVER centers the trigger in the viewport! Strictly aligns to `block='end'`.
    """
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw = float(vp.get("width", 1280.0))
    vh = float(vp.get("height", 720.0))

    top = float(rect.get("top", rect.get("y", 0.0)))
    height = float(rect.get("height", 0.0))
    bottom = float(rect.get("bottom", top + height))
    left = float(rect.get("left", rect.get("x", 0.0)))
    width = float(rect.get("width", 0.0))
    right = float(rect.get("right", left + width))

    dynamic_safe_top = (
        float(min_safe_top)
        if min_safe_top is not None
        else selectors.compute_popover_upward_safe_top(vh)
    )
    effective_min_top = min(dynamic_safe_top, max(HEADER_SAFE_TOP, vh - 180.0))
    horiz_ok = (left >= 0.0 and right <= vw)

    if page_type == "note":
        in_vp = (top >= HEADER_SAFE_TOP and bottom <= vh - 8.0 and horiz_ok)
        if in_vp:
            return {
                "needs_scroll": False,
                "scroll_block": None,
                "scroll_delta": 0.0,
                "effective_min_top": round(effective_min_top, 1),
                "trigger_top": round(top, 1),
                "trigger_bottom": round(bottom, 1),
                "upward_headroom_ok": top >= effective_min_top * 0.75,
                "reason": "note_rail_in_viewport",
            }
        return {
            "needs_scroll": True,
            "scroll_block": "end",
            "scroll_delta": round(bottom - (vh - 24.0), 1) if bottom > vh - 8.0 else round(top - effective_min_top, 1),
            "effective_min_top": round(effective_min_top, 1),
            "trigger_top": round(top, 1),
            "trigger_bottom": round(bottom, 1),
            "upward_headroom_ok": False,
            "reason": "note_trigger_offscreen_use_block_end",
        }

    if bottom > vh - 8.0:
        return {
            "needs_scroll": True,
            "scroll_block": "end",
            "scroll_delta": round(bottom - (vh - 24.0), 1),
            "effective_min_top": round(effective_min_top, 1),
            "trigger_top": round(top, 1),
            "trigger_bottom": round(bottom, 1),
            "upward_headroom_ok": False,
            "reason": "below_viewport_use_block_end",
        }

    if top < effective_min_top:
        return {
            "needs_scroll": True,
            "scroll_block": "end",
            "scroll_delta": round(top - effective_min_top, 1),
            "effective_min_top": round(effective_min_top, 1),
            "trigger_top": round(top, 1),
            "trigger_bottom": round(bottom, 1),
            "upward_headroom_ok": False,
            "reason": "too_high_for_upward_popover_use_block_end",
        }

    if not horiz_ok:
        return {
            "needs_scroll": True,
            "scroll_block": "end",
            "scroll_delta": 0.0,
            "effective_min_top": round(effective_min_top, 1),
            "trigger_top": round(top, 1),
            "trigger_bottom": round(bottom, 1),
            "upward_headroom_ok": True,
            "reason": "horizontally_offscreen_use_block_end",
        }

    return {
        "needs_scroll": False,
        "scroll_block": None,
        "scroll_delta": 0.0,
        "effective_min_top": round(effective_min_top, 1),
        "trigger_top": round(top, 1),
        "trigger_bottom": round(bottom, 1),
        "upward_headroom_ok": True,
        "reason": "in_safe_bottom_zone",
    }


def check_popover_clipping(
    popover_rect: Optional[Dict[str, Any]],
    viewport: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Check whether the mounted [data-e2e='video-share-container'] > div popover is clipped."""
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw = float(vp.get("width", 1280.0))
    vh = float(vp.get("height", 720.0))
    if not isinstance(popover_rect, dict):
        return {"ok": False, "clipped_top": False, "clipped_bottom": False, "reason": "missing_popover_rect"}
    top = float(popover_rect.get("top", popover_rect.get("y", 0.0)))
    left = float(popover_rect.get("left", popover_rect.get("x", 0.0)))
    w = float(popover_rect.get("width", 0.0))
    h = float(popover_rect.get("height", 0.0))
    bottom = float(popover_rect.get("bottom", top + h))
    right = float(popover_rect.get("right", left + w))

    if w < POPOVER_MIN_WIDTH or h < POPOVER_MIN_HEIGHT:
        return {
            "ok": False,
            "clipped_top": False,
            "clipped_bottom": False,
            "top": round(top, 1),
            "bottom": round(bottom, 1),
            "width": round(w, 1),
            "height": round(h, 1),
            "reason": f"popover_too_small:{round(w, 1)}x{round(h, 1)}",
        }
    clipped_top = top < -4.0
    clipped_bottom = bottom > vh + 8.0
    clipped_horiz = left < -4.0 or right > vw + 8.0
    return {
        "ok": not (clipped_top or clipped_bottom or clipped_horiz),
        "clipped_top": clipped_top,
        "clipped_bottom": clipped_bottom,
        "clipped_horiz": clipped_horiz,
        "top_overflow_px": round(abs(top), 1) if clipped_top else 0.0,
        "top": round(top, 1),
        "bottom": round(bottom, 1),
        "width": round(w, 1),
        "height": round(h, 1),
        "reason": (
            "clipped_above_viewport" if clipped_top
            else ("clipped_below_viewport" if clipped_bottom
                  else ("clipped_horizontally" if clipped_horiz else "fully_visible"))
        ),
    }


def select_share_trigger(
    candidates: List[Dict[str, Any]],
    page_type: str = "video",
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Select the authoritative share popover trigger for /video/, /article/, or /note/."""
    vp = viewport or {"width": 1280.0, "height": 720.0}
    preferred_e2e = "video-player-share" if page_type == "note" else "video-share-icon-container"
    fallback_e2e = "video-share-icon-container" if page_type == "note" else "video-player-share"

    accepted: List[Tuple[Tuple[int, int, int, float], Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates or []:
        idx = c.get("idx")
        e2e = str(c.get("e2e") or "").strip()
        rect = c.get("rect") or {}
        if not _rect_is_visible(
            rect,
            min_w=TRIGGER_MIN_SIZE,
            min_h=TRIGGER_MIN_SIZE,
            display=str(c.get("display") or "block"),
            visibility=str(c.get("visibility") or "visible"),
            opacity=c.get("opacity", 1.0),
            pointer_events=str(c.get("pointer_events") or "auto"),
        ):
            rejected.append({"idx": idx, "e2e": e2e, "reason": "hidden_or_too_small"})
            continue

        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            rejected.append({"idx": idx, "e2e": e2e, "reason": f"vid_mismatch:{feed_vid}!={expected_aweme_id}"})
            continue

        if e2e == preferred_e2e:
            sel_rank = 0
        elif e2e == fallback_e2e:
            sel_rank = 1
        else:
            sel_rank = 2

        if page_type == "note":
            ctx_rank = 0 if c.get("in_note_detail") else (1 if c.get("in_feed_active") else 2)
        else:
            ctx_rank = 0 if c.get("in_detail_video_info") else (1 if c.get("in_feed_active") else 2)

        pos = evaluate_trigger_position_for_upward_popover(rect, viewport=vp, page_type=page_type)
        pos_rank = 0 if not pos["needs_scroll"] else 1
        top_val = float(rect.get("top", rect.get("y", 0.0)))

        svg_rect = c.get("svg_rect")
        hover_rect = svg_rect if _rect_is_visible(svg_rect, min_w=12.0, min_h=12.0) else rect
        enriched = dict(c)
        enriched["selector"] = f'[data-e2e="{e2e}"]'
        enriched["hover_point"] = _rect_center(hover_rect)
        enriched["positioning"] = pos
        accepted.append(((sel_rank, ctx_rank, pos_rank, -top_val), enriched))

    if not accepted:
        return {
            "found": False,
            "reason": "share_trigger_not_found",
            "preferred_e2e": preferred_e2e,
            "rejected": rejected,
        }

    accepted.sort(key=lambda item: item[0])
    chosen = accepted[0][1]
    return {
        "found": True,
        "idx": int(chosen.get("idx", 0)),
        "e2e": chosen.get("e2e"),
        "selector": chosen["selector"],
        "rect": chosen["rect"],
        "svg_rect": chosen.get("svg_rect"),
        "hover_point": chosen["hover_point"],
        "positioning": chosen["positioning"],
        "in_detail_video_info": bool(chosen.get("in_detail_video_info")),
        "in_note_detail": bool(chosen.get("in_note_detail")),
        "rejected": rejected,
    }


def _dedupe_recipient_matches(matches: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse duplicate DOM rows ONLY when they prove identical non-empty recipient ID."""
    if len(matches) <= 1:
        return matches
    out: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for m in matches:
        ident = str(m.get("conversation_id") or m.get("uid") or m.get("sec_uid") or "").strip()
        if ident:
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
        out.append(m)
    return out


def select_share_recipient_candidate(
    rows: List[Dict[str, Any]],
    query: str,
) -> Dict[str, Any]:
    """
    Deterministically match a target recipient row inside the Share popover:
      1. Exact trimmed normalized display name match
      2. Exact case-insensitive normalized match
      3. Exact group-base match stripping trailing member count e.g. ' (5)'
    NEVER guesses on ambiguous or partial-only matches (protects allowed_chats whitelist!).
    """
    norm_q = normalize_recipient_name(query)
    if not norm_q:
        return {
            "found": False,
            "ambiguous": False,
            "match_type": None,
            "matched": None,
            "reason": "empty_recipient_query",
            "candidates": [],
        }

    valid_rows: List[Dict[str, Any]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        name_norm = normalize_recipient_name(str(r.get("name") or ""))
        if not name_norm:
            continue
        item = dict(r)
        item["name_normalized"] = name_norm
        valid_rows.append(item)

    if not valid_rows:
        return {
            "found": False,
            "ambiguous": False,
            "match_type": None,
            "matched": None,
            "reason": "no_recipient_rows_rendered",
            "candidates": [],
        }

    ql = norm_q.lower()

    exact = _dedupe_recipient_matches([r for r in valid_rows if r["name_normalized"] == norm_q])
    if len(exact) == 1:
        return {
            "found": True,
            "ambiguous": False,
            "match_type": "exact",
            "matched": exact[0],
            "reason": "matched_exact",
            "candidates": [r["name_normalized"] for r in exact],
        }
    if len(exact) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "match_type": "exact",
            "matched": None,
            "reason": f"ambiguous_exact_recipient:{len(exact)}_matches",
            "candidates": [r["name_normalized"] for r in exact[:6]],
        }

    exact_ci = _dedupe_recipient_matches([r for r in valid_rows if r["name_normalized"].lower() == ql])
    if len(exact_ci) == 1:
        return {
            "found": True,
            "ambiguous": False,
            "match_type": "exact_ci",
            "matched": exact_ci[0],
            "reason": "matched_exact_ci",
            "candidates": [r["name_normalized"] for r in exact_ci],
        }
    if len(exact_ci) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "match_type": "exact_ci",
            "matched": None,
            "reason": f"ambiguous_ci_recipient:{len(exact_ci)}_matches",
            "candidates": [r["name_normalized"] for r in exact_ci[:6]],
        }

    group_base = _dedupe_recipient_matches([
        r for r in valid_rows
        if GROUP_COUNT_SUFFIX_RE.sub("", r["name_normalized"]).strip().lower() == ql
    ])
    if len(group_base) == 1:
        return {
            "found": True,
            "ambiguous": False,
            "match_type": "exact_group_base",
            "matched": group_base[0],
            "reason": "matched_exact_group_base",
            "candidates": [r["name_normalized"] for r in group_base],
        }
    if len(group_base) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "match_type": "exact_group_base",
            "matched": None,
            "reason": f"ambiguous_group_base_recipient:{len(group_base)}_matches",
            "candidates": [r["name_normalized"] for r in group_base[:6]],
        }

    partials = [r["name_normalized"] for r in valid_rows if ql in r["name_normalized"].lower()]
    if len(partials) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "match_type": None,
            "matched": None,
            "reason": f"ambiguous_partial_recipient:{len(partials)}_matches",
            "candidates": partials[:6],
        }
    if len(partials) == 1:
        return {
            "found": False,
            "ambiguous": False,
            "match_type": None,
            "matched": None,
            "reason": "recipient_no_exact_match",
            "candidates": partials,
        }
    return {
        "found": False,
        "ambiguous": False,
        "match_type": None,
        "matched": None,
        "reason": "recipient_not_found",
        "candidates": [r["name_normalized"] for r in valid_rows[:6]],
    }


def is_share_send_xhr_url(url: str) -> bool:
    """True when URL looks like a Douyin IM/share send endpoint (excluding read-only hover endpoints)."""
    return endpoints.is_share_send_url(url)


def parse_share_send_payload(
    payload: Optional[Dict[str, Any]],
    http_status: int,
    raw_body_len: int = 0,
    raw_body_preview: str = "",
    method: str = "",
    content_type: str = "",
    url: str = "",
    body_fetch_error: str = "",
) -> Dict[str, Any]:
    """Normalize passive share/IM send XHR response (JSON or binary/protobuf HTTP 200)."""
    ctype_l = (content_type or "").lower()
    url_l = (url or "").lower()
    preview_l = str(raw_body_preview or "").lstrip().lower()
    is_explicit_binary_ct = (
        "protobuf" in ctype_l
        or "octet-stream" in ctype_l
        or "x-protobuf" in ctype_l
    )
    is_douyin_im_binary_endpoint = (
        ("imapi.douyin.com" in url_l or "imapi.snssdk.com" in url_l or "/v1/message/send" in url_l or "/im/v1/message/send" in url_l)
        and "text/html" not in ctype_l
        and "application/json" not in ctype_l
        and not preview_l.startswith(("<!doctype", "<html"))
    )
    is_binary_im = bool(
        http_status == 200
        and payload is None
        and raw_body_len > 0
        and (is_explicit_binary_ct or is_douyin_im_binary_endpoint)
    )
    body_evicted_binary = bool(
        http_status == 200
        and payload is None
        and bool(body_fetch_error)
        and (is_explicit_binary_ct or is_douyin_im_binary_endpoint)
    )
    if not isinstance(payload, dict):
        return {
            "http_status": http_status,
            "method": method,
            "content_type": content_type,
            "parse_ok": False,
            "binary_ok": is_binary_im,
            "body_evicted_binary": body_evicted_binary,
            **({"body_fetch_error": str(body_fetch_error)[:120]} if body_fetch_error else {}),
            "raw_body_len": int(raw_body_len),
            "raw_body_preview": str(raw_body_preview or "")[:120],
            "status_code": None,
            "effective_status_code": None,
            "status_msg": "",
            "msg_id": None,
            "is_rate_limit": False,
            "is_auth_error": False,
        }

    raw_code = None
    for key in ("status_code", "code", "err_no", "errno", "check_code"):
        if key in payload and payload[key] is not None and not isinstance(payload[key], bool):
            raw_code = payload[key]
            break

    eff_code: Optional[int] = None
    if raw_code is not None:
        try:
            eff_code = int(str(raw_code).strip())
        except (ValueError, TypeError):
            eff_code = None

    msg = str(
        payload.get("status_msg")
        or payload.get("message")
        or payload.get("err_tips")
        or payload.get("check_message")
        or payload.get("msg")
        or ""
    ).strip()

    msg_id: Optional[str] = None
    for cand_key in ("server_message_id", "msg_id", "message_id", "client_msg_id"):
        v = payload.get(cand_key)
        if v is not None and str(v).strip() and str(v).strip() != "0":
            msg_id = str(v).strip()
            break
    if not msg_id and isinstance(payload.get("data"), dict):
        d = payload["data"]
        for cand_key in ("server_message_id", "msg_id", "message_id", "client_msg_id"):
            v = d.get(cand_key)
            if v is not None and str(v).strip() and str(v).strip() != "0":
                msg_id = str(v).strip()
                break

    if eff_code is None and http_status == 200 and (msg_id or payload.get("success") is True):
        eff_code = 0

    is_rate_limit = bool(
        (eff_code in safety.RATE_LIMIT_ERROR_CODES)
        or (msg and safety.RATE_LIMIT_MSG_RE.search(msg))
    )
    is_auth_error = bool(eff_code in safety.AUTH_ERROR_CODES)

    return {
        "http_status": http_status,
        "method": method,
        "content_type": content_type,
        "parse_ok": True,
        "binary_ok": False,
        "raw_body_len": int(raw_body_len),
        "raw_body_preview": str(raw_body_preview or "")[:120],
        "status_code": eff_code,
        "effective_status_code": eff_code,
        "status_msg": msg[:160],
        "msg_id": msg_id,
        "is_rate_limit": is_rate_limit,
        "is_auth_error": is_auth_error,
    }


def classify_share_outcome(
    send_res: Optional[Dict[str, Any]],
    send_failures: List[Dict[str, Any]],
    dom_flipped: bool,
    toast_text: str = "",
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
) -> Dict[str, Any]:
    """
    Pure outcome classifier for Share Card submission combining passive XHR receipt,
    DOM button flip ('捎句话'/'已分享'), visible toast text, and post-click safety/drift.
    """
    clean_toast = str(sanitize_surrogates(toast_text or "")).strip()
    positive_toast = bool(clean_toast and POSITIVE_SHARE_TOAST_RE.search(clean_toast) and not NEGATIVE_SHARE_TOAST_RE.search(clean_toast))
    negative_toast = bool(clean_toast and NEGATIVE_SHARE_TOAST_RE.search(clean_toast))

    http_status = int(send_res.get("http_status") or 0) if isinstance(send_res, dict) else 0
    eff_code = send_res.get("effective_status_code") if isinstance(send_res, dict) else None
    status_msg = str(send_res.get("status_msg") or "") if isinstance(send_res, dict) else ""
    msg_id = send_res.get("msg_id") if isinstance(send_res, dict) else None

    xhr_json_confirmed = bool(
        isinstance(send_res, dict)
        and http_status == 200
        and send_res.get("parse_ok")
        and eff_code == 0
    )
    xhr_binary_confirmed = bool(
        isinstance(send_res, dict)
        and http_status == 200
        and send_res.get("binary_ok")
        and (dom_flipped or positive_toast)
    )
    xhr_evicted_binary_confirmed = bool(
        isinstance(send_res, dict)
        and http_status == 200
        and send_res.get("body_evicted_binary")
        and (not send_failures)
        and (not post_drifted)
        and dom_flipped
        and positive_toast
    )
    xhr_confirmed = xhr_json_confirmed or xhr_binary_confirmed or xhr_evicted_binary_confirmed

    xhr_rejected = bool(
        isinstance(send_res, dict)
        and (
            (send_res.get("parse_ok") and eff_code is not None and eff_code != 0)
            or (400 <= http_status < 500)
        )
    )

    if xhr_rejected:
        tr = safety.translate_douyin_error(eff_code, status_msg, toast_text=clean_toast, action="share")
        pause = bool(
            tr.get("pause_for_human")
            or post_captcha
            or post_login_expired
            or (isinstance(send_res, dict) and send_res.get("is_auth_error"))
        )
        rate_limited = bool(
            tr.get("error_category") == "rate_limited"
            or (isinstance(send_res, dict) and send_res.get("is_rate_limit"))
        )
        reason = (
            f"share_xhr_rejected_code_{eff_code}"
            if eff_code is not None
            else f"share_xhr_http_{http_status}"
        )
        return {
            "ok": False,
            "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": bool(dom_flipped),
            "toast_confirmed": positive_toast,
            "dual_verified": False,
            "msg_id": msg_id,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": tr.get("error_code"),
            "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""),
            "retryable": bool(tr.get("retryable", False)),
            "toast_text": tr.get("toast_text", clean_toast),
        }

    if xhr_confirmed:
        pause = bool(post_captcha or post_login_expired)
        dual = bool(dom_flipped or positive_toast)
        if dom_flipped and positive_toast:
            reason = "dual_verified_xhr_dom_and_toast"
        elif dom_flipped:
            reason = "dual_verified_xhr_and_dom"
        elif positive_toast:
            reason = "dual_verified_xhr_and_toast"
        else:
            reason = "xhr_confirmed_only"
        return {
            "ok": not pause,
            "ledger_status": ledger.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "xhr_confirmed": True,
            "dom_flipped": bool(dom_flipped),
            "toast_confirmed": positive_toast,
            "dual_verified": dual,
            "msg_id": msg_id,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("分享后触发安全验证，请人工处理" if post_captcha else "分享后登录态失效，请重新登录") if pause else "",
            "retryable": False,
            "toast_text": clean_toast,
        }

    if post_captcha or post_login_expired:
        tr = (
            safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
            if (clean_toast and not positive_toast)
            else None
        )
        reason = "captcha_after_share_click" if post_captcha else "login_expired_after_share_click"
        st = ledger.STATUS_UNKNOWN_NEED_AUDIT if (dom_flipped or positive_toast) else ledger.STATUS_FAILED_DEFINITE
        return {
            "ok": False,
            "ledger_status": st,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False,
            "dom_flipped": bool(dom_flipped),
            "toast_confirmed": positive_toast,
            "dual_verified": False,
            "msg_id": msg_id,
            "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
            "pause_for_human": True,
            "reason": reason,
            "error_code": tr.get("error_code") if tr else None,
            "error_category": "captcha_required" if post_captcha else "auth_required",
            "human_message": (
                tr.get("human_message")
                if (tr and tr.get("human_message"))
                else ("触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录")
            ),
            "retryable": False,
            "toast_text": clean_toast,
        }

    if negative_toast:
        tr = safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
        pause = bool(tr.get("pause_for_human"))
        rate_limited = bool(tr.get("error_category") == "rate_limited")
        if dom_flipped:
            return {
                "ok": False,
                "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
                "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_UNKNOWN_AUDIT,
                "xhr_confirmed": False,
                "dom_flipped": True,
                "toast_confirmed": False,
                "dual_verified": False,
                "msg_id": msg_id,
                "rate_limited": rate_limited,
                "pause_for_human": pause,
                "reason": "negative_toast_conflict_with_dom_flip",
                "error_code": tr.get("error_code"),
                "error_category": tr.get("error_category"),
                "human_message": tr.get("human_message", ""),
                "retryable": False,
                "toast_text": clean_toast,
            }
        return {
            "ok": False,
            "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": False,
            "toast_confirmed": False,
            "dual_verified": False,
            "msg_id": msg_id,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": f"share_rejected_toast:{tr.get('error_category') or 'unknown'}",
            "error_code": tr.get("error_code"),
            "error_category": tr.get("error_category"),
            "human_message": tr.get("human_message", ""),
            "retryable": False,
            "toast_text": clean_toast,
        }

    no_http_error = (send_res is None) and (not send_failures) and (not post_drifted)
    if no_http_error and (dom_flipped or positive_toast):
        if dom_flipped and positive_toast:
            reason = "dom_and_toast_confirmed_no_xhr"
            dual = True
        elif dom_flipped:
            reason = "dom_flipped_without_xhr"
            dual = False
        else:
            reason = "positive_toast_without_xhr"
            dual = False
        return {
            "ok": True,
            "ledger_status": ledger.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "xhr_confirmed": False,
            "dom_flipped": bool(dom_flipped),
            "toast_confirmed": positive_toast,
            "dual_verified": dual,
            "msg_id": msg_id,
            "rate_limited": False,
            "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended" if not dual else None,
            "reason": reason,
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": clean_toast,
        }

    parts: List[str] = []
    if post_drifted:
        parts.append("url_drifted")
    if send_failures:
        parts.append("xhr_loading_failed")
    if send_res is None:
        parts.append("no_share_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    else:
        parts.append("unverified_share_response")
    if not dom_flipped:
        parts.append("dom_unflipped")
    if not positive_toast:
        parts.append("no_positive_toast")

    tr = (
        safety.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
        if (clean_toast and not positive_toast)
        else None
    )
    return {
        "ok": False,
        "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False,
        "dom_flipped": bool(dom_flipped),
        "toast_confirmed": positive_toast,
        "dual_verified": False,
        "msg_id": msg_id,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
        "pause_for_human": False,
        "reason": "+".join(parts),
        "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (
            tr.get("human_message")
            if (tr and tr.get("human_message"))
            else "分享结果未确认（未捕获成功回执且界面未确认翻转），请先只读审计 /chat"
        ),
        "retryable": False,
        "toast_text": clean_toast,
    }


# ---------------------------------------------------------------------------
# Passive XHR Capture (Backed by unified CDPNetworkTap)
# ---------------------------------------------------------------------------

class ShareNetworkCapture:
    """Passive XHR capture for share workflows powered by `CDPNetworkTap`."""

    def __init__(self) -> None:
        self.tap = CDPNetworkTap(
            routes={
                "send": endpoints.is_share_send_url,
                "spotlight": endpoints.SPOTLIGHT_RELATION_RE,
                "shorten": endpoints.WEB_SHORTEN_RE,
                "detail": endpoints.AWEME_DETAIL_RE,
            },
            submit_routes=("send",),
            immediate_fetch=True,
        )
        self.details: List[Dict[str, Any]] = []
        self.spotlight_relations: List[Dict[str, Any]] = []
        self.shorten_links: List[str] = []
        self.send_requests: List[Dict[str, Any]] = []
        self.send_responses: List[Dict[str, Any]] = []
        self.send_failures: List[Dict[str, Any]] = []
        self._processed_record_ids: set = set()
        self._processed_req_ids: set = set()
        self._processed_fail_ids: set = set()

    def reset_send(self) -> None:
        self.tap.reset_route("send")
        self.send_requests.clear()
        self.send_responses.clear()
        self.send_failures.clear()
        self._processed_record_ids = {k for k in self._processed_record_ids if not k.startswith("send:")}
        self._processed_req_ids.clear()
        self._processed_fail_ids.clear()

    def pick_best_send_response(self) -> Optional[Dict[str, Any]]:
        if not self.send_responses:
            return None
        for resp in reversed(self.send_responses):
            http_st = resp.get("http_status")
            if (
                resp.get("parse_ok")
                or resp.get("binary_ok")
                or resp.get("body_evicted_binary")
                or (isinstance(http_st, int) and 400 <= http_st < 500)
            ):
                return resp
        return self.send_responses[-1]

    def _sync_from_tap(self) -> None:
        for req in self.tap.requests.get("send", ()):
            rid = str(req.get("request_id") or "")
            if rid and rid in self._processed_req_ids:
                continue
            if rid:
                self._processed_req_ids.add(rid)
            self.send_requests.append({
                "request_id": rid,
                "method": req.get("method", ""),
                "url": req.get("base_url") or str(req.get("url") or "").split("?")[0],
            })

        for fail in self.tap.failures.get("send", ()):
            rid = str(fail.get("request_id") or "")
            if rid and rid in self._processed_fail_ids:
                continue
            if rid:
                self._processed_fail_ids.add(rid)
            self.send_failures.append({
                "request_id": rid,
                "error_text": fail.get("error_text", ""),
                "canceled": bool(fail.get("canceled")),
            })

        for route in ("send", "spotlight", "shorten", "detail"):
            for rec in self.tap.records.get(route, ()):
                key = f"{route}:{rec.get('request_id')}"
                if key in self._processed_record_ids:
                    continue
                self._processed_record_ids.add(key)
                payload = rec.get("payload")
                if route == "send":
                    parsed = parse_share_send_payload(
                        payload if isinstance(payload, dict) else None,
                        int(rec.get("http_status") or 0),
                        raw_body_len=int(rec.get("raw_body_len") or 0),
                        raw_body_preview=str(rec.get("raw_body_preview") or ""),
                        method=str(rec.get("method") or ""),
                        content_type=str(rec.get("content_type") or ""),
                        url=str(rec.get("url") or ""),
                        body_fetch_error=str(rec.get("body_fetch_error") or ""),
                    )
                    parsed["url"] = str(rec.get("base_url") or str(rec.get("url") or "").split("?")[0])
                    self.send_responses.append(parsed)
                elif route == "spotlight" and isinstance(payload, dict):
                    self.spotlight_relations.append(payload)
                elif route == "shorten" and isinstance(payload, dict):
                    short_url = str(payload.get("data") or "").strip()
                    if short_url:
                        self.shorten_links.append(short_url)
                elif route == "detail" and isinstance(payload, dict):
                    self.details.append(payload)

    def drain(self, cdp: Any) -> None:
        self.tap.drain(cdp)
        raw_events = getattr(cdp, "events", None)
        if isinstance(raw_events, list) and raw_events:
            batch = list(raw_events)
            raw_events.clear()
            for ev in batch:
                self.tap._process_event(cdp, ev)
        self._sync_from_tap()

    def collect(self, cdp: Any, include_unfinished_send: bool = False) -> None:
        self.drain(cdp)
        self.tap.collect(
            cdp,
            include_unfinished_submit=bool(include_unfinished_send),
        )
        self._sync_from_tap()

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            if d.get("status_code") != 0:
                continue
            ad = d.get("aweme_detail")
            if not isinstance(ad, dict):
                continue
            if aweme_id and str(ad.get("aweme_id") or "") != str(aweme_id):
                continue
            return {
                "aweme_id": str(ad.get("aweme_id") or ""),
                "aweme_type": ad.get("aweme_type"),
                "desc": str(ad.get("desc") or "")[:120],
            }
        return None


__all__ = [
    "STATE_DB",
    "SEND_ENV_FILE",
    "LOCK_WRAPPER",
    "DEFAULT_LOCKFILE",
    "EXIT_OK",
    "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG",
    "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE",
    "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT",
    "DEFAULT_SHARE_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "MAX_NOTE_CHARS",
    "TRIGGER_MIN_SIZE",
    "POPOVER_MIN_WIDTH",
    "POPOVER_MIN_HEIGHT",
    "POPOVER_UPWARD_SAFE_TOP",
    "POPOVER_OPEN_TIMEOUT",
    "HEADER_SAFE_TOP",
    "DEFAULT_DRYRUN_SHOT",
    "AWEME_DETAIL_URL_RE",
    "SPOTLIGHT_RELATION_URL_RE",
    "WEB_SHORTEN_URL_RE",
    "SHARE_SEND_URL_RE",
    "SHARE_SEND_EXCLUDE_RE",
    "POSITIVE_SHARE_TOAST_RE",
    "NEGATIVE_SHARE_TOAST_RE",
    "GROUP_COUNT_SUFFIX_RE",
    "parse_target",
    "extract_aweme_id",
    "is_chat_url",
    "CDPClient",
    "_already_under_lock",
    "_maybe_reexec_with_lock",
    "get_work_tab",
    "ensure_chat_tab",
    "get_chat_tab",
    "park_work_and_refocus_chat",
    "call_js_fn",
    "normalize_recipient_name",
    "resolve_share_ledger_key",
    "validate_share_note",
    "check_recipient_whitelist",
    "_rect_is_visible",
    "_rect_center",
    "evaluate_trigger_position_for_upward_popover",
    "check_popover_clipping",
    "select_share_trigger",
    "select_share_recipient_candidate",
    "is_share_send_xhr_url",
    "parse_share_send_payload",
    "classify_share_outcome",
    "ShareNetworkCapture",
]
