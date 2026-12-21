#!/opt/seestars/venv/bin/python
"""
douyin_comment.py — 抖音作品评论原子执行模块（被 douyin-ctl.py comment 薄封装调用，也可独立执行）

核心保障：
  1. 默认安全演练（dry-run）：必须显式传 --send 且 /var/lib/seestars/send.env 中
     SEESTARS_ALLOW_SEND=1 才真实提交；--dry-run 与 --send 互斥，不传参数默认 dry-run。
  2. 统一互斥锁兼容：检测是否已在 /opt/seestars/bin/run-with-lock.sh 保护下（比对
     patrol.lock.meta 持锁 PID 与祖先进程链，绝不自死锁）；未套锁且未传 --no-lock 时
     自动经 run-with-lock.sh --wait 排队拿锁。
  3. 双 Tab 隔离与停泊：强制在 work Tab 操作，代码层硬拦截对 chat Tab 的非 /chat 导航
     与对 work Tab 的 /chat 导航；finally 默认停播、停泊 work 至 about:blank、清理多余
     非 chat Tab 并切回 chat Tab 前台焦点。
  4. 6 步输入框定位与 Draft.js 三信号就绪：
     - 先读状态再停播/关连播（防播放按钮反转与连播漂移）
     - /note/ 语义点击「评论(N)」Tab；/video/ 滚动触发评论区加载
     - 语义优先（feed-active-video #merge-all-comment-container > #merge-all-comment-container
       > #comment-input-container > .comment-input-container > 兜底）+ 几何过滤
       （w>=120 && 24<=h<=200，精准过滤 0x0 隐藏副本与 10x258 收起态抽屉竖条）
     - scrollIntoView({block:'center'}) + elementFromPoint 避让 #douyin-header 与弹窗遮挡
     - 点击左侧文本区（避开 .commentInput-right-ct 图标区）
     - 轮询 Draft.js 懒挂载三信号（.comment-input-container-focus +
       .public-DraftEditor-content[contenteditable="true"] + activeElement 落入编辑器内）
     - Input.insertText 后只回读 .public-DraftEditor-content.innerText 验真
  5. 幂等账本与双验真：
     - 接入 douyin_actions.py（state.db），发送前评论区查重（--dedupe any|same-text|off）
     - claim() 返回 can_send=false 一律拒绝发送；UNKNOWN_NEED_AUDIT / SENDING 绝不自动重试，
       仅在显式 --audit-retry 且只读审计确认远端不存在时释放补发
     - 提交监听 POST /aweme/v1/web/comment/publish 回执（status_code + comment.cid）+
       可见 [data-e2e="comment-list"] 回读双验真，精准落盘 CONFIRMED(cid) /
       FAILED_DEFINITE / UNKNOWN_NEED_AUDIT。
  6. 绝对安全红线：
     - 绝不点击主站「一键登录」弹窗
     - 验证码/掉登立即停手，写 PAUSED_FOR_HUMAN 并返回退出码 3
     - 关键节点多点校验 URL aweme_id 漂移，漂移立即中止（退出码 4）
     - 敏感词前置硬拦截（退出码 2）

退出码约定：
  0  - 成功（--send 已 CONFIRMED，或 dry-run 验真通过，或已确认/查重安全跳过）
  1  - 运行时 / CDP 异常
  2  - 参数非法、拒绝 /chat URL、标志冲突或命中敏感词
  3  - 检测到验证码 / 安全验证 / 登录失效 / FSM 处于 PAUSED_FOR_HUMAN（批量脚本应立即熔断）
  4  - 明确非验证码失败（URL 漂移、作品不可见、定位/遮挡失败、三信号超时、文本验真失败、publish API 明确拒发）
  5  - 被安全闸或账本状态拦截（send.env 未放行、blocked_by_SENDING / UNKNOWN_NEED_AUDIT、达到 max_attempts、审计不可靠拒发）
  6  - UNKNOWN_NEED_AUDIT（已按 Enter 但 XHR 回执与 DOM 回读均未确认，严禁自动重试，需先只读审计）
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
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import websocket

# Ensure sibling modules in /opt/seestars/bin (e.g. douyin_actions) are importable
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402

CDP_HTTP = "http://127.0.0.1:9222"
WORK_PARK_URL = "about:blank"
LOCK_WRAPPER = "/opt/seestars/bin/run-with-lock.sh"
DEFAULT_LOCKFILE = "/var/lib/seestars/patrol.lock"
STATE_DB = Path("/var/lib/seestars/state.db")
SEND_ENV_FILE = Path("/var/lib/seestars/send.env")
DEFAULT_DRYRUN_SHOT = "/tmp/douyin-comment-dryrun.jpg"

EXIT_OK = 0
EXIT_RUNTIME_ERR = 1
EXIT_INVALID_ARG = 2
EXIT_CAPTCHA_OR_AUTH = 3
EXIT_FAILED_DEFINITE = 4
EXIT_BLOCKED_GATE = 5
EXIT_UNKNOWN_AUDIT = 6

MAX_COMMENT_CHARS = 500
INPUT_MIN_WIDTH = 120.0
INPUT_MIN_HEIGHT = 24.0
INPUT_MAX_HEIGHT = 200.0
HEADER_SAFE_TOP = 72.0

PUBLISH_URL_RE = re.compile(r"/aweme/v1/web/comment/publish/?(?:\?|$)")
COMMENT_LIST_URL_RE = re.compile(r"/aweme/v1/web/comment/list/?(?:\?|$)")
AWEME_DETAIL_URL_RE = re.compile(r"/aweme/v1/web/aweme/detail/?(?:\?|$)")

SENSITIVE_PATTERNS = [
    r"100\.\d{1,3}\.\d{1,3}\.\d{1,3}",   # Tailscale IPs
    r"(?:172\.(?:1[6-9]|2\d|3[0-1]))\.\d{1,3}\.\d{1,3}",
    r"(?:192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}",
    r"/var/lib/|/etc/|/home/[a-zA-Z0-9._-]+|/Users/[a-zA-Z0-9._-]+",
    r"ssh-(?:rsa|ed25519)|tskey-|ghp_|sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}",
    r"\b(?:password|passwd|密码)\s*[:=：]\s*\S+",
]

CAPTCHA_MSG_RE = re.compile(r"验证|安全校验|滑块|风控|频繁操作请验证")


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Auto-Wrapping (run-with-lock.sh compatible)
# ---------------------------------------------------------------------------

def _get_ancestor_pids() -> set:
    pids = set()
    pid = os.getpid()
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        pids.add(pid)
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                break
            fields = stat_text[rparen + 2:].split()
            pid = int(fields[1])
        except Exception:
            break
    return pids


def _already_under_lock(
    lockfile: Optional[str] = None,
    ancestor_pids: Optional[set] = None,
) -> bool:
    if os.environ.get("DOUYIN_COMMENT_LOCKED") == "1":
        return True
    lf = lockfile or os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE)
    meta_path = Path(f"{lf}.meta")
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        holder_pid = int(meta.get("pid", -1))
        ancestors = ancestor_pids if ancestor_pids is not None else _get_ancestor_pids()
        return holder_pid in ancestors
    except Exception:
        return False


def _maybe_reexec_with_lock(
    lock_wait: float,
    lock_timeout: float,
    owner: str = "comment",
) -> None:
    if _already_under_lock():
        return
    if not os.path.exists(LOCK_WRAPPER):
        return
    env = os.environ.copy()
    env["DOUYIN_COMMENT_LOCKED"] = "1"
    entry_script = os.path.abspath(sys.argv[0])
    cmd = [
        LOCK_WRAPPER,
        "--wait", str(lock_wait),
        "--timeout", str(lock_timeout),
        "--owner", owner,
        "--",
        sys.executable,
        entry_script,
        *sys.argv[1:],
    ]
    os.execve(LOCK_WRAPPER, cmd, env)


# ---------------------------------------------------------------------------
# Pure Helper Functions (URL, Text, Geometry, Signals, Dedupe, Ledger, Outcome)
# ---------------------------------------------------------------------------

def is_chat_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host != "douyin.com" and not host.endswith(".douyin.com"):
        return False
    path = parsed.path or ""
    return path == "/chat" or path.startswith("/chat/")


def extract_aweme_id(text: str) -> Optional[str]:
    if not text:
        return None
    s = text.strip()
    if re.fullmatch(r"\d{10,25}", s):
        return s
    for pat in (
        r"/(?:note|video|slides)/(\d{10,25})",
        r"[?&](?:modal_id|aweme_id|item_id)=(\d{10,25})",
    ):
        m = re.search(pat, s)
        if m:
            return m.group(1)
    return None


def parse_target(target: str, work_type: str = "auto") -> Tuple[str, Optional[str], str]:
    """
    Parse target (bare aweme_id or Douyin URL) into (canonical_url, expected_aweme_id, type_hint).
    Raises ValueError on /chat URLs, non-Douyin URLs, or malformed input.
    """
    if work_type not in ("auto", "note", "video"):
        raise ValueError(f"invalid_work_type:{work_type}")
    raw = (target or "").strip()
    if not raw:
        raise ValueError("empty_target")
    if is_chat_url(raw):
        raise ValueError("refused_chat_url_on_work_tab")

    if re.fullmatch(r"\d{10,25}", raw):
        path_kind = "note" if work_type == "note" else "video"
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
        if work_type in ("note", "video"):
            return f"https://www.douyin.com/{work_type}/{aweme_id}", aweme_id, work_type
        if re.search(r"/(?:note|slides)/\d{10,25}", path):
            return f"https://www.douyin.com/note/{aweme_id}", aweme_id, "note"
        if re.search(r"/video/\d{10,25}", path):
            return f"https://www.douyin.com/video/{aweme_id}", aweme_id, "video"
        # e.g. ?modal_id=<id> on /jingxuan or /user/... -> canonicalize to /video/<id> (Douyin auto-handles notes)
        return f"https://www.douyin.com/video/{aweme_id}", aweme_id, "auto"

    raise ValueError(f"cannot_extract_aweme_id:{raw}")


def normalize_comment_text(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def validate_comment_text(text: str) -> Tuple[bool, Optional[str]]:
    if text is None or not normalize_comment_text(text):
        return False, "empty_comment_text"
    if len(text) > MAX_COMMENT_CHARS:
        return False, f"comment_text_too_long:{len(text)}>{MAX_COMMENT_CHARS}"
    for pat in SENSITIVE_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return False, "sensitive_content_matched"
    return True, None


def select_comment_input_candidate(
    candidates: List[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Semantic-priority + geometry-filtered selector for Douyin .comment-input-inner-container.

    Filters out:
      - hidden/0x0 duplicates (e.g. /note/ hidden lower-panel copy)
      - collapsed drawer vertical strips (e.g. 10x258 strip on feed/modal)
      - display:none / visibility:hidden / opacity:0 / pointer-events:none
      - mismatched feed-active-video data-e2e-vid (isolates adjacent Swiper items)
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

        # Semantic priority tier (lower = stronger semantic anchor)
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

    # Ensure strictly inside box even for narrow widths
    click_x = max(x + 12.0, min(click_x, x + max(12.0, w - 12.0)))
    click_y = y + h / 2.0
    return {
        "x": round(click_x, 1),
        "y": round(click_y, 1),
        "offset_x": round(click_x - x, 1),
    }


def check_three_signals(state: Optional[Dict[str, Any]]) -> bool:
    if not state:
        return False
    return bool(
        state.get("focus_class")
        and state.get("draft_mounted")
        and state.get("active_focused")
    )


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


def _merge_xhr_and_dom_comments(
    xhr_comments: List[Dict[str, Any]],
    dom_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Merge XHR comments (carrying cid) with visible DOM items without double-counting.
    Handles emoji <img> stripping in DOM innerText (e.g. DOM '示例账号' vs XHR '示例账号🐙').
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
    # Handle short comments (e.g. "？") where DOM joins lines as "？ 11小时前·某地 0"
    if c_norm.startswith(t_norm + " ") or t_norm.startswith(c_norm + " "):
        return True
    return False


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
        author_hit = bool(
            author_key
            and (
                author_key in c_author.lower()
                or (c.get("source") == "dom" and c_raw and author_key in c_raw.lower())
            )
        )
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
    Pure state-machine pre-check aligned with douyin_actions.py rules.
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

    if status == da.STATUS_CONFIRMED:
        return {
            "action": "skip_confirmed",
            "would_can_send": False,
            "current_status": status,
            "attempt_count": attempts,
            "cid": cid,
            "reason": "blocked_by_CONFIRMED",
        }

    if status in (da.STATUS_SENDING, da.STATUS_UNKNOWN_NEED_AUDIT):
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

    if status == da.STATUS_FAILED_DEFINITE:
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

    if status == da.STATUS_PENDING:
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


def parse_publish_payload(payload: Any, http_status: int) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {
            "http_status": http_status,
            "status_code": None,
            "status_msg": "",
            "cid": "",
            "aweme_id": "",
            "is_captcha_error": False,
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
    is_captcha_err = bool(status_code not in (None, 0) and CAPTCHA_MSG_RE.search(status_msg))
    is_rate_limit = bool(
        status_code in cdpmod.RATE_LIMIT_ERROR_CODES
        or (status_code not in (None, 0) and cdpmod.RATE_LIMIT_MSG_RE.search(status_msg))
    )
    return {
        "http_status": http_status,
        "status_code": status_code,
        "status_msg": status_msg[:160],
        "cid": cid,
        "aweme_id": aweme_id,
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
) -> Dict[str, Any]:
    """
    Combine POST /aweme/v1/web/comment/publish receipt + visible comment-list DOM read-back
    into deterministic ledger status & exit code.
    """
    http_status = (publish_res or {}).get("http_status")
    status_code = (publish_res or {}).get("status_code")
    status_msg = (publish_res or {}).get("status_msg") or ""
    cid = (publish_res or {}).get("cid") or ""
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
        pause = bool(post_captcha or post_login_expired or is_captcha_err)
        if status_code not in (None, 0):
            reason = f"publish_rejected:code={status_code}:{status_msg[:80]}"
        else:
            reason = f"publish_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "cid": None,
            "xhr_confirmed": False,
            "dom_confirmed": dom_confirmed,
            "dual_verified": False,
            "rate_limited": is_rate_limit,
            "pause_for_human": pause,
            "reason": reason,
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
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "cid": cid or None,
            "xhr_confirmed": xhr_confirmed,
            "dom_confirmed": dom_confirmed,
            "dual_verified": dual_verified,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
        }

    if post_captcha or post_login_expired:
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "cid": None,
            "xhr_confirmed": False,
            "dom_confirmed": False,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": "captcha_after_submit" if post_captcha else "login_expired_after_submit",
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

    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "cid": None,
        "xhr_confirmed": False,
        "dom_confirmed": False,
        "dual_verified": False,
        "pause_for_human": False,
        "reason": "+".join(reason_parts),
    }


# ---------------------------------------------------------------------------
# Environment & State DB Helpers
# ---------------------------------------------------------------------------

def load_send_env(env_file: Path = SEND_ENV_FILE) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def db_get_state(key: str, default: str = "", db_path: Path = STATE_DB) -> str:
    if not db_path.exists():
        return default
    try:
        con = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT value FROM patrol_state WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default
        finally:
            con.close()
    except Exception:
        return default


def log_safety_pause(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not db_path.exists():
        return
    try:
        con = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES(?,?,?)",
                ("WARN", action, detail[:500]),
            )
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
                ("fsm_state", "PAUSED_FOR_HUMAN"),
            )
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
                ("last_error", action),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def log_info_event(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not db_path.exists():
        return
    try:
        con = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES(?,?,?)",
                ("INFO", action, detail[:500]),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Minimal Raw CDP Client + Dual-Tab Isolation (work Tab only)
# ---------------------------------------------------------------------------

class CDPClient:
    def __init__(
        self,
        ws_url: str,
        timeout: float = 15.0,
        role: str = "work",
        target_id: str = "",
        tab_url: str = "",
    ):
        self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self.seq = 0
        self.events: List[Dict[str, Any]] = []
        self.role = role
        self.target_id = target_id
        self.tab_url = tab_url

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        if self.role == "chat" and method == "Page.navigate":
            target_url = (params or {}).get("url", "")
            if not is_chat_url(target_url):
                raise RuntimeError(f"Blocked navigation of chat tab to non-/chat URL: {target_url}")
        if self.role == "work" and method == "Page.navigate":
            target_url = (params or {}).get("url", "")
            if is_chat_url(target_url):
                raise RuntimeError(f"Blocked navigation of work tab to /chat URL: {target_url}")
        self.seq += 1
        req_id = self.seq
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError(f"CDP timeout on {method}")
            self.ws.settimeout(rem)
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error {method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def bring_to_front(self) -> None:
        self.call("Page.bringToFront")

    def pump_events(self, duration: float = 0.25) -> None:
        end = time.time() + duration
        while time.time() < end:
            rem = max(0.03, end - time.time())
            self.ws.settimeout(rem)
            try:
                raw = self.ws.recv()
                msg = json.loads(raw)
                if "method" in msg:
                    self.events.append(msg)
            except websocket.WebSocketTimeoutException:
                break
            except Exception:
                break

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 15.0) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or "JS error"
            raise RuntimeError(str(desc)[:300])
        return res.get("result", {}).get("value")

    def human_click(self, x: float, y: float) -> None:
        jx = x + random.uniform(-2.0, 2.0)
        jy = y + random.uniform(-1.5, 1.5)
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, jx - 10), "y": max(0.0, jy - 6)})
        time.sleep(random.uniform(0.04, 0.10))
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
        time.sleep(random.uniform(0.05, 0.12))
        self.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": jx, "y": jy, "button": "left", "clickCount": 1
        })
        time.sleep(random.uniform(0.04, 0.09))
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": jx, "y": jy, "button": "left", "clickCount": 1
        })

    def dispatch_key(self, key: str, code: str, key_code: int, modifiers: int = 0) -> None:
        base = {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": key_code,
            "nativeVirtualKeyCode": key_code,
        }
        if modifiers:
            base["modifiers"] = modifiers
        self.call("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        time.sleep(0.04)
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", **base})

    def capture_jpeg(self, out_path: Path, quality: int = 75) -> Dict[str, Any]:
        res = self.call("Page.captureScreenshot", {"format": "jpeg", "quality": max(40, min(95, quality))}, timeout=15.0)
        data = base64.b64decode(res["data"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out_path)
        return {"path": str(out_path), "bytes": len(data)}

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def list_page_tabs() -> List[Dict[str, Any]]:
    with urllib.request.urlopen(f"{CDP_HTTP}/json/list", timeout=4) as r:
        tabs = json.loads(r.read().decode())
    return [
        t for t in tabs
        if t.get("type") == "page"
        and not (t.get("url") or "").startswith(("devtools://", "chrome://", "chrome-extension://"))
    ]


def browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{CDP_HTTP}/json/version", timeout=4) as r:
        ver = json.loads(r.read().decode())
    bclient = CDPClient(ver["webSocketDebuggerUrl"], timeout=timeout, role="browser")
    try:
        return bclient.call(method, params or {}, timeout=timeout)
    finally:
        bclient.close()


def get_work_tab() -> Dict[str, Any]:
    pages = list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]
    if work_pages:
        for t in work_pages:
            if (t.get("url") or "") == WORK_PARK_URL:
                return t
        for t in work_pages:
            if "douyin.com" in (t.get("url") or ""):
                return t
        return work_pages[0]
    res = browser_cdp_call("Target.createTarget", {"url": WORK_PARK_URL})
    target_id = res.get("targetId")
    if not target_id:
        raise RuntimeError("Failed to create work tab via Target.createTarget")
    deadline = time.time() + 4.0
    while time.time() < deadline:
        for t in list_page_tabs():
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        time.sleep(0.1)
    raise RuntimeError(f"Created work tab {target_id} did not appear in /json/list")


def park_work_and_refocus_chat(cdp: CDPClient, work_target_id: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {"parked": False, "closed_extra_tabs": 0, "chat_refocused": False}
    try:
        cdp.eval_js(
            "document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;",
            timeout=5.0,
        )
    except Exception:
        pass
    try:
        cdp.call("Page.navigate", {"url": WORK_PARK_URL}, timeout=8.0)
        time.sleep(0.35)
        info["parked"] = True
        cdpmod.db_set_state("parked", "1")
    except Exception:
        pass
    try:
        for t in list_page_tabs():
            tid = t.get("id", "")
            if tid and tid != work_target_id and not is_chat_url(t.get("url", "")):
                try:
                    browser_cdp_call("Target.closeTarget", {"targetId": tid})
                    info["closed_extra_tabs"] += 1
                except Exception:
                    pass
    except Exception:
        pass
    try:
        chat_pages = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
        if chat_pages:
            ctab = chat_pages[0]
            browser_cdp_call("Target.activateTarget", {"targetId": ctab["id"]})
            cws = CDPClient(ctab["webSocketDebuggerUrl"], timeout=5.0, role="chat", target_id=ctab["id"])
            try:
                cws.bring_to_front()
                info["chat_refocused"] = True
            finally:
                cws.close()
    except Exception:
        pass
    return info


# ---------------------------------------------------------------------------
# Passive XHR Capture (comment/list, aweme/detail, comment/publish)
# ---------------------------------------------------------------------------

class CommentNetworkCapture:
    def __init__(self) -> None:
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.comment_lists: List[Dict[str, Any]] = []
        self.details: List[Dict[str, Any]] = []
        self.publish_requests: List[Dict[str, Any]] = []
        self.publish_responses: List[Dict[str, Any]] = []
        self.publish_failures: List[Dict[str, Any]] = []

    def reset_publish(self) -> None:
        self.publish_requests.clear()
        self.publish_responses.clear()
        self.publish_failures.clear()

    def drain(self, cdp: CDPClient) -> None:
        while cdp.events:
            ev = cdp.events.pop(0)
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = req.get("url") or ""
                rid = params.get("requestId")
                if rid and PUBLISH_URL_RE.search(url):
                    self.publish_requests.append({
                        "request_id": rid,
                        "method": req.get("method") or "",
                        "url": url.split("?")[0],
                    })
                    self.pending[rid] = {"kind": "publish", "url": url, "status": 0}
            elif m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                if not rid:
                    continue
                if PUBLISH_URL_RE.search(url):
                    self.pending[rid] = {"kind": "publish", "url": url, "status": status}
                elif status == 200 and COMMENT_LIST_URL_RE.search(url):
                    self.pending[rid] = {"kind": "comment_list", "url": url, "status": status}
                elif status == 200 and AWEME_DETAIL_URL_RE.search(url):
                    self.pending[rid] = {"kind": "detail", "url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending:
                    self.finished.add(rid)
            elif m == "Network.loadingFailed":
                rid = params.get("requestId")
                if rid and rid in self.pending and self.pending[rid]["kind"] == "publish":
                    self.publish_failures.append({
                        "request_id": rid,
                        "error_text": params.get("errorText") or "",
                        "canceled": bool(params.get("canceled")),
                    })

    def collect(self, cdp: CDPClient, include_unfinished_publish: bool = False) -> None:
        self.drain(cdp)
        rids = list(self.finished)
        if include_unfinished_publish:
            for rid, meta in self.pending.items():
                if meta.get("kind") == "publish" and meta.get("status", 0) > 0 and rid not in rids:
                    rids.append(rid)

        for rid in rids:
            if rid in self.fetched:
                continue
            meta = self.pending.get(rid)
            if not meta:
                continue
            kind = meta["kind"]
            http_status = int(meta.get("status") or 0)
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                self.fetched.add(rid)
                payload = json.loads(raw) if raw else None
                if kind == "publish":
                    parsed = parse_publish_payload(payload, http_status)
                    parsed["url"] = meta["url"].split("?")[0]
                    self.publish_responses.append(parsed)
                elif kind == "comment_list" and isinstance(payload, dict):
                    self.comment_lists.append(payload)
                elif kind == "detail" and isinstance(payload, dict):
                    self.details.append(payload)
            except Exception:
                if kind == "publish" and rid in self.finished:
                    self.fetched.add(rid)
                    parsed = parse_publish_payload(None, http_status)
                    parsed["url"] = meta["url"].split("?")[0]
                    self.publish_responses.append(parsed)


# ---------------------------------------------------------------------------
# Page Interaction Helpers (Safety, Playback, Comments, Input Box, Draft.js)
# ---------------------------------------------------------------------------

def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    try:
        cookies_res = cdp.call("Network.getCookies", {"urls": ["https://www.douyin.com"]}, timeout=5.0)
        names = {c.get("name", "") for c in cookies_res.get("cookies", [])}
        has_login = any(k in names for k in ("sessionid", "sessionid_ss", "sid_tt", "uid_tt"))
    except Exception:
        has_login = True

    info = cdp.eval_js("""(() => {
        const body = document.body ? document.body.innerText.slice(0, 4000) : "";
        const hasCaptchaText = /请完成下列验证|向右拖动滑块|点击.*验证|安全验证|验证后继续访问/.test(body);
        const visibleCaptchaBoxes = [...document.querySelectorAll("[class*=captcha],[id*=captcha],[class*=verify],[id*=secsdk]")]
            .filter(e => {
                const r = e.getBoundingClientRect();
                const cs = getComputedStyle(e);
                return r.width > 120 && r.height > 120 && cs.visibility !== "hidden" && cs.display !== "none" && parseFloat(cs.opacity || "1") > 0;
            }).length;
        const loginBlocking = (/扫码登录|验证码登录|登录后免费畅享/.test(body)) &&
            !document.querySelector("[data-e2e=user-info]") &&
            !document.querySelector("[data-e2e=player-container]") &&
            !document.querySelector("video");
        const unavailable = /你要观看的视频不存在|该作品已被删除|作品已删除|当前视频暂无法观看|私密账号|设为私密/.test(body);
        return {
            url: location.href,
            title: document.title,
            hasCaptchaText,
            visibleCaptchaBoxes,
            loginBlocking,
            unavailable,
        };
    })()""") or {}

    captcha = bool(info.get("hasCaptchaText") or (info.get("visibleCaptchaBoxes") or 0) > 0)
    login_expired = (not has_login) or bool(info.get("loginBlocking"))
    return {
        "has_login_cookie": has_login,
        "captcha_detected": captcha,
        "login_expired": login_expired,
        "unavailable": bool(info.get("unavailable")),
        "url": info.get("url") or "",
        "title": info.get("title") or "",
    }


def read_and_stop_playback(cdp: CDPClient) -> Dict[str, Any]:
    """Read playback & autoplay state first, then disable autoplay / pause safely (never blindly toggle)."""
    before = cdp.eval_js("""(() => {
        const playBtn = document.querySelector('xg-icon.xgplayer-play');
        const root = document.querySelector('.xgplayer');
        const media = [...document.querySelectorAll('video,audio')].map(m => ({
            tag: m.tagName, paused: m.paused, muted: m.muted
        }));
        const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
        const autoBtn = autoEl ? autoEl.querySelector('button.xg-switch') : null;
        return {
            play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
            has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
            media,
            autoplay_exists: Boolean(autoEl),
            autoplay_e2e_state: autoEl ? autoEl.getAttribute('data-e2e-state') : null,
            autoplay_checked_cls: autoBtn ? autoBtn.classList.contains('xg-switch-checked') : false,
        };
    })()""") or {}

    actions: List[str] = []

    auto_on = (
        before.get("autoplay_e2e_state") == "video-player-auto-playing"
        or bool(before.get("autoplay_checked_cls"))
    )
    if auto_on:
        cdp.eval_js("""(() => {
            const btn = document.querySelector('[data-e2e="video-player-auto-play"] button.xg-switch');
            if (btn) btn.click();
            return Boolean(btn);
        })()""")
        actions.append("disable_autoplay_click")
        time.sleep(0.25)

    any_unpaused = any(not m.get("paused", True) for m in (before.get("media") or []))
    ui_playing = (before.get("play_data_state") == "play") and not before.get("has_pause_cls")
    if any_unpaused or ui_playing:
        cdp.eval_js("""(() => {
            document.querySelectorAll('video,audio').forEach(m => {
                try { m.muted = true; if (!m.paused) m.pause(); } catch(e){}
            });
            return true;
        })()""")
        actions.append("media_element_pause")
        time.sleep(0.35)

        mid = cdp.eval_js("""(() => {
            const playBtn = document.querySelector('xg-icon.xgplayer-play');
            const root = document.querySelector('.xgplayer');
            const anyPlaying = [...document.querySelectorAll('video,audio')].some(m => !m.paused);
            return {
                play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
                has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
                anyPlaying,
            };
        })()""") or {}
        if mid.get("anyPlaying") or (mid.get("play_data_state") == "play" and not mid.get("has_pause_cls")):
            cdp.eval_js("""(() => {
                const playBtn = document.querySelector('xg-icon.xgplayer-play');
                if (playBtn && playBtn.getAttribute('data-state') === 'play') {
                    playBtn.click();
                    return true;
                }
                return false;
            })()""")
            actions.append("xgplayer_play_btn_click")
            time.sleep(0.35)

    after = cdp.eval_js("""(() => {
        const playBtn = document.querySelector('xg-icon.xgplayer-play');
        const root = document.querySelector('.xgplayer');
        const allPaused = [...document.querySelectorAll('video,audio')].every(m => m.paused);
        return {
            play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
            has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
            all_media_paused: allPaused,
        };
    })()""") or {}
    return {"actions": actions, "after": after}


def detect_page_type(cdp: CDPClient) -> str:
    res = cdp.eval_js("""(() => {
        const p = location.pathname || '';
        const q = location.search || '';
        if (p.startsWith('/note/') || p.startsWith('/slides/') || document.querySelector('[data-e2e="note-detail"]')) {
            return 'note';
        }
        if (p.startsWith('/video/')) {
            return 'video';
        }
        if (q.includes('modal_id=')) {
            return 'modal';
        }
        return 'video';
    })()""")
    return str(res or "video")


def expand_comment_section(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    page_type: str,
) -> Dict[str, Any]:
    """
    Expand comment section safely:
      - /note/: semantic click on '评论(N)' tab inside [data-e2e="note-detail"] (if not already open)
      - /video/: ensure comment section is hydrated (scroll #comment-input-container into view if lazy)
      - modal/feed: click [data-e2e="feed-comment-icon"] inside active video if drawer closed
    """
    if page_type == "note":
        already = cdp.eval_js("""(() => {
            const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
            const inputs = [...document.querySelectorAll('.comment-input-inner-container')].filter(el => {
                const r = el.getBoundingClientRect();
                return r.width >= 120 && r.height >= 24 && r.height <= 200;
            });
            return {has_list: lists.length > 0, has_input: inputs.length > 0};
        })()""") or {}
        if already.get("has_list") and already.get("has_input"):
            return {"action": "note_already_open"}

        click_res = cdp.eval_js("""(() => {
            const root = document.querySelector('[data-e2e="note-detail"]') || document;
            const cands = [...root.querySelectorAll('div,span,button')].filter(el => {
                if (el.children.length > 0) return false;
                const t = (el.textContent || '').trim();
                if (!/^评论(\\s*\\(\\d+\\)|\\s*\\d+)?$/.test(t)) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
            if (!cands.length) return {clicked: false, reason: 'comment_tab_not_found'};
            let pick = cands.find(el => {
                const p = el.parentElement;
                const gp = p ? p.parentElement : null;
                return (p && (p.innerText || '').includes('相关推荐')) || (gp && (gp.innerText || '').includes('相关推荐'));
            }) || cands[0];
            pick.click();
            return {clicked: true, label: (pick.textContent || '').trim()};
        })()""") or {}

        if click_res.get("clicked"):
            dl = time.time() + 4.0
            while time.time() < dl:
                cdp.pump_events(0.25)
                net.collect(cdp)
                vis = cdp.eval_js("""(() => {
                    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    const inputs = [...document.querySelectorAll('.comment-input-inner-container')].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width >= 120 && r.height >= 24 && r.height <= 200;
                    });
                    if (!lists.length || !inputs.length) return -1;
                    const items = lists[0].querySelectorAll('[data-e2e="comment-item"]').length;
                    const empty = /暂时没有更多评论|暂无评论|抢首评/.test(lists[0].innerText || '');
                    return items > 0 ? items : (empty ? 0 : -1);
                })()""")
                if isinstance(vis, int) and vis >= 0:
                    click_res["visible_items"] = vis
                    break
        return {"action": "note_click_comment_tab", **click_res}

    if page_type == "modal":
        opened = cdp.eval_js("""(() => {
            const active = document.querySelector('[data-e2e="feed-active-video"]') || document;
            const inputs = [...active.querySelectorAll('#merge-all-comment-container .comment-input-inner-container')].filter(el => {
                const r = el.getBoundingClientRect();
                return r.width >= 120 && r.height >= 24 && r.height <= 200;
            });
            if (inputs.length) return {already: true};
            const icon = active.querySelector('[data-e2e="feed-comment-icon"]');
            if (!icon) return {already: false, clicked: false};
            icon.click();
            return {already: false, clicked: true};
        })()""") or {}
        if opened.get("clicked"):
            cdp.pump_events(1.5)
            net.collect(cdp)
        return {"action": "modal_comment_drawer", **opened}

    # /video/ detail page: comments sit directly below player (often y > 720, lazy-loaded on scroll)
    # Wait briefly for initial XHR, and if comment list not hydrated yet, scroll #comment-input-container into view
    cdp.pump_events(0.8)
    net.collect(cdp)
    hydrated = cdp.eval_js("""(() => {
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        if (!lists.length) return false;
        const items = lists[0].querySelectorAll('[data-e2e="comment-item"]').length;
        const empty = /暂时没有更多评论|暂无评论|抢首评/.test(lists[0].innerText || '');
        return items > 0 || empty;
    })()""")
    scrolled_for_load = False
    if not hydrated:
        sc_res = cdpmod.scroll_to_comment_section(cdp)
        scrolled_for_load = bool(sc_res.get("scrolled"))
        dl = time.time() + 3.5
        while time.time() < dl:
            cdp.pump_events(0.25)
            net.collect(cdp)
            ok = cdp.eval_js("""(() => {
                const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                if (!lists.length) return false;
                const items = lists[0].querySelectorAll('[data-e2e="comment-item"]').length;
                const empty = /暂时没有更多评论|暂无评论|抢首评/.test(lists[0].innerText || '');
                return items > 0 || empty;
            })()""")
            if ok:
                break
    return {"action": "video_comment_section", "scrolled_for_load": scrolled_for_load}


def read_comments_snapshot(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
    limit: int = 30,
) -> Dict[str, Any]:
    """
    Read comments from both passive /comment/list/ XHR and visible [data-e2e="comment-list"] DOM
    (strictly excluding .comment-input-container / .comment-input-inner-container / [contenteditable]).
    """
    net.collect(cdp)
    dom_res = cdp.eval_js(f"""(() => {{
        const limit = {int(limit)};
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
        }});
        // Parse header count label if visible (e.g. '评论(3)' or '全部评论(5)')
        let headerCount = null;
        for (const el of document.querySelectorAll('div,span')) {{
            if (el.children.length > 0) continue;
            const t = (el.textContent || '').trim();
            const m = t.match(/^(?:全部)?评论\\s*[\\(（]?(\\d+)[\\)）]?$/);
            if (m) {{
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) {{
                    headerCount = parseInt(m[1], 10);
                    break;
                }}
            }}
        }}
        if (!lists.length) {{
            return {{found_visible_list: false, total_dom_items: 0, empty_hint: false, header_count: headerCount, items: []}};
        }}
        const list = lists[0];
        const txtAll = list.innerText || '';
        const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(txtAll);
        const allItems = [...list.querySelectorAll('[data-e2e="comment-item"]')];
        const topItems = allItems.filter(it => {{
            if (it.closest('.comment-input-container, .comment-input-inner-container')) return false;
            if (it.querySelector('[contenteditable="true"], textarea, input')) return false;
            let p = it.parentElement;
            while (p && p !== list) {{
                if (p.getAttribute('data-e2e') === 'comment-item') return false;
                p = p.parentElement;
            }}
            return true;
        }});
        const items = [];
        for (const it of topItems.slice(0, limit)) {{
            const clone = it.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|收起|留下你的精彩评论吧)$/.test(l));
            if (!cleaned.length) continue;
            const author = cleaned[0].slice(0, 60);
            const rest = cleaned.slice(1).join(' ').slice(0, 300);
            const rawText = cleaned.join(' ').slice(0, 360);
            items.push({{author, text: rest || cleaned[0].slice(0, 300), raw_text: rawText, cid: '', source: 'dom'}});
        }}
        return {{
            found_visible_list: true,
            total_dom_items: topItems.length,
            empty_hint: emptyHint,
            header_count: headerCount,
            items,
        }};
    }})()""") or {}

    xhr_comments: List[Dict[str, Any]] = []
    seen_cids = set()
    xhr_total: Optional[int] = None
    matched_xhr = False
    for pl in reversed(net.comment_lists):
        if pl.get("status_code") != 0:
            continue
        cs = pl.get("comments") or []
        if not cs:
            if pl.get("total") == 0:
                matched_xhr = True
                if xhr_total is None:
                    xhr_total = 0
            continue
        if aweme_id and not any(str(c.get("aweme_id", "")) == str(aweme_id) for c in cs):
            continue
        matched_xhr = True
        if xhr_total is None and isinstance(pl.get("total"), int):
            xhr_total = pl["total"]
        for c in cs:
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "")
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
            user = c.get("user") or {}
            xhr_comments.append({
                "cid": cid,
                "author": (user.get("nickname") or "").strip(),
                "text": (c.get("text") or "").strip()[:300],
                "source": "xhr",
            })
            if len(xhr_comments) >= limit:
                break

    dom_items = dom_res.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_comments, dom_items)

    audit_reliable = bool(
        matched_xhr
        or (dom_res.get("found_visible_list") and (dom_res.get("total_dom_items", 0) > 0 or dom_res.get("empty_hint")))
    )
    return {
        "xhr_total": xhr_total,
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "header_count": dom_res.get("header_count"),
        "empty_hint": bool(dom_res.get("empty_hint")),
        "audit_reliable": audit_reliable,
        "xhr_count": len(xhr_comments),
        "comments": merged,
        "dom_items": dom_items,
    }


def collect_comment_input_candidates(cdp: CDPClient) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
    data = cdp.eval_js("""(() => {
        const vw = window.innerWidth, vh = window.innerHeight;
        const nodes = [...document.querySelectorAll('.comment-input-inner-container')];
        const out = nodes.map((el, idx) => {
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            const feedActive = el.closest('[data-e2e="feed-active-video"]');
            const mergeAll = el.closest('#merge-all-comment-container');
            const inputId = el.closest('#comment-input-container');
            const inputCls = el.closest('.comment-input-container');
            const rightCt = el.querySelector('.commentInput-right-ct');
            const rr = rightCt ? rightCt.getBoundingClientRect() : null;
            return {
                idx,
                in_feed_active_merge: Boolean(feedActive && mergeAll && feedActive.contains(mergeAll)),
                feed_active_vid: feedActive ? feedActive.getAttribute('data-e2e-vid') : null,
                in_merge_all: Boolean(mergeAll),
                in_comment_input_id: Boolean(inputId),
                in_comment_input_cls: Boolean(inputCls),
                display: cs.display,
                visibility: cs.visibility,
                opacity: cs.opacity,
                pointer_events: cs.pointerEvents,
                rect: {
                    x: r.x, y: r.y, width: r.width, height: r.height,
                    top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                },
                right_ct_rect: rr ? {
                    x: rr.x, y: rr.y, width: rr.width, height: rr.height,
                    left: rr.left, right: rr.right,
                } : null,
                placeholder_text: (el.innerText || '').trim().slice(0, 60),
            };
        });
        return {viewport: {width: vw, height: vh}, candidates: out};
    })()""") or {}
    return data.get("candidates") or [], data.get("viewport") or {"width": 1280.0, "height": 720.0}


def locate_and_prepare_input_box(
    cdp: CDPClient,
    expected_aweme_id: Optional[str],
) -> Dict[str, Any]:
    candidates, viewport = collect_comment_input_candidates(cdp)
    selected, rejected = select_comment_input_candidate(
        candidates, expected_aweme_id=expected_aweme_id, viewport=viewport
    )
    if not selected:
        return {
            "found": False,
            "total_candidates": len(candidates),
            "rejected": rejected,
            "viewport": viewport,
        }

    idx = int(selected["idx"])
    rect_before = selected["rect"]
    target_nonce = cdpmod.tag_element_by_js(
        cdp, f"[...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
    )
    el_lookup_js = (
        f"document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={target_nonce}]') "
        f"|| [...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
        if target_nonce
        else f"[...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
    )
    scrolled = False
    if needs_scroll_into_view(rect_before, viewport):
        cdp.eval_js(f"""(() => {{
            const el = {el_lookup_js};
            if (!el) return false;
            el.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        scrolled = True
        time.sleep(0.30)

    def _measure_and_check_occlusion() -> Dict[str, Any]:
        info = cdp.eval_js(f"""(() => {{
            const el = {el_lookup_js};
            if (!el) return null;
            const r = el.getBoundingClientRect();
            const rightCt = el.querySelector('.commentInput-right-ct');
            const rr = rightCt ? rightCt.getBoundingClientRect() : null;
            return {{
                rect: {{
                    x: r.x, y: r.y, width: r.width, height: r.height,
                    top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                }},
                right_ct_rect: rr ? {{
                    x: rr.x, y: rr.y, width: rr.width, height: rr.height,
                    left: rr.left, right: rr.right,
                }} : null,
            }};
        }})()""")
        if not info:
            return {"missing": True}
        pt = compute_safe_click_point(info["rect"], info.get("right_ct_rect"))
        occ = cdp.eval_js(f"""(() => {{
            const el = {el_lookup_js};
            if (!el) return {{ok: false, reason: 'element_disappeared'}};
            const hit = document.elementFromPoint({pt['x']}, {pt['y']});
            if (!hit) return {{ok: false, reason: 'no_element_at_point'}};
            const allowParent = el.closest('.comment-input-container');
            const inside = (hit === el) || el.contains(hit) || Boolean(allowParent && hit === allowParent);
            const inHeader = Boolean(hit.closest('#douyin-header, header'));
            const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
            const hitText = Array.from(String((hit.innerText || '').trim())).slice(0, 80).join('');
            const ancText = modalAnc ? Array.from(String((modalAnc.innerText || '').trim())).slice(0, 120).join('') : '';
            const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
            const hitId = hit.id || '';
            const hitCls = (typeof hit.className === 'string' ? hit.className : '').slice(0, 80);
            return {{
                ok: inside && !inHeader && !hitIsLoginOrCaptcha,
                inside,
                in_header: inHeader,
                hit_is_login_or_captcha: hitIsLoginOrCaptcha,
                hit_tag: hit.tagName,
                hit_id: hitId,
                hit_cls: hitCls,
                hit_text: hitText,
            }};
        }})()""") or {"ok": False, "reason": "occlusion_eval_failed"}
        return {"rect": info["rect"], "right_ct_rect": info.get("right_ct_rect"), "click_point": pt, "occlusion": occ}

    measured = _measure_and_check_occlusion()
    if measured.get("missing"):
        cdpmod.clear_element_tag(cdp, target_nonce)
        return {"found": False, "reason": "element_disappeared_after_scroll", "total_candidates": len(candidates)}

    # If still occluded by #douyin-header, scroll the true scrollable ancestor by exact pixel delta
    if not (measured.get("occlusion") or {}).get("ok") and (measured.get("occlusion") or {}).get("in_header"):
        comp = cdpmod.compensate_header_occlusion(cdp, nonce=target_nonce)
        if not comp.get("adjusted"):
            cdp.eval_js(f"""(() => {{
                const el = {el_lookup_js};
                if (el) el.scrollIntoView({{block: 'end', inline: 'nearest'}});
                return Boolean(el);
            }})()""")
            time.sleep(0.30)
        scrolled = True
        measured = _measure_and_check_occlusion()

    r_after = measured["rect"]
    return {
        "found": True,
        "idx": idx,
        "target_nonce": target_nonce,
        "tier": selected["tier"],
        "tier_label": selected["tier_label"],
        "total_candidates": len(candidates),
        "rejected": rejected,
        "viewport": viewport,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "right_ct_rect": measured.get("right_ct_rect"),
        "click_point": measured["click_point"],
        "occlusion": measured["occlusion"],
    }


def read_draft_signals(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> Dict[str, Any]:
    el_js = (
        f"document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={target_nonce}]') "
        f"|| [...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
        if target_nonce
        else f"[...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
    )
    return cdp.eval_js(f"""(() => {{
        const el = {el_js};
        if (!el) return {{exists: false, focus_class: false, draft_mounted: false, active_focused: false, draft_text: ''}};
        const container = el.closest('.comment-input-container') || el;
        const focusClass = Boolean(
            container.classList.contains('comment-input-container-focus')
            || el.classList.contains('comment-input-container-focus')
            || el.closest('.comment-input-container-focus')
        );
        const editor = container.querySelector('.public-DraftEditor-content[contenteditable="true"]')
            || el.querySelector('.public-DraftEditor-content[contenteditable="true"]');
        const draftMounted = Boolean(editor);
        const ae = document.activeElement;
        const activeFocused = Boolean(editor && ae && (ae === editor || editor.contains(ae)));
        const draftText = editor ? (editor.innerText || '') : '';
        const editorRect = editor ? (() => {{
            const r = editor.getBoundingClientRect();
            return {{x: r.x, y: r.y, width: r.width, height: r.height}};
        }})() : null;
        return {{
            exists: true,
            focus_class: focusClass,
            draft_mounted: draftMounted,
            active_focused: activeFocused,
            draft_text: draftText,
            active_tag: ae ? ae.tagName : '',
            editor_rect: editorRect,
        }};
    }})()""") or {"exists": False, "focus_class": False, "draft_mounted": False, "active_focused": False, "draft_text": ""}


def click_and_wait_three_signals(
    cdp: CDPClient,
    idx: int,
    click_point: Dict[str, float],
    timeout_sec: float = 1.8,
    target_nonce: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Click left zone of input box and poll for Draft.js lazy-mount 3 signals:
      1. .comment-input-container-focus
      2. .public-DraftEditor-content[contenteditable="true"] mounted
      3. document.activeElement inside that contenteditable
    Retries click at most once if signals don't converge on attempt 1.
    """
    t0 = time.time()
    cdp.bring_to_front()
    time.sleep(0.08)

    last_state: Dict[str, Any] = {}
    for attempt in (1, 2):
        if attempt == 1:
            cdp.human_click(click_point["x"], click_point["y"])
        else:
            # Retry: re-check occlusion before clicking to avoid hitting a sudden modal/captcha popup
            er = last_state.get("editor_rect")
            rx = (er["x"] + min(40.0, er["width"] * 0.25)) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["x"]
            ry = (er["y"] + er["height"] / 2.0) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["y"]
            if target_nonce:
                re_occ = cdpmod.check_strict_occlusion_at_point(
                    cdp, rx, ry, nonce=target_nonce, allow_parent_selector=".comment-input-container"
                )
                if not re_occ.get("ok"):
                    return {
                        "ready": False,
                        "attempts": 1,
                        "ready_ms": round((time.time() - t0) * 1000, 1),
                        "focus_class": bool(last_state.get("focus_class")),
                        "draft_mounted": bool(last_state.get("draft_mounted")),
                        "active_focused": bool(last_state.get("active_focused")),
                        "retry_blocked_occlusion": re_occ,
                    }
            cdp.human_click(rx, ry)

        dl = time.time() + (timeout_sec if attempt == 1 else 1.5)
        while time.time() < dl:
            time.sleep(0.10)
            last_state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
            if check_three_signals(last_state):
                return {
                    "ready": True,
                    "attempts": attempt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "focus_class": True,
                    "draft_mounted": True,
                    "active_focused": True,
                }

    return {
        "ready": False,
        "attempts": 2,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "focus_class": bool(last_state.get("focus_class")),
        "draft_mounted": bool(last_state.get("draft_mounted")),
        "active_focused": bool(last_state.get("active_focused")),
        "active_tag": last_state.get("active_tag", ""),
    }


def clear_draft_editor(cdp: CDPClient, idx: int) -> bool:
    """Clear Draft.js editor content cleanly via Ctrl+A + Backspace (with Selection fallback) and blur."""
    state = read_draft_signals(cdp, idx)
    if not state.get("draft_mounted"):
        return True
    if normalize_comment_text(state.get("draft_text") or ""):
        cdp.dispatch_key("a", "KeyA", 65, modifiers=2)
        time.sleep(0.05)
        cdp.dispatch_key("Backspace", "Backspace", 8)
        time.sleep(0.15)
        state2 = read_draft_signals(cdp, idx)
        if normalize_comment_text(state2.get("draft_text") or ""):
            # Fallback: explicitly select all children in Draft editor and press Backspace
            cdp.eval_js(f"""(() => {{
                const nodes = [...document.querySelectorAll('.comment-input-inner-container')];
                const el = nodes[{idx}];
                const container = el ? (el.closest('.comment-input-container') || el) : null;
                const ed = container ? container.querySelector('.public-DraftEditor-content[contenteditable="true"]') : null;
                if (!ed) return false;
                ed.focus();
                const range = document.createRange();
                range.selectNodeContents(ed);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
                return true;
            }})()""")
            time.sleep(0.05)
            cdp.dispatch_key("Backspace", "Backspace", 8)
            time.sleep(0.15)
    after = read_draft_signals(cdp, idx)
    cleared = normalize_comment_text(after.get("draft_text") or "") == ""
    try:
        cdp.eval_js("if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); true;")
    except Exception:
        pass
    return cleared


# ---------------------------------------------------------------------------
# Main Comment Workflow
# ---------------------------------------------------------------------------

def _resolve_args_fields(args: argparse.Namespace) -> Tuple[str, str]:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    pos_text = getattr(args, "text_pos", None)
    opt_text = getattr(args, "text_opt", None)

    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    if pos_text and opt_text:
        raise ValueError("duplicate_text_arg:use_either_positional_or_--text")

    target = opt_target if opt_target is not None else (pos_target or "")
    text = opt_text if opt_text is not None else (pos_text or "")
    if not target:
        raise ValueError("missing_target")
    if not text:
        raise ValueError("missing_text")
    return target, text


def run_comment(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()

    # 1. Static argument & safety validation (before lock or browser)
    try:
        raw_target, text = _resolve_args_fields(args)
        target_url, expected_id, type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "error": str(e), "sent": False}, EXIT_INVALID_ARG

    text_ok, text_err = validate_comment_text(text)
    if not text_ok:
        return {"ok": False, "error": text_err, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "error": f"invalid_max_attempts:{args.max_attempts}", "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()

    if want_send and not task_id:
        return {
            "ok": False,
            "error": "missing_--task-id_required_for_--send",
            "sent": False,
        }, EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = load_send_env(send_env_file)
    allow_send_env = env.get("SEESTARS_ALLOW_SEND", "0") == "1"
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "dry_run": True,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)

    # Check FSM state before real send
    fsm_state = db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "dry_run": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_CAPTCHA_OR_AUTH

    # 2. Early ledger pre-check when both task_id & expected_id are already known
    ledger_precheck: Optional[Dict[str, Any]] = None
    if task_id and expected_id:
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, expected_id, "comment", db_path=db_path) if db_path.exists() else None
        ledger_precheck = evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "dry_run": False,
                    "sent": False,
                    "skipped": True,
                    "already_confirmed": True,
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "cid": ledger_precheck.get("cid"),
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Connect to work Tab and execute browser workflow
    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = CommentNetworkCapture()
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    enter_dispatched = False
    aweme_id = expected_id or ""
    input_idx: Optional[int] = None
    result_payload: Dict[str, Any] = {"ok": False, "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable")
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

        # Wait for page hydration (strictly require visible hydrated nodes, not 0x0 SSR stubs;
        # tolerate transient navigation errors from /video/->/note/ or v.douyin.com redirects)
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl:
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
                        return hasCtrl;
                    }
                    const vi = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasVisibleVideoInfo = Boolean(vi && vi.getBoundingClientRect().height > 0);
                    const hasVisibleInput = [...document.querySelectorAll('.comment-input-inner-container')].some(e => {
                        const r = e.getBoundingClientRect();
                        return r.width >= 120 && r.height >= 24 && r.height <= 200;
                    });
                    const hasPlayer = Boolean(document.querySelector('xg-icon.xgplayer-play, video'));
                    return (hasVisibleVideoInfo && hasPlayer) || hasVisibleInput;
                })()""")
            except RuntimeError as exc:
                if _is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if _is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.5)
        net.collect(cdp)

        # 4. Safety check (captcha / login expired / unavailable) — NEVER click login modal!
        safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                safety = check_safety(cdp)
                break
            except RuntimeError as exc:
                if _is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.5)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            log_safety_pause(f"comment_{reason}", f"target={raw_target} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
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
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL aweme_id drift check & resolve short URL baseline
        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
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
                    "sent": False,
                    "error": "cannot_resolve_aweme_id_from_redirect",
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = actual_id
            # Run deferred ledger pre-check for short URLs now that aweme_id is locked
            if task_id:
                if real_send:
                    da.init_schema(db_path)
                existing_row = da.get_action(task_id, aweme_id, "comment", db_path=db_path) if db_path.exists() else None
                ledger_precheck = evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "sent": False,
                            "skipped": True,
                            "already_confirmed": True,
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "cid": ledger_precheck.get("cid"),
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_OK)
                        return result_payload, result_code
                    if ledger_precheck["action"] == "block":
                        _set_result({
                            "ok": False,
                            "dry_run": False,
                            "sent": False,
                            "error": "blocked_by_ledger_state",
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        # 6. Read-first playback stop & disable autoplay
        playback = read_and_stop_playback(cdp)

        # 7. Detect rendered page type and expand comment section
        page_type = detect_page_type(cdp)
        panel_info = expand_comment_section(cdp, net, page_type)

        # 8. Read baseline comments & run dedupe audit
        snap_before = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        dedupe = check_duplicate_comments(
            snap_before["comments"],
            author_substr=args.author,
            target_text=text,
            mode=args.dedupe,
        )
        comments_before_summary = {
            "xhr_total": snap_before["xhr_total"],
            "dom_item_count": snap_before["dom_item_count"],
            "header_count": snap_before["header_count"],
            "audit_reliable": snap_before["audit_reliable"],
            "checked_count": len(snap_before["comments"]),
        }

        if dedupe["duplicate"]:
            matched_cid = (dedupe.get("matched_comment") or {}).get("cid") or None
            if real_send and task_id:
                da.mark(
                    task_id, aweme_id, "comment", da.STATUS_CONFIRMED,
                    cid=matched_cid,
                    detail=f"audit_existing_{args.dedupe}",
                    upsert=True,
                    db_path=db_path,
                )
            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "sent": False,
                "skipped": True,
                "reason": f"duplicate_comment_{args.dedupe}",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "cid": matched_cid,
                "drifted": False,
                "playback": playback,
                "comment_panel": panel_info,
                "dedupe": dedupe,
                "ledger_precheck": ledger_precheck,
                "comments_before": comments_before_summary,
            }, EXIT_OK)
            return result_payload, result_code

        # 9. Locate input box (semantic-first + geometry-filtered), scrollIntoView center, occlusion check
        loc = locate_and_prepare_input_box(cdp, expected_aweme_id=aweme_id)
        if not loc.get("found"):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "comment_input_not_found",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "input_locate": loc,
                "comments_before": comments_before_summary,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_safety = check_safety(cdp)
            if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "input_locate": loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "comment_input_occluded",
                "aweme_id": aweme_id,
                "page_type": page_type,
                "input_locate": loc,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        input_idx = int(loc["idx"])

        # Re-check URL drift right before clicking
        cur_url_pre_click = str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre_click) != aweme_id:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": extract_aweme_id(cur_url_pre_click),
                "url": cur_url_pre_click,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 10. Click left zone & poll 3 signals for Draft.js ready
        input_nonce = loc.get("target_nonce")
        signals = click_and_wait_three_signals(cdp, input_idx, loc["click_point"], target_nonce=input_nonce)
        if not signals.get("ready"):
            sig_safety = check_safety(cdp)
            if sig_safety["captcha_detected"] or sig_safety["login_expired"]:
                reason = "captcha_detected" if sig_safety["captcha_detected"] else "login_expired"
                log_safety_pause(f"comment_click_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "signals": signals,
                    "safety": sig_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "draft_editor_not_ready",
                "aweme_id": aweme_id,
                "page_type": page_type,
                "input_locate": loc,
                "signals": signals,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 11. Clear stale draft if any, insertText, and verify .public-DraftEditor-content.innerText
        pre_state = read_draft_signals(cdp, input_idx)
        if normalize_comment_text(pre_state.get("draft_text") or ""):
            clear_draft_editor(cdp, input_idx)
            signals = click_and_wait_three_signals(cdp, input_idx, loc["click_point"], target_nonce=input_nonce)
            if not signals.get("ready"):
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "draft_editor_lost_focus_after_clear",
                    "aweme_id": aweme_id,
                    "signals": signals,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        cdp.call("Input.insertText", {"text": text})
        time.sleep(0.28)
        after_type_state = read_draft_signals(cdp, input_idx)
        draft_check = verify_draft_text(after_type_state.get("draft_text") or "", text)
        if not draft_check["matched"]:
            clear_draft_editor(cdp, input_idx)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "draft_text_mismatch",
                "aweme_id": aweme_id,
                "page_type": page_type,
                "input_locate": loc,
                "signals": signals,
                "draft_verify": draft_check,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 12. DRY-RUN EXIT BOUNDARY (zero Enter pressed, zero ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.10)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            draft_cleared = False
            if not getattr(args, "keep_draft", False):
                draft_cleared = clear_draft_editor(cdp, input_idx)

            snap_after_dry = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
            comments_after_summary = {
                "xhr_total": snap_after_dry["xhr_total"],
                "dom_item_count": snap_after_dry["dom_item_count"],
                "header_count": snap_after_dry["header_count"],
                "unchanged": (
                    snap_after_dry["xhr_total"] == snap_before["xhr_total"]
                    and snap_after_dry["dom_item_count"] == snap_before["dom_item_count"]
                ),
            }
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "sent": False,
                "blocked_by": blocked_by,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "comment_panel": panel_info,
                "dedupe": dedupe,
                "ledger_precheck": ledger_precheck,
                "input_locate": loc,
                "signals": signals,
                "draft_verify": {**draft_check, "cleared": draft_cleared},
                "comments_before": comments_before_summary,
                "comments_after": comments_after_summary,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 13. REAL SEND PATH: audit-retry release (if requested) -> claim() -> Enter -> dual verify -> mark()
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            if not snap_before["audit_reliable"]:
                clear_draft_editor(cdp, input_idx)
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "comments_before": comments_before_summary,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code
            da.release_for_retry_after_audit(
                task_id,
                aweme_id,
                "comment",
                audit_detail=f"audit_absent_before_retry:{args.dedupe}",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            aweme_id,
            "comment",
            detail=f"sending:{normalize_comment_text(text)[:40]}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            clear_draft_editor(cdp, input_idx)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        # Humanized pause before submit (natural commentSendCelltime)
        time.sleep(random.uniform(0.8, 1.8))

        # Final pre-Enter guard: drift + safety + 3 signals + draft text intact
        pre_send_safety = check_safety(cdp)
        if pre_send_safety["captcha_detected"] or pre_send_safety["login_expired"]:
            reason = "captcha_before_enter" if pre_send_safety["captcha_detected"] else "login_expired_before_enter"
            clear_draft_editor(cdp, input_idx)
            da.mark(task_id, aweme_id, "comment", da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
                "safety": pre_send_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre_enter = pre_send_safety["url"] or str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre_enter) != aweme_id:
            da.mark(task_id, aweme_id, "comment", da.STATUS_FAILED_DEFINITE, detail="drifted_before_enter", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": extract_aweme_id(cur_url_pre_enter),
                "url": cur_url_pre_enter,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        pre_enter_sig = read_draft_signals(cdp, input_idx)
        if not check_three_signals(pre_enter_sig) or not verify_draft_text(pre_enter_sig.get("draft_text") or "", text)["matched"]:
            clear_draft_editor(cdp, input_idx)
            da.mark(task_id, aweme_id, "comment", da.STATUS_FAILED_DEFINITE, detail="lost_focus_or_text_before_enter", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "lost_focus_or_text_before_enter",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Count matching-text DOM comments before Enter so post-Enter DOM read-back checks for NEW appearance
        before_same_text_dom = sum(
            1 for item in snap_before["dom_items"]
            if _comment_text_matches(item.get("text") or "", text)
        )

        # Arm network capture & press Enter
        cdp.events.clear()
        net.reset_publish()
        enter_dispatched = True
        cdp.dispatch_key("Enter", "Enter", 13)

        # Dual-verification wait loop (publish XHR receipt + visible comment-list DOM read-back)
        publish_res: Optional[Dict[str, Any]] = None
        dom_matched = False
        post_safety: Dict[str, Any] = {}
        post_drifted = False

        wait_dl = time.time() + 5.5
        got_xhr_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.30)
            net.collect(cdp, include_unfinished_publish=(time.time() > wait_dl - 1.0))
            if net.publish_responses and publish_res is None:
                publish_res = net.publish_responses[-1]
                got_xhr_ts = time.time()
                if publish_res.get("status_code") not in (None, 0):
                    time.sleep(0.5)
                    break

            snap_now = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
            after_same_text_dom = sum(
                1 for item in snap_now["dom_items"]
                if _comment_text_matches(item.get("text") or "", text)
            )
            if after_same_text_dom > before_same_text_dom:
                dom_matched = True

            if publish_res and dom_matched:
                break
            if publish_res and publish_res.get("status_code") == 0 and publish_res.get("cid") and got_xhr_ts and (time.time() - got_xhr_ts >= 1.8):
                break

        # Final collect & safety/drift check
        net.collect(cdp, include_unfinished_publish=True)
        if net.publish_responses:
            publish_res = net.publish_responses[-1]
        snap_post = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        after_same_text_dom = sum(
            1 for item in snap_post["dom_items"]
            if _comment_text_matches(item.get("text") or "", text)
        )
        if after_same_text_dom > before_same_text_dom:
            dom_matched = True

        post_safety = check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (extract_aweme_id(post_url) != aweme_id)

        outcome = classify_publish_outcome(
            publish_res=publish_res,
            dom_matched=dom_matched,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
        )

        # Persist outcome in douyin_actions ledger
        da.mark(
            task_id,
            aweme_id,
            "comment",
            outcome["ledger_status"],
            cid=outcome["cid"],
            detail=outcome["reason"],
            db_path=db_path,
        )
        if outcome["pause_for_human"]:
            log_safety_pause(f"comment_submit_{outcome['reason']}", f"aweme={aweme_id} task={task_id}", db_path=db_path)
        else:
            log_info_event(
                f"comment_{outcome['ledger_status'].lower()}",
                f"task={task_id} aweme={aweme_id} cid={outcome['cid'] or ''} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "sent": True,
            "aweme_id": aweme_id,
            "task_id": task_id,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "cid": outcome["cid"],
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_confirmed": outcome["dom_confirmed"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            "reason": outcome["reason"],
            "claim": claim_res,
            "publish_xhr": publish_res,
            "publish_requests": net.publish_requests,
            "publish_failures": net.publish_failures,
            "input_locate": loc,
            "signals": signals,
            "draft_verify": draft_check,
            "comments_before": comments_before_summary,
            "comments_after": {
                "xhr_total": snap_post["xhr_total"],
                "dom_item_count": snap_post["dom_item_count"],
                "header_count": snap_post["header_count"],
                "dom_matched": dom_matched,
            },
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and aweme_id:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    aweme_id,
                    "comment",
                    fallback_status,
                    detail=f"exception:{repr(e)[:200]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        _set_result({
            "ok": False,
            "dry_run": not real_send,
            "sent": enter_dispatched,
            "error": repr(e)[:300],
            "aweme_id": aweme_id,
            "task_id": task_id,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and enter_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if not getattr(args, "no_park", False):
            try:
                park_info = park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


# ---------------------------------------------------------------------------
# CLI Registration (shared by `douyin-ctl.py comment` and standalone CLI)
# ---------------------------------------------------------------------------

def add_comment_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("text_pos", nargs="?", default=None, help="评论文本（也可使用 --text）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--text", dest="text_opt", default=None, help="评论文本")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（--send 时必填；dry-run 时用于只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env 总闸放行）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练到填字验真不按 Enter（默认行为）")

    parser.add_argument(
        "--dedupe",
        choices=["any", "same-text", "off"],
        default="any",
        help="评论区查重策略：any=作者已有任意评论即跳过（默认）；same-text=仅同文跳过；off=关闭评论区查重",
    )
    parser.add_argument("--author", default=cdpmod.get_default_self_author(), help="查重匹配的己方昵称子串（默认读取 DOUYIN_SELF_NICKNAME 或 send.env）")
    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="仅当只读审计确认远端不存在时，才将 SENDING/UNKNOWN_NEED_AUDIT 释放为 FAILED_DEFINITE 并尝试补发",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument(
        "--screenshot",
        default=DEFAULT_DRYRUN_SHOT,
        help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）",
    )
    parser.add_argument("--keep-draft", action="store_true", default=False, help="dry-run 验真后保留输入框文本不清空")
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab（批量连跑时使用）")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_comment(args: argparse.Namespace) -> None:
    # Fast-fail static validation before waiting on flock
    try:
        raw_target, text = _resolve_args_fields(args)
        parse_target(raw_target, args.type)
    except ValueError as e:
        print(json.dumps({"ok": False, "error": str(e), "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    text_ok, text_err = validate_comment_text(text)
    if not text_ok:
        print(json.dumps({"ok": False, "error": text_err, "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
            owner="comment",
        )

    result, exit_code = run_comment(args)
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(exit_code)


def register_comment_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "comment",
        help="作品评论原子命令（work Tab + 6 步定位 + Draft.js 三信号 + 账本幂等 + 双验真，默认 dry-run）",
    )
    add_comment_arguments(p)
    p.set_defaults(fn=cmd_comment)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic work-comment CLI (default dry-run; explicit --send required)"
    )
    add_comment_arguments(parser)
    args = parser.parse_args()
    cmd_comment(args)


if __name__ == "__main__":
    main()
