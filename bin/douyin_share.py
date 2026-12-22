#!/opt/seestars/venv/bin/python
"""
douyin_share.py — 抖音作品卡片站内分享原子执行模块
（被 douyin-ctl.py share 薄封装调用，也可独立执行）

核心保障（与 douyin_comment.py / douyin_react.py 安全 rigor 100% 对齐）：
  1. 默认安全演练（dry-run）：必须显式传 --send 且同时通过 5 道安全门禁才真实点击「分享」：
     - Gate 1: /var/lib/seestars/send.env 中 SEESTARS_ALLOW_SEND=1
     - Gate 2: --to 收件人必须在 state.db 的 allowed_chats 白名单内（或存在 '*' 通配）
     - Gate 3: Phase 2 写安全守护 evaluate_write_safety_guards("share")
               （账号指纹锁 + 限流冷却窗口 + 紧急写熔断 SEESTARS_FUSE_SHARE_24H=30）
     - Gate 4: SQLite 5 态幂等账本 douyin_actions（action_type="share",
               target_key=f"{aweme_id}:{normalize(to)}"）：CONFIRMED 跳过返回 0，
               SENDING / UNKNOWN_NEED_AUDIT 拦截返回 5（仅显式 --audit-retry 释放），
               FAILED_DEFINITE 最多重试至 max_attempts
     - Gate 5: FSM 非 PAUSED_FOR_HUMAN、无验证码/掉登、无 URL 漂移、--note 无敏感词
     （任何门禁绝不阻塞 dry-run 演练，dry-run 零点击、零写账本）
  2. 实测验证的分享浮层交互（Pi 5 1280x720 视口）：
     - 严格双 Tab 隔离：仅在 work Tab 运行（硬拦截 /chat URL），先停播/关连播再操作。
     - 触发器按页面类型语义定位（不使用易变的 CSS-module 哈希类）：
       * /video/（及 /article/）：优先可见 [data-e2e="video-share-icon-container"]，
         回退 [data-e2e="video-player-share"]
       * /note/：优先可见 [data-e2e="video-player-share"]，
         回退 [data-e2e="video-share-icon-container"]
     - 向上展开裁剪防护：浮层主体 [data-e2e="video-share-container"] > div（~300x468px，
       父容器本身 0x0）向上展开；绝不对 /video/ 分享触发器调用 scrollIntoView({block:"center"})，
       保证触发器 rect.top >= 540（仅必要时使用 block:"end"），防止搜索框与顶部好友裁剪出视口。
     - 悬停打开（mouseMoved 至触发器中心），等待最多 3.5s 至浮层挂载并可被动捕获
       /aweme/v1/web/im/spotlight/relation/。
     - 浮层内先扫已渲染 58px 好友行，未命中时在 [data-e2e="video-share-container"]
       input.semi-input[placeholder="搜索"] 输入 --to 筛选，经确定性纯函数
       select_share_recipient_candidate(rows, query) 精确匹配（歧义/未命中一律拒点）。
     - 初始浮层不含附言输入框时，若显式真发且卡片已 CONFIRMED，则在停泊 work Tab 后
       自动切至专用 /chat Tab 向同一白名单收件人补发 --note 文本消息（独立 5 态账本
       action_type="share_note" 幂等防重 + chat_send 写熔断保护；卡片未确认时绝不补发；
       dry-run 零发送并诚实透出 note_via="chat_followup"）。
     - 结束前始终以 Escape + mouseMoved(10, 10)（含失焦中性点击兜底）干净关闭浮层，
       并在 finally 默认停泊 work Tab 至 about:blank 且切回 chat Tab。

退出码约定（与 douyin_comment.py / douyin_react.py 完全一致）：
  0  - 成功（--send 已 CONFIRMED / 账本已确认跳过 / dry-run 演练通过）
  1  - 运行时 / CDP 异常
  2  - 参数非法、拒绝 /chat URL、缺少 --to、--note 命中敏感词、标志冲突或 --send 缺 --task-id
  3  - 验证码 / 安全验证 / 登录失效 / FSM 处于 PAUSED_FOR_HUMAN / 弹窗遮挡
  4  - 明确非验证码失败（URL 漂移、作品不可见、触发器/浮层/收件人定位失败、歧义收件人、接口明确拒发）
  5  - 被安全闸或账本状态拦截（send.env 关闭、白名单拦截、账号指纹不匹配、限流冷却中、写熔断、账本拦截）
  6  - UNKNOWN_NEED_AUDIT（已点击分享但未获明确回执/状态翻转，严禁自动重试）
  75 - run-with-lock.sh --wait 等待锁超时
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_chat  # noqa: E402
import douyin_comment as dc  # noqa: E402

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE
LOCK_WRAPPER = cdpmod.LOCK_WRAPPER
DEFAULT_LOCKFILE = cdpmod.DEFAULT_LOCKFILE

EXIT_OK = cdpmod.EXIT_OK
EXIT_RUNTIME_ERR = cdpmod.EXIT_RUNTIME_ERR
EXIT_INVALID_ARG = cdpmod.EXIT_INVALID_ARG
EXIT_CAPTCHA_OR_AUTH = cdpmod.EXIT_CAPTCHA_OR_AUTH
EXIT_FAILED_DEFINITE = cdpmod.EXIT_FAILED_DEFINITE
EXIT_BLOCKED_GATE = cdpmod.EXIT_BLOCKED_GATE
EXIT_UNKNOWN_AUDIT = cdpmod.EXIT_UNKNOWN_AUDIT

DEFAULT_SHARE_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_NOTE_CHARS = 300
TRIGGER_MIN_SIZE = 16.0
POPOVER_MIN_WIDTH = 160.0
POPOVER_MIN_HEIGHT = 180.0
POPOVER_UPWARD_SAFE_TOP = 540.0
POPOVER_OPEN_TIMEOUT = 3.5
HEADER_SAFE_TOP = dc.HEADER_SAFE_TOP


def _default_dryrun_shot_path(filename: str) -> str:
    if (os.environ.get("SEESTARS_TMP_DIR") or "").strip():
        return str(cdpmod.TMP_DIR / filename)
    return f"/tmp/{filename}"


DEFAULT_DRYRUN_SHOT = _default_dryrun_shot_path("douyin-share-dryrun.jpg")

AWEME_DETAIL_URL_RE = dc.AWEME_DETAIL_URL_RE
SPOTLIGHT_RELATION_URL_RE = re.compile(r"/aweme/v1/web/im/spotlight/relation/?(?:\?|$)", re.IGNORECASE)
WEB_SHORTEN_URL_RE = re.compile(r"/aweme/v1/web/web_shorten/?(?:\?|$)", re.IGNORECASE)

# Passive share/IM send XHR detector (strictly excludes read-only hover/list/static assets)
SHARE_SEND_URL_RE = re.compile(
    r"(?:/im/message/send|/im/v\d+/message/send|/v\d+/message/send|/message/send"
    r"|send_message|/im_api/|/aweme/v\d+/web/share/|/share/)",
    re.IGNORECASE,
)
SHARE_SEND_EXCLUDE_RE = re.compile(
    r"(?:spotlight/relation|web_shorten|qrcode/info|/im/v\d+/user/|/im/user/"
    r"|/conversation/list|/message/list|/get_by_user|read_receipt|mark_read"
    r"|\.(?:js|css|png|jpg|jpeg|webp|gif|svg|woff2?|ico)(?:\?|$))",
    re.IGNORECASE,
)

POSITIVE_SHARE_TOAST_RE = re.compile(r"已分享|分享成功|发送成功|已发送")
NEGATIVE_SHARE_TOAST_RE = re.compile(
    r"分享失败|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|频繁|太快|手速|稍后再试|"
    r"限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效|不存在|已删除"
)
GROUP_COUNT_SUFFIX_RE = re.compile(r"\s*[\(（]\d+[\)）]\s*$")


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Auto-Wrapping (run-with-lock.sh compatible)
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
    return cdpmod.is_already_under_lock(
        lockfile=lockfile or os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE),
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
    cdpmod.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_SHARE_LOCKED",
        lockfile=os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE),
        lock_wrapper=LOCK_WRAPPER,
    )


# ---------------------------------------------------------------------------
# Pure Helper Functions (Target, Recipient, Note, Whitelist, Geometry, Outcome)
# ---------------------------------------------------------------------------

parse_target = dc.parse_target
extract_aweme_id = cdpmod.extract_aweme_id
is_chat_url = cdpmod.is_chat_url
CDPClient = cdpmod.CDPClient


def get_work_tab() -> Dict[str, Any]:
    return cdpmod.get_work_tab()


def ensure_chat_tab(wait_hydrated: bool = True, timeout: float = 12.0) -> Dict[str, Any]:
    return cdpmod.ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)


def get_chat_tab(create_if_missing: bool = False) -> Dict[str, Any]:
    return cdpmod.get_chat_tab(create_if_missing=create_if_missing)


def park_work_and_refocus_chat(
    cdp: cdpmod.CDPClient,
    work_target_id: str,
    db_path: Union[Path, str] = STATE_DB,
) -> Dict[str, Any]:
    return cdpmod.park_work_and_refocus_chat(cdp, work_target_id, db_path=db_path)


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
    """Validate optional --note against length limit and cdpmod.check_sensitive_text."""
    if not note:
        return True, None
    if len(note) > MAX_NOTE_CHARS:
        return False, f"share_note_too_long:{len(note)}>{MAX_NOTE_CHARS}"
    hit = cdpmod.check_sensitive_text(note, send_env_file=send_env_file or SEND_ENV_FILE)
    if hit:
        return False, hit
    return True, None


def check_recipient_whitelist(
    recipient: str,
    db_path: Union[Path, str] = STATE_DB,
) -> Dict[str, Any]:
    """
    Read-only check against allowed_chats whitelist in state.db (exact match or '*'),
    matching evaluate_chat_send_gates in douyin-ctl.py.
    """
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
        with cdpmod.open_db(resolved) as con:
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
    min_safe_top: float = POPOVER_UPWARD_SAFE_TOP,
) -> Dict[str, Any]:
    """
    Evaluate share trigger vertical placement for Douyin's UPWARD-opening ~468px share popover.

    CRITICAL (live-verified on 1280x720 Pi 5):
      - NEVER use scrollIntoView({block:'center'}) on /video/ share trigger!
      - Keep trigger at rect.top >= 540 (within bottom safe zone) so the upward popover's
        search box & top recipient rows remain inside the viewport (y >= 0).
      - Only scroll using block='end' (or exact negative scrollTop adjustment) when off-screen
        or scrolled too high above min_safe_top.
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

    # Effective minimum top for upward popover (~468px tall): 540px on 720p screens
    effective_min_top = min(float(min_safe_top), max(HEADER_SAFE_TOP, vh - 180.0))
    horiz_ok = (left >= 0.0 and right <= vw)

    # On /note/, the right action rail is fixed inside the split viewer; only scroll if truly off-screen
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

    # On /video/ and /article/: strictly protect upward headroom (rect.top >= 540 on 720p)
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
    """
    Select the authoritative share popover trigger:
      - /video/ & /article/ (and default): visible [data-e2e="video-share-icon-container"],
        fallback visible [data-e2e="video-player-share"].
      - /note/: visible [data-e2e="video-player-share"],
        fallback visible [data-e2e="video-share-icon-container"].
    """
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
      1. Exact trimmed normalized display name match (rejects if >1 distinct rows match)
      2. Exact case-insensitive normalized match (rejects if >1 distinct rows match)
      3. Exact group-base match stripping trailing member count e.g. ' (5)' (rejects if >1 match)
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

    # Tier 1: exact normalized match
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

    # Tier 2: exact case-insensitive normalized match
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

    # Tier 3: group member count suffix stripped exact match (e.g. "测试群聊 (5)" == "测试群聊")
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

    # No exact match — report partial candidates purely for diagnostics, NEVER auto-send to a different name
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
    if not url:
        return False
    if SHARE_SEND_EXCLUDE_RE.search(url):
        return False
    return bool(SHARE_SEND_URL_RE.search(url))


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

    # Douyin APIs vary between status_code, code, err_no, status, check_code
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

    # If JSON has server_message_id/msg_id and no error code on HTTP 200, treat as effective 0
    if eff_code is None and http_status == 200 and (msg_id or payload.get("success") is True):
        eff_code = 0

    is_rate_limit = bool(
        (eff_code in cdpmod.RATE_LIMIT_ERROR_CODES)
        or (msg and cdpmod.RATE_LIMIT_MSG_RE.search(msg))
    )
    is_auth_error = bool(eff_code in cdpmod.AUTH_ERROR_CODES)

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
    Pure outcome classifier for Share Card submission combining:
      1. Passive share/IM send XHR receipt (JSON status_code==0 or protobuf HTTP 200)
      2. DOM button flip ('已分享' / disabled state)
      3. Visible toast text ('已分享' / '发送成功' vs error/rate-limit/privacy toast)
      4. Post-click safety & URL drift
    Translates all platform errors via cdpmod.translate_douyin_error.
    """
    clean_toast = str(cdpmod.sanitize_surrogates(toast_text or "")).strip()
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

    # 1. Explicit XHR rejection -> FAILED_DEFINITE (or PAUSED_FOR_HUMAN on auth/captcha)
    if xhr_rejected:
        tr = cdpmod.translate_douyin_error(eff_code, status_msg, toast_text=clean_toast, action="share")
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
            "ledger_status": da.STATUS_FAILED_DEFINITE,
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

    # 2. XHR confirmed success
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
            "ledger_status": da.STATUS_CONFIRMED,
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

    # 3. Post-click captcha / login expired without XHR confirmation
    if post_captcha or post_login_expired:
        tr = (
            cdpmod.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
            if (clean_toast and not positive_toast)
            else None
        )
        reason = "captcha_after_share_click" if post_captcha else "login_expired_after_share_click"
        ledger = da.STATUS_UNKNOWN_NEED_AUDIT if (dom_flipped or positive_toast) else da.STATUS_FAILED_DEFINITE
        return {
            "ok": False,
            "ledger_status": ledger,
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

    # 4. Explicit negative toast without XHR confirmation
    if negative_toast:
        tr = cdpmod.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
        pause = bool(tr.get("pause_for_human"))
        rate_limited = bool(tr.get("error_category") == "rate_limited")
        if dom_flipped:
            return {
                "ok": False,
                "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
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
            "ledger_status": da.STATUS_FAILED_DEFINITE,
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

    # 5. Clean DOM flip and/or positive toast with zero HTTP errors/failures (e.g. Frontier WebSocket send)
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
            "ledger_status": da.STATUS_CONFIRMED,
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

    # 6. Uncertain / ambiguous -> UNKNOWN_NEED_AUDIT (exit 6, NEVER auto-retry!)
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
        cdpmod.translate_douyin_error(None, "", toast_text=clean_toast, action="share")
        if (clean_toast and not positive_toast)
        else None
    )
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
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
# Passive XHR Capture (aweme/detail + spotlight/relation + share/IM send)
# ---------------------------------------------------------------------------

class ShareNetworkCapture:
    def __init__(self) -> None:
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.ignored_rids: set = set()
        self.details: List[Dict[str, Any]] = []
        self.spotlight_relations: List[Dict[str, Any]] = []
        self.shorten_links: List[str] = []
        self.send_requests: List[Dict[str, Any]] = []
        self.send_responses: List[Dict[str, Any]] = []
        self.send_failures: List[Dict[str, Any]] = []

    def reset_send(self) -> None:
        self.send_requests.clear()
        self.send_responses.clear()
        self.send_failures.clear()
        self.ignored_rids.clear()
        for rid in [k for k, v in self.pending.items() if v.get("kind") == "send"]:
            self.pending.pop(rid, None)
            self.finished.discard(rid)
            self.fetched.discard(rid)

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

    def drain(self, cdp: cdpmod.CDPClient) -> None:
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
                if rid and is_share_send_xhr_url(url):
                    if method == "OPTIONS" or req_type.lower() in (
                        "preflight", "document", "script", "stylesheet", "image", "font", "media",
                    ):
                        self.ignored_rids.add(rid)
                        continue
                    self.send_requests.append({
                        "request_id": rid,
                        "method": method,
                        "url": url.split("?")[0],
                    })
                    self.pending[rid] = {
                        "kind": "send",
                        "url": url,
                        "status": 0,
                        "method": method,
                        "content_type": "",
                    }
            elif m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                req_type = str(params.get("type") or "")
                headers = resp.get("headers") or {}
                ctype = ""
                clen = 0
                if isinstance(headers, dict):
                    for hk, hv in headers.items():
                        hkl = str(hk).lower()
                        if hkl == "content-type":
                            ctype = str(hv or "")
                        elif hkl == "content-length":
                            try:
                                clen = max(clen, int(str(hv).strip()))
                            except (ValueError, TypeError):
                                pass
                try:
                    resp_enc = int(resp.get("encodedDataLength") or 0)
                except (ValueError, TypeError):
                    resp_enc = 0
                if not rid or rid in self.ignored_rids:
                    continue
                if is_share_send_xhr_url(url):
                    if req_type.lower() in (
                        "preflight", "document", "script", "stylesheet", "image", "font", "media",
                    ):
                        self.ignored_rids.add(rid)
                        continue
                    prev_meta = self.pending.get(rid) or {}
                    prev_method = str(prev_meta.get("method") or "")
                    self.pending[rid] = {
                        "kind": "send",
                        "url": url,
                        "status": status,
                        "method": prev_method,
                        "content_type": ctype,
                        "content_length": max(int(prev_meta.get("content_length") or 0), clen),
                        "encoded_data_len": max(int(prev_meta.get("encoded_data_len") or 0), resp_enc),
                    }
                elif status == 200 and SPOTLIGHT_RELATION_URL_RE.search(url):
                    self.pending[rid] = {"kind": "spotlight", "url": url, "status": status}
                elif status == 200 and WEB_SHORTEN_URL_RE.search(url):
                    self.pending[rid] = {"kind": "shorten", "url": url, "status": status}
                elif status == 200 and AWEME_DETAIL_URL_RE.search(url):
                    self.pending[rid] = {"kind": "detail", "url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid not in self.ignored_rids and rid in self.pending:
                    try:
                        fin_enc = int(params.get("encodedDataLength") or 0)
                    except (ValueError, TypeError):
                        fin_enc = 0
                    if fin_enc > 0:
                        self.pending[rid]["encoded_data_len"] = max(
                            int(self.pending[rid].get("encoded_data_len") or 0),
                            fin_enc,
                        )
                    self.finished.add(rid)
            elif m == "Network.loadingFailed":
                rid = params.get("requestId")
                if rid and rid not in self.ignored_rids and rid in self.pending and self.pending[rid]["kind"] == "send":
                    self.send_failures.append({
                        "request_id": rid,
                        "error_text": params.get("errorText") or "",
                        "canceled": bool(params.get("canceled")),
                    })

    def collect(self, cdp: cdpmod.CDPClient, include_unfinished_send: bool = False) -> None:
        self.drain(cdp)
        rids = list(self.finished)
        if include_unfinished_send:
            for rid, meta in self.pending.items():
                if meta.get("kind") == "send" and meta.get("status", 0) > 0 and rid not in rids:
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
            ctype = str(meta.get("content_type") or "")
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                is_b64 = bool(res.get("base64Encoded"))
                if is_b64:
                    raw_bytes = base64.b64decode(raw)
                    raw_len = len(raw_bytes)
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
                else:
                    raw_text = str(raw)
                    raw_len = len(raw_text)
                self.fetched.add(rid)
                raw_preview = re.sub(r"\s+", " ", raw_text).strip()[:120]
                try:
                    payload = json.loads(raw_text) if raw_text else None
                except Exception:
                    payload = None

                if kind == "send":
                    parsed = parse_share_send_payload(
                        payload,
                        http_status,
                        raw_body_len=raw_len,
                        raw_body_preview=raw_preview,
                        method=req_method,
                        content_type=ctype,
                        url=meta["url"],
                    )
                    parsed["url"] = meta["url"].split("?")[0]
                    self.send_responses.append(parsed)
                elif kind == "spotlight" and isinstance(payload, dict):
                    self.spotlight_relations.append(payload)
                elif kind == "shorten" and isinstance(payload, dict):
                    short_url = str(payload.get("data") or "").strip()
                    if short_url:
                        self.shorten_links.append(short_url)
                elif kind == "detail" and isinstance(payload, dict):
                    self.details.append(payload)
            except Exception as exc:
                if kind == "send" and rid in self.finished:
                    self.fetched.add(rid)
                    fallback_len = max(
                        int(meta.get("encoded_data_len") or 0),
                        int(meta.get("content_length") or 0),
                    )
                    parsed = parse_share_send_payload(
                        None,
                        http_status,
                        raw_body_len=fallback_len,
                        raw_body_preview="",
                        method=req_method,
                        content_type=ctype,
                        url=meta["url"],
                        body_fetch_error=repr(exc)[:120],
                    )
                    parsed["url"] = meta["url"].split("?")[0]
                    self.send_responses.append(parsed)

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


# ---------------------------------------------------------------------------
# DOM Inspection & Popover Interaction Helpers
# ---------------------------------------------------------------------------

def collect_share_trigger_snapshot(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Read all share trigger candidates ([data-e2e='video-share-icon-container'] & ['video-player-share'])."""
    js = """(() => {
        const rectObj = (el) => {
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {
                x: r.x, y: r.y, width: r.width, height: r.height,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
            };
        };
        const sels = '[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]';
        const nodes = [...document.querySelectorAll(sels)];
        const candidates = nodes.map((el, idx) => {
            const cs = getComputedStyle(el);
            const feedActive = el.closest('[data-e2e="feed-active-video"]');
            const noteDetail = el.closest('[data-e2e="note-detail"]');
            const detailInfo = el.closest('[data-e2e="detail-video-info"]');
            const svg = el.querySelector('svg');
            return {
                idx,
                e2e: el.getAttribute('data-e2e') || '',
                text: String(el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
                in_detail_video_info: Boolean(detailInfo),
                in_note_detail: Boolean(noteDetail),
                in_feed_active: Boolean(feedActive),
                feed_active_vid: feedActive ? feedActive.getAttribute('data-e2e-vid') : null,
                display: cs.display,
                visibility: cs.visibility,
                opacity: cs.opacity,
                pointer_events: cs.pointerEvents,
                rect: rectObj(el),
                svg_rect: rectObj(svg),
            };
        });
        return {
            viewport: {width: window.innerWidth || 1280, height: window.innerHeight || 720},
            candidates,
        };
    })()"""
    res = cdp.eval_js(js, timeout=6.0)
    if not isinstance(res, dict):
        return {"viewport": {"width": 1280.0, "height": 720.0}, "candidates": []}
    return res


def locate_and_prepare_share_trigger(
    cdp: cdpmod.CDPClient,
    page_type: str,
    expected_aweme_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Locate the share trigger, tag it with a temporary nonce, position it safely for the
    UPWARD-opening share popover (NEVER scrollIntoView({block:'center'})!), and check strict occlusion.
    """
    snap = collect_share_trigger_snapshot(cdp)
    vp = snap.get("viewport") or {"width": 1280.0, "height": 720.0}
    loc = select_share_trigger(
        snap.get("candidates") or [],
        page_type=page_type,
        expected_aweme_id=expected_aweme_id,
        viewport=vp,
    )
    if not loc.get("found"):
        return loc

    trigger_idx = int(loc["idx"])
    nonce = cdpmod.tag_element_by_js(
        cdp,
        f"document.querySelectorAll('[data-e2e=\"video-share-icon-container\"], [data-e2e=\"video-player-share\"]')[{trigger_idx}]",
    )
    if not nonce:
        return {"found": False, "reason": "share_trigger_tag_failed", "rejected": loc.get("rejected", [])}
    loc["target_nonce"] = nonce

    pos = loc["positioning"]
    scrolled = False
    scroll_detail: Dict[str, Any] = {}
    if pos.get("needs_scroll"):
        eff_min_top = float(pos.get("effective_min_top") or POPOVER_UPWARD_SAFE_TOP)
        # CRITICAL: ONLY use block:'end' (NEVER 'center'!) and fine-tune scrollable ancestor if needed
        scroll_detail = cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
            if (!el) return {{scrolled: false, reason: 'missing'}};
            const before = el.getBoundingClientRect();
            el.scrollIntoView({{block: 'end', inline: 'nearest'}});
            let after = el.getBoundingClientRect();
            let adjusted = Math.abs(after.top - before.top) > 1;
            const vh = window.innerHeight || 720;
            if ({json.dumps(page_type)} !== 'note' && after.top < {eff_min_top}) {{
                const delta = after.top - {eff_min_top};
                let sc = el.parentElement;
                while (sc && sc !== document.body && sc !== document.documentElement) {{
                    const cs = getComputedStyle(sc);
                    if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) break;
                    sc = sc.parentElement;
                }}
                if (!sc || sc === document.body || sc === document.documentElement) {{
                    sc = document.querySelector('.parent-route-container.route-scroll-container') || null;
                }}
                if (sc && sc.scrollHeight > sc.clientHeight + 4) {{
                    sc.scrollTop = Math.max(0, sc.scrollTop + delta);
                }} else {{
                    window.scrollBy(0, delta);
                }}
                after = el.getBoundingClientRect();
                adjusted = Math.abs(after.top - before.top) > 1;
            }}
            const svg = el.querySelector('svg');
            const sr = svg ? svg.getBoundingClientRect() : null;
            return {{
                scrolled: adjusted,
                block: 'end',
                top_before: Math.round(before.top * 10) / 10,
                top_after: Math.round(after.top * 10) / 10,
                rect: {{
                    x: after.x, y: after.y, width: after.width, height: after.height,
                    top: after.top, bottom: after.bottom, left: after.left, right: after.right,
                }},
                svg_rect: sr ? {{
                    x: sr.x, y: sr.y, width: sr.width, height: sr.height,
                    top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right,
                }} : null,
            }};
        }})()""", timeout=5.0) or {}
        scrolled = bool(scroll_detail.get("scrolled"))
        if scrolled:
            time.sleep(0.25)
        if isinstance(scroll_detail.get("rect"), dict):
            loc["rect"] = scroll_detail["rect"]
            loc["svg_rect"] = scroll_detail.get("svg_rect")
            hover_rect = loc["svg_rect"] if _rect_is_visible(loc.get("svg_rect"), min_w=12.0, min_h=12.0) else loc["rect"]
            loc["hover_point"] = _rect_center(hover_rect)
            loc["positioning"] = evaluate_trigger_position_for_upward_popover(
                loc["rect"], viewport=vp, page_type=page_type
            )

    loc["scrolled"] = scrolled
    loc["scroll_detail"] = scroll_detail

    pt = loc["hover_point"]
    occ = cdpmod.check_strict_occlusion_at_point(
        cdp,
        pt["x"],
        pt["y"],
        nonce=nonce,
        allow_parent_selector='[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]',
    )
    loc["occlusion"] = occ
    return loc


def inspect_share_popover(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """
    Inspect the mounted Share popover ([data-e2e="video-share-container"] > div) without
    relying on obfuscated CSS-module hashes.
    """
    js = f"""(() => {{
        const vw = window.innerWidth || 1280;
        const vh = window.innerHeight || 720;
        const rectObj = (el) => {{
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {{
                x: Math.round(r.x * 10) / 10,
                y: Math.round(r.y * 10) / 10,
                width: Math.round(r.width * 10) / 10,
                height: Math.round(r.height * 10) / 10,
                top: Math.round(r.top * 10) / 10,
                bottom: Math.round(r.bottom * 10) / 10,
                left: Math.round(r.left * 10) / 10,
                right: Math.round(r.right * 10) / 10,
            }};
        }};
        const isVis = (el, minW, minH) => {{
            if (!el) return false;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) return false;
            const r = el.getBoundingClientRect();
            return r.width >= minW && r.height >= minH;
        }};
        const containers = [...document.querySelectorAll('[data-e2e="video-share-container"]')];
        let panel = null;
        for (const c of containers) {{
            for (const ch of [...c.children]) {{
                if (isVis(ch, {POPOVER_MIN_WIDTH}, {POPOVER_MIN_HEIGHT})) {{
                    panel = ch;
                    break;
                }}
            }}
            if (panel) break;
        }}
        if (!panel) {{
            return {{open: false, viewport: {{width: vw, height: vh}}, rows: []}};
        }}
        const panelRect = rectObj(panel);
        const searchInput =
            panel.querySelector('input.semi-input[placeholder="搜索"]')
            || panel.querySelector('input[placeholder*="搜索"]')
            || panel.querySelector('input[type="text"]');
        const searchVis = isVis(searchInput, 40, 16);
        const searchInfo = searchInput ? {{
            found: true,
            visible: searchVis,
            placeholder: searchInput.getAttribute('placeholder') || '',
            value: String(searchInput.value || ''),
            rect: rectObj(searchInput),
        }} : {{found: false, visible: false, placeholder: '', value: '', rect: null}};

        const otherInputs = [...panel.querySelectorAll('input, textarea, [contenteditable="true"]')]
            .filter(el => el !== searchInput && el.type !== 'hidden' && el.type !== 'checkbox' && el.type !== 'radio' && isVis(el, 40, 16));
        const hasNoteInput = otherInputs.length > 0;

        // Locate share buttons inside panel (right-aligned leaf div/button with text '分享'/'捎句话'/'已分享'/'发送'/'已发送')
        const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
        const rawBtns = [...panel.querySelectorAll('div, button, span')].filter(el => {{
            if (!isVis(el, 32, 18)) return false;
            const r = el.getBoundingClientRect();
            if (r.width > 120 || r.height > 48) return false;
            const txt = String(el.innerText || '').replace(/\\s+/g, ' ').trim();
            if (!btnTextRe.test(txt)) return false;
            // Must be leaf-like (no child matching same text)
            const hasMatchingChild = [...el.children].some(ch => btnTextRe.test(String(ch.innerText || '').replace(/\\s+/g, ' ').trim()));
            if (hasMatchingChild) return false;
            return true;
        }});

        const readFiberMeta = (el) => {{
            try {{
                const fk = Object.keys(el).find(k => k.startsWith('__reactFiber'));
                let f = fk ? el[fk] : null;
                for (let d = 0; d < 10 && f; d++, f = f.return) {{
                    const p = f.memoizedProps || {{}};
                    if (p.conversationShortId !== undefined || p.isGroup !== undefined || p.confirmSharee !== undefined || p.friend !== undefined || p.user !== undefined) {{
                        const u = p.friend || p.user || p.item || {{}};
                        return {{
                            is_group: typeof p.isGroup === 'boolean' ? p.isGroup : (typeof u.isGroup === 'boolean' ? u.isGroup : null),
                            conversation_id: String(p.conversationShortId || u.conversationShortId || u.conversationId || '').trim(),
                            uid: String(u.uid || u.sec_uid || u.secUid || '').trim(),
                        }};
                    }}
                }}
            }} catch (_) {{}}
            return {{is_group: null, conversation_id: '', uid: ''}};
        }};

        const rows = [];
        const seenRows = new Set();
        rawBtns.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
        for (const btn of rawBtns) {{
            let row = btn.parentElement;
            let bestRow = null;
            for (let depth = 0; depth < 5 && row && row !== panel; depth++, row = row.parentElement) {{
                const rr = row.getBoundingClientRect();
                if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160) {{
                    const btnsInRow = rawBtns.filter(b => row.contains(b));
                    if (btnsInRow.length === 1) {{
                        bestRow = row;
                        if (row.querySelector('img')) break;
                    }}
                }}
            }}
            if (!bestRow || seenRows.has(bestRow)) continue;
            seenRows.add(bestRow);

            const btnTxt = String(btn.innerText || '').replace(/\\s+/g, ' ').trim();
            const btnCs = getComputedStyle(btn);
            const btnCls = String(btn.className || '');
            const dataUserId = String(btn.getAttribute('data-userid') || '').trim();
            const disabled = Boolean(
                btn.hasAttribute('disabled')
                || btn.getAttribute('aria-disabled') === 'true'
                || /disabled/i.test(btnCls)
                || btnCs.pointerEvents === 'none'
            );
            const alreadyShared = (
                btnTxt === '捎句话'
                || btnTxt === '已分享'
                || btnTxt === '已发送'
                || /hasShared/i.test(btnCls)
            );

            // Extract display name cleanly by cloning row and removing the action button
            const clone = bestRow.cloneNode(true);
            const btnRect = btn.getBoundingClientRect();
            const allCloneNodes = [...clone.querySelectorAll('div, button, span')];
            for (const cn of allCloneNodes) {{
                const t = String(cn.innerText || '').replace(/\\s+/g, ' ').trim();
                if (btnTextRe.test(t) && cn.children.length === 0) {{
                    cn.remove();
                }}
            }}
            const lines = String(clone.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean)
                .filter(s => !btnTextRe.test(s));
            const name = (lines[0] || '').slice(0, 80);
            const subtext = (lines.slice(1).join(' ') || '').slice(0, 80);

            const fmeta = readFiberMeta(bestRow);
            const bRect = rectObj(btn);
            const rRect = rectObj(bestRow);
            const bcy = bRect.y + bRect.height / 2;
            const inVp = (
                bRect.width >= 20 && bRect.height >= 16
                && bcy >= Math.max(0, panelRect.top)
                && bcy <= Math.min(vh, panelRect.bottom)
                && bRect.left >= 0 && bRect.right <= vw
            );
            rows.push({{
                idx: rows.length,
                name,
                subtext,
                button_text: btnTxt,
                already_shared: alreadyShared,
                disabled,
                is_group: fmeta.is_group,
                conversation_id: fmeta.conversation_id,
                uid: fmeta.uid || dataUserId,
                data_userid: dataUserId,
                row_rect: rRect,
                button_rect: bRect,
                button_in_viewport: inVp,
            }});
        }}

        const panelText = String(panel.innerText || '').slice(0, 400);
        return {{
            open: true,
            viewport: {{width: vw, height: vh}},
            popover_rect: panelRect,
            has_header: panelText.includes('分享给朋友'),
            has_note_input: hasNoteInput,
            search_input: searchInfo,
            row_count: rows.length,
            rows,
        }};
    }})()"""
    res = cdp.eval_js(js, timeout=6.0)
    if not isinstance(res, dict):
        return {"open": False, "viewport": {"width": 1280.0, "height": 720.0}, "rows": []}
    return res


def is_share_popover_open(cdp: cdpmod.CDPClient) -> bool:
    """Fast lightweight check for whether [data-e2e='video-share-container'] > div is visible."""
    try:
        return bool(cdp.eval_js(f"""(() => {{
            const containers = [...document.querySelectorAll('[data-e2e="video-share-container"]')];
            for (const c of containers) {{
                for (const ch of [...c.children]) {{
                    const cs = getComputedStyle(ch);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
                    const r = ch.getBoundingClientRect();
                    if (r.width >= {POPOVER_MIN_WIDTH} && r.height >= {POPOVER_MIN_HEIGHT}) return true;
                }}
            }}
            return false;
        }})()""", timeout=4.0))
    except Exception:
        return False


def close_share_popover(cdp: cdpmod.CDPClient, timeout: float = 1.5) -> Dict[str, Any]:
    """
    Close the hover Share popover cleanly.
    Live-verified (#5 Section 4, #16 Defect 1):
      - Escape alone while hovered does NOT close the popover; Escape + mouseMoved(10, 10)
        reliably closes it (~0.4-0.6s) when no input has focus.
      - Once the popover's search <input> has focus, Escape + mouseMoved(10, 10) (and even
        blur alone) can leave it open; blurring document.activeElement + a neutral outside
        click at (10, 10) + mouseMoved(10, 10) reliably dismisses it.
    """
    try:
        cdp.dispatch_key("Escape", "Escape", 27)
    except Exception:
        pass
    time.sleep(0.08)
    try:
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 10.0, "y": 10.0})
    except Exception:
        pass

    total_timeout = max(0.2, float(timeout))
    primary_wait = min(0.8, max(0.25, total_timeout * 0.55))
    dl_primary = time.time() + primary_wait
    still_open = is_share_popover_open(cdp)
    while still_open and time.time() < dl_primary:
        time.sleep(0.15)
        still_open = is_share_popover_open(cdp)

    used_fallback = False
    if still_open:
        used_fallback = True
        try:
            cdp.eval_js(
                "(() => { try { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); } catch (_) {} return true; })()",
                timeout=3.0,
            )
        except Exception:
            pass
        try:
            click_fn = getattr(cdp, "click_point", None)
            if callable(click_fn):
                click_fn(10.0, 10.0)
            else:
                cdp.human_click(10.0, 10.0)
        except Exception:
            pass
        time.sleep(0.08)
        try:
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 10.0, "y": 10.0})
        except Exception:
            pass
        dl_fallback = time.time() + max(0.4, total_timeout * 0.65)
        still_open = is_share_popover_open(cdp)
        while still_open and time.time() < dl_fallback:
            time.sleep(0.15)
            still_open = is_share_popover_open(cdp)

    return {
        "closed": not still_open,
        "still_open": still_open,
        "used_neutral_click_fallback": used_fallback,
    }


def open_share_popover_via_hover(
    cdp: cdpmod.CDPClient,
    net: ShareNetworkCapture,
    trigger_loc: Dict[str, Any],
    timeout: float = POPOVER_OPEN_TIMEOUT,
    budget: Optional[dc.ActionBudget] = None,
) -> Dict[str, Any]:
    """Hover onto share trigger center and wait up to 3.5s for popover mount."""
    pt = trigger_loc["hover_point"]
    hx = max(1.0, float(pt["x"]) + random.uniform(-1.5, 1.5))
    hy = max(1.0, float(pt["y"]) + random.uniform(-1.5, 1.5))

    def _hover_once() -> None:
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved",
            "x": max(1.0, hx - random.uniform(6.0, 12.0)),
            "y": max(1.0, hy - random.uniform(4.0, 8.0)),
        })
        time.sleep(0.05)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": hx, "y": hy})

    cdp.bring_to_front()
    time.sleep(0.06)
    _hover_once()

    eff_timeout = budget.cap_timeout(timeout, floor_s=0.5) if budget else float(timeout)
    t_start = time.time()
    dl = t_start + max(0.5, eff_timeout)
    rehovered = False
    last_snap: Dict[str, Any] = {"open": False, "rows": []}

    while time.time() < dl:
        if budget:
            budget.beat("share_popover_open", "waiting_hover_mount")
        cdp.pump_events(0.18)
        net.collect(cdp)
        snap = inspect_share_popover(cdp)
        last_snap = snap
        if snap.get("open") and (
            snap.get("has_header")
            or (snap.get("search_input") or {}).get("visible")
            or (snap.get("row_count") or 0) > 0
        ):
            # Give initial rows a brief settle window if search input mounted before rows hydrated
            if (snap.get("row_count") or 0) == 0 and (time.time() - t_start) < 1.2:
                time.sleep(0.25)
                cdp.pump_events(0.15)
                net.collect(cdp)
                snap = inspect_share_popover(cdp)
                last_snap = snap
            break
        if not rehovered and (time.time() - t_start) >= 1.5:
            _hover_once()
            rehovered = True

    clip = check_popover_clipping(
        last_snap.get("popover_rect"),
        viewport=last_snap.get("viewport"),
    ) if last_snap.get("open") else {"ok": False, "reason": "popover_not_open"}
    return {
        "open": bool(last_snap.get("open")),
        "clipping": clip,
        "snapshot": last_snap,
        "spotlight_xhr_captured": len(net.spotlight_relations) > 0,
    }


def search_recipient_in_popover(
    cdp: cdpmod.CDPClient,
    net: ShareNetworkCapture,
    query: str,
    timeout: float = 2.5,
) -> Dict[str, Any]:
    """
    Type --to into [data-e2e='video-share-container'] input.semi-input[placeholder='搜索']
    (fallback input[type='text']) and wait for filtered rows to stabilize.
    """
    search_nonce = cdpmod.tag_element_by_js(
        cdp,
        """(() => {
            const containers = [...document.querySelectorAll('[data-e2e="video-share-container"]')];
            for (const c of containers) {
                for (const ch of [...c.children]) {
                    const r = ch.getBoundingClientRect();
                    if (r.width >= 160 && r.height >= 180) {
                        return ch.querySelector('input.semi-input[placeholder="搜索"]')
                            || ch.querySelector('input[placeholder*="搜索"]')
                            || ch.querySelector('input[type="text"]');
                    }
                }
            }
            return null;
        })()""",
    )
    if not search_nonce:
        return {"ok": False, "error": "share_search_input_not_found"}

    try:
        info = cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{search_nonce}"]');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {{
                x: Math.round((r.x + r.width / 2) * 10) / 10,
                y: Math.round((r.y + r.height / 2) * 10) / 10,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                width: r.width, height: r.height,
                value: String(el.value || ''),
            }};
        }})()""", timeout=4.0)
        if not isinstance(info, dict) or info.get("width", 0) < 20 or info.get("height", 0) < 12:
            return {"ok": False, "error": "share_search_input_hidden"}
        if info.get("top", -1) < 0:
            return {"ok": False, "error": "share_search_input_clipped_above_viewport", "rect": info}

        occ = cdpmod.check_strict_occlusion_at_point(
            cdp, info["x"], info["y"], nonce=search_nonce,
            allow_parent_selector='.semi-input-wrapper, [data-e2e="video-share-container"]',
        )
        if not occ.get("ok"):
            return {"ok": False, "error": "share_search_input_occluded", "occlusion": occ}

        cdp.human_click(info["x"], info["y"])
        time.sleep(0.10)
        # Ensure focus and clear any prior query
        cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{search_nonce}"]');
            if (el) {{
                try {{ el.focus({{preventScroll: true}}); }} catch (_) {{ try {{ el.focus(); }} catch (__) {{}} }}
            }}
            return true;
        }})()""", timeout=3.0)
        if info.get("value"):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "modifiers": 2})
            cdp.dispatch_key("Backspace", "Backspace", 8)
            time.sleep(0.06)

        cdp.call("Input.insertText", {"text": query})
        time.sleep(0.35)

        dl = time.time() + max(0.6, float(timeout))
        last_snap = inspect_share_popover(cdp)
        last_names: Optional[List[str]] = None
        stable_ticks = 0
        while time.time() < dl:
            cdp.pump_events(0.18)
            net.collect(cdp)
            snap = inspect_share_popover(cdp)
            last_snap = snap
            if not snap.get("open"):
                return {"ok": False, "error": "popover_closed_during_search", "snapshot": snap}
            match_try = select_share_recipient_candidate(snap.get("rows") or [], query)
            if match_try.get("found"):
                return {"ok": True, "snapshot": snap, "match": match_try}
            cur_names = [str(r.get("name") or "") for r in (snap.get("rows") or [])]
            if cur_names == last_names:
                stable_ticks += 1
                if stable_ticks >= 3:
                    break
            else:
                last_names = cur_names
                stable_ticks = 0

        final_match = select_share_recipient_candidate(last_snap.get("rows") or [], query)
        return {"ok": True, "snapshot": last_snap, "match": final_match}
    finally:
        cdpmod.clear_element_tag(cdp, search_nonce)


def tag_and_prepare_recipient_share_button(
    cdp: cdpmod.CDPClient,
    matched_row: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Locate & tag the exact matched recipient's '分享' button inside the popover,
    scroll it into view within the popover list if needed (NEVER scrolling main page up),
    and run strict elementFromPoint occlusion check.
    """
    target_idx = int(matched_row.get("idx", 0))
    target_name = normalize_recipient_name(str(matched_row.get("name") or ""))

    nonce = cdpmod.tag_element_by_js(
        cdp,
        f"""(() => {{
            const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
            const isVis = (el, minW, minH) => {{
                if (!el) return false;
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) return false;
                const r = el.getBoundingClientRect();
                return r.width >= minW && r.height >= minH;
            }};
            const containers = [...document.querySelectorAll('[data-e2e="video-share-container"]')];
            let panel = null;
            for (const c of containers) {{
                for (const ch of [...c.children]) {{
                    if (isVis(ch, {POPOVER_MIN_WIDTH}, {POPOVER_MIN_HEIGHT})) {{
                        panel = ch;
                        break;
                    }}
                }}
                if (panel) break;
            }}
            if (!panel) return null;
            const rawBtns = [...panel.querySelectorAll('div, button, span')].filter(el => {{
                if (!isVis(el, 32, 18)) return false;
                const r = el.getBoundingClientRect();
                if (r.width > 120 || r.height > 48) return false;
                const txt = String(el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (!btnTextRe.test(txt)) return false;
                return ![...el.children].some(ch => btnTextRe.test(String(ch.innerText || '').replace(/\\s+/g, ' ').trim()));
            }}).sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);

            const seenRows = new Set();
            const entries = [];
            for (const btn of rawBtns) {{
                let row = btn.parentElement;
                let bestRow = null;
                for (let d = 0; d < 5 && row && row !== panel; d++, row = row.parentElement) {{
                    const rr = row.getBoundingClientRect();
                    if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160 && rawBtns.filter(b => row.contains(b)).length === 1) {{
                        bestRow = row;
                        if (row.querySelector('img')) break;
                    }}
                }}
                if (!bestRow || seenRows.has(bestRow)) continue;
                seenRows.add(bestRow);
                const clone = bestRow.cloneNode(true);
                for (const cn of [...clone.querySelectorAll('div, button, span')]) {{
                    const t = String(cn.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (btnTextRe.test(t) && cn.children.length === 0) cn.remove();
                }}
                const lines = String(clone.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean)
                    .filter(s => !btnTextRe.test(s));
                const nm = (lines[0] || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').replace(/\\s+/g, ' ').trim();
                entries.push({{idx: entries.length, name: nm, btn}});
            }}
            const exactIdx = entries[{target_idx}];
            if (exactIdx && exactIdx.name === {json.dumps(target_name)}) return exactIdx.btn;
            const byName = entries.filter(e => e.name === {json.dumps(target_name)});
            if (byName.length === 1) return byName[0].btn;
            if (exactIdx) return exactIdx.btn;
            return null;
        }})()""",
    )
    if not nonce:
        return {"found": False, "reason": "recipient_share_button_disappeared"}

    # Scroll button into view within popover's inner scroll container ONLY if clipped
    btn_info = cdp.eval_js(f"""(() => {{
        const btn = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
        if (!btn) return null;
        let r = btn.getBoundingClientRect();
        const panel = btn.closest('[data-e2e="video-share-container"] > div');
        const pr = panel ? panel.getBoundingClientRect() : null;
        const vh = window.innerHeight || 720;
        let scrolledInner = false;
        if (pr && (r.top < Math.max(0, pr.top + 4) || r.bottom > Math.min(vh, pr.bottom - 4))) {{
            let sc = btn.parentElement;
            while (sc && sc !== panel && sc !== document.body) {{
                const cs = getComputedStyle(sc);
                if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) {{
                    const sr = sc.getBoundingClientRect();
                    if (r.top < sr.top) {{
                        sc.scrollTop = Math.max(0, sc.scrollTop - (sr.top - r.top) - 8);
                        scrolledInner = true;
                    }} else if (r.bottom > sr.bottom) {{
                        sc.scrollTop = sc.scrollTop + (r.bottom - sr.bottom) + 8;
                        scrolledInner = true;
                    }}
                    break;
                }}
                sc = sc.parentElement;
            }}
            r = btn.getBoundingClientRect();
        }}
        const txt = String(btn.innerText || '').replace(/\\s+/g, ' ').trim();
        const cs = getComputedStyle(btn);
        const cls = String(btn.className || '');
        const dataUserId = String(btn.getAttribute('data-userid') || '').trim();
        return {{
            rect: {{
                x: Math.round(r.x * 10) / 10,
                y: Math.round(r.y * 10) / 10,
                width: Math.round(r.width * 10) / 10,
                height: Math.round(r.height * 10) / 10,
                top: Math.round(r.top * 10) / 10,
                bottom: Math.round(r.bottom * 10) / 10,
                left: Math.round(r.left * 10) / 10,
                right: Math.round(r.right * 10) / 10,
            }},
            click_point: {{
                x: Math.round((r.x + r.width / 2) * 10) / 10,
                y: Math.round((r.y + r.height / 2) * 10) / 10,
            }},
            button_text: txt,
            data_userid: dataUserId,
            already_shared: (txt === '捎句话' || txt === '已分享' || txt === '已发送' || /hasShared/i.test(cls)),
            disabled: Boolean(btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true' || cs.pointerEvents === 'none'),
            scrolled_inner: scrolledInner,
        }};
    }})()""", timeout=4.0)

    if not isinstance(btn_info, dict) or not btn_info.get("rect"):
        cdpmod.clear_element_tag(cdp, nonce)
        return {"found": False, "reason": "recipient_share_button_rect_missing"}

    if btn_info.get("scrolled_inner"):
        time.sleep(0.15)

    pt = btn_info["click_point"]
    occ = cdpmod.check_strict_occlusion_at_point(
        cdp, pt["x"], pt["y"], nonce=nonce,
    )
    resolved_uid = str(
        btn_info.get("data_userid")
        or matched_row.get("data_userid")
        or matched_row.get("uid")
        or ""
    ).strip()
    return {
        "found": True,
        "target_nonce": nonce,
        "rect": btn_info["rect"],
        "click_point": pt,
        "button_text": btn_info["button_text"],
        "data_userid": resolved_uid,
        "already_shared": bool(btn_info["already_shared"]),
        "disabled": bool(btn_info["disabled"]),
        "scrolled_inner": bool(btn_info["scrolled_inner"]),
        "occlusion": occ,
    }


def read_share_button_post_state(
    cdp: cdpmod.CDPClient,
    btn_nonce: str,
    data_userid: str = "",
    recipient_name: str = "",
) -> Dict[str, Any]:
    """
    Read whether the recipient's share button flipped after clicking.
    Live-verified on Douyin Web (ImShare): clicking '分享' flips button text to '捎句话'
    (remaining clickable with CSS module class *hasShared*) rather than disabling it.
    Falls back to [data-userid] and recipient-row matching inside the popover if React
    replaces the DOM node and drops the temporary nonce attribute.
    """
    norm_uid = str(data_userid or "").strip()
    norm_name = normalize_recipient_name(recipient_name or "")
    try:
        res = cdp.eval_js(f"""(() => {{
            const btnTextRe = /^(分享|捎句话|已分享|发送|已发送)$/;
            let btn = {json.dumps(btn_nonce or "")}
                ? document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]')
                : null;
            let foundVia = btn ? 'nonce' : '';

            const findPanel = () => {{
                const containers = [...document.querySelectorAll('[data-e2e="video-share-container"]')];
                for (const c of containers) {{
                    for (const ch of [...c.children]) {{
                        const cs = getComputedStyle(ch);
                        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
                        const r = ch.getBoundingClientRect();
                        if (r.width >= {POPOVER_MIN_WIDTH} && r.height >= {POPOVER_MIN_HEIGHT}) return ch;
                    }}
                }}
                return null;
            }};

            const uidTarget = {json.dumps(norm_uid)};
            const nameTarget = {json.dumps(norm_name)};
            if (!btn && (uidTarget || nameTarget)) {{
                const panel = findPanel();
                if (panel) {{
                    if (uidTarget) {{
                        const uidMatches = [...panel.querySelectorAll('[data-userid]')].filter(
                            el => String(el.getAttribute('data-userid') || '').trim() === uidTarget
                        );
                        if (uidMatches.length === 1) {{
                            btn = uidMatches[0];
                            foundVia = 'data_userid';
                        }}
                    }}
                    if (!btn && nameTarget) {{
                        const rawBtns = [...panel.querySelectorAll('div, button, span')].filter(el => {{
                            const cs = getComputedStyle(el);
                            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) return false;
                            const r = el.getBoundingClientRect();
                            if (r.width < 32 || r.height < 18 || r.width > 120 || r.height > 48) return false;
                            const txt = String(el.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (!btnTextRe.test(txt)) return false;
                            return ![...el.children].some(ch => btnTextRe.test(String(ch.innerText || '').replace(/\\s+/g, ' ').trim()));
                        }});
                        const matchedBtns = [];
                        for (const cand of rawBtns) {{
                            let row = cand.parentElement;
                            let bestRow = null;
                            for (let d = 0; d < 5 && row && row !== panel; d++, row = row.parentElement) {{
                                const rr = row.getBoundingClientRect();
                                if (rr.height >= 36 && rr.height <= 96 && rr.width >= 160 && rawBtns.filter(b => row.contains(b)).length === 1) {{
                                    bestRow = row;
                                    if (row.querySelector('img')) break;
                                }}
                            }}
                            if (!bestRow) continue;
                            const clone = bestRow.cloneNode(true);
                            for (const cn of [...clone.querySelectorAll('div, button, span')]) {{
                                const t = String(cn.innerText || '').replace(/\\s+/g, ' ').trim();
                                if (btnTextRe.test(t) && cn.children.length === 0) cn.remove();
                            }}
                            const lines = String(clone.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean)
                                .filter(s => !btnTextRe.test(s));
                            const nm = (lines[0] || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').replace(/\\s+/g, ' ').trim();
                            if (nm === nameTarget) matchedBtns.push(cand);
                        }}
                        if (matchedBtns.length === 1) {{
                            btn = matchedBtns[0];
                            foundVia = 'recipient_name';
                        }}
                    }}
                }}
            }}

            if (!btn) return {{exists: false, flipped: false, button_text: '', found_via: ''}};
            const txt = String(btn.innerText || '').replace(/\\s+/g, ' ').trim();
            const cs = getComputedStyle(btn);
            const cls = String(btn.className || '');
            const hasSharedCls = /hasShared/i.test(cls);
            const disabled = Boolean(
                btn.hasAttribute('disabled')
                || btn.getAttribute('aria-disabled') === 'true'
                || /disabled|shared|sent/i.test(cls)
                || cs.pointerEvents === 'none'
            );
            const flipped = (
                txt === '捎句话'
                || txt === '已分享'
                || txt === '已发送'
                || hasSharedCls
                || (disabled && txt !== '分享')
            );
            return {{
                exists: true,
                flipped,
                button_text: txt,
                disabled,
                has_shared_class: hasSharedCls,
                found_via: foundVia,
            }};
        }})()""", timeout=3.0)
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"exists": False, "flipped": False, "button_text": "", "found_via": ""}


def capture_share_toast(cdp: cdpmod.CDPClient) -> str:
    """
    Capture visible share toast (e.g. '分享成功' / '分享失败').
    Checks cdpmod.capture_visible_toast first, then falls back to scanning short fixed /
    high-z-index floating overlays outside [data-e2e='video-share-container'] so CSS-module-hashed
    custom Douyin toast portals are never missed.
    """
    base = cdpmod.capture_visible_toast(cdp)
    if base:
        return base
    try:
        extra = cdp.eval_js("""(() => {
            const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
            const toastRe = /分享成功|分享失败|已分享|发送成功|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|操作过于频繁|频繁|太快|手速|稍后再试|限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效/;
            const cands = [];
            const nodes = document.querySelectorAll('div, span, p');
            for (const el of nodes) {
                if (el.closest('[data-e2e="video-share-container"]')) continue;
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
                const pos = cs.position;
                const zi = parseInt(cs.zIndex || '0', 10) || 0;
                if (pos !== 'fixed' && zi < 100) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 36 || r.width > 540 || r.height < 16 || r.height > 110) continue;
                if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) continue;
                const txt = String(el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (txt.length < 2 || txt.length > 80) continue;
                if (!toastRe.test(txt)) continue;
                // Prefer leaf-most matching floating toast element
                const childMatch = [...el.children].some(ch => toastRe.test(String(ch.innerText || '').replace(/\\s+/g, ' ').trim()));
                if (childMatch) continue;
                cands.push({txt, zi, area: r.width * r.height});
            }
            if (!cands.length) return '';
            cands.sort((a, b) => (b.zi - a.zi) || (a.area - b.area));
            return cands[0].txt;
        })()""", timeout=2.5)
        if isinstance(extra, str) and extra.strip():
            return str(cdpmod.sanitize_surrogates(extra)).strip()
    except Exception:
        pass
    return ""


def maybe_handle_secondary_share_modal(
    cdp: cdpmod.CDPClient,
    note: str = "",
) -> Dict[str, Any]:
    """
    Check if clicking '分享' opened a secondary confirmation/note modal.
    - If a secondary modal with an explicit note input exists and `note` is non-empty,
      fills the note and clicks its explicit send/confirm button.
    - If NO note input exists (as live-verified in #5 Section 4 where clicking '分享'
      sends directly), NEVER fakes it — returns note_applied=False with
      note_reason="popover_has_no_note_input".
    """
    probe = cdp.eval_js("""(() => {
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        const isVis = (el, minW, minH) => {
            if (!el) return false;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) return false;
            const r = el.getBoundingClientRect();
            return r.width >= minW && r.height >= minH && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
        };
        const loginRe = /扫码登录|验证码登录|手机号登录|一键登录|安全验证|向右拖动滑块/;
        const modals = [...document.querySelectorAll('[role="dialog"], [aria-modal="true"], .semi-modal')]
            .filter(m => isVis(m, 200, 120) && !loginRe.test(String(m.innerText || '').slice(0, 400)));
        for (const m of modals) {
            const txt = String(m.innerText || '');
            if (!/(分享|留言|附言|发送给|说点什么)/.test(txt)) continue;
            const noteEl = [...m.querySelectorAll('textarea, input[type="text"], [contenteditable="true"]')]
                .find(el => {
                    const ph = String(el.getAttribute('placeholder') || '');
                    return !/搜索/.test(ph) && isVis(el, 80, 20);
                });
            const confirmBtn = [...m.querySelectorAll('button, div[role="button"], div')]
                .find(b => {
                    if (!isVis(b, 40, 24)) return false;
                    const br = b.getBoundingClientRect();
                    if (br.width > 180 || br.height > 54) return false;
                    const t = String(b.innerText || '').replace(/\\s+/g, ' ').trim();
                    return /^(发送|确认发送|确定|分享)$/.test(t) && b.children.length === 0;
                });
            const nr = noteEl ? noteEl.getBoundingClientRect() : null;
            const cr = confirmBtn ? confirmBtn.getBoundingClientRect() : null;
            return {
                modal_found: true,
                has_note_input: Boolean(noteEl),
                note_point: nr ? {x: Math.round((nr.x + nr.width / 2) * 10) / 10, y: Math.round((nr.y + nr.height / 2) * 10) / 10} : null,
                has_confirm_btn: Boolean(confirmBtn),
                confirm_point: cr ? {x: Math.round((cr.x + cr.width / 2) * 10) / 10, y: Math.round((cr.y + cr.height / 2) * 10) / 10} : null,
            };
        }
        return {modal_found: false, has_note_input: false, has_confirm_btn: false};
    })()""", timeout=3.0) or {"modal_found": False, "has_note_input": False, "has_confirm_btn": False}

    if not probe.get("modal_found"):
        return {
            "modal_found": False,
            "note_applied": False,
            "note_reason": "popover_has_no_note_input" if note else "no_note_provided",
            "confirm_clicked": False,
        }

    note_applied = False
    note_reason = "no_note_provided"
    if note:
        if probe.get("has_note_input") and isinstance(probe.get("note_point"), dict):
            npt = probe["note_point"]
            cdp.human_click(npt["x"], npt["y"])
            time.sleep(0.10)
            cdp.call("Input.insertText", {"text": note})
            time.sleep(0.15)
            note_applied = True
            note_reason = "applied_in_share_modal"
        else:
            note_reason = "popover_has_no_note_input"

    confirm_clicked = False
    if probe.get("has_confirm_btn") and isinstance(probe.get("confirm_point"), dict):
        cpt = probe["confirm_point"]
        cdp.human_click(cpt["x"], cpt["y"])
        confirm_clicked = True
        time.sleep(0.15)

    return {
        "modal_found": True,
        "note_applied": note_applied,
        "note_reason": note_reason,
        "confirm_clicked": confirm_clicked,
    }


def _focus_chat_composer(
    cdp: cdpmod.CDPClient,
    click: bool = True,
    move_caret_end: bool = True,
) -> Dict[str, Any]:
    """Locate, focus, and verify DOM focus on the active Douyin /chat composer box."""
    def _locate_and_focus(do_dom_focus: bool, caret_end: bool) -> Dict[str, Any]:
        res = cdp.eval_js(f"""(() => {{
            const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
            const cands = [...document.querySelectorAll('.messageEditorinputArea[contenteditable="true"], [contenteditable="true"], textarea')].filter(e => {{
                const cs = getComputedStyle(e);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
                const ph = (e.getAttribute('placeholder') || e.getAttribute('aria-label') || '').trim();
                if (/搜索/.test(ph)) return false;
                const r = e.getBoundingClientRect();
                return r.width > 80 && r.height > 20 && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
            }});
            if (!cands.length) return {{found: false, focused: false}};
            cands.sort((a, b) => {{
                const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                return (rb.bottom - ra.bottom) || (rb.width * rb.height - ra.width * ra.height);
            }});
            const box = cands[0];
            const r = box.getBoundingClientRect();
            if ({'true' if do_dom_focus else 'false'}) {{
                try {{ box.focus({{preventScroll: true}}); }} catch (_) {{ try {{ box.focus(); }} catch (__) {{}} }}
                if ({'true' if caret_end else 'false'}) {{
                    try {{
                        if (box.isContentEditable) {{
                            const range = document.createRange();
                            range.selectNodeContents(box);
                            range.collapse(false);
                            const sel = window.getSelection();
                            sel.removeAllRanges();
                            sel.addRange(range);
                        }} else if (typeof box.selectionStart === 'number') {{
                            const n = (box.value || '').length;
                            box.setSelectionRange(n, n);
                        }}
                    }} catch (_) {{}}
                }}
            }}
            const ae = document.activeElement;
            const focused = Boolean(ae && (ae === box || box.contains(ae)));
            return {{
                found: true,
                focused,
                x: Math.round((r.x + r.width / 2) * 10) / 10,
                y: Math.round((r.y + r.height / 2) * 10) / 10,
                tag: box.tagName,
            }};
        }})()""", timeout=4.0)
        return res if isinstance(res, dict) else {"found": False, "focused": False}

    info = _locate_and_focus(do_dom_focus=not click, caret_end=move_caret_end)
    if not info.get("found"):
        return info
    if click:
        cdp.human_click(info["x"], info["y"])
        time.sleep(0.12)
        info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
        if not info.get("focused"):
            cdp.human_click(info["x"], info["y"])
            time.sleep(0.12)
            info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
    elif not info.get("focused"):
        info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
    return info


def send_share_note_via_chat_tab(
    chat_name: str,
    note_text: str,
    aweme_id: str,
    task_id: str,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Dict[str, Any]:
    """
    Option A follow-up: after a share card is CONFIRMED on the work Tab, send --note as a
    follow-up text message to the same whitelisted recipient on the dedicated /chat Tab.
    Protected by its own 5-state idempotent ledger row (action_type='share_note') and
    the Phase 2 chat_send write safety guard (cooldown + SEESTARS_FUSE_CHAT_1H).
    """
    clean_chat = normalize_recipient_name(chat_name)
    clean_note = str(note_text or "").strip()
    note_lkey = resolve_share_ledger_key(aweme_id, clean_chat)
    if not clean_note or not clean_chat:
        return {
            "ok": False,
            "sent": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": "empty_note_or_chat",
        }

    # 1. Independent 5-state idempotent ledger check for share_note (never double-send)
    da.init_schema(db_path)
    existing = da.get_action(task_id, note_lkey, "share_note", db_path=db_path)
    if existing:
        st = existing.get("status")
        if st == da.STATUS_CONFIRMED:
            return {
                "ok": True,
                "already_confirmed": True,
                "sent": False,
                "verified": True,
                "note_applied": True,
                "note_via": "chat_followup",
                "note_reason": "already_confirmed_in_ledger",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": da.STATUS_CONFIRMED,
            }
        if st in (da.STATUS_SENDING, da.STATUS_UNKNOWN_NEED_AUDIT):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": f"note_ledger_blocked:{st}",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": st,
            }

    # 2. Phase 2 safety guard for chat_send (cooldown + SEESTARS_FUSE_CHAT_1H)
    guard = cdpmod.evaluate_write_safety_guards(
        "chat_send",
        cdp=None,
        check_account=False,
        db_path=db_path,
        send_env_file=send_env_file,
    )
    if not guard.get("ok"):
        return {
            "ok": False,
            "sent": False,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_blocked:{guard.get('error') or 'guard'}",
            "blocked_by": guard.get("blocked_by", []),
            "safety_guards": guard,
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
        }

    # 3. Connect to dedicated hydrated /chat Tab (strict dual-tab isolation)
    claimed_note = False
    enter_dispatched = False
    chat_cdp: Optional[cdpmod.CDPClient] = None
    try:
        ensure_info = ensure_chat_tab(wait_hydrated=True, timeout=12.0)
        if not ensure_info.get("ok"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": ensure_info.get("error") or "ensure_chat_tab_failed",
                "ensure_chat": ensure_info,
            }
        chat_tab = get_chat_tab(create_if_missing=False)
        chat_cdp = CDPClient(
            chat_tab["webSocketDebuggerUrl"],
            timeout=15.0,
            role="chat",
            target_id=chat_tab.get("id", ""),
            tab_url=chat_tab.get("url", ""),
        )
        chat_cdp.bring_to_front()
        time.sleep(0.10)

        chat_safety = cdpmod.check_safety(chat_cdp)
        if chat_safety.get("captcha_detected") or chat_safety.get("login_expired"):
            reason = "chat_captcha_detected" if chat_safety.get("captcha_detected") else "chat_login_expired"
            dc.log_safety_pause(f"share_note_{reason}", f"aweme={aweme_id} to={clean_chat}", db_path=db_path)
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": reason,
                "pause_for_human": True,
                "safety": chat_safety,
            }
        cur_chat_url = chat_safety.get("url") or str(chat_cdp.eval_js("location.href") or "")
        if not is_chat_url(cur_chat_url):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": f"chat_tab_not_on_chat_url:{cur_chat_url[:80]}",
            }

        opened = douyin_chat.ensure_conversation_open(chat_cdp, clean_chat)
        if not opened.get("ok"):
            diag = {} if "diag_screenshot" in opened else cdpmod.capture_failure_diag(
                chat_cdp, "share_note_open_chat_failed", hint={"chat": clean_chat, "aweme_id": aweme_id}
            )
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": opened.get("error") or "chat_open_failed",
                "chat_open": opened,
                **diag,
            }

        focus_pre = _focus_chat_composer(chat_cdp, click=True, move_caret_end=True)
        if not focus_pre.get("found"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_not_found",
            }
        if not focus_pre.get("focused"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_focus_failed",
            }

        # 4. Atomic ledger claim -> SENDING right before typing/submitting
        claim_note = da.claim(
            task_id,
            note_lkey,
            "share_note",
            detail=f"note_to:{clean_chat[:40]}",
            allow_retry_failed=True,
            max_attempts=2,
            db_path=db_path,
        )
        if not claim_note.get("can_send"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "note_ledger_claim_rejected",
                "claim": claim_note,
            }
        claimed_note = True

        time.sleep(random.uniform(0.30, 0.65))
        chat_cdp.call("Input.insertText", {"text": clean_note})
        time.sleep(min(1.8, 0.30 + len(clean_note) * 0.025) + random.uniform(0.10, 0.30))

        focus_send = _focus_chat_composer(chat_cdp, click=False, move_caret_end=True)
        if not focus_send.get("focused"):
            try:
                douyin_chat.clear_chat_composer(chat_cdp)
            except Exception:
                pass
            da.mark(
                task_id, note_lkey, "share_note", da.STATUS_FAILED_DEFINITE,
                detail="chat_input_lost_focus_before_send", db_path=db_path,
            )
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_lost_focus_before_send",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": da.STATUS_FAILED_DEFINITE,
            }

        chat_cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        chat_cdp.events.clear()
        enter_dispatched = True
        chat_cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "windowsVirtualKeyCode": 13})
        time.sleep(0.05)
        chat_cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "windowsVirtualKeyCode": 13})
        chat_cdp.pump_events(2.0)

        batch, chat_cdp.events = chat_cdp.events, []
        send_xhrs: List[Dict[str, Any]] = []
        for ev in batch:
            if ev.get("method") == "Network.responseReceived":
                resp = (ev.get("params") or {}).get("response") or {}
                u = str(resp.get("url") or "")
                if any(k in u for k in ("send_message", "message/send", "/im/", "im_api", "imapi.douyin.com", "imapi.snssdk.com")):
                    send_xhrs.append({"status": resp.get("status"), "url": u.split("?")[0][-70:]})

        probe_text = clean_note[:24]
        probe_json = json.dumps(probe_text)
        verify_dom = chat_cdp.eval_js(f"""(() => {{
            const listEl = document.querySelector('.messageMessageListlist, [class*="messageList"], [class*="MessageList"]');
            const listText = listEl ? String(listEl.innerText || '') : String((document.body && document.body.innerText) || '');
            const domPresent = listText.includes({probe_json});
            const ed = document.querySelector('.messageEditorinputArea[contenteditable="true"], .messageEditorinputArea');
            const edText = ed ? String(ed.innerText || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').trim() : '';
            return {{dom_present: domPresent, composer_cleared: edText.length === 0}};
        }})()""", timeout=4.0) or {}
        dom_present = bool(verify_dom.get("dom_present"))
        composer_cleared = bool(verify_dom.get("composer_cleared"))

        http_ok = any(x.get("status") == 200 for x in send_xhrs) if send_xhrs else None
        http_err = any(isinstance(x.get("status"), int) and x["status"] >= 400 for x in send_xhrs)
        verified = bool(
            (not http_err)
            and dom_present
            and (http_ok is True or (http_ok is None and composer_cleared))
        )

        # Keep composer clean & focused like `say` / `reply`
        try:
            _focus_chat_composer(chat_cdp, click=True, move_caret_end=True)
        except Exception:
            pass

        # Record send_log + Phase 2 chat_send write fuse
        try:
            with cdpmod.open_db(db_path) as con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS send_log ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_name TEXT, "
                    "sent_at TEXT DEFAULT CURRENT_TIMESTAMP)"
                )
                con.execute("INSERT INTO send_log(chat_name) VALUES(?)", (clean_chat,))
        except Exception:
            pass
        try:
            cdpmod.record_write_fuse_event("chat_send", target_key=clean_chat, db_path=db_path)
        except Exception:
            pass

        rate_limited = False
        cooldown_info = None
        if verified:
            da.mark(
                task_id, note_lkey, "share_note", da.STATUS_CONFIRMED,
                detail="sent_via_chat_followup", db_path=db_path,
            )
            cdpmod.reset_cooldown_streak_on_success(db_path=db_path)
            dc.log_info_event(
                "share_note_confirmed",
                f"task={task_id} target={note_lkey} xhr={len(send_xhrs)}",
                db_path=db_path,
            )
            return {
                "ok": True,
                "sent": True,
                "verified": True,
                "note_applied": True,
                "note_via": "chat_followup",
                "note_reason": "sent_via_chat_followup",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": da.STATUS_CONFIRMED,
                "chat": clean_chat,
                "found_via": opened.get("found_via"),
                "chat_tab_created": bool(ensure_info.get("created", False)),
                "dom_present": dom_present,
                "composer_cleared": composer_cleared,
                "send_xhrs": send_xhrs[:8],
            }

        toast = capture_share_toast(chat_cdp)
        if toast and cdpmod.RATE_LIMIT_MSG_RE.search(toast):
            rate_limited = True
            try:
                cooldown_info = cdpmod.record_rate_limit_cooldown(f"share_note:{toast}", db_path=db_path)
            except Exception:
                pass
        da.mark(
            task_id, note_lkey, "share_note", da.STATUS_UNKNOWN_NEED_AUDIT,
            detail="chat_followup_unverified", db_path=db_path,
        )
        dc.log_info_event(
            "share_note_unknown_need_audit",
            f"task={task_id} target={note_lkey} dom={dom_present} xhr={len(send_xhrs)}",
            db_path=db_path,
        )
        return {
            "ok": False,
            "sent": True,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": "chat_followup_unverified",
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
            "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
            "chat": clean_chat,
            "found_via": opened.get("found_via"),
            "dom_present": dom_present,
            "composer_cleared": composer_cleared,
            "send_xhrs": send_xhrs[:8],
            "toast_text": toast,
            "rate_limited": rate_limited,
            **({"cooldown": cooldown_info} if cooldown_info else {}),
        }
    except Exception as exc:
        if claimed_note:
            try:
                da.mark(
                    task_id,
                    note_lkey,
                    "share_note",
                    da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE,
                    detail=f"exception:{repr(exc)[:180]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        return {
            "ok": False,
            "sent": enter_dispatched,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_exception:{repr(exc)[:140]}",
            "error": repr(exc)[:200],
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
            "ledger_status": (
                da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE
            ) if claimed_note else None,
        }
    finally:
        if chat_cdp is not None:
            chat_cdp.close()


# ---------------------------------------------------------------------------
# Main Share Workflow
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


def run_share(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": "share", "error": str(e), "sent": False}, EXIT_INVALID_ARG

    to_raw = (getattr(args, "to", None) or "").strip()
    to_norm = normalize_recipient_name(to_raw)
    if not to_norm:
        return {
            "ok": False,
            "action": "share",
            "error": "missing_--to_recipient",
            "sent": False,
        }, EXIT_INVALID_ARG

    note_text = getattr(args, "note", None) or ""
    note_ok, note_err = validate_share_note(note_text, send_env_file=send_env_file)
    if not note_ok:
        return {
            "ok": False,
            "action": "share",
            "error": note_err,
            "sent": False,
        }, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {
            "ok": False,
            "action": "share",
            "error": f"invalid_max_attempts:{args.max_attempts}",
            "sent": False,
        }, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {
            "ok": False,
            "action": "share",
            "error": "missing_--task-id_required_for_--send",
            "sent": False,
        }, EXIT_INVALID_ARG

    # 2. Pre-browser Safety Gates (strict on --send, informational only on dry-run)
    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = cdpmod.load_send_env(send_env_file)
    allow_send_env = env.get("SEESTARS_ALLOW_SEND", "0") == "1"
    if not allow_send_env:
        blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "action": "share",
            "dry_run": True,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_BLOCKED_GATE

    whitelist_info = check_recipient_whitelist(to_norm, db_path=db_path)
    if not whitelist_info["allowed"]:
        blocked_by.append(f"chat_not_in_whitelist:{to_norm}")
    if want_send and not whitelist_info["allowed"]:
        return {
            "ok": False,
            "action": "share",
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_whitelist",
            "blocked_by": [f"chat_not_in_whitelist:{to_norm}"],
            "whitelist": whitelist_info,
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env and whitelist_info["allowed"])

    fsm_state = cdpmod.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": "share",
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_CAPTCHA_OR_AUTH

    if real_send:
        early_guard = cdpmod.evaluate_write_safety_guards(
            "share",
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "action": "share",
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "aweme_id": expected_id,
                "to": to_norm,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 3. Early ledger pre-check when both task_id & expected_id are known
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target_key = resolve_share_ledger_key(expected_id, to_norm) if expected_id else ""
    if task_id and expected_id:
        if real_send:
            da.init_schema(db_path)
        existing_row = (
            da.get_action(task_id, ledger_target_key, "share", db_path=db_path)
            if db_path.exists()
            else None
        )
        ledger_precheck = dc.evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "action": "share",
                    "dry_run": False,
                    "skipped": True,
                    "already_confirmed": True,
                    "clicked": False,
                    "sent": False,
                    "aweme_id": expected_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": "share",
                    "ledger_status": da.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": "share",
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": "share",
                    "ledger_precheck": ledger_precheck,
                    "hint": "SENDING/UNKNOWN_NEED_AUDIT never auto-retries; pass --audit-retry only after auditing /chat.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 4. Connect to work Tab and execute browser workflow (strict dual-Tab isolation)
    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ShareNetworkCapture()
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_SHARE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(getattr(args, "no_park", False))}
    popover_opened = False
    popover_closed_already = False
    tags_cleared = False
    work_parked_already = False
    work_cdp_closed = False
    claimed_row = False
    click_dispatched = False
    trigger_nonce: Optional[str] = None
    btn_nonce: Optional[str] = None
    aweme_id = expected_id or ""
    result_payload: Dict[str, Any] = {"ok": False, "action": "share", "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = "share"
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
                if extract_aweme_id(cur_tab_url) == expected_id:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False

        cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for page hydration (visible share trigger on /video/ or /note/ or /article/)
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("share_hydrate", f"target={aweme_id or raw_target} to={to_norm}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = cdp.eval_js(f"""(() => {{
                    const nodes = [...document.querySelectorAll('[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]')];
                    return nodes.some(el => {{
                        const cs = getComputedStyle(el);
                        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) return false;
                        const r = el.getBoundingClientRect();
                        return r.width >= {TRIGGER_MIN_SIZE} && r.height >= {TRIGGER_MIN_SIZE};
                    }});
                }})()""", timeout=4.0)
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = cdpmod.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.45)
        net.collect(cdp)

        # 5. Safety check (captcha / login / unavailable)
        safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                safety = cdpmod.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.45)
                    cdp.pump_events(0.20)
                    net.collect(cdp)
                    continue
                raise

        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            dc.log_safety_pause(f"share_{reason}", f"target={raw_target} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "to": to_norm,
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
                "to": to_norm,
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 6. URL drift check & short-URL aweme_id resolution
        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_id = extract_aweme_id(cur_url)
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
            ledger_target_key = resolve_share_ledger_key(aweme_id, to_norm)
            if task_id:
                if real_send:
                    da.init_schema(db_path)
                existing_row = (
                    da.get_action(task_id, ledger_target_key, "share", db_path=db_path)
                    if db_path.exists()
                    else None
                )
                ledger_precheck = dc.evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "skipped": True,
                            "already_confirmed": True,
                            "clicked": False,
                            "sent": False,
                            "aweme_id": aweme_id,
                            "to": to_norm,
                            "task_id": task_id,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": "share",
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
                            "to": to_norm,
                            "task_id": task_id,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": "share",
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        # Full Phase 2 safety guards BEFORE any hover/click on real --send
        if real_send:
            write_guard = cdpmod.evaluate_write_safety_guards(
                "share",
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
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 7. Pause playback & detect page type
        playback = cdpmod.read_and_stop_playback(cdp)
        page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))

        # 8. Locate & safely position share trigger (upward-opening clipping guard!)
        trigger_loc = locate_and_prepare_share_trigger(cdp, page_type=page_type, expected_aweme_id=aweme_id)
        if not trigger_loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp, "share_trigger_not_found", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_trigger_not_found",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "trigger_locate": trigger_loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code
        trigger_nonce = trigger_loc.get("target_nonce")

        trig_occ = trigger_loc.get("occlusion") or {}
        if not trig_occ.get("ok"):
            occ_safety = cdpmod.check_safety(cdp)
            if trig_occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if trig_occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                dc.log_safety_pause(f"share_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "trigger_locate": trigger_loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp, "share_trigger_occluded",
                hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": trig_occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_trigger_occluded",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "trigger_locate": trigger_loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 9. Open Share Popover via Hover (with self-healing upward clipping recovery if top < 0)
        pop_open = open_share_popover_via_hover(cdp, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=budget)
        popover_opened = bool(pop_open.get("open"))
        if not popover_opened:
            pop_safety = cdpmod.check_safety(cdp)
            if pop_safety["captcha_detected"] or pop_safety["login_expired"]:
                reason = "captcha_detected" if pop_safety["captcha_detected"] else "login_expired"
                dc.log_safety_pause(f"share_hover_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "safety": pop_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp, "share_popover_not_mounted", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_popover_not_mounted",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "trigger_locate": trigger_loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Self-heal if popover clipped above viewport (top < -4) on /video/
        if (pop_open.get("clipping") or {}).get("clipped_top") and page_type != "note":
            overflow = float((pop_open.get("clipping") or {}).get("top_overflow_px") or 100.0)
            close_share_popover(cdp, timeout=1.0)
            popover_opened = False
            cdp.eval_js(f"""(() => {{
                const sc = document.querySelector('.parent-route-container.route-scroll-container');
                const delta = -({overflow + 24.0});
                if (sc && sc.scrollHeight > sc.clientHeight + 4) {{
                    sc.scrollTop = Math.max(0, sc.scrollTop + delta);
                }} else {{
                    window.scrollBy(0, delta);
                }}
                return true;
            }})()""", timeout=4.0)
            time.sleep(0.25)
            cdpmod.clear_element_tag(cdp, trigger_nonce)
            trigger_nonce = None
            trigger_loc = locate_and_prepare_share_trigger(cdp, page_type=page_type, expected_aweme_id=aweme_id)
            if trigger_loc.get("found"):
                trigger_nonce = trigger_loc.get("target_nonce")
                pop_open = open_share_popover_via_hover(cdp, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=budget)
                popover_opened = bool(pop_open.get("open"))
            if not popover_opened:
                diag = cdpmod.capture_failure_diag(
                    cdp, "share_popover_not_mounted_after_reposition", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "share_popover_not_mounted",
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "page_type": page_type,
                    "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"},
                    **diag,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        popover_snap = pop_open.get("snapshot") or {}

        # 10. Lookup recipient in currently rendered rows, else search in popover input
        found_via = "initial_list"
        match_res = select_share_recipient_candidate(popover_snap.get("rows") or [], to_norm)
        exact_ambiguous = bool(match_res.get("ambiguous") and match_res.get("match_type") is not None)
        if not match_res.get("found") and not exact_ambiguous:
            found_via = "search"
            search_res = search_recipient_in_popover(cdp, net, to_norm, timeout=2.5)
            if not search_res.get("ok"):
                diag = cdpmod.capture_failure_diag(
                    cdp, "share_search_failed",
                    hint={"aweme_id": aweme_id, "to": to_norm, "err": search_res.get("error", "")},
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": search_res.get("error") or "share_search_failed",
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "page_type": page_type,
                    "popover_clipping": pop_open.get("clipping"),
                    "search": search_res,
                    **diag,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            popover_snap = search_res.get("snapshot") or popover_snap
            match_res = search_res.get("match") or match_res

        if not match_res.get("found"):
            err_name = "ambiguous_recipient" if match_res.get("ambiguous") else "recipient_not_found"
            diag = cdpmod.capture_failure_diag(
                cdp, err_name,
                hint={"aweme_id": aweme_id, "to": to_norm, "candidates": match_res.get("candidates", [])[:4]},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": err_name,
                "reason": match_res.get("reason"),
                "candidates": match_res.get("candidates", []),
                "found_via": found_via,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "popover_clipping": pop_open.get("clipping"),
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        matched_row = match_res["matched"]
        recipient_summary = {
            "name": matched_row.get("name"),
            "match_type": match_res.get("match_type"),
            "found_via": found_via,
            "is_group": matched_row.get("is_group"),
            "button_text": matched_row.get("button_text"),
            "already_shared": bool(matched_row.get("already_shared")),
        }

        # 11. Tag recipient's '分享' button & verify rect + strict occlusion
        btn_loc = tag_and_prepare_recipient_share_button(cdp, matched_row)
        if not btn_loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp, "share_button_not_found", hint={"aweme_id": aweme_id, "to": to_norm}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_button_not_found",
                "reason": btn_loc.get("reason"),
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "recipient": recipient_summary,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code
        btn_nonce = btn_loc.get("target_nonce")

        btn_occ = btn_loc.get("occlusion") or {}
        if not btn_occ.get("ok"):
            occ_safety = cdpmod.check_safety(cdp)
            if btn_occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if btn_occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                dc.log_safety_pause(f"share_btn_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "recipient": recipient_summary,
                    "button_locate": btn_loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp, "share_button_occluded",
                hint={"aweme_id": aweme_id, "to": to_norm, "hit_tag": btn_occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_button_occluded",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "recipient": recipient_summary,
                "button_locate": btn_loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 12. DRY-RUN EXIT BOUNDARY (ZERO send clicks, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            close_info = close_share_popover(cdp)
            popover_closed_already = True
            has_note_input = bool(popover_snap.get("has_note_input"))
            if not note_text:
                note_via = None
                note_reason = "no_note_provided"
            elif has_note_input:
                note_via = "share_modal"
                note_reason = "dry_run_not_sent"
            else:
                note_via = "chat_followup"
                note_reason = "dry_run_would_send_via_chat_followup"
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "sent": False,
                "clicked": False,
                "would_click": not bool(btn_loc.get("already_shared")),
                "blocked_by": blocked_by,
                "whitelist": whitelist_info,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key or resolve_share_ledger_key(aweme_id, to_norm),
                "ledger_action_type": "share",
                "ledger_precheck": ledger_precheck,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"},
                "popover": {
                    "open": True,
                    "clipping": pop_open.get("clipping"),
                    "spotlight_xhr_captured": pop_open.get("spotlight_xhr_captured"),
                    "has_note_input": has_note_input,
                    "row_count": popover_snap.get("row_count", 0),
                    "closed": bool(close_info["closed"]),
                },
                "popover_closed": bool(close_info["closed"]),
                "recipient": recipient_summary,
                "button_locate": {k: v for k, v in btn_loc.items() if k != "target_nonce"},
                "note_requested": note_text or None,
                "note_applied": False,
                "note_via": note_via,
                "note_reason": note_reason,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 13. REAL SEND PATH
        # 13A. Already shared in current popover session (e.g. --reuse-if-loaded) -> zero click, mark CONFIRMED
        if btn_loc.get("already_shared"):
            da.mark(
                task_id,
                ledger_target_key,
                "share",
                da.STATUS_CONFIRMED,
                detail="already_shared_in_popover",
                upsert=True,
                db_path=db_path,
            )
            close_info = close_share_popover(cdp)
            popover_closed_already = True
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "ledger_action_type": "share",
                "ledger_status": da.STATUS_CONFIRMED,
                "recipient": recipient_summary,
                "popover_closed": close_info["closed"],
            }, EXIT_OK)
            return result_payload, result_code

        # 13B. Explicit --audit-retry release from SENDING / UNKNOWN_NEED_AUDIT
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                ledger_target_key,
                "share",
                audit_detail="explicit_audit_retry_row_not_shared",
                db_path=db_path,
            )

        # 13C. Atomic claim -> SENDING
        claim_res = da.claim(
            task_id,
            ledger_target_key,
            "share",
            detail=f"sharing_to:{to_norm[:40]}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            close_info = close_share_popover(cdp)
            popover_closed_already = True
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "popover_closed": bool(close_info["closed"]),
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        time.sleep(random.uniform(0.25, 0.55))

        # Final pre-click safety & drift check
        pre_safety = cdpmod.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, ledger_target_key, "share", da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            dc.log_safety_pause(f"share_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre) != aweme_id:
            da.mark(task_id, ledger_target_key, "share", da.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": extract_aweme_id(cur_url_pre),
                "url": cur_url_pre,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 13D. Arm Network capture & perform SINGLE click on recipient's '分享' button
        cdp.events.clear()
        net.reset_send()
        cdp.bring_to_front()
        time.sleep(0.05)
        click_dispatched = True
        bpt = btn_loc["click_point"]
        btn_data_userid = str(
            btn_loc.get("data_userid")
            or matched_row.get("data_userid")
            or matched_row.get("uid")
            or ""
        ).strip()
        matched_name = str(matched_row.get("name") or to_norm)
        click_ts = time.time()
        cdp.human_click(bpt["x"], bpt["y"])

        # 13E. Double-verification wait loop (starts immediately so transient '分享成功' toast is caught!)
        modal_checked = False
        modal_info: Dict[str, Any] = {
            "modal_found": False,
            "note_applied": False,
            "note_reason": "popover_has_no_note_input" if note_text else "no_note_provided",
            "confirm_clicked": False,
        }
        send_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        dom_flipped = False
        btn_post_state: Dict[str, Any] = {}
        wait_dl = time.time() + budget.cap_timeout(5.0, floor_s=1.5)
        got_xhr_ts: Optional[float] = None

        while time.time() < wait_dl:
            cdp.pump_events(0.15)
            net.collect(cdp, include_unfinished_send=(time.time() > wait_dl - 1.0))
            latest = net.pick_best_send_response()
            if latest is not None:
                send_res = latest
                eff_code = send_res.get("effective_status_code")
                http_st = send_res.get("http_status")
                is_reject = (
                    (send_res.get("parse_ok") and eff_code is not None and eff_code != 0)
                    or (isinstance(http_st, int) and 400 <= http_st < 500)
                )
                if is_reject:
                    time.sleep(0.30)
                    toast_text = capture_share_toast(cdp) or toast_text
                    break
                if http_st == 200 and (eff_code == 0 or send_res.get("binary_ok") or send_res.get("body_evicted_binary")):
                    if got_xhr_ts is None:
                        got_xhr_ts = time.time()

            btn_post_state = read_share_button_post_state(
                cdp, btn_nonce, data_userid=btn_data_userid, recipient_name=matched_name,
            )
            if btn_post_state.get("flipped"):
                dom_flipped = True

            cur_toast = capture_share_toast(cdp)
            if cur_toast:
                toast_text = cur_toast

            pos_toast = bool(toast_text and POSITIVE_SHARE_TOAST_RE.search(toast_text) and not NEGATIVE_SHARE_TOAST_RE.search(toast_text))
            neg_toast = bool(toast_text and NEGATIVE_SHARE_TOAST_RE.search(toast_text))

            # Lazily probe for a secondary confirm/note modal only if no immediate send signal appeared
            if not modal_checked and not dom_flipped and not pos_toast and send_res is None and (time.time() - click_ts) >= 0.35:
                modal_checked = True
                modal_info = maybe_handle_secondary_share_modal(cdp, note=note_text)

            if send_res and send_res.get("http_status") == 200 and (
                send_res.get("effective_status_code") == 0
                or send_res.get("binary_ok")
                or (send_res.get("body_evicted_binary") and dom_flipped and pos_toast)
            ) and (dom_flipped or pos_toast):
                break
            if got_xhr_ts is not None and (time.time() - got_xhr_ts >= 1.5):
                break
            if neg_toast and send_res is None:
                break
            if dom_flipped and pos_toast and (time.time() > wait_dl - 3.2):
                break

        # Final collect & safety/drift read-back
        net.collect(cdp, include_unfinished_send=True)
        best_final = net.pick_best_send_response()
        if best_final is not None:
            send_res = best_final
        if not dom_flipped:
            btn_post_state = read_share_button_post_state(
                cdp, btn_nonce, data_userid=btn_data_userid, recipient_name=matched_name,
            )
            dom_flipped = bool(btn_post_state.get("flipped"))
        if not toast_text:
            toast_text = capture_share_toast(cdp)

        post_safety = cdpmod.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (extract_aweme_id(post_url) != aweme_id)

        outcome = classify_share_outcome(
            send_res=send_res,
            send_failures=net.send_failures,
            dom_flipped=dom_flipped,
            toast_text=toast_text,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
        )

        # Persist ledger status & update Phase 2 cooldown / write fuse
        da.mark(
            task_id,
            ledger_target_key,
            "share",
            outcome["ledger_status"],
            cid=outcome.get("msg_id"),
            detail=outcome["reason"],
            db_path=db_path,
        )
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = cdpmod.record_rate_limit_cooldown(
                    f"share:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        if outcome["ledger_status"] == da.STATUS_CONFIRMED:
            try:
                cdpmod.record_write_fuse_event("share", target_key=ledger_target_key, db_path=db_path)
            except Exception:
                pass
            if outcome.get("ok"):
                cdpmod.reset_cooldown_streak_on_success(db_path=db_path)

        if outcome["pause_for_human"]:
            dc.log_safety_pause(
                f"share_submit_{outcome['reason']}",
                f"target={ledger_target_key} task={task_id}",
                db_path=db_path,
            )
        else:
            dc.log_info_event(
                f"share_{outcome['ledger_status'].lower()}",
                f"task={task_id} target={ledger_target_key} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        close_info = close_share_popover(cdp)
        popover_closed_already = True

        # Option A: if share card is CONFIRMED and --note was requested (not already applied in modal),
        # park & close work Tab FIRST to preserve strict dual-tab isolation & Pi RAM, then follow up
        # on the dedicated /chat Tab.
        note_applied = bool(modal_info.get("note_applied", False))
        note_via: Optional[str] = "share_modal" if note_applied else None
        note_reason: Optional[str] = modal_info.get("note_reason") if note_applied else ("no_note_provided" if not note_text else None)
        note_followup: Optional[Dict[str, Any]] = None
        final_ok = bool(outcome["ok"])
        final_exit_code = int(outcome["exit_code"])
        final_warning = outcome.get("warning")

        if note_text and not note_applied:
            if outcome["ledger_status"] == da.STATUS_CONFIRMED and not outcome["pause_for_human"]:
                for _nonce in (btn_nonce, trigger_nonce):
                    if _nonce:
                        cdpmod.clear_element_tag(cdp, _nonce)
                tags_cleared = True
                if not getattr(args, "no_park", False):
                    try:
                        park_info = park_work_and_refocus_chat(cdp, cdp.target_id, db_path=db_path)
                    except Exception as pe:
                        park_info = {"parked": False, "error": repr(pe)[:160]}
                    work_parked_already = True
                cdp.close()
                work_cdp_closed = True

                note_followup = send_share_note_via_chat_tab(
                    chat_name=to_norm,
                    note_text=note_text,
                    aweme_id=aweme_id,
                    task_id=task_id,
                    db_path=db_path,
                    send_env_file=send_env_file,
                )
                note_applied = bool(note_followup.get("note_applied"))
                note_via = note_followup.get("note_via") or "chat_followup"
                note_reason = note_followup.get("note_reason")
                if note_followup.get("pause_for_human"):
                    final_ok = False
                    final_exit_code = EXIT_CAPTCHA_OR_AUTH
                    final_warning = "share_card_confirmed_but_chat_note_paused_for_human"
                elif not note_applied:
                    final_warning = "share_card_confirmed_but_note_failed"
            else:
                note_via = None
                note_reason = "skipped_share_card_not_confirmed"

        _set_result({
            "ok": final_ok,
            "dry_run": False,
            "status": "shared" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "clicked": True,
            "sent": True,
            "aweme_id": aweme_id,
            "to": to_norm,
            "task_id": task_id,
            "ledger_target": ledger_target_key,
            "ledger_action_type": "share",
            "ledger_status": outcome["ledger_status"],
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "msg_id": outcome.get("msg_id"),
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "toast_confirmed": outcome["toast_confirmed"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            **({"warning": final_warning} if final_warning else {}),
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "note_requested": note_text or None,
            "note_applied": note_applied,
            "note_via": note_via,
            "note_reason": note_reason,
            **({"note_followup": note_followup} if note_followup is not None else {}),
            "secondary_modal": modal_info,
            "recipient": recipient_summary,
            "button_post_state": btn_post_state,
            "popover_closed": close_info["closed"],
            "claim": claim_res,
            "send_xhr": send_res,
            "send_requests": net.send_requests,
            "send_failures": net.send_failures,
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, final_exit_code)
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and ledger_target_key:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    ledger_target_key,
                    "share",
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
            "to": to_norm,
            "task_id": task_id,
            "ledger_target": ledger_target_key or None,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if popover_opened and not popover_closed_already and not work_cdp_closed:
            try:
                close_info = close_share_popover(cdp, timeout=1.5)
                result_payload["popover_closed"] = bool(close_info.get("closed"))
            except Exception:
                result_payload["popover_closed"] = False
        if not tags_cleared and not work_cdp_closed:
            for _nonce in (btn_nonce, trigger_nonce):
                if _nonce:
                    cdpmod.clear_element_tag(cdp, _nonce)
        if not work_parked_already and not getattr(args, "no_park", False) and not work_cdp_closed:
            try:
                park_info = park_work_and_refocus_chat(cdp, cdp.target_id, db_path=db_path)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        if not work_cdp_closed:
            cdp.close()


# ---------------------------------------------------------------------------
# CLI Registration (shared by `douyin-ctl.py share` and standalone CLI)
# ---------------------------------------------------------------------------

def add_share_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /video/ /note/ /article/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--to", default="", help="目标好友或群聊名称（--send 时必须在 allowed_chats 白名单内）")
    parser.add_argument("--note", default="", help="可选附言（前置敏感词检查；若抖音分享浮层无附言框，卡片 CONFIRMED 后自动切至 /chat Tab 补发附言）")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（action_type=share；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env、白名单、账号锁、冷却、熔断与账本门禁）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练悬停浮层与精确匹配收件人，零点击、零写账本（默认行为）")

    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="显式释放 SENDING/UNKNOWN_NEED_AUDIT 为 FAILED_DEFINITE 并尝试补发（仅在只读审计 /chat 后使用）",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_SHARE_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_SHARE_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument(
        "--screenshot",
        default=DEFAULT_DRYRUN_SHOT,
        help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）",
    )
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_share(args: argparse.Namespace) -> None:
    # Fast-fail static validation before waiting on flock
    try:
        raw_target = _resolve_target_arg(args)
        parse_target(raw_target, args.type)
    except ValueError as e:
        print(json.dumps({"ok": False, "action": "share", "error": str(e), "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not normalize_recipient_name(getattr(args, "to", "") or ""):
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--to_recipient", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    note_ok, note_err = validate_share_note(getattr(args, "note", "") or "")
    if not note_ok:
        print(json.dumps({"ok": False, "action": "share", "error": note_err, "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
            owner="share",
        )

    result, exit_code = run_share(args)
    print(json.dumps(cdpmod.sanitize_surrogates(result), ensure_ascii=False))
    sys.exit(exit_code)


def register_share_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "share",
        help="站内分享作品卡片给好友/群聊（work Tab + 悬停浮层防裁剪 + 白名单/熔断/账本幂等，默认 dry-run）",
    )
    add_share_arguments(p)
    p.set_defaults(fn=cmd_share)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic in-app share card CLI (default dry-run; explicit --send required)"
    )
    add_share_arguments(parser)
    args = parser.parse_args()
    cmd_share(args)


if __name__ == "__main__":
    main()
