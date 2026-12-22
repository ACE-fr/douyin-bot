#!/opt/seestars/venv/bin/python
"""
douyin_react.py — 抖音作品点赞（like）与收藏（favorite）原子执行模块
（被 douyin-ctl.py like / favorite 薄封装调用，也可独立执行）

核心保障（与 douyin_comment.py 同风格、复用基础能力）：
  1. 默认安全演练（dry-run）：必须显式传 --send、--task-id 且 /var/lib/seestars/send.env 中
     SEESTARS_ALLOW_SEND=1 才真实点击；--dry-run 与 --send 互斥，不传参数默认 dry-run。
  2. 绝对幂等、绝不误取消（不提供 undo）：
     - 先读当前远端状态（三信号互证：语义属性 [data-e2e="video-player-digg|collect"] 的
       data-e2e-state + 静态 SVG computedFill 配色 + /video/ 被动 aweme/detail XHR）。
     - 已赞（video-player-is-digged）/ 已收藏（video-player-is-collected）零点击直接返回
       status="already"（--send 时顺手登记 CONFIRMED, attempt_count=0）。
     - 状态读不清或信号矛盾 -> 判 unclear 立即中止、零点击（退出码 4），绝不盲点。
     - 未赞 / 未收藏最多只点 1 次，绝不连点触发 toggle 取消。
  3. 语义优先 DOM 定位（杜绝快捷键误触与硬编码坐标）：
     - 优先点击可见 [data-e2e="video-player-digg|collect"]（/note/、全屏、modal/feed）。
     - 非全屏 /video/ 详情页该节点为 0x0 时，锚定 [data-e2e="detail-video-info"] 内
       [data-e2e="video-share-icon-container"] 同级动作栏 [like, comment, collect, share]，
       并结合 Lottie SVG viewBox（like: "0 0 90 94" / favorite: "0 0 100 100"）双重校核，
       自动适应不同计数宽度造成的横向位移；视口外自动 scrollIntoView center +
       elementFromPoint 遮挡检测（遇登录/验证弹窗绝不点击，熔断写 PAUSED_FOR_HUMAN）。
  4. 点击后双验真与账本状态机：
     - 轮询 DOM data-e2e-state 翻转 + 配色翻转 + 计数变化（自动兼容 "1.1万" 缩写计数），
       并监听提交接口回执：
       * like:     POST /aweme/v1/web/commit/item/digg/  (status_code==0 && is_digg!=None)
       * favorite: POST /aweme/v1/web/aweme/collect/     (status_code==0)
     - 接入 douyin_actions.py（action_type 区分 "like" / "favorite"），UNKNOWN_NEED_AUDIT
       与 SENDING 绝不自动重试，仅在显式 --audit-retry 且只读审计确认远端未生效时释放补发。
  5. 统一套锁、双 Tab 隔离与停泊：
     - 自动识别 run-with-lock.sh 持锁 PID 祖先链绝不死锁；直接调用自动排队套锁。
     - 强制在 work Tab 操作（绝不动 /chat），先读状态再停播/关连播，finally 默认停播、
       停泊 work 到 about:blank 并切回 chat Tab。

退出码约定（与 douyin_comment.py 完全对齐）：
  0  - 成功（CONFIRMED / 远端已生效 already 零点击 / dry-run 通过 / 账本已确认跳过）
  1  - 运行时 / CDP 异常
  2  - 参数非法、拒绝 /chat URL、标志冲突或 --send 缺 --task-id
  3  - 验证码 / 安全验证 / 登录失效 / FSM 处于 PAUSED_FOR_HUMAN / 弹窗遮挡（批量脚本应立即熔断）
  4  - 明确非验证码失败（URL 漂移、作品不可见、状态读不清 unclear、按钮定位/遮挡失败、接口明确拒发）
  5  - 被安全闸或账本状态拦截（send.env 关闭、blocked_by_SENDING/UNKNOWN_NEED_AUDIT、达到 max_attempts、审计不可靠拒发）
  6  - UNKNOWN_NEED_AUDIT（已点 1 次但 XHR 回执与 DOM 状态翻转均未确认，严禁自动重试）
  75 - run-with-lock.sh --wait 等待锁超时
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE
LOCK_WRAPPER = cdpmod.LOCK_WRAPPER
DEFAULT_LOCKFILE = cdpmod.DEFAULT_LOCKFILE


def _default_dryrun_shot_path(filename: str) -> str:
    if (os.environ.get("SEESTARS_TMP_DIR") or "").strip():
        return str(cdpmod.TMP_DIR / filename)
    return f"/tmp/{filename}"

EXIT_OK = dc.EXIT_OK
EXIT_RUNTIME_ERR = dc.EXIT_RUNTIME_ERR
EXIT_INVALID_ARG = dc.EXIT_INVALID_ARG
EXIT_CAPTCHA_OR_AUTH = dc.EXIT_CAPTCHA_OR_AUTH
EXIT_FAILED_DEFINITE = dc.EXIT_FAILED_DEFINITE
EXIT_BLOCKED_GATE = dc.EXIT_BLOCKED_GATE
EXIT_UNKNOWN_AUDIT = dc.EXIT_UNKNOWN_AUDIT

HEADER_SAFE_TOP = dc.HEADER_SAFE_TOP
BUTTON_MIN_SIZE = 16.0
DEFAULT_REACT_TIMEOUT = 35.0
DEFAULT_COMMENT_LIKE_TIMEOUT = 50.0
DEFAULT_HEARTBEAT_INTERVAL = dc.DEFAULT_HEARTBEAT_INTERVAL

DIGG_SUBMIT_URL_RE = re.compile(r"/aweme/v1/web/commit/item/digg/?(?:\?|$)")
COLLECT_SUBMIT_URL_RE = re.compile(r"/aweme/v1/web/aweme/collect/?(?:\?|$)")
COMMENT_DIGG_SUBMIT_URL_RE = re.compile(r"/aweme/v1/web/comment/digg/?(?:\?|$)")
COMMENT_LIST_URL_RE = dc.COMMENT_LIST_URL_RE
COMMENT_REPLY_LIST_URL_RE = dc.COMMENT_REPLY_LIST_URL_RE
AWEME_DETAIL_URL_RE = dc.AWEME_DETAIL_URL_RE

RATE_LIMIT_MSG_RE = re.compile(r"太快|频繁|封禁|受限|稍后再试")
AUTH_ERROR_CODES = frozenset({8}) | frozenset(cdpmod.AUTH_ERROR_CODES)
RATE_LIMIT_ERROR_CODES = frozenset({3009007, 3009008}) | frozenset(cdpmod.RATE_LIMIT_ERROR_CODES)

RGB_RE = re.compile(
    r"rgba?\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)"
    r"(?:\s*,\s*(\d+(?:\.\d+)?))?\s*\)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Color & Spec Definitions (source-verified on Douyin live web bundles)
# ---------------------------------------------------------------------------

def parse_rgb(css_color: str) -> Optional[Tuple[int, int, int, float]]:
    if not css_color:
        return None
    m = RGB_RE.search(str(css_color).strip())
    if not m:
        return None
    r = int(round(float(m.group(1))))
    g = int(round(float(m.group(2))))
    b = int(round(float(m.group(3))))
    a = float(m.group(4)) if m.group(4) is not None else 1.0
    return (r, g, b, a)


def is_white_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    return r >= 220 and g >= 220 and b >= 220 and a >= 0.4


def is_like_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    # Verified: #ff2c55 -> rgb(255, 44, 85), also covers #fe2c55
    return r >= 220 and g <= 80 and b <= 110 and a >= 0.6


def is_favorite_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    # Verified: #ffb802 -> rgb(255, 184, 2) in client-entry~399aacbc CSS, Lottie gold #face15 -> rgb(250, 206, 21)
    return r >= 220 and 140 <= g <= 230 and b <= 80 and a >= 0.6


ACTION_SPECS: Dict[str, Dict[str, Any]] = {
    "like": {
        "action_type": "like",
        "label_zh": "点赞",
        "e2e_attr": "video-player-digg",
        "e2e_selector": '[data-e2e="video-player-digg"]',
        "state_active": "video-player-is-digged",
        "state_inactive": "video-player-no-digged",
        "detail_xhr_field": "user_digged",
        "detail_count_field": "digg_count",
        "zero_label": "赞",
        "detail_bar_offset_from_share": -3,  # [0]=like, [1]=comment, [2]=collect, [3]=share
        "detail_svg_viewbox": "0 0 90 94",
        "submit_url_re": DIGG_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/commit/item/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
    "favorite": {
        "action_type": "favorite",
        "label_zh": "收藏",
        "e2e_attr": "video-player-collect",
        "e2e_selector": '[data-e2e="video-player-collect"]',
        "state_active": "video-player-is-collected",
        "state_inactive": "video-player-no-collect",
        "detail_xhr_field": "collect_stat",
        "detail_count_field": "collect_count",
        "zero_label": "收藏",
        "detail_bar_offset_from_share": -1,  # [0]=like, [1]=comment, [2]=collect, [3]=share
        "detail_svg_viewbox": "0 0 100 100",
        "submit_url_re": COLLECT_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/aweme/collect/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-favorite-dryrun.jpg"),
        "active_color_fn": is_favorite_active_rgb,
    },
    "comment_like": {
        "action_type": "comment_like",
        "label_zh": "评论点赞",
        "e2e_attr": None,
        "e2e_selector": None,
        "state_active": "active",
        "state_inactive": "inactive",
        "detail_xhr_field": "user_digged",
        "detail_count_field": "digg_count",
        "zero_label": "赞",
        "detail_bar_offset_from_share": 0,
        "detail_svg_viewbox": "",
        "submit_url_re": COMMENT_DIGG_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/comment/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-comment-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
}


def resolve_react_ledger_key(
    action_type: str,
    aweme_id: str,
    cid: str = "",
    match_query: str = "",
) -> str:
    """
    Compute douyin_actions target key:
      - like / favorite: aweme_id
      - comment_like: f"{aweme_id}:{cid}" (or f"{aweme_id}:m:<match>" if cid absent)
    """
    if action_type != "comment_like":
        return aweme_id
    c = (cid or "").strip()
    if c:
        return f"{aweme_id}:{c}"
    mq = dc.normalize_comment_text(match_query or "")
    if mq:
        return f"{aweme_id}:m:{mq[:48]}"
    return aweme_id


def get_action_spec(action_type: str) -> Dict[str, Any]:
    if action_type not in ACTION_SPECS:
        raise ValueError(f"unsupported_action_type:{action_type}")
    return ACTION_SPECS[action_type]


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Auto-Wrapping (run-with-lock.sh compatible)
# ---------------------------------------------------------------------------

def _already_under_lock(
    lockfile: Optional[str] = None,
    ancestor_pids: Optional[set] = None,
) -> bool:
    if os.environ.get("DOUYIN_REACT_LOCKED") == "1" or os.environ.get("DOUYIN_COMMENT_LOCKED") == "1":
        return True
    return dc._already_under_lock(lockfile=lockfile, ancestor_pids=ancestor_pids)


def _maybe_reexec_with_lock(
    lock_wait: float,
    lock_timeout: float,
    owner: str,
) -> None:
    if _already_under_lock():
        return
    cdpmod.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_REACT_LOCKED",
        lockfile=os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE),
        lock_wrapper=LOCK_WRAPPER,
    )


# ---------------------------------------------------------------------------
# Pure Functions (State Evaluation, Color, Count, Target Selection, Outcome)
# ---------------------------------------------------------------------------

def is_comment_like_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    """Neutral white/gray/dark icon color used by unliked comment heart icons."""
    spread = max(r, g, b) - min(r, g, b)
    return spread <= 35 and a >= 0.15


def classify_comment_like_color(
    fills: List[str],
    strokes: Optional[List[str]] = None,
    is_lottie: bool = False,
) -> str:
    """Classify comment-like heart icon color into active/inactive/skipped_lottie/no_color/unknown."""
    if is_lottie:
        return "skipped_lottie"
    colors = list(fills or []) + list(strokes or [])
    parsed = [p for c in colors if (p := parse_rgb(c)) is not None and p[3] > 0.05]
    if not parsed:
        return "no_color"
    has_active = any(is_like_active_rgb(*rgb) for rgb in parsed)
    has_inactive = any(is_comment_like_inactive_rgb(*rgb) for rgb in parsed)
    if has_active:
        return "active"
    if has_inactive:
        return "inactive"
    return "unknown"


def evaluate_comment_like_state(
    dom_btn: Optional[Dict[str, Any]],
    xhr_comment: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Conservative multi-signal state evaluation for a comment's like button:
      - DOM class / attribute signal (active_signal / inactive_signal)
      - SVG computed fill/stroke color (red active vs neutral inactive)
      - Passive comment/list or comment/list/reply XHR `user_digged` (0 / 1)
    Never guesses on missing signals or conflicts -> returns state='unclear'.
    """
    spec = get_action_spec("comment_like")
    if not dom_btn:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "comment_like_button_missing",
            "dom_state": "missing",
            "attr_state": "missing",
            "color_state": "no_color",
            "xhr_state": None,
            "count": parse_count_text("", spec["zero_label"]),
        }

    act_sig = dom_btn.get("active_signal")
    inact_sig = dom_btn.get("inactive_signal")
    if act_sig is True and inact_sig is True:
        attr_state = "conflict"
    elif act_sig is True:
        attr_state = "active"
    elif inact_sig is True:
        attr_state = "inactive"
    else:
        attr_state = "unknown"

    fills = list(dom_btn.get("svg_fills") or [])
    strokes = list(dom_btn.get("svg_strokes") or [])
    is_lottie = bool(dom_btn.get("is_lottie"))
    color_state = classify_comment_like_color(fills, strokes, is_lottie=is_lottie)

    xhr_state: Optional[str] = None
    xhr_raw_val = None
    xhr_count: Optional[int] = None
    if check_xhr and isinstance(xhr_comment, dict):
        if "user_digged" in xhr_comment and xhr_comment["user_digged"] is not None:
            xhr_raw_val = xhr_comment["user_digged"]
            try:
                iv = int(xhr_raw_val)
                if iv == 1:
                    xhr_state = "active"
                elif iv == 0:
                    xhr_state = "inactive"
            except Exception:
                pass
        if isinstance(xhr_comment.get("digg_count"), int):
            xhr_count = xhr_comment["digg_count"]

    count_parsed = parse_count_text(str(dom_btn.get("text") or ""), spec["zero_label"])
    if not count_parsed["exact"] and xhr_count is not None:
        count_parsed["xhr_count"] = xhr_count

    if attr_state == "conflict":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "contradictory_comment_like_attrs",
            "dom_state": "unknown",
            "attr_state": attr_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if attr_state in ("active", "inactive") and color_state in ("active", "inactive") and attr_state != color_state:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"dom_color_conflict:attr={attr_state},color={color_state}",
            "dom_state": "unknown",
            "attr_state": attr_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if attr_state in ("active", "inactive"):
        dom_state = attr_state
    elif color_state in ("active", "inactive"):
        dom_state = color_state
    else:
        dom_state = "unknown"

    if dom_state == "unknown":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "comment_like_dom_state_unknown",
            "dom_state": dom_state,
            "attr_state": attr_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if check_xhr and xhr_state in ("active", "inactive") and xhr_state != dom_state:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"xhr_dom_conflict:dom={dom_state},xhr={xhr_state}",
            "dom_state": dom_state,
            "attr_state": attr_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    return {
        "state": dom_state,
        "reliable": True,
        "reason": "signals_consistent",
        "dom_state": dom_state,
        "attr_state": attr_state,
        "color_state": color_state,
        "svg_fills": fills[:4],
        "xhr_state": xhr_state,
        "xhr_raw": xhr_raw_val,
        "count": count_parsed,
    }


def classify_svg_color(
    action_type: str,
    fills: List[str],
    is_lottie: bool = False,
) -> str:
    """
    Cross-check static SVG path computed fill color.
    Skips multi-path Lottie animations (which keep both white and colored paths in DOM).
    Returns one of {'active', 'inactive', 'skipped_lottie', 'no_color', 'unknown'}.
    """
    spec = get_action_spec(action_type)
    if is_lottie:
        return "skipped_lottie"
    parsed = [p for f in (fills or []) if (p := parse_rgb(f)) is not None]
    if not parsed:
        return "no_color"
    active_fn: Callable[[int, int, int, float], bool] = spec["active_color_fn"]
    has_active = any(active_fn(*rgb) for rgb in parsed)
    has_inactive = any(is_white_inactive_rgb(*rgb) for rgb in parsed)
    if has_active and not has_inactive:
        return "active"
    if has_inactive and not has_active:
        return "inactive"
    return "unknown"


def parse_count_text(text: str, zero_label: str = "") -> Dict[str, Any]:
    raw = (text or "").strip().replace(",", "").replace(" ", "")
    if not raw:
        return {"raw": "", "value": None, "exact": False, "abbreviated": False}
    if zero_label and raw == zero_label:
        return {"raw": raw, "value": 0, "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+", raw):
        return {"raw": raw, "value": int(raw), "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+(?:\.\d+)?[万wWkK亿]", raw):
        return {"raw": raw, "value": None, "exact": False, "abbreviated": True}
    return {"raw": raw, "value": None, "exact": False, "abbreviated": False}


def compare_counts(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    b = before or {}
    a = after or {}
    b_raw = b.get("raw", "")
    a_raw = a.get("raw", "")
    if b.get("exact") and a.get("exact") and isinstance(b.get("value"), int) and isinstance(a.get("value"), int):
        delta = a["value"] - b["value"]
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": b["value"],
            "after_value": a["value"],
            "delta": delta,
            "increased": delta > 0,
            "exact": True,
            "note": "exact_integer_diff",
        }
    if b.get("abbreviated") or a.get("abbreviated"):
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": None,
            "after_value": None,
            "delta": None,
            "increased": None,
            "exact": False,
            "note": "abbreviated_count_cannot_detect_plus_1",
        }
    return {
        "before_raw": b_raw,
        "after_raw": a_raw,
        "before_value": b.get("value"),
        "after_value": a.get("value"),
        "delta": None,
        "increased": None,
        "exact": False,
        "note": "non_numeric_or_missing_count",
    }


def select_state_anchor(
    candidates: List[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """
    Pick the authoritative [data-e2e="video-player-digg|collect"] node.
    Returns (selected_anchor, rejected_list, error_reason).
    If multiple anchors at the winning semantic tier disagree on data-e2e-state,
    returns (None, rejected, "contradictory_state_anchors") to avoid blind clicks.
    """
    accepted: List[Tuple[int, int, Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates or []:
        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            rejected.append({"idx": c.get("idx"), "reason": f"vid_mismatch:{feed_vid}!={expected_aweme_id}"})
            continue

        if c.get("in_feed_active"):
            tier = 1
            tier_label = "feed-active-video"
        elif c.get("in_note_detail"):
            tier = 2
            tier_label = "note-detail"
        else:
            tier = 3
            tier_label = "page-level"

        rect = c.get("rect") or {}
        vis = bool(
            float(rect.get("width") or 0) >= BUTTON_MIN_SIZE
            and float(rect.get("height") or 0) >= BUTTON_MIN_SIZE
            and (c.get("display") or "").lower() != "none"
            and (c.get("visibility") or "").lower() not in ("hidden", "collapse")
            and float(c.get("opacity", 1.0) or 0.0) > 0.0
        )
        enriched = dict(c)
        enriched["tier"] = tier
        enriched["tier_label"] = tier_label
        enriched["visible"] = vis
        accepted.append((tier, 0 if vis else 1, enriched))

    if not accepted:
        return None, rejected, "state_anchor_not_found"

    accepted.sort(key=lambda item: (item[0], item[1]))
    best_tier = accepted[0][0]
    same_tier = [item[2] for item in accepted if item[0] == best_tier]
    distinct_states = {str(x.get("e2e_state") or "").strip() for x in same_tier if (x.get("e2e_state") or "").strip()}
    if len(distinct_states) > 1:
        return None, rejected, f"contradictory_state_anchors:{sorted(distinct_states)}"

    return same_tier[0], rejected, None


def evaluate_action_state(
    action_type: str,
    anchor: Optional[Dict[str, Any]],
    detail_xhr: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
    anchor_error: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Multi-signal state determination (strictly conservative — never guess on conflicts):
      Signal 1: [data-e2e="video-player-digg|collect"] data-e2e-state
      Signal 2: Static SVG <path> computed fill color (auto-skipped for multi-path Lottie)
      Signal 3: Passive /aweme/v1/web/aweme/detail/ XHR field (user_digged / collect_stat)
    Returns dict with state in {'active', 'inactive', 'unclear'}.
    """
    spec = get_action_spec(action_type)
    if anchor_error:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": anchor_error,
            "dom_state": "missing",
            "e2e_state": None,
            "color_state": "no_color",
            "xhr_state": None,
            "count": parse_count_text("", spec["zero_label"]),
        }

    if not anchor:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "state_anchor_missing",
            "dom_state": "missing",
            "e2e_state": None,
            "color_state": "no_color",
            "xhr_state": None,
            "count": parse_count_text("", spec["zero_label"]),
        }

    raw_e2e_state = str(anchor.get("e2e_state") or "").strip()
    if raw_e2e_state == spec["state_active"]:
        dom_state = "active"
    elif raw_e2e_state == spec["state_inactive"]:
        dom_state = "inactive"
    else:
        dom_state = "unknown"

    path_count = int(anchor.get("svg_path_count") or 0)
    is_lottie = bool(anchor.get("is_lottie")) or path_count > 2
    fills = list(anchor.get("svg_fills") or [])
    color_state = classify_svg_color(action_type, fills, is_lottie=is_lottie)

    xhr_state: Optional[str] = None
    xhr_raw_val = None
    xhr_count: Optional[int] = None
    if check_xhr and isinstance(detail_xhr, dict):
        field = spec["detail_xhr_field"]
        if field in detail_xhr and detail_xhr[field] is not None:
            xhr_raw_val = detail_xhr[field]
            if int(xhr_raw_val) == 1:
                xhr_state = "active"
            elif int(xhr_raw_val) == 0:
                xhr_state = "inactive"
        cfield = spec["detail_count_field"]
        if cfield in detail_xhr and isinstance(detail_xhr[cfield], int):
            xhr_count = detail_xhr[cfield]

    count_parsed = parse_count_text(str(anchor.get("text") or ""), spec["zero_label"])
    if not count_parsed["exact"] and xhr_count is not None:
        # Keep DOM raw text for visibility, but record exact XHR integer too
        count_parsed["xhr_count"] = xhr_count

    if dom_state == "unknown":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"unknown_e2e_state:{raw_e2e_state!r}",
            "dom_state": dom_state,
            "e2e_state": raw_e2e_state or None,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if color_state == "unknown":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"unknown_svg_color:{fills[:3]}",
            "dom_state": dom_state,
            "e2e_state": raw_e2e_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if color_state in ("active", "inactive") and color_state != dom_state:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"dom_color_conflict:dom={dom_state},color={color_state}",
            "dom_state": dom_state,
            "e2e_state": raw_e2e_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    if check_xhr and xhr_state in ("active", "inactive") and xhr_state != dom_state:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"xhr_dom_conflict:dom={dom_state},xhr={xhr_state}",
            "dom_state": dom_state,
            "e2e_state": raw_e2e_state,
            "color_state": color_state,
            "svg_fills": fills[:4],
            "xhr_state": xhr_state,
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    return {
        "state": dom_state,
        "reliable": True,
        "reason": "signals_consistent",
        "dom_state": dom_state,
        "e2e_state": raw_e2e_state,
        "color_state": color_state,
        "svg_fills": fills[:4],
        "xhr_state": xhr_state,
        "xhr_raw": xhr_raw_val,
        "count": count_parsed,
    }


def _rect_is_visible(rect: Optional[Dict[str, Any]], display: str = "block", visibility: str = "visible", opacity: Any = 1.0) -> bool:
    if not rect:
        return False
    w = float(rect.get("width") or 0.0)
    h = float(rect.get("height") or 0.0)
    try:
        op = float(opacity)
    except Exception:
        op = 1.0
    return (
        w >= BUTTON_MIN_SIZE
        and h >= BUTTON_MIN_SIZE
        and (display or "").lower() != "none"
        and (visibility or "").lower() not in ("hidden", "collapse")
        and op > 0.0
    )


def _rect_center(rect: Dict[str, Any]) -> Dict[str, float]:
    x = float(rect.get("x", rect.get("left", 0.0)))
    y = float(rect.get("y", rect.get("top", 0.0)))
    w = float(rect.get("width", 0.0))
    h = float(rect.get("height", 0.0))
    return {"x": round(x + w / 2.0, 1), "y": round(y + h / 2.0, 1)}


def select_click_target(
    action_type: str,
    state_candidates: List[Dict[str, Any]],
    detail_bar: Optional[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Pure semantic-first button locator (zero hardcoded pixel coordinates):
      Priority 1: Visible [data-e2e="video-player-digg|collect"] (/note/, fullscreen, modal/feed)
      Priority 2A: [data-e2e="detail-video-info"] action bar anchored on [data-e2e="video-share-icon-container"]
                   (child index offset -3 for like, -1 for favorite) + Lottie SVG viewBox check
      Priority 2B: Fallback unique Lottie SVG viewBox inside [data-e2e="detail-video-info"]
    """
    spec = get_action_spec(action_type)
    vp = viewport or {"width": 1280.0, "height": 720.0}
    rejected: List[Dict[str, Any]] = []

    # Priority 1: visible video-player-digg / video-player-collect
    anchor, anchor_rejected, _ = select_state_anchor(state_candidates, expected_aweme_id=expected_aweme_id)
    rejected.extend(anchor_rejected)
    if anchor and anchor.get("visible"):
        svg_rect = anchor.get("svg_rect")
        target_rect = svg_rect if _rect_is_visible(svg_rect) else anchor["rect"]
        pt = _rect_center(target_rect)
        return {
            "found": True,
            "source": "video-player-e2e",
            "e2e_attr": spec["e2e_attr"],
            "tier_label": anchor.get("tier_label"),
            "candidate_idx": int(anchor.get("idx", 0)),
            "detail_item_idx": None,
            "rect": anchor["rect"],
            "svg_rect": svg_rect,
            "click_point": pt,
            "viewbox_matched": True,
            "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
            "rejected": rejected,
        }

    # Priority 2: [data-e2e="detail-video-info"] on non-fullscreen /video/ page
    if not detail_bar or not detail_bar.get("exists"):
        return {
            "found": False,
            "reason": "no_visible_e2e_and_no_detail_video_info",
            "rejected": rejected,
        }

    bar_aweme_id = str(detail_bar.get("aweme_id_attr") or "").strip()
    if expected_aweme_id and bar_aweme_id and bar_aweme_id != str(expected_aweme_id):
        return {
            "found": False,
            "reason": f"detail_video_info_aweme_mismatch:{bar_aweme_id}!={expected_aweme_id}",
            "rejected": rejected,
        }

    items = detail_bar.get("items") or []
    expected_vb = spec["detail_svg_viewbox"]
    offset = int(spec["detail_bar_offset_from_share"])

    # 2A: Structural index relative to [data-e2e="video-share-icon-container"]
    share_idx = detail_bar.get("share_idx")
    if isinstance(share_idx, int) and share_idx >= 3:
        target_idx = share_idx + offset
        if 0 <= target_idx < len(items):
            item = items[target_idx]
            if item.get("e2e") == "video-share-icon-container":
                rejected.append({"detail_item_idx": target_idx, "reason": "unexpected_share_container"})
            elif _rect_is_visible(
                item.get("rect"),
                display=item.get("display", "flex"),
                visibility=item.get("visibility", "visible"),
                opacity=item.get("opacity", 1.0),
            ):
                svg_rect = item.get("svg_rect")
                vb = str(item.get("svg_viewbox") or "").strip()
                vb_ok = (vb == expected_vb)
                if vb and not vb_ok:
                    rejected.append({"detail_item_idx": target_idx, "reason": f"detail_bar_viewbox_mismatch:{vb}!={expected_vb}"})
                else:
                    target_rect = svg_rect if _rect_is_visible(svg_rect) else item["rect"]
                    pt = _rect_center(target_rect)
                    return {
                        "found": True,
                        "source": "detail-video-info-share-anchor",
                        "e2e_attr": "detail-video-info",
                        "tier_label": f"detail-bar[share{offset:+d}]",
                        "candidate_idx": None,
                        "detail_item_idx": int(item.get("idx", target_idx)),
                        "rect": item["rect"],
                        "svg_rect": svg_rect,
                        "svg_viewbox": vb,
                        "viewbox_matched": vb_ok,
                        "item_text": item.get("text", ""),
                        "click_point": pt,
                        "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
                        "rejected": rejected,
                    }
            else:
                rejected.append({"detail_item_idx": target_idx, "reason": "detail_bar_item_not_visible"})

    # 2B: Fallback unique Lottie SVG viewBox inside detail-video-info
    vb_matches = [
        it for it in items
        if str(it.get("svg_viewbox") or "").strip() == expected_vb
        and it.get("e2e") != "video-share-icon-container"
        and _rect_is_visible(
            it.get("rect"),
            display=it.get("display", "flex"),
            visibility=it.get("visibility", "visible"),
            opacity=it.get("opacity", 1.0),
        )
    ]
    if len(vb_matches) == 1:
        item = vb_matches[0]
        svg_rect = item.get("svg_rect")
        target_rect = svg_rect if _rect_is_visible(svg_rect) else item["rect"]
        pt = _rect_center(target_rect)
        return {
            "found": True,
            "source": "detail-video-info-viewbox-fallback",
            "e2e_attr": "detail-video-info",
            "tier_label": f"detail-bar[viewBox={expected_vb}]",
            "candidate_idx": None,
            "detail_item_idx": int(item.get("idx", 0)),
            "rect": item["rect"],
            "svg_rect": svg_rect,
            "svg_viewbox": expected_vb,
            "viewbox_matched": True,
            "item_text": item.get("text", ""),
            "click_point": pt,
            "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
            "rejected": rejected,
        }

    return {
        "found": False,
        "reason": f"detail_bar_target_not_found:items={len(items)},share_idx={share_idx},vb_matches={len(vb_matches)}",
        "rejected": rejected,
    }


def extract_submit_request_params(url: str, post_data: str = "") -> Dict[str, str]:
    """
    Extract safe, compact diagnostic parameters (cid, aweme_id, digg_type, item_type, level,
    action_type) from outgoing submit XHR URL query string and/or POST body.
    """
    keep_keys = ("cid", "aweme_id", "digg_type", "item_type", "level", "action_type")
    out: Dict[str, str] = {}
    if url:
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query, keep_blank_values=False)
            for k in keep_keys:
                vals = q.get(k)
                if vals:
                    out[k] = str(vals[-1]).strip()
        except Exception:
            pass
    if post_data:
        raw_pd = str(post_data).strip()
        if raw_pd.startswith("{"):
            try:
                obj = json.loads(raw_pd)
                if isinstance(obj, dict):
                    for k in keep_keys:
                        if k in obj and obj[k] is not None and str(obj[k]).strip() != "":
                            out[k] = str(obj[k]).strip()
            except Exception:
                pass
        else:
            try:
                pq = urllib.parse.parse_qs(raw_pd, keep_blank_values=False)
                for k in keep_keys:
                    vals = pq.get(k)
                    if vals:
                        out[k] = str(vals[-1]).strip()
            except Exception:
                pass
    return out


def validate_comment_like_submit_request(
    submit_requests: List[Dict[str, Any]],
    target_cid: str = "",
    aweme_id: str = "",
) -> Dict[str, Any]:
    """
    Validate captured outgoing /aweme/v1/web/comment/digg request parameters when present:
    reject explicit unlike (digg_type == '2'), unexpected digg_type, or cid/aweme_id mismatch.
    """
    params: Optional[Dict[str, Any]] = None
    for req in reversed(submit_requests or []):
        if isinstance(req, dict) and isinstance(req.get("params"), dict) and req["params"]:
            params = req["params"]
            break
    if not params:
        return {"ok": True, "checked": False, "reason": "no_request_params_captured"}

    digg_type = str(params.get("digg_type") or "").strip()
    if digg_type == "2":
        return {
            "ok": False,
            "checked": True,
            "reason": "comment_like_request_digg_type_unlike",
            "digg_type": digg_type,
            "params": params,
        }
    if digg_type and digg_type != "1":
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_unexpected_digg_type:{digg_type}",
            "digg_type": digg_type,
            "params": params,
        }

    req_cid = str(params.get("cid") or "").strip()
    if target_cid and req_cid and req_cid != str(target_cid).strip():
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_cid_mismatch:{req_cid}!={target_cid}",
            "params": params,
        }

    req_aweme = str(params.get("aweme_id") or "").strip()
    if aweme_id and req_aweme and req_aweme != str(aweme_id).strip():
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_aweme_mismatch:{req_aweme}!={aweme_id}",
            "params": params,
        }

    return {"ok": True, "checked": True, "reason": "ok", "params": params}


def classify_comment_like_persistence(
    xhr_comment: Optional[Dict[str, Any]],
    dom_state: Optional[Dict[str, Any]],
    found_comment: bool = True,
    reload_error: str = "",
) -> Dict[str, Any]:
    """
    Evaluate post-reload persistence verification for comment-like after an initial status_code=0 receipt:
      - Fresh server XHR user_digged == 1 (or reliable post-reload DOM active when XHR absent) -> CONFIRMED (exit 0)
      - Fresh server XHR user_digged == 0 (or reliable post-reload DOM inactive) -> FAILED_DEFINITE risk_shadow_drop (exit 4)
      - Target not found / reload inconclusive -> UNKNOWN_NEED_AUDIT (exit 6)
    """
    xhr_ud: Optional[int] = None
    xhr_digg_count: Any = None
    if isinstance(xhr_comment, dict):
        raw_ud = xhr_comment.get("user_digged")
        if raw_ud in (1, True, "1"):
            xhr_ud = 1
        elif raw_ud in (0, False, "0"):
            xhr_ud = 0
        xhr_digg_count = xhr_comment.get("digg_count")

    dom_st = str((dom_state or {}).get("state") or "unclear")
    dom_rel = bool((dom_state or {}).get("reliable"))

    if xhr_ud == 1:
        return {
            "ok": True,
            "persistence_verified": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "reason": "comment_like_persistence_confirmed_xhr",
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "source": "xhr",
            "post_reload_user_digged": 1,
            "post_reload_digg_count": xhr_digg_count,
        }

    if xhr_ud == 0:
        return {
            "ok": False,
            "persistence_verified": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_FAILED_DEFINITE,
            "reason": "comment_like_shadow_dropped_after_status_0",
            "error_category": "risk_shadow_drop",
            "human_message": "抖音接口虽返回 status_code=0，但刷新回读确认点赞未落盘（疑似网页版评论点赞触发服务端静默丢弃），未记为成功",
            "retryable": False,
            "source": "xhr",
            "post_reload_user_digged": 0,
            "post_reload_digg_count": xhr_digg_count,
        }

    if found_comment and dom_rel and dom_st == "active":
        return {
            "ok": True,
            "persistence_verified": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "reason": "comment_like_persistence_confirmed_dom",
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "source": "dom",
            "post_reload_user_digged": None,
            "post_reload_digg_count": ((dom_state or {}).get("count") or {}).get("value"),
        }

    if found_comment and dom_rel and dom_st == "inactive":
        return {
            "ok": False,
            "persistence_verified": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_FAILED_DEFINITE,
            "reason": "comment_like_shadow_dropped_after_status_0",
            "error_category": "risk_shadow_drop",
            "human_message": "抖音接口虽返回 status_code=0，但刷新回读确认点赞未落盘（疑似网页版评论点赞触发服务端静默丢弃），未记为成功",
            "retryable": False,
            "source": "dom",
            "post_reload_user_digged": None,
            "post_reload_digg_count": ((dom_state or {}).get("count") or {}).get("value"),
        }

    return {
        "ok": False,
        "persistence_verified": None,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "reason": "comment_like_persist_check_inconclusive",
        "error_category": "persist_check_inconclusive",
        "human_message": "评论点赞接口返回 status_code=0，但刷新回读未能定位或确认目标评论状态，已标记待审计（未记为成功）",
        "retryable": False,
        "source": "none",
        "detail": reload_error or ("comment_not_found_after_reload" if not found_comment else f"dom_state_{dom_st}"),
    }


def parse_submit_payload(
    action_type: str,
    payload: Any,
    http_status: int,
    raw_body_len: Optional[int] = None,
    raw_body_preview: str = "",
    method: str = "",
) -> Dict[str, Any]:
    """
    Parse Douyin digg or collect response JSON following exact live frontend checks:
      - like (/aweme/v1/web/commit/item/digg/): status_code === 0 && is_digg !== undefined
      - favorite (/aweme/v1/web/aweme/collect/): status_code === 0
      - comment_like (/aweme/v1/web/comment/digg): status_code === 0 (also records log_pb)
    """
    get_action_spec(action_type)
    extra_meta: Dict[str, Any] = {}
    if method:
        extra_meta["method"] = str(method).upper()
    if raw_body_len is not None:
        extra_meta["raw_body_len"] = int(raw_body_len)
        extra_meta["raw_body_preview"] = str(raw_body_preview or "")[:120]

    if not isinstance(payload, dict):
        return {
            "http_status": http_status,
            "status_code": None,
            "effective_status_code": None,
            "is_digg": None,
            "status_msg": "",
            "is_auth_error": False,
            "is_captcha_error": False,
            "is_rate_limit": False,
            "parse_ok": False,
            **extra_meta,
        }

    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except Exception:
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    is_digg = payload.get("is_digg") if "is_digg" in payload else None
    raw_log_pb = payload.get("log_pb")
    if isinstance(raw_log_pb, dict):
        extra_meta["log_pb"] = {str(k): str(v)[:80] for k, v in list(raw_log_pb.items())[:4]}

    effective_status_code = status_code
    if action_type == "like" and status_code == 0 and is_digg is None:
        # Mirrors Douyin client-entry~4.31325f04.js: 0===s.status_code&&void 0===s.is_digg&&(c=-1)
        effective_status_code = -1

    is_auth_error = bool(effective_status_code in AUTH_ERROR_CODES)
    is_captcha_error = bool(
        effective_status_code not in (None, 0) and dc.CAPTCHA_MSG_RE.search(status_msg)
    )
    is_rate_limit = bool(
        effective_status_code in RATE_LIMIT_ERROR_CODES
        or (effective_status_code not in (None, 0) and RATE_LIMIT_MSG_RE.search(status_msg))
    )

    return {
        "http_status": http_status,
        "status_code": status_code,
        "effective_status_code": effective_status_code,
        "is_digg": is_digg,
        "status_msg": status_msg[:160],
        "is_auth_error": is_auth_error,
        "is_captcha_error": is_captcha_error,
        "is_rate_limit": is_rate_limit,
        "parse_ok": True,
        **extra_meta,
    }


def classify_react_outcome(
    action_type: str,
    submit_res: Optional[Dict[str, Any]],
    submit_failures: List[Dict[str, Any]],
    state_after: Dict[str, Any],
    count_cmp: Dict[str, Any],
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
    request_validation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Combine submit XHR receipt + DOM state flip + count comparison + post-click safety/drift
    + visible toast translation into deterministic ledger status, exit code & human_message.
    """
    get_action_spec(action_type)
    http_status = (submit_res or {}).get("http_status")
    eff_code = (submit_res or {}).get("effective_status_code")
    status_msg = (submit_res or {}).get("status_msg") or ""
    is_auth_err = bool((submit_res or {}).get("is_auth_error"))
    is_captcha_err = bool((submit_res or {}).get("is_captcha_error"))
    is_rate_limit = bool((submit_res or {}).get("is_rate_limit"))

    xhr_confirmed = bool(submit_res and http_status == 200 and eff_code == 0)
    xhr_explicit_reject = bool(
        submit_res is not None
        and (
            (eff_code is not None and eff_code != 0)
            or (isinstance(http_status, int) and 400 <= http_status < 500)
        )
    )
    dom_flipped = bool(state_after.get("state") == "active" and not post_drifted)
    count_increased = count_cmp.get("increased")

    # 1. Explicit backend rejection overrides optimistic UI updates
    if xhr_explicit_reject:
        translated = cdpmod.translate_douyin_error(
            eff_code,
            status_msg=status_msg or (f"HTTP {http_status}" if isinstance(http_status, int) else ""),
            toast_text=toast_text,
            action=action_type,
        )
        pause = bool(
            post_captcha
            or post_login_expired
            or is_auth_err
            or is_captcha_err
            or translated.get("pause_for_human")
        )
        rate_limited = bool(
            is_rate_limit
            or translated.get("error_category") == "rate_limited"
        )
        if eff_code is not None and eff_code != 0:
            reason = f"{action_type}_rejected:code={eff_code}:{status_msg[:80]}"
        else:
            reason = f"{action_type}_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": translated.get("error_code"),
            "error_category": translated.get("error_category"),
            "human_message": translated.get("human_message", ""),
            "retryable": bool(translated.get("retryable", False)),
            "toast_text": translated.get("toast_text", toast_text or ""),
        }

    # 2. XHR confirmed (status_code == 0, valid receipt)
    if xhr_confirmed:
        # Refuse CONFIRMED if outgoing /comment/digg request params explicitly mismatched (e.g. unlike digg_type=2 or wrong cid)
        if (
            action_type == "comment_like"
            and isinstance(request_validation, dict)
            and request_validation.get("ok") is False
        ):
            return {
                "ok": False,
                "ledger_status": da.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False,
                "dom_flipped": dom_flipped,
                "dual_verified": False,
                "count_increased": count_increased,
                "rate_limited": False,
                "pause_for_human": False,
                "reason": str(request_validation.get("reason") or "comment_like_request_param_mismatch"),
                "error_code": None,
                "error_category": "request_param_mismatch",
                "human_message": "评论点赞请求参数校验异常（疑似取消赞或目标评论不匹配），拒绝记为成功",
                "retryable": False,
                "toast_text": toast_text or "",
            }
        pause = bool(post_captcha or post_login_expired)
        dual = bool(dom_flipped)
        reason = "dual_verified_xhr_and_dom" if dual else "xhr_confirmed_dom_unflipped"
        return {
            "ok": not pause,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "xhr_confirmed": True,
            "dom_flipped": dom_flipped,
            "dual_verified": dual,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("操作后触发安全验证，请人工处理" if post_captcha else "操作后登录态失效，请重新登录") if pause else "",
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 3. Post-click captcha / login expiry without XHR confirmation
    if post_captcha or post_login_expired:
        reason = "captcha_after_click" if post_captcha else "login_expired_after_click"
        ledger = da.STATUS_UNKNOWN_NEED_AUDIT if dom_flipped else da.STATUS_FAILED_DEFINITE
        cat = "captcha_required" if post_captcha else "auth_required"
        hmsg = "触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录"
        if toast_text:
            tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type)
            if tr.get("human_message"):
                hmsg = tr["human_message"]
        return {
            "ok": False,
            "ledger_status": ledger,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": reason,
            "error_code": None,
            "error_category": cat,
            "human_message": hmsg,
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 3B. Silent HTTP 200 empty body (anti-bot / second-verification drop): NEVER confirm optimistic DOM!
    is_empty_200 = bool(
        submit_res is not None
        and http_status == 200
        and not submit_res.get("parse_ok")
        and submit_res.get("raw_body_len") == 0
    )
    if is_empty_200:
        tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
        if not dom_flipped and state_after.get("state") == "inactive":
            pause = bool(tr and tr.get("pause_for_human"))
            action_label = get_action_spec(action_type)["label_zh"]
            default_msg = (
                "接口返回空响应（疑似触发风控或二次校验），点赞未落盘"
                if action_type in ("like", "comment_like")
                else f"接口返回空响应（疑似触发风控或二次校验），{action_label}未落盘"
            )
            return {
                "ok": False,
                "ledger_status": da.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False,
                "dom_flipped": False,
                "dual_verified": False,
                "count_increased": count_increased,
                "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
                "pause_for_human": pause,
                "reason": f"{action_type}_rejected_empty_body",
                "error_code": tr.get("error_code") if tr else None,
                "error_category": "risk_or_empty_response",
                "human_message": (
                    tr.get("human_message")
                    if (tr and tr.get("human_message"))
                    else default_msg
                ),
                "retryable": False,
                "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
            }
        return {
            "ok": False,
            "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
            "pause_for_human": False,
            "reason": "empty_200_submit_response_unverified",
            "error_code": tr.get("error_code") if tr else None,
            "error_category": "risk_or_empty_response",
            "human_message": (
                tr.get("human_message")
                if (tr and tr.get("human_message"))
                else "接口返回空响应（疑似触发风控或二次校验），页面状态尚未确认回滚，请先只读审计"
            ),
            "retryable": False,
            "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
        }

    # 4. DOM reliably flipped without XHR capture (ONLY if no HTTP error and no network failure!
    # NEVER confirm comment_like on optimistic DOM alone without an XHR receipt!)
    if dom_flipped and submit_res is None and not submit_failures and action_type != "comment_like":
        return {
            "ok": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "xhr_confirmed": False,
            "dom_flipped": True,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended",
            "reason": "dom_flipped_without_xhr",
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 5. Ambiguous outcome -> UNKNOWN_NEED_AUDIT (NEVER auto-retry!)
    parts: List[str] = []
    if post_drifted:
        parts.append("url_drifted")
    if submit_failures:
        parts.append("xhr_loading_failed")
    if submit_res is None:
        parts.append("no_submit_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    else:
        parts.append("unparseable_submit_response")
    if not dom_flipped:
        parts.append(f"dom_state_{state_after.get('state', 'unknown')}")

    tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False,
        "dom_flipped": dom_flipped,
        "dual_verified": False,
        "count_increased": count_increased,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
        "pause_for_human": False,
        "reason": "+".join(parts),
        "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (
            tr.get("human_message")
            if (tr and tr.get("human_message"))
            else "操作结果未知（未捕获明确回执且状态未确认翻转），请先只读审计"
        ),
        "retryable": False,
        "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
    }


# ---------------------------------------------------------------------------
# Passive XHR Capture (aweme/detail + digg/collect submit receipt)
# ---------------------------------------------------------------------------

class ReactNetworkCapture:
    def __init__(self, action_type: str) -> None:
        self.action_type = action_type
        self.spec = get_action_spec(action_type)
        self.submit_re = self.spec["submit_url_re"]
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.ignored_rids: set = set()
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []
        self.reply_lists: List[Dict[str, Any]] = []
        self.submit_requests: List[Dict[str, Any]] = []
        self.submit_responses: List[Dict[str, Any]] = []
        self.submit_failures: List[Dict[str, Any]] = []

    def reset_submit(self) -> None:
        self.submit_requests.clear()
        self.submit_responses.clear()
        self.submit_failures.clear()
        self.ignored_rids.clear()
        for rid in [k for k, v in self.pending.items() if v.get("kind") == "submit"]:
            self.pending.pop(rid, None)
            self.finished.discard(rid)
            self.fetched.discard(rid)

    def reset_for_reload(self) -> None:
        """Reset page/comment XHR caches before a persistence reload while preserving original submit diagnostics."""
        self.details.clear()
        self.comment_lists.clear()
        self.reply_lists.clear()
        self.pending.clear()
        self.finished.clear()
        self.fetched.clear()
        self.ignored_rids.clear()

    def pick_best_submit_response(self) -> Optional[Dict[str, Any]]:
        """
        Choose the most authoritative submit response: prefer the latest parsed JSON receipt
        (or explicit 4xx HTTP error) over an earlier empty-200/unparseable response.
        """
        if not self.submit_responses:
            return None
        for resp in reversed(self.submit_responses):
            http_st = resp.get("http_status")
            if resp.get("parse_ok") or (isinstance(http_st, int) and 400 <= http_st < 500):
                return resp
        return self.submit_responses[-1]

    def drain(self, cdp: dc.CDPClient) -> None:
        batch, cdp.events = cdp.events, []
        for ev in batch:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = req.get("url") or ""
                rid = params.get("requestId")
                method = str(req.get("method") or "").upper()
                req_type = str(params.get("type") or "")
                if rid and self.submit_re.search(url):
                    if method == "OPTIONS" or req_type.lower() == "preflight":
                        self.ignored_rids.add(rid)
                        continue
                    req_params = extract_submit_request_params(url, str(req.get("postData") or ""))
                    self.submit_requests.append({
                        "request_id": rid,
                        "method": method,
                        "url": url.split("?")[0],
                        "params": req_params,
                    })
                    self.pending[rid] = {"kind": "submit", "url": url, "status": 0, "method": method, "params": req_params}
            elif m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                req_type = str(params.get("type") or "")
                if not rid or rid in self.ignored_rids:
                    continue
                if self.submit_re.search(url):
                    if req_type.lower() == "preflight":
                        self.ignored_rids.add(rid)
                        continue
                    prev_method = str((self.pending.get(rid) or {}).get("method") or "")
                    self.pending[rid] = {"kind": "submit", "url": url, "status": status, "method": prev_method}
                elif status == 200 and AWEME_DETAIL_URL_RE.search(url):
                    self.pending[rid] = {"kind": "detail", "url": url, "status": status}
                elif status == 200 and COMMENT_REPLY_LIST_URL_RE.search(url):
                    self.pending[rid] = {"kind": "reply_list", "url": url, "status": status}
                elif status == 200 and COMMENT_LIST_URL_RE.search(url):
                    self.pending[rid] = {"kind": "comment_list", "url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid not in self.ignored_rids and rid in self.pending:
                    self.finished.add(rid)
            elif m == "Network.loadingFailed":
                rid = params.get("requestId")
                if rid and rid not in self.ignored_rids and rid in self.pending and self.pending[rid]["kind"] == "submit":
                    self.submit_failures.append({
                        "request_id": rid,
                        "error_text": params.get("errorText") or "",
                        "canceled": bool(params.get("canceled")),
                    })

    def collect(self, cdp: dc.CDPClient, include_unfinished_submit: bool = False) -> None:
        self.drain(cdp)
        rids = list(self.finished)
        if include_unfinished_submit:
            for rid, meta in self.pending.items():
                if meta.get("kind") == "submit" and meta.get("status", 0) > 0 and rid not in rids:
                    rids.append(rid)

        for rid in rids:
            if rid in self.fetched or rid in self.ignored_rids:
                continue
            meta = self.pending.get(rid)
            if not meta:
                continue
            kind = meta["kind"]
            http_status = int(meta.get("status") or 0)
            req_method = str(meta.get("method") or "")
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                self.fetched.add(rid)
                raw_len = len(raw)
                raw_preview = re.sub(r"\s+", " ", raw).strip()[:120]
                try:
                    payload = json.loads(raw) if raw else None
                except Exception:
                    payload = None
                if kind == "submit":
                    parsed = parse_submit_payload(
                        self.action_type,
                        payload,
                        http_status,
                        raw_body_len=raw_len,
                        raw_body_preview=raw_preview,
                        method=req_method,
                    )
                    parsed["url"] = meta["url"].split("?")[0]
                    self.submit_responses.append(parsed)
                elif kind == "detail" and isinstance(payload, dict):
                    self.details.append(payload)
                elif kind == "comment_list" and isinstance(payload, dict):
                    self.comment_lists.append(payload)
                elif kind == "reply_list" and isinstance(payload, dict):
                    self.reply_lists.append(payload)
            except Exception:
                if kind == "submit" and rid in self.finished:
                    self.fetched.add(rid)
                    parsed = parse_submit_payload(
                        self.action_type,
                        None,
                        http_status,
                        raw_body_len=0,
                        raw_body_preview="",
                        method=req_method,
                    )
                    parsed["url"] = meta["url"].split("?")[0]
                    self.submit_responses.append(parsed)

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            if d.get("status_code") != 0:
                continue
            ad = d.get("aweme_detail")
            if not isinstance(ad, dict):
                continue
            if aweme_id and str(ad.get("aweme_id") or "") != str(aweme_id):
                continue
            st = ad.get("statistics") or {}
            return {
                "aweme_id": str(ad.get("aweme_id") or ""),
                "aweme_type": ad.get("aweme_type"),
                "user_digged": ad.get("user_digged"),
                "collect_stat": ad.get("collect_stat"),
                "digg_count": st.get("digg_count"),
                "collect_count": st.get("collect_count"),
            }
        return None

    def get_comments_for_aweme(self, aweme_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for pl in self.comment_lists + self.reply_lists:
            if pl.get("status_code") != 0:
                continue
            for c in pl.get("comments") or []:
                if aweme_id and str(c.get("aweme_id") or "") not in ("", str(aweme_id)):
                    continue
                cid = str(c.get("cid") or "").strip()
                if cid and cid in seen:
                    continue
                if cid:
                    seen.add(cid)
                user = c.get("user") or {}
                out.append({
                    "cid": cid,
                    "author": (user.get("nickname") or "").strip(),
                    "text": (c.get("text") or "").strip()[:300],
                    "user_digged": c.get("user_digged"),
                    "digg_count": c.get("digg_count"),
                    "reply_id": str(c.get("reply_id") or "").strip(),
                    "source": "xhr",
                })
        return out

    def get_comment_by_cid(self, cid: str, aweme_id: str = "") -> Optional[Dict[str, Any]]:
        target = str(cid or "").strip()
        if not target:
            return None
        for c in reversed(self.get_comments_for_aweme(aweme_id)):
            if c.get("cid") == target:
                return c
        return None


# ---------------------------------------------------------------------------
# DOM Inspection & Interaction Helpers
# ---------------------------------------------------------------------------

def collect_react_dom_snapshot(cdp: dc.CDPClient, action_type: str) -> Dict[str, Any]:
    spec = get_action_spec(action_type)
    e2e_attr = spec["e2e_attr"]
    js = f"""(() => {{
        const rectObj = (el) => {{
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {{
                x: r.x, y: r.y, width: r.width, height: r.height,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
            }};
        }};
        const nodes = [...document.querySelectorAll('[data-e2e="{e2e_attr}"]')];
        const stateCandidates = nodes.map((el, idx) => {{
            const cs = getComputedStyle(el);
            const feedActive = el.closest('[data-e2e="feed-active-video"]');
            const noteDetail = el.closest('[data-e2e="note-detail"]');
            const svgs = [...el.querySelectorAll('svg')];
            const primarySvg = svgs[0] || null;
            const paths = primarySvg ? [...primarySvg.querySelectorAll('path')] : [];
            const fills = paths.slice(0, 6).map(p => getComputedStyle(p).fill);
            const vb = primarySvg ? (primarySvg.getAttribute('viewBox') || '') : '';
            const isLottie = paths.length > 2 || vb === '0 0 90 94' || vb === '0 0 100 100';
            return {{
                idx,
                e2e: el.getAttribute('data-e2e'),
                e2e_state: el.getAttribute('data-e2e-state'),
                text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
                in_feed_active: Boolean(feedActive),
                feed_active_vid: feedActive ? feedActive.getAttribute('data-e2e-vid') : null,
                in_note_detail: Boolean(noteDetail),
                display: cs.display,
                visibility: cs.visibility,
                opacity: cs.opacity,
                rect: rectObj(el),
                svg_rect: rectObj(primarySvg),
                svg_viewbox: vb,
                svg_path_count: paths.length,
                svg_fills: fills,
                is_lottie: isLottie,
            }};
        }});

        const detailInfo = document.querySelector('[data-e2e="detail-video-info"]');
        let detailBar = {{exists: false, aweme_id_attr: null, has_share_anchor: false, share_idx: null, items: []}};
        if (detailInfo) {{
            const shareEl = detailInfo.querySelector('[data-e2e="video-share-icon-container"]');
            const bar = shareEl ? shareEl.parentElement : null;
            let rawItems = [];
            let shareIdx = null;
            if (bar) {{
                const ch = [...bar.children];
                shareIdx = ch.indexOf(shareEl);
                rawItems = ch.map((el, idx) => {{
                    const cs = getComputedStyle(el);
                    const svg = el.querySelector('svg');
                    return {{
                        idx,
                        e2e: el.getAttribute('data-e2e'),
                        text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
                        display: cs.display,
                        visibility: cs.visibility,
                        opacity: cs.opacity,
                        rect: rectObj(el),
                        svg_rect: rectObj(svg),
                        svg_viewbox: svg ? (svg.getAttribute('viewBox') || '') : '',
                    }};
                }});
            }} else {{
                // Fallback scan of SVGs inside detail-video-info when share anchor is absent
                const svgs = [...detailInfo.querySelectorAll('svg')];
                rawItems = svgs.map((svg, idx) => {{
                    const item = svg.closest('div') ? (svg.closest('div').parentElement || svg.parentElement) : svg.parentElement;
                    const el = item || svg;
                    const cs = getComputedStyle(el);
                    return {{
                        idx,
                        e2e: el.getAttribute('data-e2e'),
                        text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
                        display: cs.display,
                        visibility: cs.visibility,
                        opacity: cs.opacity,
                        rect: rectObj(el),
                        svg_rect: rectObj(svg),
                        svg_viewbox: svg.getAttribute('viewBox') || '',
                    }};
                }});
            }}
            detailBar = {{
                exists: true,
                aweme_id_attr: detailInfo.getAttribute('data-e2e-aweme-id'),
                has_share_anchor: Boolean(shareEl),
                share_idx: shareIdx,
                items: rawItems,
            }};
        }}

        return {{
            viewport: {{width: window.innerWidth, height: window.innerHeight}},
            state_candidates: stateCandidates,
            detail_bar: detailBar,
        }};
    }})()"""
    return cdp.eval_js(js) or {
        "viewport": {"width": 1280.0, "height": 720.0},
        "state_candidates": [],
        "detail_bar": {"exists": False, "items": []},
    }


def read_react_state(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    action_type: str,
    aweme_id: str,
    check_xhr: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    def _read_once() -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
        net.collect(cdp)
        snap = collect_react_dom_snapshot(cdp, action_type)
        anc, anc_rej, anc_err = select_state_anchor(
            snap.get("state_candidates") or [], expected_aweme_id=aweme_id
        )
        dxhr = net.get_detail_for_aweme(aweme_id) if check_xhr else None
        ev = evaluate_action_state(
            action_type=action_type,
            anchor=anc,
            detail_xhr=dxhr,
            check_xhr=check_xhr,
            anchor_error=anc_err,
        )
        ev["anchor_tier"] = anc.get("tier_label") if anc else None
        ev["anchor_visible"] = bool(anc.get("visible")) if anc else False
        ev["anchor_rejected"] = anc_rej
        return ev, snap, anc

    state_eval, dom_snap, anchor = _read_once()
    # Single settle retry on initial read when state anchor hasn't finished hydrating yet (e.g. /article/ like)
    if check_xhr and state_eval.get("state") == "unclear" and anchor is None:
        try:
            cdp.pump_events(0.35)
        except Exception:
            pass
        time.sleep(0.15)
        state_eval, dom_snap, _ = _read_once()
    return state_eval, dom_snap


def locate_and_prepare_button(
    cdp: dc.CDPClient,
    action_type: str,
    aweme_id: str,
    dom_snap: Dict[str, Any],
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    spec = get_action_spec(action_type)
    e2e_attr = spec["e2e_attr"]
    vp = dom_snap.get("viewport") or {"width": 1280.0, "height": 720.0}
    loc = select_click_target(
        action_type=action_type,
        state_candidates=dom_snap.get("state_candidates") or [],
        detail_bar=dom_snap.get("detail_bar"),
        expected_aweme_id=aweme_id,
        viewport=vp,
    )
    if not loc.get("found"):
        return loc

    source = loc["source"]
    cand_idx = loc.get("candidate_idx")
    detail_idx = loc.get("detail_item_idx")
    rect_before = loc["rect"]
    scrolled = False

    def _resolve_js_element_expr() -> str:
        if source == "video-player-e2e":
            return f"""(() => {{
                const nodes = [...document.querySelectorAll('[data-e2e="{e2e_attr}"]')];
                return nodes[{int(cand_idx)}] || null;
            }})()"""
        if detail_idx is not None and (
            source == "detail-video-info-share-anchor"
            or bool((dom_snap.get("detail_bar") or {}).get("has_share_anchor"))
        ):
            return f"""(() => {{
                const di = document.querySelector('[data-e2e="detail-video-info"]');
                const sh = di ? di.querySelector('[data-e2e="video-share-icon-container"]') : null;
                const bar = sh ? sh.parentElement : null;
                return (bar && bar.children[{int(detail_idx)}]) || null;
            }})()"""
        return f"""(() => {{
            const di = document.querySelector('[data-e2e="detail-video-info"]');
            if (!di) return null;
            const svg = di.querySelector('svg[viewBox="{spec["detail_svg_viewbox"]}"]');
            if (!svg) return null;
            return svg.closest('div') || svg.parentElement || svg;
        }})()"""

    raw_el_expr = _resolve_js_element_expr()
    target_nonce = cdpmod.tag_element_by_js(cdp, raw_el_expr)
    el_expr = (
        f"(document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={target_nonce}]') || ({raw_el_expr}))"
        if target_nonce
        else raw_el_expr
    )

    if allow_scroll and loc.get("needs_scroll"):
        cdp.eval_js(f"""(() => {{
            const el = {el_expr};
            if (!el) return false;
            el.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occlusion() -> Dict[str, Any]:
        measured = cdp.eval_js(f"""(() => {{
            const el = {el_expr};
            if (!el) return null;
            const r = el.getBoundingClientRect();
            const svg = el.querySelector('svg');
            const sr = svg ? svg.getBoundingClientRect() : null;
            const useR = (sr && sr.width >= {BUTTON_MIN_SIZE} && sr.height >= {BUTTON_MIN_SIZE}) ? sr : r;
            const cx = +(useR.x + useR.width / 2).toFixed(1);
            const cy = +(useR.y + useR.height / 2).toFixed(1);
            const hit = document.elementFromPoint(cx, cy);
            if (!hit) {{
                return {{
                    rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right}},
                    click_point: {{x: cx, y: cy}},
                    occlusion: {{ok: false, reason: 'no_element_at_point'}},
                }};
            }}
            const inside = (hit === el) || el.contains(hit);
            const inHeader = Boolean(hit.closest('#douyin-header, header'));
            const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
            const hitText = Array.from(String((hit.innerText || '').trim())).slice(0, 80).join('');
            const ancText = modalAnc ? Array.from(String((modalAnc.innerText || '').trim())).slice(0, 120).join('') : '';
            const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
            return {{
                rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right}},
                svg_rect: sr ? {{x: sr.x, y: sr.y, width: sr.width, height: sr.height}} : null,
                click_point: {{x: cx, y: cy}},
                occlusion: {{
                    ok: inside && !inHeader && !hitIsLoginOrCaptcha,
                    inside,
                    in_header: inHeader,
                    hit_is_login_or_captcha: hitIsLoginOrCaptcha,
                    hit_tag: hit.tagName,
                    hit_id: hit.id || '',
                    hit_cls: (typeof hit.className === 'string' ? hit.className : '').slice(0, 80),
                    hit_text: hitText,
                }},
            }};
        }})()""")
        return measured or {"missing": True}

    m = _measure_and_occlusion()
    if m.get("missing"):
        cdpmod.clear_element_tag(cdp, target_nonce)
        return {"found": False, "reason": "button_disappeared_after_scroll", "source": source}

    if allow_scroll and not (m.get("occlusion") or {}).get("ok") and (m.get("occlusion") or {}).get("in_header"):
        comp = cdpmod.compensate_header_occlusion(cdp, nonce=target_nonce)
        if not comp.get("adjusted"):
            cdp.eval_js(f"""(() => {{
                const el = {el_expr};
                if (el) el.scrollIntoView({{block: 'end', inline: 'nearest'}});
                return Boolean(el);
            }})()""")
            time.sleep(0.30)
        scrolled = True
        m = _measure_and_occlusion()
    cdpmod.clear_element_tag(cdp, target_nonce)

    r_after = m["rect"]
    out = dict(loc)
    out.update({
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    })
    return out


# ---------------------------------------------------------------------------
# Comment-Like DOM Helpers (Live DOM Verified)
# ---------------------------------------------------------------------------

def tag_comment_like_button(cdp: dc.CDPClient, item_nonce: str) -> Optional[str]:
    """
    Find & tag the comment item's own like <p> (first <p> inside the tagged comment-item
    containing <svg viewBox="0 0 20 20">, preferring the heart path 'M7.646' so we NEVER
    target the sibling dislike/bury <p>).
    """
    find_js = f"""(() => {{
        const item = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
        if (!item) return null;
        const ps = [...item.querySelectorAll('p')].filter(p => {{
            if (p.closest('[data-e2e="comment-item"]') !== item) return false;
            if (p.closest('.comment-input-container, .comment-input-inner-container')) return false;
            const svg = p.querySelector('svg[viewBox="0 0 20 20"]');
            if (!svg) return false;
            const r = p.getBoundingClientRect();
            return r.width > 8 && r.height > 8;
        }});
        if (!ps.length) return null;
        // Prefer heart path starting with M7.646; fallback to first <p> (second sibling is bury/dislike)
        const heart = ps.find(p => {{
            const path = p.querySelector('svg[viewBox="0 0 20 20"] path');
            const d = path ? String(path.getAttribute('d') || '') : '';
            return d.startsWith('M7.646');
        }});
        return heart || ps[0];
    }})()"""
    return cdpmod.tag_element_by_js(cdp, find_js)


def inspect_tagged_comment_like_button(cdp: dc.CDPClient, btn_nonce: str) -> Optional[Dict[str, Any]]:
    """
    Read live DOM + React fiber (props.isDigged, props.otherDiggCount, props.commentInfo.cid)
    + SVG computed fill/stroke color from the tagged comment-like <p>.
    """
    raw = cdp.eval_js(f"""(() => {{
        const btn = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
        if (!btn) return null;
        const r = btn.getBoundingClientRect();
        const svg = btn.querySelector('svg[viewBox="0 0 20 20"]') || btn.querySelector('svg');
        const sr = svg ? svg.getBoundingClientRect() : null;
        const paths = svg ? [...svg.querySelectorAll('path')] : [];
        const fills = [];
        const strokes = [];
        for (const p of paths.slice(0, 6)) {{
            const cs = getComputedStyle(p);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
            if (cs.fill && cs.fill !== 'none') fills.push(cs.fill);
            if (cs.stroke && cs.stroke !== 'none') strokes.push(cs.stroke);
        }}
        let fiberIsDigged = null;
        let fiberDiggCount = null;
        let fiberCid = '';
        try {{
            const fk = Object.keys(btn).find(k => k.startsWith('__reactFiber'));
            let f = fk ? btn[fk] : null;
            for (let d = 0; d < 14 && f; d++, f = f.return) {{
                const pr = f.memoizedProps || {{}};
                if (typeof pr.isDigged === 'boolean') {{
                    fiberIsDigged = pr.isDigged;
                    if (typeof pr.otherDiggCount === 'number') fiberDiggCount = pr.otherDiggCount;
                    if (pr.commentInfo && pr.commentInfo.cid) fiberCid = String(pr.commentInfo.cid);
                    break;
                }}
                if (pr.commentInfo && typeof pr.commentInfo === 'object') {{
                    if (pr.commentInfo.cid && !fiberCid) fiberCid = String(pr.commentInfo.cid);
                    if (typeof pr.commentInfo.user_digged === 'number' && fiberIsDigged === null) {{
                        fiberIsDigged = (pr.commentInfo.user_digged === 1);
                    }}
                }}
            }}
        }} catch (_) {{}}
        const cls = String(btn.className || '');
        const ariaPressed = btn.getAttribute('aria-pressed');
        const e2eState = btn.getAttribute('data-e2e-state') || '';
        let activeSignal = null;
        let inactiveSignal = null;
        if (fiberIsDigged === true) activeSignal = true;
        else if (fiberIsDigged === false) inactiveSignal = true;
        else if (ariaPressed === 'true' || /is-digged|digged|liked|active/i.test(e2eState)) activeSignal = true;
        else if (ariaPressed === 'false' || /no-digged/i.test(e2eState)) inactiveSignal = true;
        return {{
            text: String(btn.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
            class_name: cls.slice(0, 80),
            e2e_state: e2eState || null,
            aria_pressed: ariaPressed,
            fiber_is_digged: fiberIsDigged,
            fiber_digg_count: fiberDiggCount,
            fiber_cid: fiberCid,
            active_signal: activeSignal,
            inactive_signal: inactiveSignal,
            svg_fills: fills,
            svg_strokes: strokes,
            svg_path_count: paths.length,
            is_lottie: paths.length > 3,
            rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right}},
            svg_rect: sr ? {{x: sr.x, y: sr.y, width: sr.width, height: sr.height, top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right}} : null,
            viewport: {{width: window.innerWidth || 1280, height: window.innerHeight || 720}},
        }};
    }})()""")
    return raw if isinstance(raw, dict) else None


def read_comment_like_state(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    btn_nonce: str,
    target_cid: str = "",
    aweme_id: str = "",
    check_xhr: bool = True,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    net.collect(cdp)
    dom_btn = inspect_tagged_comment_like_button(cdp, btn_nonce)
    cid = target_cid or ((dom_btn or {}).get("fiber_cid") or "")
    xhr_comment = net.get_comment_by_cid(cid, aweme_id=aweme_id) if (check_xhr and cid) else None
    state_eval = evaluate_comment_like_state(dom_btn, xhr_comment=xhr_comment, check_xhr=check_xhr)
    return state_eval, dom_btn


def prepare_comment_like_button(
    cdp: dc.CDPClient,
    btn_nonce: str,
    dom_btn: Optional[Dict[str, Any]] = None,
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    """Scroll tagged comment-like <p> into view if needed, run strict occlusion check + header compensation."""
    info = dom_btn or inspect_tagged_comment_like_button(cdp, btn_nonce)
    if not info or not info.get("rect"):
        return {"found": False, "reason": "comment_like_button_missing"}

    vp = info.get("viewport") or {"width": 1280.0, "height": 720.0}
    rect_before = info["rect"]
    scrolled = False
    if allow_scroll and dc.needs_scroll_into_view(rect_before, vp):
        cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
            if (!el) return false;
            el.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occ() -> Dict[str, Any]:
        cur = inspect_tagged_comment_like_button(cdp, btn_nonce)
        if not cur or not cur.get("rect"):
            return {"missing": True}
        sr = cur.get("svg_rect")
        use_r = sr if (sr and float(sr.get("width") or 0) >= 12.0 and float(sr.get("height") or 0) >= 12.0) else cur["rect"]
        pt = _rect_center(use_r)
        occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=btn_nonce)
        return {"rect": cur["rect"], "svg_rect": sr, "click_point": pt, "occlusion": occ}

    m = _measure_and_occ()
    if m.get("missing"):
        return {"found": False, "reason": "comment_like_button_disappeared_after_scroll"}

    occ_cur = m.get("occlusion") or {}
    if allow_scroll and not occ_cur.get("ok") and not occ_cur.get("hit_is_login_or_captcha"):
        if occ_cur.get("in_header"):
            comp = cdpmod.compensate_header_occlusion(cdp, nonce=btn_nonce)
            if not comp.get("adjusted"):
                cdp.eval_js(f"""(() => {{
                    const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
                    if (el) el.scrollIntoView({{block: 'end', inline: 'nearest'}});
                    return Boolean(el);
                }})()""")
                time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()
        elif not scrolled:
            # Target may sit inside a sub-viewport scrollable container (e.g. /note/ right-sidebar comment list)
            # clipped behind the bottom composer bar even though rect is inside the outer viewport.
            cdp.eval_js(f"""(() => {{
                const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
                if (el) el.scrollIntoView({{block: 'center', inline: 'nearest'}});
                return Boolean(el);
            }})()""")
            time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()

    if m.get("missing"):
        return {"found": False, "reason": "comment_like_button_disappeared_after_scroll"}

    r_after = m["rect"]
    return {
        "found": True,
        "source": "comment-item-like-p",
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    }


def verify_comment_like_persistence(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    aweme_id: str,
    target_cid: str,
    query: str,
    page_type: str = "video",
    budget: Optional[dc.ActionBudget] = None,
    settle_sec: float = 1.2,
) -> Dict[str, Any]:
    """
    Post-reload server persistence check for comment-like:
    Waits briefly, reloads the work page, re-opens comments, captures fresh /aweme/v1/web/comment/list/
    XHR and/or post-reload DOM state for target_cid, and classifies via classify_comment_like_persistence().
    """
    if budget is not None:
        budget.beat("comment_like_verify_persist", f"cid={target_cid or query}")
        if budget.expired():
            return classify_comment_like_persistence(None, None, found_comment=False, reload_error="budget_expired_before_persist_check")

    if settle_sec > 0:
        time.sleep(settle_sec)

    reload_item_nonce: Optional[str] = None
    reload_btn_nonce: Optional[str] = None
    try:
        net.reset_for_reload()
        cdp.events.clear()
        cdp.call("Page.reload", {"ignoreCache": True}, timeout=20.0)

        hydrate_wait = 12.0
        if budget is not None:
            rem = budget.remaining()
            hydrate_wait = min(hydrate_wait, max(1.0, rem - 1.0))
        hydrate_dl = time.time() + hydrate_wait
        while time.time() < hydrate_dl and (budget is None or not budget.expired()):
            if budget is not None:
                budget.beat("comment_like_verify_hydrate", f"aweme={aweme_id}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = cdp.eval_js("""(() => {
                    const p = location.pathname || '';
                    const isNotePath = p.startsWith('/note/') || p.startsWith('/slides/');
                    const noteDetail = document.querySelector('[data-e2e="note-detail"]');
                    if (isNotePath || noteDetail) {
                        if (!noteDetail) return false;
                        const pc = document.querySelector('[data-e2e="player-container"]');
                        const hasCtrl = Boolean(pc && (pc.querySelector('xg-icon.xgplayer-play') || [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100)));
                        const hasVisList = [...document.querySelectorAll('[data-e2e="comment-list"]')].some(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 50 && r.height > 30;
                        });
                        return hasCtrl || hasVisList;
                    }
                    const vi = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
                    return Boolean((vi && vi.getBoundingClientRect().height > 0) || hasList);
                })()""")
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break

        time.sleep(0.4)
        net.collect(cdp)

        reload_safety: Dict[str, Any] = {}
        for _att in range(3):
            try:
                reload_safety = dc.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _att < 2:
                    time.sleep(0.4)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise
        if reload_safety.get("captcha_detected") or reload_safety.get("login_expired") or reload_safety.get("unavailable"):
            err_tag = (
                "reload_captcha" if reload_safety.get("captcha_detected")
                else ("reload_login_expired" if reload_safety.get("login_expired") else "reload_unavailable")
            )
            return classify_comment_like_persistence(None, None, found_comment=False, reload_error=err_tag)

        dc.read_and_stop_playback(cdp)
        reload_page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id)) or page_type
        dc.expand_comment_section(cdp, net, reload_page_type, budget=budget)
        net.collect(cdp)

        xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id) if target_cid else None
        if isinstance(xhr_comment, dict) and xhr_comment.get("user_digged") in (0, 1, True, False, "0", "1"):
            return classify_comment_like_persistence(xhr_comment, None, found_comment=True)

        find_res = dc.scroll_and_find_comment_item(
            cdp,
            net,
            aweme_id=aweme_id,
            query=target_cid or query,
            budget=budget,
            page_type=reload_page_type,
        )
        if not find_res.get("found") and not find_res.get("timed_out") and target_cid and not budget.expired():
            try:
                import douyin_browse as _dbrowse
                jres = _dbrowse.jump_to_comment_via_notification(
                    cdp, net, aweme_id=aweme_id, target_cid=target_cid, budget=budget
                )
            except Exception:
                jres = {"jumped": False}
            if jres.get("jumped"):
                reload_page_type = dc.detect_page_type(cdp) or "modal"
                find_res = dc.scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=target_cid, budget=budget, page_type=reload_page_type
                )
        net.collect(cdp)
        if not target_cid and isinstance(find_res.get("target_comment"), dict):
            target_cid = str(find_res["target_comment"].get("cid") or "").strip()
        xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id) if target_cid else None
        if not find_res.get("found"):
            return classify_comment_like_persistence(
                xhr_comment,
                None,
                found_comment=bool(xhr_comment),
                reload_error=str(find_res.get("reason") or "comment_not_found_after_reload"),
            )

        reload_item_nonce = find_res.get("item_nonce")
        reload_btn_nonce = tag_comment_like_button(cdp, reload_item_nonce or "")
        dom_state: Optional[Dict[str, Any]] = None
        if reload_btn_nonce:
            dom_state, _ = read_comment_like_state(
                cdp, net, reload_btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
            )
            if xhr_comment is None and target_cid:
                xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id)
        return classify_comment_like_persistence(xhr_comment, dom_state, found_comment=True)
    except Exception as exc:
        return classify_comment_like_persistence(
            None,
            None,
            found_comment=False,
            reload_error=f"persist_reload_exception:{repr(exc)[:140]}",
        )
    finally:
        for _n in (reload_btn_nonce, reload_item_nonce):
            if _n:
                cdpmod.clear_element_tag(cdp, _n)


def run_comment_like(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    action_type = "comment_like"
    spec = get_action_spec(action_type)

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

    cid_opt = (getattr(args, "cid", None) or "").strip()
    match_opt = (getattr(args, "match", None) or "").strip()
    if not cid_opt and not match_opt:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--cid_or_--match",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG
    if cid_opt and not re.fullmatch(r"\d{10,25}", cid_opt):
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_cid:{cid_opt}",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_max_attempts:{args.max_attempts}",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--task-id_required_for_--send",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = dc.load_send_env(send_env_file)
    allow_send_env = env.get("SEESTARS_ALLOW_SEND", "0") == "1"
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "action": action_type,
            "dry_run": True,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "cid": cid_opt or None,
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)
    fsm_state = dc.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": action_type,
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "cid": cid_opt or None,
            "task_id": task_id,
        }, EXIT_CAPTCHA_OR_AUTH

    if real_send:
        early_guard = cdpmod.evaluate_write_safety_guards(
            action_type,
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "action": action_type,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "aweme_id": expected_id,
                "cid": cid_opt or None,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 2. Early ledger pre-check when task_id, expected_id & --cid are already known
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target = ""
    if task_id and expected_id and cid_opt:
        ledger_target = resolve_react_ledger_key(action_type, expected_id, cid=cid_opt)
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, ledger_target, action_type, db_path=db_path) if db_path.exists() else None
        ledger_precheck = dc.evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "action": action_type,
                    "dry_run": False,
                    "status": "already",
                    "already": True,
                    "already_confirmed": True,
                    "clicked": False,
                    "sent": False,
                    "aweme_id": expected_id,
                    "cid": cid_opt,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "ledger_status": da.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": action_type,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "cid": cid_opt,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Connect to work Tab and execute browser workflow
    work_tab = dc.get_work_tab()
    if dc.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    click_dispatched = False
    aweme_id = expected_id or ""
    target_cid = cid_opt
    item_nonce: Optional[str] = None
    btn_nonce: Optional[str] = None
    result_payload: Dict[str, Any] = {"ok": False, "action": action_type, "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = action_type
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        try:
            cdp.eval_js(
                "document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;",
                timeout=4.0,
            )
        except Exception:
            pass
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
                if dc.extract_aweme_id(cur_tab_url) == expected_id:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False
        cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for page hydration
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("comment_like_hydrate", f"target={aweme_id or raw_target}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = cdp.eval_js("""(() => {
                    const p = location.pathname || '';
                    const isNotePath = p.startsWith('/note/') || p.startsWith('/slides/');
                    const noteDetail = document.querySelector('[data-e2e="note-detail"]');
                    if (isNotePath || noteDetail) {
                        if (!noteDetail) return false;
                        const pc = document.querySelector('[data-e2e="player-container"]');
                        const hasCtrl = Boolean(pc && (pc.querySelector('xg-icon.xgplayer-play') || [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100)));
                        const hasVisList = [...document.querySelectorAll('[data-e2e="comment-list"]')].some(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 50 && r.height > 30;
                        });
                        return hasCtrl || hasVisList;
                    }
                    const vi = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
                    return Boolean((vi && vi.getBoundingClientRect().height > 0) || hasList);
                })()""")
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = dc.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.5)
        net.collect(cdp)

        # 4. Safety check
        safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                safety = dc.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.5)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise

        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={raw_target} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "task_id": task_id,
                "safety": safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if safety["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL drift check
        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_id = dc.extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "url_aweme_id_drifted",
                    "drifted": True,
                    "expected_aweme_id": expected_id,
                    "actual_aweme_id": actual_id,
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = expected_id
        else:
            if not actual_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "cannot_resolve_aweme_id_from_redirect",
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = actual_id

        # Phase 2 write safety guards BEFORE any DOM clicks (account lock + cooldown + emergency fuse)
        if real_send:
            write_guard = cdpmod.evaluate_write_safety_guards(
                action_type,
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not write_guard["ok"]:
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": write_guard["error"],
                    "blocked_by": write_guard["blocked_by"],
                    "safety_guards": write_guard,
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "task_id": task_id,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 6. Stop playback & expand comment section
        playback = dc.read_and_stop_playback(cdp)
        budget.beat("comment_like_panel", f"aweme={aweme_id}")
        page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
        panel_info = dc.expand_comment_section(cdp, net, page_type, budget=budget)

        # 7. Find & tag target comment item (scrolling comment list, then notification jump fallback for buried cids)
        query = cid_opt or match_opt
        est_total = max(
            (int(p.get("total") or 0) for p in (getattr(net, "comment_lists", None) or []) if isinstance(p, dict)),
            default=0,
        )
        if cid_opt and est_total > 60:
            find_res = dc.scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=query, max_scrolls=0, budget=budget, page_type=page_type
            )
        else:
            find_res = dc.scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=query, budget=budget, page_type=page_type
            )
        if not find_res.get("found") and not find_res.get("timed_out") and not budget.expired():
            try:
                import douyin_browse as _dbrowse
                jump_res = _dbrowse.jump_to_comment_via_notification(
                    cdp,
                    net,
                    aweme_id=aweme_id,
                    target_cid=cid_opt or "",
                    author_hint="" if cid_opt else match_opt,
                    budget=budget,
                )
            except Exception as _jexc:
                jump_res = {"jumped": False, "reason": f"jump_exception:{repr(_jexc)[:100]}"}
            if jump_res.get("jumped"):
                cur_url = str(jump_res.get("url") or cur_url)
                page_type = dc.detect_page_type(cdp) or str(jump_res.get("page_type") or "modal")
                playback = dc.read_and_stop_playback(cdp)
                find_res = dc.scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=query, max_scrolls=3, budget=budget, page_type=page_type
                )
            find_res["notification_jump"] = jump_res
        if not find_res.get("found"):
            is_to = bool(find_res.get("timed_out"))
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_comment_not_found",
                hint={"aweme_id": aweme_id, "page_type": page_type, "timed_out": is_to},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "timed_out": is_to,
                "error": "timeout_exceeded" if is_to else "comment_not_found",
                "reason": find_res.get("reason", "comment_item_not_found"),
                "error_code": None,
                "error_category": "timeout" if is_to else "target_missing",
                "human_message": (
                    f"在超时预算内未找到目标评论（{query}）"
                    if is_to
                    else f"未在评论区找到目标评论（{query}）"
                ),
                "retryable": is_to,
                "toast_text": "",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "match": match_opt or None,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
                "comment_panel": panel_info,
                "comment_search": find_res,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        item_nonce = find_res.get("item_nonce")
        target_comment = find_res.get("target_comment") or {}
        if not target_cid and target_comment.get("cid"):
            target_cid = str(target_comment["cid"]).strip()
        ledger_target = resolve_react_ledger_key(action_type, aweme_id, cid=target_cid, match_query=match_opt)

        # Deferred ledger pre-check when --match or short URL was used
        if task_id and ledger_precheck is None:
            if real_send:
                da.init_schema(db_path)
            existing_row = da.get_action(task_id, ledger_target, action_type, db_path=db_path) if db_path.exists() else None
            ledger_precheck = dc.evaluate_ledger_precheck(
                existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
            )
            if real_send:
                if ledger_precheck["action"] == "skip_confirmed":
                    _set_result({
                        "ok": True,
                        "dry_run": False,
                        "status": "already",
                        "already": True,
                        "already_confirmed": True,
                        "clicked": False,
                        "sent": False,
                        "aweme_id": aweme_id,
                        "cid": target_cid or None,
                        "ledger_target": ledger_target,
                        "task_id": task_id,
                        "ledger_status": da.STATUS_CONFIRMED,
                        "ledger_precheck": ledger_precheck,
                    }, EXIT_OK)
                    return result_payload, result_code
                if ledger_precheck["action"] == "block":
                    _set_result({
                        "ok": False,
                        "dry_run": False,
                        "clicked": False,
                        "sent": False,
                        "error": "blocked_by_ledger_state",
                        "aweme_id": aweme_id,
                        "cid": target_cid or None,
                        "ledger_target": ledger_target,
                        "task_id": task_id,
                        "ledger_precheck": ledger_precheck,
                    }, EXIT_BLOCKED_GATE)
                    return result_payload, result_code

        # 8. Tag like button & read current remote state (fiber + SVG color + XHR user_digged)
        btn_nonce = tag_comment_like_button(cdp, item_nonce or "")
        if not btn_nonce:
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_not_found",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_not_found",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        state_before, dom_btn_before = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
        )
        if not target_cid and (dom_btn_before or {}).get("fiber_cid"):
            target_cid = str(dom_btn_before["fiber_cid"]).strip()
            ledger_target = resolve_react_ledger_key(action_type, aweme_id, cid=target_cid, match_query=match_opt)

        # 8A. State UNCLEAR -> ABORT, ZERO CLICKS!
        if state_before["state"] not in ("active", "inactive"):
            if real_send and ledger_precheck and ledger_precheck["action"] == "audit_then_release":
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "status": "unclear",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "ledger_target": ledger_target,
                    "target_comment": target_comment,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "state_before": state_before,
                    "ledger_precheck": ledger_precheck,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_state_unclear",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "unclear",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "state_unclear_refuse_click",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 8B. State ALREADY ACTIVE -> ZERO CLICKS, return "already"!
        if state_before["state"] == "active":
            loc_ro = prepare_comment_like_button(cdp, btn_nonce, dom_btn=dom_btn_before, allow_scroll=False)
            ledger_row = None
            if real_send and task_id:
                detail_msg = (
                    "audit_confirmed_active_remote"
                    if (ledger_precheck and ledger_precheck["action"] == "audit_then_release")
                    else "already_active_remote"
                )
                ledger_row = da.mark(
                    task_id,
                    ledger_target,
                    action_type,
                    da.STATUS_CONFIRMED,
                    cid=target_cid or None,
                    detail=detail_msg,
                    upsert=True,
                    db_path=db_path,
                )
                dc.log_info_event(
                    f"{action_type}_already_confirmed",
                    f"task={task_id} target={ledger_target} detail={detail_msg}",
                    db_path=db_path,
                )
            shot_info = None
            if not real_send:
                shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
                if shot_arg and str(shot_arg).lower() != "none":
                    cdp.bring_to_front()
                    time.sleep(0.08)
                    shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "status": "already",
                "already": True,
                "would_click": False,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by if not real_send else [],
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "drifted": False,
                "playback": playback,
                "state_before": state_before,
                "button_locate": loc_ro,
                "ledger_precheck": ledger_precheck,
                "ledger_status": da.STATUS_CONFIRMED if ledger_row else None,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 9. State INACTIVE -> Scroll into view & strict occlusion check
        loc = prepare_comment_like_button(cdp, btn_nonce, dom_btn=dom_btn_before, allow_scroll=True)
        if not loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_not_found",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "inactive",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_not_found",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_safety = dc.check_safety(cdp)
            if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                dc.log_safety_pause(f"{action_type}_{reason}", f"target={ledger_target}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "button_locate": loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_occluded",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "hit_tag": occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_occluded",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "page_type": page_type,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 10. DRY-RUN EXIT BOUNDARY (ZERO clicks, ZERO submit XHR, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            state_after_dry, _ = read_comment_like_state(
                cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
            )
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "status": "would_click",
                "already": False,
                "would_click": True,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": dc.extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "state_before": state_before,
                "state_after": state_after_dry,
                "state_unchanged": (state_after_dry["state"] == state_before["state"]),
                "button_locate": loc,
                "ledger_precheck": ledger_precheck,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 11. REAL SEND PATH: audit-retry release -> claim() -> pre-click guard -> single click -> dual verify
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                ledger_target,
                action_type,
                audit_detail="audit_confirmed_inactive_remote",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            ledger_target,
            action_type,
            detail=f"clicking:{loc['source']}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        time.sleep(random.uniform(0.3, 0.7))

        pre_safety = dc.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={ledger_target}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_url_pre) != aweme_id:
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": dc.extract_aweme_id(cur_url_pre),
                "url": cur_url_pre,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        recheck_state, _ = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
        )
        if recheck_state["state"] == "active":
            da.mark(task_id, ledger_target, action_type, da.STATUS_CONFIRMED, cid=target_cid or None, detail="already_active_before_click", db_path=db_path)
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "ledger_status": da.STATUS_CONFIRMED,
                "state_before": recheck_state,
                "claim": claim_res,
            }, EXIT_OK)
            return result_payload, result_code
        if recheck_state["state"] != "inactive":
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_state_unclear_before_click",
                hint={"aweme_id": aweme_id, "cid": target_cid or ""},
            )
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail="state_became_unclear_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "status": "unclear",
                "clicked": False,
                "sent": False,
                "error": "state_unclear_before_click",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "state_before": recheck_state,
                "claim": claim_res,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Arm network listener & perform SINGLE click (NEVER double-click!)
        cdp.events.clear()
        net.reset_submit()
        cdp.bring_to_front()
        time.sleep(0.06)
        click_dispatched = True
        pt = loc["click_point"]
        cdp.human_click(pt["x"], pt["y"])

        # Poll for /aweme/v1/web/comment/digg/ XHR receipt + DOM state flip
        submit_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        state_after: Dict[str, Any] = state_before
        wait_dl = time.time() + 5.0
        got_confirmed_ts: Optional[float] = None
        got_empty_200_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.25)
            net.collect(cdp, include_unfinished_submit=(time.time() > wait_dl - 1.0))
            latest = net.pick_best_submit_response()
            if latest is not None:
                submit_res = latest
                eff_code = submit_res.get("effective_status_code")
                http_st = submit_res.get("http_status")
                is_explicit_reject = (
                    (eff_code is not None and eff_code != 0)
                    or (isinstance(http_st, int) and 400 <= http_st < 500)
                )
                if is_explicit_reject:
                    time.sleep(0.45)
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if http_st == 200 and eff_code == 0:
                    if got_confirmed_ts is None:
                        got_confirmed_ts = time.time()
                elif http_st == 200 and not submit_res.get("parse_ok") and submit_res.get("raw_body_len") == 0:
                    if got_empty_200_ts is None:
                        got_empty_200_ts = time.time()

            state_after, _ = read_comment_like_state(
                cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
            )
            # NEVER early-break on optimistic active DOM unless XHR is genuinely confirmed (HTTP 200 + code 0)!
            if (
                submit_res
                and submit_res.get("http_status") == 200
                and submit_res.get("effective_status_code") == 0
                and state_after.get("state") == "active"
            ):
                break
            if got_confirmed_ts is not None and (time.time() - got_confirmed_ts >= 1.5):
                break
            # Empty HTTP 200 (suspected risk/preflight drop): wait ~1.8s for a real POST OR optimistic DOM revert + toast
            if got_empty_200_ts is not None:
                if state_after.get("state") == "inactive" and (time.time() - got_empty_200_ts >= 0.6):
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if time.time() - got_empty_200_ts >= 1.8:
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break

        net.collect(cdp, include_unfinished_submit=True)
        best_final = net.pick_best_submit_response()
        if best_final is not None:
            submit_res = best_final
        if not toast_text and (not submit_res or submit_res.get("effective_status_code") != 0):
            toast_text = cdpmod.capture_visible_toast(cdp)
        state_after, _ = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
        )
        count_cmp = compare_counts(state_before.get("count"), state_after.get("count"))

        post_safety = dc.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (dc.extract_aweme_id(post_url) != aweme_id)

        req_validation = validate_comment_like_submit_request(
            net.submit_requests,
            target_cid=target_cid,
            aweme_id=aweme_id,
        )
        outcome = classify_react_outcome(
            action_type=action_type,
            submit_res=submit_res,
            submit_failures=net.submit_failures,
            state_after=state_after,
            count_cmp=count_cmp,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
            request_validation=req_validation,
        )

        # Post-reload persistence verification (default ON for real --send comment-like)
        verify_persist_enabled = bool(getattr(args, "verify_persist", True))
        persistence_check: Optional[Dict[str, Any]] = None
        persistence_verified: Optional[bool] = None
        if outcome["ok"] and outcome["ledger_status"] == da.STATUS_CONFIRMED:
            if verify_persist_enabled:
                # Clear pre-reload element tags cleanly before page reload
                for _nonce in (btn_nonce, item_nonce):
                    if _nonce:
                        cdpmod.clear_element_tag(cdp, _nonce)
                btn_nonce = None
                item_nonce = None
                persistence_check = verify_comment_like_persistence(
                    cdp,
                    net,
                    aweme_id=aweme_id,
                    target_cid=target_cid,
                    query=query,
                    page_type=page_type,
                    budget=budget,
                )
                persistence_verified = persistence_check.get("persistence_verified")
                if persistence_verified is True:
                    outcome["reason"] = f"{outcome['reason']}+{persistence_check['reason']}"
                else:
                    outcome = {
                        **outcome,
                        "ok": False,
                        "ledger_status": persistence_check["ledger_status"],
                        "exit_code": persistence_check["exit_code"],
                        "dual_verified": False,
                        "reason": persistence_check["reason"],
                        "error_category": persistence_check.get("error_category"),
                        "human_message": persistence_check.get("human_message", ""),
                        "retryable": bool(persistence_check.get("retryable", False)),
                    }
            else:
                persistence_check = {"skipped": True, "reason": "disabled_by_--no-verify-persist"}

        da.mark(
            task_id,
            ledger_target,
            action_type,
            outcome["ledger_status"],
            cid=target_cid or None,
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            cdpmod.record_write_fuse_event(action_type, target_key=ledger_target, db_path=db_path)
        except Exception:
            pass
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = cdpmod.record_rate_limit_cooldown(
                    f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        elif outcome.get("ok") and outcome.get("ledger_status") == da.STATUS_CONFIRMED:
            cdpmod.reset_cooldown_streak_on_success(db_path=db_path)
        if outcome["pause_for_human"]:
            dc.log_safety_pause(
                f"{action_type}_submit_{outcome['reason']}",
                f"target={ledger_target} task={task_id}",
                db_path=db_path,
            )
        else:
            dc.log_info_event(
                f"{action_type}_{outcome['ledger_status'].lower()}",
                f"task={task_id} target={ledger_target} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != spec["default_dryrun_shot"] and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "already": False,
            "clicked": True,
            "sent": True,
            "aweme_id": aweme_id,
            "cid": target_cid or None,
            "ledger_target": ledger_target,
            "target_comment": target_comment,
            "task_id": task_id,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "dual_verified": outcome["dual_verified"],
            "persistence_verified": persistence_verified,
            "persistence_check": persistence_check,
            "request_validation": req_validation,
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "count_change": count_cmp,
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "claim": claim_res,
            "submit_xhr": submit_res,
            "submit_requests": net.submit_requests,
            "submit_failures": net.submit_failures,
            "button_locate": loc,
            "state_before": state_before,
            "state_after": state_after,
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and ledger_target:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    ledger_target,
                    action_type,
                    fallback_status,
                    cid=target_cid or None,
                    detail=f"exception:{repr(e)[:200]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        _set_result({
            "ok": False,
            "dry_run": not real_send,
            "clicked": click_dispatched,
            "sent": click_dispatched,
            "error": repr(e)[:300],
            "aweme_id": aweme_id,
            "cid": target_cid or None,
            "ledger_target": ledger_target or None,
            "task_id": task_id,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        for _nonce in (btn_nonce, item_nonce):
            if _nonce:
                cdpmod.clear_element_tag(cdp, _nonce)
        if not getattr(args, "no_park", False):
            try:
                park_info = dc.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


# ---------------------------------------------------------------------------
# Main React Workflow (like / favorite / comment_like)
# ---------------------------------------------------------------------------

def _resolve_target_arg(args: argparse.Namespace) -> str:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    target = opt_target if opt_target is not None else (pos_target or "")
    if not target:
        raise ValueError("missing_target")
    return target


def run_react(
    action_type: str,
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    if action_type == "comment_like":
        return run_comment_like(args, db_path=db_path, send_env_file=send_env_file)
    t0 = time.time()
    spec = get_action_spec(action_type)

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_max_attempts:{args.max_attempts}",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()

    if want_send and not task_id:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--task-id_required_for_--send",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = dc.load_send_env(send_env_file)
    allow_send_env = env.get("SEESTARS_ALLOW_SEND", "0") == "1"
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "action": action_type,
            "dry_run": True,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)

    # Check FSM state before real send
    fsm_state = dc.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": action_type,
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_CAPTCHA_OR_AUTH

    if real_send:
        early_guard = cdpmod.evaluate_write_safety_guards(
            action_type,
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "action": action_type,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "aweme_id": expected_id,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 2. Early ledger pre-check when both task_id & expected_id are known
    ledger_precheck: Optional[Dict[str, Any]] = None
    if task_id and expected_id:
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, expected_id, action_type, db_path=db_path) if db_path.exists() else None
        ledger_precheck = dc.evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "action": action_type,
                    "dry_run": False,
                    "status": "already",
                    "already": True,
                    "already_confirmed": True,
                    "clicked": False,
                    "sent": False,
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "ledger_status": da.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": action_type,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Connect to work Tab and execute browser workflow
    work_tab = dc.get_work_tab()
    if dc.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    click_dispatched = False
    aweme_id = expected_id or ""
    result_payload: Dict[str, Any] = {"ok": False, "action": action_type, "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = action_type
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        try:
            cdp.eval_js(
                "document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;",
                timeout=4.0,
            )
        except Exception:
            pass
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
                if dc.extract_aweme_id(cur_tab_url) == expected_id:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False
        cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for hydration: require target state anchor with data-e2e-state AND visible click surface.
        # On /article/, ONLY favorite lacks a visible collect button (and may lack state anchor), so gate
        # the detail-video-info early-exit strictly to action_type == "favorite" (like MUST wait for video-player-digg!).
        e2e_attr = spec["e2e_attr"]
        allow_article_early_js = "true" if action_type == "favorite" else "false"
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("react_hydrate", f"action={action_type} target={aweme_id or raw_target}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = cdp.eval_js(f"""(() => {{
                    const p = location.pathname || '';
                    const di = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasDetailBar = Boolean(di && di.getBoundingClientRect().height > 0 && di.querySelector('svg'));
                    if ({allow_article_early_js} && p.startsWith('/article/') && hasDetailBar) return true;
                    const anchors = [...document.querySelectorAll('[data-e2e="{e2e_attr}"]')];
                    const hasState = anchors.some(el => Boolean(el.getAttribute('data-e2e-state')));
                    if (!hasState) return false;
                    const anyVisAnchor = anchors.some(el => {{
                        const r = el.getBoundingClientRect();
                        return r.width >= {BUTTON_MIN_SIZE} && r.height >= {BUTTON_MIN_SIZE};
                    }});
                    if (anyVisAnchor) return true;
                    return hasDetailBar;
                }})()""")
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = dc.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.5)
        net.collect(cdp)

        # 4. Safety check (captcha / login expired / unavailable) — NEVER click login modal!
        safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                safety = dc.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.5)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise

        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={raw_target} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "safety": safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if safety["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL aweme_id drift check & short URL resolution
        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_id = dc.extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "url_aweme_id_drifted",
                    "drifted": True,
                    "expected_aweme_id": expected_id,
                    "actual_aweme_id": actual_id,
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = expected_id
        else:
            if not actual_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "cannot_resolve_aweme_id_from_redirect",
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = actual_id
            if task_id:
                if real_send:
                    da.init_schema(db_path)
                existing_row = da.get_action(task_id, aweme_id, action_type, db_path=db_path) if db_path.exists() else None
                ledger_precheck = dc.evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "status": "already",
                            "already": True,
                            "already_confirmed": True,
                            "clicked": False,
                            "sent": False,
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "ledger_status": da.STATUS_CONFIRMED,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_OK)
                        return result_payload, result_code
                    if ledger_precheck["action"] == "block":
                        _set_result({
                            "ok": False,
                            "dry_run": False,
                            "clicked": False,
                            "sent": False,
                            "error": "blocked_by_ledger_state",
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        # Phase 2 write safety guards BEFORE any DOM clicks (account lock + cooldown + emergency fuse)
        if real_send:
            write_guard = cdpmod.evaluate_write_safety_guards(
                action_type,
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not write_guard["ok"]:
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": write_guard["error"],
                    "blocked_by": write_guard["blocked_by"],
                    "safety_guards": write_guard,
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 6. Read-first playback stop & disable autoplay
        playback = dc.read_and_stop_playback(cdp)
        page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))

        # 7. Read current remote state (3-signal cross-check)
        state_before, dom_snap = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=True)

        # 7-ARTICLE: Douyin Web /article/ pages render a 3-item action bar (like/comment/share) with NO visible
        # favorite/collect button; abort cleanly before state_unclear or click rather than mis-clicking comment/share.
        if action_type == "favorite" and page_type == "article" and state_before["state"] != "active":
            probe_loc = select_click_target(
                action_type=action_type,
                state_candidates=dom_snap.get("state_candidates") or [],
                detail_bar=dom_snap.get("detail_bar"),
                expected_aweme_id=aweme_id,
                viewport=dom_snap.get("viewport"),
            )
            if not probe_loc.get("found"):
                if real_send and task_id:
                    da.init_schema(db_path)
                    da.mark(
                        task_id,
                        aweme_id,
                        action_type,
                        da.STATUS_FAILED_DEFINITE,
                        detail="favorite_unsupported_on_article",
                        upsert=True,
                        db_path=db_path,
                    )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "status": "unsupported",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "favorite_unsupported_on_article",
                    "reason": probe_loc.get("reason", "favorite_button_not_rendered_on_article"),
                    "error_code": None,
                    "error_category": "unsupported_on_article",
                    "human_message": "抖音网页版长文(/article/)页面暂未提供可见收藏按钮",
                    "retryable": False,
                    "toast_text": "",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "playback": playback,
                    "state_before": state_before,
                    "button_locate": probe_loc,
                    "ledger_precheck": ledger_precheck,
                    "ledger_status": da.STATUS_FAILED_DEFINITE if (real_send and task_id) else None,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        # 7A. State UNCLEAR -> ABORT, ZERO CLICKS!
        if state_before["state"] != "active" and state_before["state"] != "inactive":
            if real_send and ledger_precheck and ledger_precheck["action"] == "audit_then_release":
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "status": "unclear",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "playback": playback,
                    "state_before": state_before,
                    "ledger_precheck": ledger_precheck,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear",
                hint={"aweme_id": aweme_id, "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "unclear",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "state_unclear_refuse_click",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 7B. State ALREADY ACTIVE -> ZERO CLICKS, return "already" (never toggle-cancel!)
        if state_before["state"] == "active":
            # Read-only button locate (no scroll, no click) for dry-run / diagnostic verification
            loc_ro = locate_and_prepare_button(cdp, action_type, aweme_id, dom_snap, allow_scroll=False)
            ledger_row = None
            if real_send and task_id:
                detail_msg = (
                    "audit_confirmed_active_remote"
                    if (ledger_precheck and ledger_precheck["action"] == "audit_then_release")
                    else "already_active_remote"
                )
                ledger_row = da.mark(
                    task_id,
                    aweme_id,
                    action_type,
                    da.STATUS_CONFIRMED,
                    detail=detail_msg,
                    upsert=True,
                    db_path=db_path,
                )
                dc.log_info_event(
                    f"{action_type}_already_confirmed",
                    f"task={task_id} aweme={aweme_id} detail={detail_msg}",
                    db_path=db_path,
                )

            shot_info = None
            if not real_send:
                shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
                if shot_arg and str(shot_arg).lower() != "none":
                    cdp.bring_to_front()
                    time.sleep(0.08)
                    shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "status": "already",
                "already": True,
                "would_click": False,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by if not real_send else [],
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "drifted": False,
                "playback": playback,
                "state_before": state_before,
                "button_locate": loc_ro,
                "ledger_precheck": ledger_precheck,
                "ledger_status": da.STATUS_CONFIRMED if ledger_row else None,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 8. State is INACTIVE -> Locate clickable button & check occlusion
        loc = locate_and_prepare_button(cdp, action_type, aweme_id, dom_snap, allow_scroll=True)
        if not loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_not_found",
                hint={"aweme_id": aweme_id, "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "inactive",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": f"{action_type}_button_not_found",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_safety = dc.check_safety(cdp)
            if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "button_locate": loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_occluded",
                hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": f"{action_type}_button_occluded",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 9. DRY-RUN EXIT BOUNDARY (ZERO clicks, ZERO submit XHR, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            state_after_dry, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=True)
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "status": "would_click",
                "already": False,
                "would_click": True,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": dc.extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "state_before": state_before,
                "state_after": state_after_dry,
                "state_unchanged": (state_after_dry["state"] == state_before["state"]),
                "button_locate": loc,
                "ledger_precheck": ledger_precheck,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 10. REAL SEND PATH: audit-retry release -> claim() -> pre-click guard -> single click -> dual verify
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                aweme_id,
                action_type,
                audit_detail="audit_confirmed_inactive_remote",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            aweme_id,
            action_type,
            detail=f"clicking:{loc['source']}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        # Brief humanized pause before clicking
        time.sleep(random.uniform(0.3, 0.7))

        # Final pre-click safety + drift + state guard
        pre_safety = dc.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_url_pre) != aweme_id:
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": dc.extract_aweme_id(cur_url_pre),
                "url": cur_url_pre,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        recheck_state, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
        if recheck_state["state"] == "active":
            da.mark(task_id, aweme_id, action_type, da.STATUS_CONFIRMED, detail="already_active_before_click", db_path=db_path)
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "ledger_status": da.STATUS_CONFIRMED,
                "state_before": recheck_state,
                "claim": claim_res,
            }, EXIT_OK)
            return result_payload, result_code
        if recheck_state["state"] != "inactive":
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear_before_click",
                hint={"aweme_id": aweme_id},
            )
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail="state_became_unclear_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "status": "unclear",
                "clicked": False,
                "sent": False,
                "error": "state_unclear_before_click",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "state_before": recheck_state,
                "claim": claim_res,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Arm network listener & perform SINGLE click (NEVER double-click!)
        cdp.events.clear()
        net.reset_submit()
        cdp.bring_to_front()
        time.sleep(0.06)
        click_dispatched = True
        pt = loc["click_point"]
        cdp.human_click(pt["x"], pt["y"])

        # Poll for submit XHR receipt + DOM state flip + count update
        submit_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        state_after: Dict[str, Any] = state_before
        wait_dl = time.time() + 5.0
        got_confirmed_ts: Optional[float] = None
        got_empty_200_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.25)
            net.collect(cdp, include_unfinished_submit=(time.time() > wait_dl - 1.0))
            latest = net.pick_best_submit_response()
            if latest is not None:
                submit_res = latest
                eff_code = submit_res.get("effective_status_code")
                http_st = submit_res.get("http_status")
                is_explicit_reject = (
                    (eff_code is not None and eff_code != 0)
                    or (isinstance(http_st, int) and 400 <= http_st < 500)
                )
                if is_explicit_reject:
                    # Wait briefly for toast mount & any optimistic UI rollback
                    time.sleep(0.45)
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if http_st == 200 and eff_code == 0:
                    if got_confirmed_ts is None:
                        got_confirmed_ts = time.time()
                elif http_st == 200 and not submit_res.get("parse_ok") and submit_res.get("raw_body_len") == 0:
                    if got_empty_200_ts is None:
                        got_empty_200_ts = time.time()

            state_after, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
            # NEVER early-break on optimistic active DOM unless XHR is genuinely confirmed (HTTP 200 + code 0)!
            if (
                submit_res
                and submit_res.get("http_status") == 200
                and submit_res.get("effective_status_code") == 0
                and state_after.get("state") == "active"
            ):
                break
            if got_confirmed_ts is not None and (time.time() - got_confirmed_ts >= 1.5):
                break
            # Empty HTTP 200 (suspected risk/preflight drop): wait ~1.8s for a real POST OR optimistic DOM revert + toast
            if got_empty_200_ts is not None:
                if state_after.get("state") == "inactive" and (time.time() - got_empty_200_ts >= 0.6):
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if time.time() - got_empty_200_ts >= 1.8:
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break

        # Final collect & read-back
        net.collect(cdp, include_unfinished_submit=True)
        best_final = net.pick_best_submit_response()
        if best_final is not None:
            submit_res = best_final
        if not toast_text and (not submit_res or submit_res.get("effective_status_code") != 0):
            toast_text = cdpmod.capture_visible_toast(cdp)
        state_after, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
        count_cmp = compare_counts(state_before.get("count"), state_after.get("count"))

        post_safety = dc.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (dc.extract_aweme_id(post_url) != aweme_id)

        outcome = classify_react_outcome(
            action_type=action_type,
            submit_res=submit_res,
            submit_failures=net.submit_failures,
            state_after=state_after,
            count_cmp=count_cmp,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
        )

        da.mark(
            task_id,
            aweme_id,
            action_type,
            outcome["ledger_status"],
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            cdpmod.record_write_fuse_event(action_type, target_key=aweme_id, db_path=db_path)
        except Exception:
            pass
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = cdpmod.record_rate_limit_cooldown(
                    f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        elif outcome.get("ok") and outcome.get("ledger_status") == da.STATUS_CONFIRMED:
            cdpmod.reset_cooldown_streak_on_success(db_path=db_path)
        if outcome["pause_for_human"]:
            dc.log_safety_pause(
                f"{action_type}_submit_{outcome['reason']}",
                f"aweme={aweme_id} task={task_id}",
                db_path=db_path,
            )
        else:
            dc.log_info_event(
                f"{action_type}_{outcome['ledger_status'].lower()}",
                f"task={task_id} aweme={aweme_id} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != spec["default_dryrun_shot"] and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "already": False,
            "clicked": True,
            "sent": True,
            "aweme_id": aweme_id,
            "task_id": task_id,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "count_change": count_cmp,
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "claim": claim_res,
            "submit_xhr": submit_res,
            "submit_requests": net.submit_requests,
            "submit_failures": net.submit_failures,
            "button_locate": loc,
            "state_before": state_before,
            "state_after": state_after,
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and aweme_id:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    aweme_id,
                    action_type,
                    fallback_status,
                    detail=f"exception:{repr(e)[:200]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        _set_result({
            "ok": False,
            "dry_run": not real_send,
            "clicked": click_dispatched,
            "sent": click_dispatched,
            "error": repr(e)[:300],
            "aweme_id": aweme_id,
            "task_id": task_id,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if not getattr(args, "no_park", False):
            try:
                park_info = dc.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


# ---------------------------------------------------------------------------
# CLI Registration (shared by `douyin-ctl.py like|favorite` and standalone CLI)
# ---------------------------------------------------------------------------

def add_react_arguments(parser: argparse.ArgumentParser, action_type: str) -> None:
    spec = get_action_spec(action_type)
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    if action_type == "comment_like":
        parser.add_argument("--cid", default="", help="目标评论 cid（15-22 位数字，与 --match 二选一）")
        parser.add_argument("--match", default="", help="按 '作者:片段'、作者昵称或评论文本片段匹配目标评论（与 --cid 二选一）")
        persist_group = parser.add_mutually_exclusive_group()
        persist_group.add_argument(
            "--verify-persist",
            dest="verify_persist",
            action="store_true",
            default=True,
            help="真执行返回 status_code=0 后刷新回读评论列表确认落盘（默认开启，防静默风控丢弃误报成功）",
        )
        persist_group.add_argument(
            "--no-verify-persist",
            dest="verify_persist",
            action="store_false",
            help="跳过点赞后刷新回读落盘校验（不推荐，仅用于排查）",
        )
    parser.add_argument("--task-id", default="", help=f"幂等账本 task_id（action_type={action_type}；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真执行（须同时满足 send.env 总闸放行；已生效时仍零点击返回 already）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练判态与定位，零点击、零写账本（默认行为）")

    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="仅当只读审计可靠确认远端未生效时，才将 SENDING/UNKNOWN_NEED_AUDIT 释放为 FAILED_DEFINITE 并尝试补发",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument(
        "--screenshot",
        default=spec["default_dryrun_shot"],
        help=f"截图路径（dry-run 默认 {spec['default_dryrun_shot']}，传 none 禁用）",
    )
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab（批量连跑时使用）")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    default_to = DEFAULT_COMMENT_LIKE_TIMEOUT if action_type == "comment_like" else DEFAULT_REACT_TIMEOUT
    parser.add_argument("--timeout", type=float, default=default_to, help=f"总超时秒数（默认 {int(default_to)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def _make_cmd_handler(action_type: str) -> Callable[[argparse.Namespace], None]:
    def _handler(args: argparse.Namespace) -> None:
        # Fast-fail static validation before waiting on flock
        try:
            raw_target = _resolve_target_arg(args)
            dc.parse_target(raw_target, args.type)
        except ValueError as e:
            print(json.dumps({"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)

        if action_type == "comment_like":
            cid_val = (getattr(args, "cid", "") or "").strip()
            match_val = (getattr(args, "match", "") or "").strip()
            if not cid_val and not match_val:
                print(json.dumps({
                    "ok": False,
                    "action": action_type,
                    "error": "missing_--cid_or_--match",
                    "clicked": False,
                    "sent": False,
                }, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)
            if cid_val and not re.fullmatch(r"\d{10,25}", cid_val):
                print(json.dumps({
                    "ok": False,
                    "action": action_type,
                    "error": f"invalid_cid:{cid_val}",
                    "clicked": False,
                    "sent": False,
                }, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)

        if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
            print(json.dumps({
                "ok": False,
                "action": action_type,
                "error": "missing_--task-id_required_for_--send",
                "clicked": False,
                "sent": False,
            }, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)

        if not getattr(args, "no_lock", False):
            _maybe_reexec_with_lock(
                lock_wait=float(getattr(args, "lock_wait", 60.0)),
                lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
                owner=action_type,
            )

        result, exit_code = run_react(action_type, args)
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(exit_code)

    return _handler


cmd_like = _make_cmd_handler("like")
cmd_favorite = _make_cmd_handler("favorite")
cmd_comment_like = _make_cmd_handler("comment_like")


def register_react_subparsers(
    subparsers: Any,
) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    p_like = subparsers.add_parser(
        "like",
        help="作品点赞原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_like, "like")
    p_like.set_defaults(fn=cmd_like)

    p_fav = subparsers.add_parser(
        "favorite",
        help="作品收藏原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_fav, "favorite")
    p_fav.set_defaults(fn=cmd_favorite)

    p_clike = subparsers.add_parser(
        "comment-like",
        help="评论点赞原子命令（按 --cid / --match 定位评论 + 先读态防误取消 + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_clike, "comment_like")
    p_clike.set_defaults(fn=cmd_comment_like)

    return p_like, p_fav, p_clike


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic work like/favorite CLI (default dry-run; explicit --send required; never unlikes/unfavorites)"
    )
    sub = parser.add_subparsers(dest="react_cmd", required=True)
    register_react_subparsers(sub)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
