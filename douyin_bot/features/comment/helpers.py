#!/usr/bin/env python3
"""
douyin_bot.features.comment.helpers — Pure comment helpers, universal composer
readiness predicates, ledger/dedupe/restriction/outcome classifiers, and
CDPNetworkTap-backed passive XHR capture.
"""
from __future__ import annotations

import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints as ep
from douyin_bot.adapters.douyin import errors as dy_errors
from douyin_bot.runtime import cdp as cdp_mod
from douyin_bot.runtime import config, guards, ledger, lock, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    TaskBudget,
)
from douyin_bot.runtime.network import CDPNetworkTap

CDP_HTTP = config.CDP_HTTP
WORK_PARK_URL = config.WORK_PARK_URL
LOCK_WRAPPER = config.LOCK_WRAPPER
DEFAULT_LOCKFILE = config.DEFAULT_LOCKFILE
STATE_DB = config.STATE_DB
SEND_ENV_FILE = config.SEND_ENV_FILE
DEFAULT_DRYRUN_SHOT = str(config.TMP_DIR / "douyin-comment-dryrun.jpg")

DEFAULT_COMMENT_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_COMMENT_CHARS = 500
INPUT_MIN_WIDTH = 120.0
INPUT_MIN_HEIGHT = 24.0
INPUT_MAX_HEIGHT = 200.0
HEADER_SAFE_TOP = 72.0

PUBLISH_URL_RE = ep.COMMENT_PUBLISH_RE
COMMENT_LIST_URL_RE = ep.COMMENT_LIST_RE
COMMENT_REPLY_LIST_URL_RE = ep.COMMENT_LIST_REPLY_RE
AWEME_DETAIL_URL_RE = ep.AWEME_DETAIL_RE
COMMENT_RESTRICTED_DOM_RE = dy_errors.COMMENT_RESTRICTED_DOM_RE
SENSITIVE_PATTERNS = guards.SENSITIVE_PATTERNS
CAPTCHA_MSG_RE = re.compile(r"验证|安全校验|滑块|风控|频繁操作请验证")

is_chat_url = cdp_mod.is_chat_url
extract_aweme_id = cdp_mod.extract_aweme_id
_get_ancestor_pids = lock.get_ancestor_pids

UNIVERSAL_EDITOR_ENGINES = frozenset({
    "slate",
    "slate_editor_kit",
    "lexical",
    "aria_textbox",
    "contenteditable",
    "textarea",
})


def _already_under_lock(
    lockfile: Optional[str] = None,
    ancestor_pids: Optional[set] = None,
) -> bool:
    return lock.is_already_under_lock(
        lockfile=lockfile or config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE),
        env_flag="DOUYIN_COMMENT_LOCKED",
        ancestor_pids=ancestor_pids,
    )


def _maybe_reexec_with_lock(
    lock_wait: float,
    lock_timeout: float,
    owner: str = "comment",
) -> None:
    lock.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_COMMENT_LOCKED",
        lockfile=config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=DEFAULT_LOCKFILE),
        lock_wrapper=LOCK_WRAPPER,
    )


def call_js_fn(
    cdp: Any,
    fn_decl: str,
    args: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Any:
    """Invoke a static anonymous JS function with structured JSON arguments (zero eval_js interpolation)."""
    fn = getattr(cdp, "call_js_fn", None)
    if callable(fn):
        return fn(fn_decl, args=args, timeout=timeout)
    raise RuntimeError("CDP client does not implement call_js_fn")


class ActionBudget(TaskBudget):
    """Compatibility alias over runtime TaskBudget (returns inf for remaining() when timeout_s=0)."""

    def __init__(
        self,
        timeout_s: float = DEFAULT_COMMENT_TIMEOUT,
        heartbeat_s: float = DEFAULT_HEARTBEAT_INTERVAL,
        cleanup_buffer_s: float = 2.0,
    ) -> None:
        super().__init__(
            timeout_s=timeout_s,
            heartbeat_s=heartbeat_s,
            cleanup_buffer_s=cleanup_buffer_s,
            clock=time.monotonic,
            unlimited_remaining_is_none=False,
        )


def parse_target(target: str, work_type: str = "auto") -> Tuple[str, Optional[str], str]:
    """
    Parse target (bare aweme_id or Douyin URL) into (canonical_url, expected_aweme_id, type_hint).
    Raises ValueError on /chat URLs, non-Douyin URLs, or malformed input.
    """
    if work_type not in ("auto", "note", "video", "article"):
        raise ValueError(f"invalid_work_type:{work_type}")
    raw = (target or "").strip()
    if not raw:
        raise ValueError("empty_target")
    if is_chat_url(raw):
        raise ValueError("refused_chat_url_on_work_tab")

    if re.fullmatch(r"\d{10,25}", raw):
        path_kind = work_type if work_type in ("note", "article") else "video"
        return f"https://www.douyin.com/{path_kind}/{raw}", raw, work_type

    if not raw.startswith(("http://", "https://")):
        raise ValueError(f"invalid_target:{raw}")

    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if not (host == "douyin.com" or host.endswith(".douyin.com")):
        raise ValueError(f"non_douyin_url:{raw}")

    aweme_id = extract_aweme_id(raw)
    path = parsed.path or ""

    if host == "v.douyin.com":
        return raw, aweme_id, work_type

    if aweme_id:
        if work_type in ("note", "video", "article"):
            return f"https://www.douyin.com/{work_type}/{aweme_id}", aweme_id, work_type
        if re.search(r"/(?:note|slides)/\d{10,25}", path):
            return f"https://www.douyin.com/note/{aweme_id}", aweme_id, "note"
        if re.search(r"/article/\d{10,25}", path):
            return f"https://www.douyin.com/article/{aweme_id}", aweme_id, "article"
        if re.search(r"/video/\d{10,25}", path):
            return f"https://www.douyin.com/video/{aweme_id}", aweme_id, "video"
        return f"https://www.douyin.com/video/{aweme_id}", aweme_id, "auto"

    raise ValueError(f"cannot_extract_aweme_id:{raw}")


def normalize_comment_text(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def validate_comment_text(
    text: str,
    send_env_file: Optional[Union[Path, str]] = None,
) -> Tuple[bool, Optional[str]]:
    if text is None or not normalize_comment_text(text):
        return False, "empty_comment_text"
    if len(text) > MAX_COMMENT_CHARS:
        return False, f"comment_text_too_long:{len(text)}>{MAX_COMMENT_CHARS}"
    hit = guards.check_sensitive_text(text, send_env_file=send_env_file or SEND_ENV_FILE)
    if hit:
        return False, hit
    return True, None


def select_comment_input_candidate(
    candidates: List[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Semantic-priority + geometry-filtered selector for Douyin .comment-input-inner-container.
    Filters out hidden/0x0 duplicates, collapsed 10x258 strips, non-interactive wrappers,
    and mismatched Swiper feed-active-video data-e2e-vid elements.
    """
    vp = viewport or {"width": 1280.0, "height": 720.0}
    vw = float(vp.get("width", 1280.0))
    vh = float(vp.get("height", 720.0))

    accepted: List[Tuple[Tuple[int, int, float, float], Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates:
        idx = c.get("idx")
        rect = c.get("rect") or {}
        w = float(rect.get("width") or 0.0)
        h = float(rect.get("height") or 0.0)
        x = float(rect.get("x") or 0.0)
        y = float(rect.get("y") or 0.0)
        top = float(rect.get("top", y))
        bottom = float(rect.get("bottom", y + h))
        left = float(rect.get("left", x))
        right = float(rect.get("right", x + w))

        display = (c.get("display") or "").lower()
        visibility = (c.get("visibility") or "").lower()
        pointer_events = (c.get("pointer_events") or "").lower()
        try:
            opacity = float(c.get("opacity", 1.0))
        except Exception:
            opacity = 1.0

        reasons: List[str] = []
        if display == "none":
            reasons.append("display_none")
        if visibility in ("hidden", "collapse"):
            reasons.append(f"visibility_{visibility}")
        if opacity <= 0.0:
            reasons.append("opacity_zero")
        if pointer_events == "none":
            reasons.append("pointer_events_none")
        if w < INPUT_MIN_WIDTH:
            reasons.append(f"width_lt_{int(INPUT_MIN_WIDTH)}:{round(w, 1)}")
        if h < INPUT_MIN_HEIGHT or h > INPUT_MAX_HEIGHT:
            reasons.append(f"height_out_of_range_{int(INPUT_MIN_HEIGHT)}_{int(INPUT_MAX_HEIGHT)}:{round(h, 1)}")

        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            reasons.append(f"vid_mismatch:{feed_vid}!={expected_aweme_id}")

        if reasons:
            rejected.append({
                "idx": idx,
                "rect": [round(x, 1), round(y, 1), round(w, 1), round(h, 1)],
                "reasons": reasons,
            })
            continue

        if c.get("in_feed_active_merge"):
            tier = 1
            tier_label = "feed-active-video>#merge-all-comment-container"
        elif c.get("in_merge_all"):
            tier = 2
            tier_label = "#merge-all-comment-container"
        elif c.get("in_comment_input_id"):
            tier = 3
            tier_label = "#comment-input-container"
        elif c.get("in_comment_input_cls"):
            tier = 4
            tier_label = ".comment-input-container"
        else:
            tier = 5
            tier_label = ".comment-input-inner-container(fallback)"

        in_vp = (
            top >= HEADER_SAFE_TOP
            and bottom <= vh - 16.0
            and left >= 0.0
            and right <= vw
        )
        cy = y + h / 2.0
        dist_center = abs(cy - vh / 2.0)

        enriched = dict(c)
        enriched["tier"] = tier
        enriched["tier_label"] = tier_label
        enriched["in_viewport"] = in_vp
        sort_key = (tier, 0 if in_vp else 1, dist_center, -w)
        accepted.append((sort_key, enriched))

    if not accepted:
        return None, rejected

    accepted.sort(key=lambda item: item[0])
    return accepted[0][1], rejected


def needs_scroll_into_view(
    rect: Dict[str, float],
    viewport: Dict[str, float],
    header_safe_top: float = HEADER_SAFE_TOP,
) -> bool:
    vw = float(viewport.get("width", 1280.0))
    vh = float(viewport.get("height", 720.0))
    top = float(rect.get("top", rect.get("y", 0.0)))
    bottom = float(rect.get("bottom", top + float(rect.get("height", 0.0))))
    left = float(rect.get("left", rect.get("x", 0.0)))
    right = float(rect.get("right", left + float(rect.get("width", 0.0))))
    return (
        top < header_safe_top
        or bottom > vh - 16.0
        or left < 0.0
        or right > vw
    )


def compute_safe_click_point(
    rect: Dict[str, float],
    right_ct_rect: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """
    Click left text area of .comment-input-inner-container, avoiding .commentInput-right-ct
    (@ / emoji / image buttons).
    """
    x = float(rect.get("x", rect.get("left", 0.0)))
    y = float(rect.get("y", rect.get("top", 0.0)))
    w = float(rect.get("width", 0.0))
    h = float(rect.get("height", 0.0))

    offset_x = min(80.0, max(20.0, w * 0.30))
    click_x = x + offset_x

    if right_ct_rect:
        rw = float(right_ct_rect.get("width") or 0.0)
        rleft = float(right_ct_rect.get("left", right_ct_rect.get("x", 0.0)) or 0.0)
        if rw > 0.0 and rleft > x + 24.0:
            max_safe_x = rleft - 16.0
            click_x = min(click_x, max_safe_x)
            click_x = max(x + 16.0, click_x)

    click_x = max(x + 12.0, min(click_x, x + max(12.0, w - 12.0)))
    click_y = y + h / 2.0
    return {
        "x": round(click_x, 1),
        "y": round(click_y, 1),
        "offset_x": round(click_x - x, 1),
    }


def check_three_signals(state: Optional[Dict[str, Any]]) -> bool:
    """
    Universal rich-text composer readiness predicate (Slate / editor-kit / Lexical / ARIA / Draft.js).
    Requires mounted editor + activeElement focus, plus either focus_class/reply_banner/in_modal
    or an explicitly identified non-Draft universal editor engine.
    """
    if not state:
        return False
    mounted = bool(state.get("draft_mounted") or state.get("editor_mounted") or state.get("mounted"))
    focused = bool(state.get("active_focused") or state.get("focused"))
    if not (mounted and focused):
        return False
    if state.get("focus_class") or state.get("reply_banner") or state.get("in_modal"):
        return True
    engine = str(state.get("editor_engine") or state.get("engine") or "").strip().lower()
    return engine in UNIVERSAL_EDITOR_ENGINES


def verify_draft_text(draft_text: str, expected_text: str) -> Dict[str, Any]:
    exp_norm = normalize_comment_text(expected_text)
    act_norm = normalize_comment_text(draft_text)
    if not exp_norm:
        return {
            "matched": False,
            "exact": False,
            "expected_chars": 0,
            "actual_chars": len(act_norm),
            "draft_text": act_norm[:200],
        }
    exact = (act_norm == exp_norm)
    matched = exact
    if not matched and act_norm:
        if exp_norm in act_norm and len(act_norm) <= len(exp_norm) + 8:
            matched = True
        elif len(exp_norm) >= 12 and exp_norm[:12] in act_norm and len(act_norm) >= int(len(exp_norm) * 0.85):
            matched = True
    return {
        "matched": matched,
        "exact": exact,
        "expected_chars": len(exp_norm),
        "actual_chars": len(act_norm),
        "draft_text": act_norm[:200],
    }


def _is_transient_nav_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(
        k in msg
        for k in (
            "Inspected target navigated",
            "Execution context was destroyed",
            "Cannot find context with specified id",
            "Cannot find default execution context",
        )
    )


def _comment_text_matches(comment_text: str, target_text: str) -> bool:
    c_norm = normalize_comment_text(comment_text)
    t_norm = normalize_comment_text(target_text)
    if not c_norm or not t_norm:
        return False
    if c_norm == t_norm:
        return True
    if len(t_norm) >= 10 and t_norm[:16] in c_norm:
        return True
    if len(c_norm) >= 10 and c_norm[:16] in t_norm:
        return True
    if c_norm.startswith(t_norm + " ") or t_norm.startswith(c_norm + " "):
        return True
    return False


def _merge_xhr_and_dom_comments(
    xhr_comments: List[Dict[str, Any]],
    dom_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merge XHR comments (carrying cid) with visible DOM items without double-counting.
    Handles emoji <img> stripping in DOM innerText.
    """
    merged: List[Dict[str, Any]] = list(xhr_comments)
    for d in dom_items:
        d_author = normalize_comment_text(d.get("author") or "").lower()
        d_text = normalize_comment_text(d.get("text") or "")
        already_in = False
        for x in merged:
            x_author = normalize_comment_text(x.get("author") or "").lower()
            x_text = normalize_comment_text(x.get("text") or "")
            author_same = bool(
                d_author
                and x_author
                and (d_author == x_author or d_author in x_author or x_author in d_author)
            )
            if author_same and _comment_text_matches(x_text, d_text):
                already_in = True
                break
        if not already_in:
            merged.append(d)
    return merged


def check_duplicate_comments(
    comments: List[Dict[str, Any]],
    author_substr: str,
    target_text: str,
    mode: str = "any",
) -> Dict[str, Any]:
    if mode not in ("any", "same-text", "off"):
        raise ValueError(f"invalid_dedupe_mode:{mode}")
    author_key = normalize_comment_text(author_substr).lower()
    author_matches: List[Dict[str, Any]] = []
    same_text_matches: List[Dict[str, Any]] = []

    for c in comments:
        c_author = normalize_comment_text(str(c.get("author") or ""))
        c_text = str(c.get("text") or "")
        c_raw = normalize_comment_text(str(c.get("raw_text") or ""))
        # Strictly match ONLY against the comment's actual author field (never body @mentions!)
        author_hit = bool(author_key and c_author and author_key in c_author.lower())
        if not author_hit:
            continue
        author_matches.append(c)
        if _comment_text_matches(c_text, target_text) or (c_raw and _comment_text_matches(c_raw, target_text)):
            same_text_matches.append(c)

    duplicate = False
    matched: Optional[Dict[str, Any]] = None
    if mode == "any" and author_matches:
        duplicate = True
        matched = author_matches[0]
    elif mode == "same-text" and same_text_matches:
        duplicate = True
        matched = same_text_matches[0]

    return {
        "mode": mode,
        "author": author_substr,
        "author_matches_count": len(author_matches),
        "same_text_matches_count": len(same_text_matches),
        "duplicate": duplicate,
        "matched_comment": {
            "cid": str(matched.get("cid") or ""),
            "author": str(matched.get("author") or ""),
            "text": str(matched.get("text") or "")[:120],
            "source": str(matched.get("source") or ""),
        } if matched else None,
    }


def evaluate_ledger_precheck(
    row: Optional[Dict[str, Any]],
    max_attempts: int = 2,
    audit_retry: bool = False,
) -> Dict[str, Any]:
    """
    Pure state-machine pre-check aligned with douyin_bot.runtime.ledger rules.
    Returns action in {'proceed', 'skip_confirmed', 'audit_then_release', 'block'}.
    """
    if row is None:
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": None,
            "attempt_count": 0,
            "cid": None,
            "reason": "new_action",
        }

    status = str(row.get("status") or "")
    attempts = int(row.get("attempt_count") or 0)
    cid = row.get("cid")

    if status == ledger.STATUS_CONFIRMED:
        return {
            "action": "skip_confirmed",
            "would_can_send": False,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "blocked_by_CONFIRMED",
        }

    if status in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT):
        if not audit_retry:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"blocked_by_{status}",
            }
        if attempts >= max_attempts:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
            }
        return {
            "action": "audit_then_release",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": f"audit_retry_from_{status}",
        }

    if status == ledger.STATUS_FAILED_DEFINITE:
        if attempts >= max_attempts:
            return {
                "action": "block",
                "would_can_send": False,
                "current_status": status,
                "attempt_count": attempts,
                "cid": cid,
                "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
            }
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "retry_from_FAILED_DEFINITE",
        }

    if status == ledger.STATUS_PENDING:
        return {
            "action": "proceed",
            "would_can_send": True,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "from_PENDING",
        }

    return {
        "action": "block",
        "would_can_send": False,
        "current_status": status,
        "attempt_count": attempts,
        "cid": cid,
        "reason": f"unexpected_status:{status}",
    }


def resolve_comment_ledger_key(
    aweme_id: str,
    reply_to: str = "",
    target_cid: str = "",
) -> Tuple[str, str]:
    rt = (reply_to or "").strip()
    cid = (target_cid or "").strip()
    if not rt and not cid:
        return aweme_id, "comment"
    if not cid and re.fullmatch(r"\d{15,22}", rt):
        cid = rt
    scope = cid if cid else f"q:{normalize_comment_text(rt)[:48]}"
    return f"{aweme_id}:{scope}", "comment_reply"


def select_reply_target_comment(
    comments: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Match a target comment for sub-reply (--reply-to) deterministically:
      1. Exact cid (15..22 digits)
      2. "author:snippet" (or fullwidth "author：snippet")
      3. Exact normalized author match
      4. Author substring match
      5. Comment text snippet match
    """
    q = (query or "").strip()
    if not q or not comments:
        return None

    if re.fullmatch(r"\d{15,22}", q):
        for c in comments:
            if str(c.get("cid") or "").strip() == q:
                return c
        return None

    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        a_part, t_part = q.split(sep, 1)
        ap = normalize_comment_text(a_part).lower()
        tp = normalize_comment_text(t_part).lower()
        if ap and tp:
            for c in comments:
                ca = normalize_comment_text(str(c.get("author") or "")).lower()
                ct = normalize_comment_text(str(c.get("text") or "")).lower()
                cr = normalize_comment_text(str(c.get("raw_text") or "")).lower()
                if ap in ca and (tp in ct or (cr and tp in cr)):
                    return c

    ql = normalize_comment_text(q).lower()
    if not ql:
        return None

    for c in comments:
        ca = normalize_comment_text(str(c.get("author") or "")).lower()
        if ca and ca == ql:
            return c

    for c in comments:
        ca = normalize_comment_text(str(c.get("author") or "")).lower()
        if ca and ql in ca:
            return c

    for c in comments:
        ct = normalize_comment_text(str(c.get("text") or "")).lower()
        cr = normalize_comment_text(str(c.get("raw_text") or "")).lower()
        if (ct and ql in ct) or (cr and ql in cr):
            return c

    return None


def evaluate_comment_restriction(
    detail_info: Optional[Dict[str, Any]],
    dom_restriction: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Combine aweme/detail XHR permission fields and visible comment panel DOM restriction cues."""
    xhr_restricted = False
    xhr_reason = ""
    xhr_msg = ""
    xhr_detail = ""

    if isinstance(detail_info, dict):
        allow_comment = detail_info.get("allow_comment")
        aweme_ctrl = detail_info.get("aweme_control") if isinstance(detail_info.get("aweme_control"), dict) else {}
        cpi = detail_info.get("comment_permission_info") if isinstance(detail_info.get("comment_permission_info"), dict) else {}
        toast_guide = str(cpi.get("toast_guide") or "").strip()

        if allow_comment is False or allow_comment == 0:
            xhr_restricted = True
            xhr_reason = "aweme_detail_allow_comment_false"
            xhr_msg = "作者已关闭评论（该作品不允许评论）"
            xhr_detail = f"allow_comment={allow_comment}"
        elif aweme_ctrl.get("can_comment") is False:
            xhr_restricted = True
            xhr_reason = "aweme_control_can_comment_false"
            xhr_msg = toast_guide or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）"
            xhr_detail = "aweme_control.can_comment=False"
        elif aweme_ctrl.get("can_show_comment") is False:
            xhr_restricted = True
            xhr_reason = "aweme_control_can_show_comment_false"
            xhr_msg = toast_guide or "作者已关闭评论（该作品评论区不可见）"
            xhr_detail = "aweme_control.can_show_comment=False"
        elif cpi.get("can_comment") is False:
            xhr_restricted = True
            xhr_reason = "comment_permission_info_can_comment_false"
            xhr_msg = toast_guide or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）"
            xhr_detail = f"comment_permission_info.can_comment=False,status={cpi.get('comment_permission_status')}"
        elif toast_guide and COMMENT_RESTRICTED_DOM_RE.search(toast_guide):
            xhr_restricted = True
            xhr_reason = "comment_permission_info_toast_guide"
            xhr_msg = toast_guide
            xhr_detail = f"toast_guide={toast_guide}"

    dom_restricted = False
    dom_reason = ""
    dom_msg = ""
    dom_detail = ""
    if isinstance(dom_restriction, dict):
        matched_phrase = str(dom_restriction.get("matched_text") or "").strip()
        input_disabled = bool(dom_restriction.get("input_disabled"))
        disabled_text = str(dom_restriction.get("disabled_text") or "").strip()
        if not matched_phrase:
            for candidate_txt in (disabled_text, str(dom_restriction.get("panel_notice") or "")):
                m = COMMENT_RESTRICTED_DOM_RE.search(candidate_txt)
                if m:
                    matched_phrase = m.group(0)
                    break
        if matched_phrase:
            dom_restricted = True
            dom_reason = "dom_comment_restricted_text"
            dom_msg = f"作者限制评论（页面提示：{matched_phrase}）"
            dom_detail = matched_phrase
        elif input_disabled:
            dom_restricted = True
            dom_reason = "dom_comment_input_disabled"
            dom_msg = f"作者限制评论（输入框已禁用{('：' + disabled_text) if disabled_text else ''}）"
            dom_detail = disabled_text or "input_disabled=True"

    if xhr_restricted or dom_restricted:
        source = "both" if (xhr_restricted and dom_restricted) else ("aweme_detail" if xhr_restricted else "dom")
        reason = xhr_reason or dom_reason
        human_message = dom_msg if (dom_restricted and not xhr_restricted) else (xhr_msg or dom_msg)
        detail = "; ".join(p for p in (xhr_detail, dom_detail) if p)
        return {
            "restricted": True,
            "reason": reason,
            "source": source,
            "error_code": None,
            "error_category": "permission_denied",
            "human_message": human_message,
            "retryable": False,
            "detail": detail,
        }

    return {
        "restricted": False,
        "reason": "",
        "source": "",
        "error_code": None,
        "error_category": None,
        "human_message": "",
        "retryable": False,
        "detail": "",
    }


def parse_publish_payload(payload: Any, http_status: int) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "http_status": http_status,
            "status_code": None,
            "status_msg": "",
            "cid": "",
            "aweme_id": "",
            "reply_id": "",
            "reply_to_reply_id": "",
            "is_captcha_error": False,
            "is_rate_limit": False,
            "parse_ok": False,
        }
    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except Exception:
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    comment_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    cid = str(comment_obj.get("cid") or payload.get("cid") or "").strip()
    aweme_id = str(comment_obj.get("aweme_id") or payload.get("aweme_id") or "").strip()
    reply_id = str(comment_obj.get("reply_id") or payload.get("reply_id") or "").strip()
    reply_to_reply_id = str(comment_obj.get("reply_to_reply_id") or payload.get("reply_to_reply_id") or "").strip()
    if reply_id == "0":
        reply_id = ""
    if reply_to_reply_id == "0":
        reply_to_reply_id = ""
    is_captcha_err = bool(status_code not in (None, 0) and CAPTCHA_MSG_RE.search(status_msg))
    is_rate_limit = bool(
        status_code in safety.RATE_LIMIT_ERROR_CODES
        or (status_code not in (None, 0) and safety.RATE_LIMIT_MSG_RE.search(status_msg))
    )
    return {
        "http_status": http_status,
        "status_code": status_code,
        "status_msg": status_msg[:160],
        "cid": cid,
        "aweme_id": aweme_id,
        "reply_id": reply_id,
        "reply_to_reply_id": reply_to_reply_id,
        "is_captcha_error": is_captcha_err,
        "is_rate_limit": is_rate_limit,
        "parse_ok": True,
    }


def classify_publish_outcome(
    publish_res: Optional[Dict[str, Any]],
    dom_matched: bool,
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
    action: str = "comment",
) -> Dict[str, Any]:
    """
    Combine POST /aweme/v1/web/comment/publish receipt + visible comment-list DOM read-back
    + visible toast translation into deterministic ledger status, exit code & human_message.
    """
    http_status = (publish_res or {}).get("http_status")
    status_code = (publish_res or {}).get("status_code")
    status_msg = (publish_res or {}).get("status_msg") or ""
    cid = (publish_res or {}).get("cid") or ""
    reply_id = (publish_res or {}).get("reply_id") or ""
    is_captcha_err = bool((publish_res or {}).get("is_captcha_error"))
    is_rate_limit = bool((publish_res or {}).get("is_rate_limit"))

    xhr_status_ok = bool(publish_res and http_status == 200 and status_code == 0)
    xhr_explicit_reject = bool(
        publish_res is not None
        and (
            (status_code not in (None, 0))
            or (isinstance(http_status, int) and 400 <= http_status < 500)
        )
    )
    xhr_confirmed = bool(xhr_status_ok and (cid or dom_matched))
    dom_confirmed = bool(dom_matched and not post_drifted)
    dual_verified = bool(xhr_confirmed and dom_confirmed)

    # 1. Explicit backend rejection MUST override optimistic DOM insertion!
    if xhr_explicit_reject:
        translated = safety.translate_douyin_error(
            status_code,
            status_msg=status_msg or (f"HTTP {http_status}" if isinstance(http_status, int) else ""),
            toast_text=toast_text,
            action=action,
        )
        pause = bool(
            post_captcha
            or post_login_expired
            or is_captcha_err
            or translated.get("pause_for_human")
        )
        rate_limited = bool(
            is_rate_limit
            or translated.get("error_category") == "rate_limited"
        )
        if status_code not in (None, 0):
            reason = f"publish_rejected:code={status_code}:{status_msg[:80]}"
        else:
            reason = f"publish_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "cid": None,
            "reply_id": None,
            "xhr_confirmed": False,
            "dom_confirmed": dom_confirmed,
            "dual_verified": False,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": translated.get("error_code"),
            "error_category": translated.get("error_category"),
            "human_message": translated.get("human_message", ""),
            "retryable": bool(translated.get("retryable", False)),
            "toast_text": translated.get("toast_text", toast_text or ""),
        }

    # 2. Confirmed via XHR receipt or clean DOM appearance (with no XHR rejection)
    if xhr_confirmed or (dom_confirmed and publish_res is None):
        pause = bool(post_captcha or post_login_expired)
        if dual_verified:
            reason = "dual_verified_xhr_and_dom"
        elif xhr_confirmed:
            reason = "xhr_confirmed_with_cid"
        else:
            reason = "dom_confirmed_without_xhr"
        return {
            "ok": not pause,
            "ledger_status": ledger.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "cid": cid or None,
            "reply_id": reply_id or None,
            "xhr_confirmed": xhr_confirmed,
            "dom_confirmed": dom_confirmed,
            "dual_verified": dual_verified,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("提交后触发安全验证，请人工处理" if post_captcha else "提交后登录态失效，请重新登录") if pause else "",
            "retryable": False,
            "toast_text": toast_text or "",
        }

    if post_captcha or post_login_expired:
        cat = "captcha_required" if post_captcha else "auth_required"
        hmsg = "触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录"
        if toast_text:
            tr = safety.translate_douyin_error(None, "", toast_text=toast_text, action=action)
            if tr.get("human_message"):
                hmsg = tr["human_message"]
        return {
            "ok": False,
            "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "cid": None,
            "reply_id": None,
            "xhr_confirmed": False,
            "dom_confirmed": False,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": "captcha_after_submit" if post_captcha else "login_expired_after_submit",
            "error_code": None,
            "error_category": cat,
            "human_message": hmsg,
            "retryable": False,
            "toast_text": toast_text or "",
        }

    reason_parts = []
    if post_drifted:
        reason_parts.append("url_drifted")
    if publish_res is None:
        reason_parts.append("no_publish_xhr")
    elif http_status and http_status != 200:
        reason_parts.append(f"http_{http_status}")
    elif status_code == 0 and not cid:
        reason_parts.append("status_0_missing_cid_and_dom")
    else:
        reason_parts.append("unparseable_publish_response")
    if not dom_confirmed:
        reason_parts.append("dom_not_matched")

    tr = safety.translate_douyin_error(None, "", toast_text=toast_text, action=action) if toast_text else None
    return {
        "ok": False,
        "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "cid": None,
        "reply_id": None,
        "xhr_confirmed": False,
        "dom_confirmed": False,
        "dual_verified": False,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
        "pause_for_human": False,
        "reason": "+".join(reason_parts),
        "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (
            tr.get("human_message")
            if (tr and tr.get("human_message"))
            else "提交结果未知（未捕获明确回执且评论区未回读到新评论），请先只读审计"
        ),
        "retryable": False,
        "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
    }


class CommentNetworkCapture:
    """Passive XHR capture backed by unified CDPNetworkTap (immediate body fetch + OPTIONS filter)."""

    def __init__(self) -> None:
        self.tap = CDPNetworkTap(
            routes={
                "publish": PUBLISH_URL_RE,
                "reply_list": COMMENT_REPLY_LIST_URL_RE,
                "comment_list": COMMENT_LIST_URL_RE,
                "detail": AWEME_DETAIL_URL_RE,
            },
            submit_routes=("publish",),
            immediate_fetch=True,
        )
        self.comment_lists: List[Dict[str, Any]] = self.tap.payloads["comment_list"]
        self.reply_lists: List[Dict[str, Any]] = self.tap.payloads["reply_list"]
        self.details: List[Dict[str, Any]] = self.tap.payloads["detail"]
        self.publish_requests: List[Dict[str, Any]] = []
        self.publish_responses: List[Dict[str, Any]] = []
        self.publish_failures: List[Dict[str, Any]] = []
        self._seen_pub_req_ids: set = set()
        self._seen_pub_rec_count: int = 0
        self._seen_pub_fail_count: int = 0

    @property
    def pending(self) -> Dict[str, Dict[str, Any]]:
        return self.tap.pending

    @property
    def finished(self) -> set:
        return self.tap.finished

    @property
    def fetched(self) -> set:
        return self.tap.fetched

    def reset_publish(self) -> None:
        self.tap.reset_route("publish")
        self.publish_requests.clear()
        self.publish_responses.clear()
        self.publish_failures.clear()
        self._seen_pub_req_ids.clear()
        self._seen_pub_rec_count = 0
        self._seen_pub_fail_count = 0

    def _sync_publish_views(self) -> None:
        for req in self.tap.requests["publish"]:
            rid = req.get("request_id")
            if rid and rid not in self._seen_pub_req_ids:
                self._seen_pub_req_ids.add(rid)
                self.publish_requests.append({
                    "request_id": rid,
                    "method": req.get("method") or "",
                    "url": req.get("base_url") or str(req.get("url") or "").split("?")[0],
                })
        recs = self.tap.records["publish"]
        while self._seen_pub_rec_count < len(recs):
            rec = recs[self._seen_pub_rec_count]
            self._seen_pub_rec_count += 1
            parsed = parse_publish_payload(rec.get("payload"), int(rec.get("http_status") or 0))
            parsed["url"] = rec.get("base_url") or str(rec.get("url") or "").split("?")[0]
            self.publish_responses.append(parsed)
        fails = self.tap.failures["publish"]
        while self._seen_pub_fail_count < len(fails):
            f = fails[self._seen_pub_fail_count]
            self._seen_pub_fail_count += 1
            self.publish_failures.append({
                "request_id": f.get("request_id"),
                "error_text": f.get("error_text") or "",
                "canceled": bool(f.get("canceled")),
            })

    def drain(self, cdp: Any) -> None:
        self.tap.drain(cdp)
        ev = getattr(cdp, "events", None)
        if ev:
            batch = list(ev)
            if hasattr(ev, "clear"):
                ev.clear()
            for item in batch:
                self.tap._process_event(cdp, item)
        self._sync_publish_views()

    def collect(self, cdp: Any, include_unfinished_publish: bool = False) -> None:
        self.drain(cdp)
        self.tap.collect(cdp, include_unfinished_submit=include_unfinished_publish)
        self._sync_publish_views()

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            if d.get("status_code") != 0:
                continue
            ad = d.get("aweme_detail")
            if not isinstance(ad, dict):
                continue
            if aweme_id and str(ad.get("aweme_id") or "") != str(aweme_id):
                continue
            status_obj = ad.get("status") if isinstance(ad.get("status"), dict) else {}
            cpi = ad.get("comment_permission_info") if isinstance(ad.get("comment_permission_info"), dict) else {}
            ctrl = ad.get("aweme_control") if isinstance(ad.get("aweme_control"), dict) else {}
            return {
                "aweme_id": str(ad.get("aweme_id") or ""),
                "aweme_type": ad.get("aweme_type"),
                "allow_comment": status_obj.get("allow_comment"),
                "in_reviewing": status_obj.get("in_reviewing"),
                "private_status": status_obj.get("private_status"),
                "comment_permission_info": cpi,
                "item_comment_settings": ad.get("item_comment_settings"),
                "aweme_control": ctrl,
            }
        return None

    def get_replies_for_cid(self, parent_cid: str) -> List[Dict[str, Any]]:
        target = str(parent_cid or "").strip()
        if not target:
            return []
        out: List[Dict[str, Any]] = []
        seen = set()
        for pl in self.reply_lists:
            if pl.get("status_code") != 0:
                continue
            for c in pl.get("comments") or []:
                rid = str(c.get("reply_id") or "").strip()
                r2r = str(c.get("reply_to_reply_id") or "").strip()
                if rid != target and r2r != target:
                    continue
                cid = str(c.get("cid") or "").strip()
                if cid and cid in seen:
                    continue
                if cid:
                    seen.add(cid)
                user = c.get("user") or {}
                out.append({
                    "cid": cid,
                    "reply_id": rid,
                    "reply_to_reply_id": r2r,
                    "author": (user.get("nickname") or "").strip(),
                    "text": (c.get("text") or "").strip()[:300],
                    "user_digged": c.get("user_digged"),
                    "digg_count": c.get("digg_count"),
                    "source": "xhr_reply",
                })
        return out


__all__ = [
    "CDP_HTTP",
    "WORK_PARK_URL",
    "LOCK_WRAPPER",
    "DEFAULT_LOCKFILE",
    "STATE_DB",
    "SEND_ENV_FILE",
    "DEFAULT_DRYRUN_SHOT",
    "EXIT_OK",
    "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG",
    "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE",
    "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT",
    "DEFAULT_COMMENT_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "MAX_COMMENT_CHARS",
    "INPUT_MIN_WIDTH",
    "INPUT_MIN_HEIGHT",
    "INPUT_MAX_HEIGHT",
    "HEADER_SAFE_TOP",
    "PUBLISH_URL_RE",
    "COMMENT_LIST_URL_RE",
    "COMMENT_REPLY_LIST_URL_RE",
    "AWEME_DETAIL_URL_RE",
    "COMMENT_RESTRICTED_DOM_RE",
    "SENSITIVE_PATTERNS",
    "CAPTCHA_MSG_RE",
    "UNIVERSAL_EDITOR_ENGINES",
    "is_chat_url",
    "extract_aweme_id",
    "_get_ancestor_pids",
    "_already_under_lock",
    "_maybe_reexec_with_lock",
    "call_js_fn",
    "ActionBudget",
    "parse_target",
    "normalize_comment_text",
    "validate_comment_text",
    "select_comment_input_candidate",
    "needs_scroll_into_view",
    "compute_safe_click_point",
    "check_three_signals",
    "verify_draft_text",
    "_is_transient_nav_error",
    "_comment_text_matches",
    "_merge_xhr_and_dom_comments",
    "check_duplicate_comments",
    "evaluate_ledger_precheck",
    "resolve_comment_ledger_key",
    "select_reply_target_comment",
    "evaluate_comment_restriction",
    "parse_publish_payload",
    "classify_publish_outcome",
    "CommentNetworkCapture",
]
