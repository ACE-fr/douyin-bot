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

try:
    import websocket  # type: ignore
except ImportError:
    websocket = None  # type: ignore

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

DEFAULT_COMMENT_TIMEOUT = 45.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
MAX_COMMENT_CHARS = 500
INPUT_MIN_WIDTH = 120.0
INPUT_MIN_HEIGHT = 24.0
INPUT_MAX_HEIGHT = 200.0
HEADER_SAFE_TOP = 72.0

PUBLISH_URL_RE = re.compile(r"/aweme/v1/web/comment/publish/?(?:\?|$)")
COMMENT_LIST_URL_RE = re.compile(r"/aweme/v1/web/comment/list/?(?:\?|$)")
COMMENT_REPLY_LIST_URL_RE = re.compile(r"/aweme/v1/web/comment/list/reply/?(?:\?|$)")
AWEME_DETAIL_URL_RE = re.compile(r"/aweme/v1/web/aweme/detail/?(?:\?|$)")

COMMENT_RESTRICTED_DOM_RE = re.compile(
    r"作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|"
    r"仅互关朋友可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|"
    r"作者限制评论|作者已限制评论|作者设置了评论权限|"
    r"由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论"
)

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
        r"/(?:note|video|slides|article)/(\d{10,25})",
        r"[?&](?:modal_id|aweme_id|item_id)=(\d{10,25})",
    ):
        m = re.search(pat, s)
        if m:
            return m.group(1)
    return None


class ActionBudget:
    """Timeout + stderr-only heartbeat budget (uses monotonic clock; stdout stays pure JSON)."""

    def __init__(
        self,
        timeout_s: float = DEFAULT_COMMENT_TIMEOUT,
        heartbeat_s: float = DEFAULT_HEARTBEAT_INTERVAL,
        cleanup_buffer_s: float = 2.0,
    ) -> None:
        self.started_at = time.monotonic()
        self.timeout_s = max(0.0, float(timeout_s or 0.0))
        self.heartbeat_s = max(0.0, float(heartbeat_s or 0.0))
        self.cleanup_buffer_s = max(0.0, float(cleanup_buffer_s))
        self.last_heartbeat_at = self.started_at
        self.heartbeat_count = 0

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def remaining(self) -> float:
        if self.timeout_s <= 0.0:
            return float("inf")
        return max(0.0, (self.timeout_s - self.cleanup_buffer_s) - self.elapsed())

    def expired(self) -> bool:
        if self.timeout_s <= 0.0:
            return False
        return self.remaining() <= 0.0

    def beat(self, stage: str, detail: str = "", force: bool = False) -> bool:
        if self.heartbeat_s <= 0.0:
            return False
        now = time.monotonic()
        if not force and (now - self.last_heartbeat_at) < self.heartbeat_s:
            return False
        self.last_heartbeat_at = now
        self.heartbeat_count += 1
        cdpmod.emit_heartbeat(stage, max(0.0, now - self.started_at), detail=detail, enabled=True)
        return True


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
        # e.g. ?modal_id=<id> on /jingxuan or /user/... -> canonicalize to /video/<id> (Douyin auto-handles notes/articles)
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
        # Strictly match ONLY against the comment's actual author field (NEVER c_raw body text,
        # which would falsely match '@self_nickname' mentions inside other users' comments!)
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


def resolve_comment_ledger_key(
    aweme_id: str,
    reply_to: str = "",
    target_cid: str = "",
) -> Tuple[str, str]:
    """
    Compute (ledger_target_key, ledger_action_type) for douyin_actions.
      - Top-level comment: (aweme_id, "comment")
      - Sub-reply (--reply-to): (f"{aweme_id}:{scope}", "comment_reply")
        so replying to a specific comment NEVER collides with a top-level comment
        or a reply to another comment on the same work.
    """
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
      5. Comment text snippet match (also falls back here if colon was part of text)
    """
    q = (query or "").strip()
    if not q or not comments:
        return None

    # 1. Exact cid (15..22 digits)
    if re.fullmatch(r"\d{15,22}", q):
        for c in comments:
            if str(c.get("cid") or "").strip() == q:
                return c
        return None

    # 2. "author:snippet" or "author：snippet"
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

    # 3. Exact normalized author match
    for c in comments:
        ca = normalize_comment_text(str(c.get("author") or "")).lower()
        if ca and ca == ql:
            return c

    # 4. Author substring match
    for c in comments:
        ca = normalize_comment_text(str(c.get("author") or "")).lower()
        if ca and ql in ca:
            return c

    # 5. Comment text snippet match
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
    """
    Pure pre-submit comment restriction evaluator combining:
      - aweme/detail XHR fields (status.allow_comment, aweme_control.can_comment, comment_permission_info)
      - visible comment panel DOM text & disabled input signals
    Returns dict with restricted (bool), error_category, human_message, retryable, source, reason, detail.
    """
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
        status_code in cdpmod.RATE_LIMIT_ERROR_CODES
        or (status_code not in (None, 0) and cdpmod.RATE_LIMIT_MSG_RE.search(status_msg))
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
        translated = cdpmod.translate_douyin_error(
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
            "ledger_status": da.STATUS_FAILED_DEFINITE,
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
            "ledger_status": da.STATUS_CONFIRMED,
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
            tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action)
            if tr.get("human_message"):
                hmsg = tr["human_message"]
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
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

    tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action) if toast_text else None
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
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
        if websocket is None:
            raise RuntimeError("Missing 'websocket-client' package; install via requirements.txt")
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
        ws_timeout_exc = getattr(websocket, "WebSocketTimeoutException", TimeoutError)
        end = time.time() + duration
        while time.time() < end:
            rem = max(0.03, end - time.time())
            self.ws.settimeout(rem)
            try:
                raw = self.ws.recv()
                msg = json.loads(raw)
                if "method" in msg:
                    self.events.append(msg)
            except ws_timeout_exc:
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
        self.reply_lists: List[Dict[str, Any]] = []
        self.details: List[Dict[str, Any]] = []
        self.publish_requests: List[Dict[str, Any]] = []
        self.publish_responses: List[Dict[str, Any]] = []
        self.publish_failures: List[Dict[str, Any]] = []

    def reset_publish(self) -> None:
        self.publish_requests.clear()
        self.publish_responses.clear()
        self.publish_failures.clear()

    def drain(self, cdp: CDPClient) -> None:
        batch, cdp.events = cdp.events, []
        for ev in batch:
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
                elif status == 200 and COMMENT_REPLY_LIST_URL_RE.search(url):
                    self.pending[rid] = {"kind": "reply_list", "url": url, "status": status}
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
                elif kind == "reply_list" and isinstance(payload, dict):
                    self.reply_lists.append(payload)
                elif kind == "detail" and isinstance(payload, dict):
                    self.details.append(payload)
            except Exception:
                if kind == "publish" and rid in self.finished:
                    self.fetched.add(rid)
                    parsed = parse_publish_payload(None, http_status)
                    parsed["url"] = meta["url"].split("?")[0]
                    self.publish_responses.append(parsed)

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


# ---------------------------------------------------------------------------
# Page Interaction Helpers (Safety, Playback, Comments, Input Box, Draft.js)
# ---------------------------------------------------------------------------

def check_comment_restriction(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
) -> Dict[str, Any]:
    """
    Pre-submit comment restriction check combining captured aweme/detail XHR fields
    and visible comment area / input DOM indicators (excluding user comment items).
    """
    net.collect(cdp)
    detail_info = net.get_detail_for_aweme(aweme_id)
    try:
        raw_dom = cdp.eval_js("""(() => {
            const restrictRe = /作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|仅互关朋友可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|作者限制评论|作者已限制评论|作者设置了评论权限|由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论/;
            const vis = (el) => {
                if (!el) return false;
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 10 && r.height > 10;
            };
            let matchedText = '';
            let inputDisabled = false;
            let disabledText = '';
            let panelNotice = '';

            const inputBoxes = [...document.querySelectorAll('#comment-input-container, .comment-input-container, .comment-input-inner-container')].filter(vis);
            for (const box of inputBoxes) {
                const txt = String(box.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160);
                const m = txt.match(restrictRe);
                if (m) {
                    matchedText = m[0];
                    disabledText = txt;
                }
                const cls = String(box.className || '');
                const cs = getComputedStyle(box);
                const hasDisabledAttr = box.hasAttribute('disabled') || box.getAttribute('aria-disabled') === 'true' || /disabled/i.test(cls);
                if (hasDisabledAttr || (cs.pointerEvents === 'none' && m)) {
                    inputDisabled = true;
                    if (!disabledText) disabledText = txt;
                }
            }

            if (!matchedText) {
                const panels = [...document.querySelectorAll('#merge-all-comment-container, [data-e2e="comment-list"]')].filter(vis);
                for (const p of panels) {
                    const clone = p.cloneNode(true);
                    clone.querySelectorAll('[data-e2e="comment-item"]').forEach(n => n.remove());
                    const txt = String(clone.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 600);
                    const m = txt.match(restrictRe);
                    if (m) {
                        matchedText = m[0];
                        panelNotice = txt.slice(0, 160);
                        break;
                    }
                }
            }

            return {
                matched_text: matchedText,
                input_disabled: inputDisabled,
                disabled_text: disabledText,
                panel_notice: panelNotice,
            };
        })()""", timeout=5.0)
    except Exception:
        raw_dom = None
    dom_res = raw_dom if isinstance(raw_dom, dict) else {}
    return evaluate_comment_restriction(detail_info, dom_res)


def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    return cdpmod.check_safety(cdp)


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


def detect_page_type(cdp: CDPClient, detail_info: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(detail_info, dict) and detail_info.get("aweme_type") == 163:
        return "article"
    res = cdp.eval_js("""(() => {
        const p = location.pathname || '';
        const q = location.search || '';
        if (p.startsWith('/article/')) {
            return 'article';
        }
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


_VISIBLE_COMMENT_LIST_JS = """(() => {
    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
    }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
    lists.sort((a, b) => b.area - a.area);
    return lists.length ? lists[0].el : null;
})()"""


def expand_comment_section(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    page_type: str,
    budget: Optional[ActionBudget] = None,
) -> Dict[str, Any]:
    """
    Expand comment section safely:
      - /note/: semantic click on right-panel '评论(N)' / '评论(1.2万)' tab (if visible comment-list not already open),
        with trusted CDP mouse-click fallback when JS .click() doesn't switch the right sidebar
      - /video/ & /article/: ensure comment section is hydrated (scroll #comment-input-container into view if lazy)
      - modal/feed: click [data-e2e="feed-comment-icon"] inside active video if drawer closed
    """
    if page_type == "note":
        check_open_js = f"""(() => {{
            const list = {_VISIBLE_COMMENT_LIST_JS};
            const inputs = [...document.querySelectorAll('.comment-input-inner-container')].filter(el => {{
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width >= {INPUT_MIN_WIDTH} && r.height >= {INPUT_MIN_HEIGHT} && r.height <= {INPUT_MAX_HEIGHT};
            }});
            return {{has_list: Boolean(list), has_input: inputs.length > 0}};
        }})()"""
        already = cdp.eval_js(check_open_js) or {}
        if already.get("has_list") and already.get("has_input"):
            return {"action": "note_already_open"}

        # Poll up to 6.0s (budget-capped) in case /note/ right-panel tabs finish hydrating slowly on cold Pi loads
        click_res: Dict[str, Any] = {"clicked": False, "reason": "comment_tab_not_found"}
        tab_wait = 6.0
        if budget is not None:
            rem = budget.remaining()
            tab_wait = min(tab_wait, max(0.5, rem - 1.0))
        tab_dl = time.time() + tab_wait
        while True:
            if budget is not None:
                budget.beat("note_comment_tab", "waiting_for_tab")
            cur_open = cdp.eval_js(check_open_js) or {}
            if cur_open.get("has_list") and cur_open.get("has_input"):
                return {"action": "note_already_open"}
            click_res = cdp.eval_js("""(() => {
                const tabRe = /^评论(?:\\s*[\\(（]\\s*\\d+(?:\\.\\d+)?[万wW]?\\s*[\\)）]|\\s+\\d+(?:\\.\\d+)?[万wW]?)?$/;
                const findIn = (root) => {
                    const raw = [...root.querySelectorAll('div,span,button')].filter(el => {
                        if (el.closest('#douyin-header, header, nav, [data-e2e="comment-item"]')) return false;
                        if (el.children.length > 2) return false;
                        const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (!tabRe.test(t)) return false;
                        const cs = getComputedStyle(el);
                        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 10 && r.height > 10;
                    });
                    // Prefer deepest matching nodes (drop parent wrappers if a descendant also matched)
                    return raw.filter(el => !raw.some(other => other !== el && el.contains(other)));
                };
                const noteRoot = document.querySelector('[data-e2e="note-detail"]');
                let cands = noteRoot ? findIn(noteRoot) : [];
                if (!cands.length) cands = findIn(document);
                if (!cands.length) return {clicked: false, reason: 'comment_tab_not_found'};
                const score = (el) => {
                    let s = 0;
                    const r = el.getBoundingClientRect();
                    if (r.left > 700) s += 4;
                    else if (r.left > 500) s += 2;
                    const p = el.parentElement;
                    const gp = p ? p.parentElement : null;
                    if ((p && (p.innerText || '').includes('相关推荐')) || (gp && (gp.innerText || '').includes('相关推荐'))) s += 8;
                    if (el.children.length === 0) s += 1;
                    return s;
                };
                cands.sort((a, b) => score(b) - score(a));
                const pick = cands[0];
                const r = pick.getBoundingClientRect();
                pick.click();
                return {
                    clicked: true,
                    label: (pick.textContent || '').replace(/\\s+/g, ' ').trim(),
                    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                };
            })()""") or {}
            if click_res.get("clicked") or time.time() >= tab_dl or (budget is not None and budget.expired()):
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        if click_res.get("clicked"):
            vis_probe_js = f"""(() => {{
                const list = {_VISIBLE_COMMENT_LIST_JS};
                const inputs = [...document.querySelectorAll('.comment-input-inner-container')].filter(el => {{
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.width >= {INPUT_MIN_WIDTH} && r.height >= {INPUT_MIN_HEIGHT} && r.height <= {INPUT_MAX_HEIGHT};
                }});
                if (!list || !inputs.length) return -1;
                const items = list.querySelectorAll('[data-e2e="comment-item"]').length;
                const empty = /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
                return items > 0 ? items : (empty ? 0 : -1);
            }})()"""
            click_ts = time.time()
            dl = click_ts + 4.5
            did_cdp_fallback = False
            while time.time() < dl:
                if budget is not None:
                    budget.beat("note_comment_tab", "waiting_for_list")
                cdp.pump_events(0.25)
                net.collect(cdp)
                vis = cdp.eval_js(vis_probe_js)
                if isinstance(vis, int) and vis >= 0:
                    click_res["visible_items"] = vis
                    break
                # Live /note/ right-sidebar often ignores synthetic JS pick.click();
                # dispatch a trusted CDP mouse click after ~0.5s if visible list hasn't opened.
                if not did_cdp_fallback and (time.time() - click_ts >= 0.45):
                    rect = click_res.get("rect")
                    if isinstance(rect, list) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
                        cx = round(float(rect[0]) + float(rect[2]) / 2.0, 1)
                        cy = round(float(rect[1]) + float(rect[3]) / 2.0, 1)
                        try:
                            cdp.bring_to_front()
                        except Exception:
                            pass
                        cdp.human_click(cx, cy)
                        did_cdp_fallback = True
                        click_res["cdp_click_fallback"] = True
                        click_res["cdp_click_point"] = [cx, cy]
                if budget is not None and budget.expired():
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

    # /video/ & /article/ detail page: comments sit directly below player (often y > 720, lazy-loaded on scroll)
    # Wait briefly for initial XHR, and if comment list not hydrated yet, scroll #comment-input-container into view
    cdp.pump_events(0.8)
    net.collect(cdp)
    hydrated_js = f"""(() => {{
        const list = {_VISIBLE_COMMENT_LIST_JS};
        if (!list) return false;
        const items = list.querySelectorAll('[data-e2e="comment-item"]').length;
        const empty = /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
        return items > 0 || empty;
    }})()"""
    hydrated = cdp.eval_js(hydrated_js)
    scrolled_for_load = False
    if not hydrated:
        sc_res = cdpmod.scroll_to_comment_section(cdp)
        scrolled_for_load = bool(sc_res.get("scrolled"))
        dl = time.time() + 3.5
        while time.time() < dl:
            cdp.pump_events(0.25)
            net.collect(cdp)
            ok = cdp.eval_js(hydrated_js)
            if ok:
                break
    return {"action": f"{page_type}_comment_section", "scrolled_for_load": scrolled_for_load}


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
        const list = {_VISIBLE_COMMENT_LIST_JS};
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
        if (!list) {{
            return {{found_visible_list: false, total_dom_items: 0, empty_hint: false, header_count: headerCount, items: []}};
        }}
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
            let fiberAuthor = '';
            let fiberCid = '';
            let fiberText = '';
            try {{
                const ownPs = [...it.querySelectorAll('p')].filter(p => p.closest('[data-e2e="comment-item"]') === it && p.querySelector('svg[viewBox="0 0 20 20"]'));
                const probe = ownPs[0] || it;
                const fk = Object.keys(probe).find(k => k.startsWith('__reactFiber'));
                let f = fk ? probe[fk] : null;
                for (let d = 0; d < 16 && f; d++, f = f.return) {{
                    const pr = f.memoizedProps || {{}};
                    const ci = pr.commentInfo || pr.comment || pr.data;
                    if (ci && typeof ci === 'object' && (ci.cid || ci.comment_id)) {{
                        fiberCid = String(ci.cid || ci.comment_id || '');
                        fiberAuthor = String((ci.user && ci.user.nickname) || ci.nickname || '').trim().slice(0, 60);
                        fiberText = String(ci.text || '').trim().slice(0, 300);
                        break;
                    }}
                }}
            }} catch (_) {{}}
            let anchorAuthor = '';
            if (!fiberAuthor) {{
                const aNodes = [...it.querySelectorAll('a[href*="/user/"]')].filter(a => a.closest('[data-e2e="comment-item"]') === it);
                for (const a of aNodes) {{
                    const at = String(a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (at && !at.startsWith('@')) {{
                        anchorAuthor = at.slice(0, 60);
                        break;
                    }}
                }}
            }}
            const clone = it.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
            if (!cleaned.length && !fiberAuthor) continue;
            const author = fiberAuthor || anchorAuthor || (cleaned[0] || '').slice(0, 60);
            const rest = fiberText || (cleaned.slice(1).join(' ') || cleaned[0] || '').slice(0, 300);
            const rawText = cleaned.join(' ').slice(0, 360);
            items.push({{author, text: rest, raw_text: rawText, cid: fiberCid, source: fiberCid ? 'dom_fiber' : 'dom'}});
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


def clear_draft_editor(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> bool:
    """Clear Draft.js editor content cleanly via Ctrl+A + Backspace (with Selection fallback) and blur."""
    state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    if not state.get("draft_mounted"):
        return True
    el_js = (
        f"document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={target_nonce}]') "
        f"|| [...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
        if target_nonce
        else f"[...document.querySelectorAll('.comment-input-inner-container')][{idx}]"
    )
    if normalize_comment_text(state.get("draft_text") or ""):
        cdp.dispatch_key("a", "KeyA", 65, modifiers=2)
        time.sleep(0.05)
        cdp.dispatch_key("Backspace", "Backspace", 8)
        time.sleep(0.15)
        state2 = read_draft_signals(cdp, idx, target_nonce=target_nonce)
        if normalize_comment_text(state2.get("draft_text") or ""):
            # Fallback: explicitly select all children in Draft editor and press Backspace
            cdp.eval_js(f"""(() => {{
                const el = {el_js};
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
    after = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    cleared = normalize_comment_text(after.get("draft_text") or "") == ""
    try:
        cdp.eval_js("if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); true;")
    except Exception:
        pass
    return cleared


# ---------------------------------------------------------------------------
# Comment Item Discovery, Tagging & Sub-Reply Helpers (Live DOM Verified)
# ---------------------------------------------------------------------------

def collect_dom_comment_items_with_meta(
    cdp: CDPClient,
    include_nested: bool = True,
) -> Dict[str, Any]:
    """
    Enumerate visible [data-e2e="comment-item"] nodes inside visible [data-e2e="comment-list"],
    extracting React fiber metadata (cid, author, text, isDigged, diggCount) from each item's
    own like <p> / item fiber alongside cleaned DOM text.
    """
    raw = cdp.eval_js(f"""(() => {{
        const includeNested = {'true' if include_nested else 'false'};
        const list = {_VISIBLE_COMMENT_LIST_JS};
        if (!list) return {{found_list: false, reached_end: false, items: []}};
        const listText = list.innerText || '';
        const reachedEnd = /暂时没有更多评论|没有更多评论|暂无评论/.test(listText);
        const allNodes = [...list.querySelectorAll('[data-e2e="comment-item"]')];
        const items = [];

        const readFiberInfo = (itemEl) => {{
            const probes = [];
            const ownPs = [...itemEl.querySelectorAll('p')].filter(p => p.closest('[data-e2e="comment-item"]') === itemEl && p.querySelector('svg[viewBox="0 0 20 20"]'));
            if (ownPs.length) probes.push(ownPs[0]);
            probes.push(itemEl);
            for (const target of probes) {{
                try {{
                    const fk = Object.keys(target).find(k => k.startsWith('__reactFiber'));
                    let f = fk ? target[fk] : null;
                    for (let d = 0; d < 16 && f; d++, f = f.return) {{
                        const p = f.memoizedProps || {{}};
                        const ci = p.commentInfo || p.comment || p.data;
                        if (ci && typeof ci === 'object' && (ci.cid || ci.comment_id)) {{
                            const u = ci.user || {{}};
                            return {{
                                cid: String(ci.cid || ci.comment_id || ''),
                                author: String(u.nickname || ci.nickname || '').trim(),
                                text: String(ci.text || '').trim().slice(0, 300),
                                reply_id: String(ci.reply_id || ci.replyId || ''),
                                root_comment_id: String(ci.root_comment_id || ''),
                                is_digged: typeof p.isDigged === 'boolean' ? p.isDigged : (ci.user_digged === 1 ? true : (ci.user_digged === 0 ? false : null)),
                                digg_count: typeof ci.digg_count === 'number' ? ci.digg_count : (typeof p.otherDiggCount === 'number' ? p.otherDiggCount : null),
                            }};
                        }}
                    }}
                }} catch (_) {{}}
            }}
            return null;
        }};

        for (let i = 0; i < allNodes.length; i++) {{
            const it = allNodes[i];
            if (it.closest('.comment-input-container, .comment-input-inner-container')) continue;
            const isNested = Boolean(it.parentElement && it.parentElement.closest('[data-e2e="comment-item"]'));
            if (!includeNested && isNested) continue;
            const r = it.getBoundingClientRect();
            const cs = getComputedStyle(it);
            if (cs.display === 'none' || cs.visibility === 'hidden' || r.width <= 0 || r.height <= 0) continue;

            const clone = it.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
            const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : '';
            const domText = cleaned.length > 1 ? cleaned.slice(1).join(' ').slice(0, 300) : (cleaned[0] || '').slice(0, 300);
            const rawText = cleaned.join(' ').slice(0, 360);
            const fi = readFiberInfo(it);

            items.push({{
                dom_idx: i,
                is_nested: isNested,
                cid: (fi && fi.cid) || '',
                author: (fi && fi.author) || domAuthor,
                text: (fi && fi.text) || domText,
                raw_text: rawText,
                reply_id: (fi && fi.reply_id && fi.reply_id !== '0') ? fi.reply_id : '',
                is_digged: fi ? fi.is_digged : null,
                digg_count: fi ? fi.digg_count : null,
                source: (fi && fi.cid) ? 'dom_fiber' : 'dom',
            }});
        }}
        return {{found_list: true, reached_end: reachedEnd, total_nodes: allNodes.length, items}};
    }})()""")
    return raw if isinstance(raw, dict) else {"found_list": False, "reached_end": False, "items": []}


def _collect_xhr_comments_from_net(net: Any, aweme_id: str) -> List[Dict[str, Any]]:
    """Extract XHR comments from CommentNetworkCapture or ReactNetworkCapture."""
    out: List[Dict[str, Any]] = []
    seen = set()
    lists = list(getattr(net, "comment_lists", []) or []) + list(getattr(net, "reply_lists", []) or [])
    for pl in lists:
        if not isinstance(pl, dict) or pl.get("status_code") != 0:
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
                "reply_to_reply_id": str(c.get("reply_to_reply_id") or "").strip(),
                "source": "xhr",
            })
    return out


def _enrich_dom_items_with_xhr(
    dom_items: List[Dict[str, Any]],
    xhr_comments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Attach XHR cid / user_digged / digg_count metadata onto matching DOM items."""
    by_cid = {c["cid"]: c for c in xhr_comments if c.get("cid")}
    enriched: List[Dict[str, Any]] = []
    for d in dom_items:
        item = dict(d)
        matched_x = by_cid.get(item.get("cid", "")) if item.get("cid") else None
        if not matched_x:
            da_norm = normalize_comment_text(item.get("author") or "").lower()
            dt_norm = normalize_comment_text(item.get("text") or "")
            for x in xhr_comments:
                xa_norm = normalize_comment_text(x.get("author") or "").lower()
                xt_norm = normalize_comment_text(x.get("text") or "")
                author_ok = bool(da_norm and xa_norm and (da_norm == xa_norm or da_norm in xa_norm or xa_norm in da_norm))
                if author_ok and _comment_text_matches(xt_norm, dt_norm):
                    matched_x = x
                    break
        if matched_x:
            if not item.get("cid") and matched_x.get("cid"):
                item["cid"] = matched_x["cid"]
            if matched_x.get("user_digged") is not None:
                item["user_digged"] = matched_x["user_digged"]
            if matched_x.get("digg_count") is not None:
                item["digg_count"] = matched_x["digg_count"]
            item["xhr_match"] = matched_x
        enriched.append(item)
    return enriched


def scroll_visible_comment_list(
    cdp: CDPClient,
    delta_y: int = 620,
) -> Dict[str, Any]:
    """
    Scroll the exact visible [data-e2e="comment-list"] container (avoiding hidden 0x0 Copy 0 on /note/).
    Tags the visible list via cdpmod.tag_element_by_js, delegates wheel scrolling to cdpmod.human_scroll,
    and falls back to explicit scrollTop + Event('scroll') when wheel scrolling doesn't advance the list.
    """
    list_nonce = cdpmod.tag_element_by_js(cdp, _VISIBLE_COMMENT_LIST_JS)
    try:
        sel = f'[{cdpmod.TARGET_TAG_ATTR}="{list_nonce}"]' if list_nonce else '[data-e2e="comment-list"]'
        sres = cdpmod.human_scroll(cdp, delta_y=delta_y, target_selector=sel)
        if not isinstance(sres, dict):
            sres = {"moved": False, "reached_edge": False}
        if not sres.get("moved"):
            vis_expr = (
                f"document.querySelector('[{cdpmod.TARGET_TAG_ATTR}=\"{list_nonce}\"]') || ({_VISIBLE_COMMENT_LIST_JS})"
                if list_nonce
                else f"({_VISIBLE_COMMENT_LIST_JS})"
            )
            try:
                fb = cdp.eval_js(f"""(() => {{
                    const visList = {vis_expr};
                    let sc = null;
                    if (visList) {{
                        let cur = visList;
                        while (cur && cur !== document.body && cur !== document.documentElement) {{
                            const cs = getComputedStyle(cur);
                            if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {{
                                sc = cur;
                                break;
                            }}
                            cur = cur.parentElement;
                        }}
                    }}
                    if (!sc) sc = document.querySelector('.parent-route-container.route-scroll-container');
                    if (!sc) return {{moved: false, top: 0, max_top: 0, found: false}};
                    const before = sc.scrollTop;
                    const maxT = Math.max(0, sc.scrollHeight - sc.clientHeight);
                    if (maxT <= before + 2) {{
                        return {{moved: false, top: Math.round(before), max_top: Math.round(maxT), reached_edge: true, found: true}};
                    }}
                    sc.scrollTop = Math.min(maxT, before + {int(delta_y)});
                    sc.dispatchEvent(new Event('scroll', {{bubbles: true}}));
                    const after = sc.scrollTop;
                    return {{
                        moved: after !== before,
                        top_before: Math.round(before),
                        top: Math.round(after),
                        max_top: Math.round(maxT),
                        reached_edge: after >= maxT - 4,
                        found: true,
                    }};
                }})()""")
            except Exception:
                fb = None
            if isinstance(fb, dict):
                sres = dict(sres)
                if fb.get("moved"):
                    sres["moved"] = True
                    sres["reached_edge"] = bool(fb.get("reached_edge"))
                    sres["scroll_top_before"] = fb.get("top_before")
                    sres["scroll_top_after"] = fb.get("top")
                    sres["fallback"] = "scrollTop"
                elif fb.get("reached_edge"):
                    sres["reached_edge"] = True
        return sres
    finally:
        if list_nonce:
            cdpmod.clear_element_tag(cdp, list_nonce)


def scroll_and_find_comment_item(
    cdp: CDPClient,
    net: Any,
    aweme_id: str,
    query: str,
    max_scrolls: int = 18,
    budget: Optional[ActionBudget] = None,
    page_type: str = "",
) -> Dict[str, Any]:
    """
    Locate target comment item matching `query` (exact cid, 'author:snippet', author, or text),
    scrolling the visible comment list if needed, and tag the winning [data-e2e="comment-item"] with
    cdpmod.tag_element_by_js to prevent virtual-list index drift.
    """
    checked_count = 0
    timed_out = False
    stalled_edge_ticks = 0
    steps_taken = 0
    retried_open_panel = False
    for step in range(max_scrolls + 1):
        steps_taken = step
        if budget is not None:
            budget.beat("comment_search", f"step={step}/{max_scrolls} checked={checked_count}")
            if step > 0 and budget.expired():
                timed_out = True
                break
        net.collect(cdp)
        dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
        # Self-heal if /note/ comment tab didn't open on first attempt instead of spinning with checked=0 until timeout
        if not dom_snap.get("found_list") and checked_count == 0:
            if not retried_open_panel and (page_type in ("", "note", "modal")):
                retried_open_panel = True
                expand_comment_section(cdp, net, page_type or "note", budget=budget)
                cdp.pump_events(0.35)
                net.collect(cdp)
                dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
            if not dom_snap.get("found_list"):
                return {
                    "found": False,
                    "timed_out": False,
                    "target_comment": None,
                    "xhr_comment": None,
                    "item_nonce": None,
                    "scroll_steps": step,
                    "checked_count": 0,
                    "reason": "comment_list_not_visible",
                }
        xhr_comments = _collect_xhr_comments_from_net(net, aweme_id)
        enriched = _enrich_dom_items_with_xhr(dom_snap.get("items") or [], xhr_comments)
        prev_checked = checked_count
        checked_count = max(checked_count, len(enriched))
        if len(enriched) > prev_checked:
            stalled_edge_ticks = 0

        matched = select_reply_target_comment(enriched, query)
        if not matched and xhr_comments:
            # Fallback: query matched in XHR (e.g. cid when fiber didn't expose it) -> correlate by author+text
            xhr_hit = select_reply_target_comment(xhr_comments, query)
            if xhr_hit:
                xa = normalize_comment_text(xhr_hit.get("author") or "").lower()
                xt = normalize_comment_text(xhr_hit.get("text") or "")
                for d in enriched:
                    da_n = normalize_comment_text(d.get("author") or "").lower()
                    dt_n = normalize_comment_text(d.get("text") or "")
                    if da_n and xa and (da_n == xa or da_n in xa or xa in da_n) and _comment_text_matches(dt_n, xt):
                        matched = dict(d)
                        if not matched.get("cid") and xhr_hit.get("cid"):
                            matched["cid"] = xhr_hit["cid"]
                        if matched.get("user_digged") is None and xhr_hit.get("user_digged") is not None:
                            matched["user_digged"] = xhr_hit["user_digged"]
                        matched["xhr_match"] = xhr_hit
                        break

        if matched is not None:
            dom_idx = int(matched["dom_idx"])
            tag_js = (
                f"(() => {{ const list = {_VISIBLE_COMMENT_LIST_JS};"
                f" return list ? ([...list.querySelectorAll('[data-e2e=\"comment-item\"]')][{dom_idx}] || null) : null; }})()"
            )
            item_nonce = cdpmod.tag_element_by_js(cdp, tag_js)
            if item_nonce:
                return {
                    "found": True,
                    "target_comment": {
                        "cid": str(matched.get("cid") or ""),
                        "author": str(matched.get("author") or ""),
                        "text": str(matched.get("text") or "")[:200],
                        "is_nested": bool(matched.get("is_nested")),
                        "user_digged": matched.get("user_digged"),
                        "is_digged": matched.get("is_digged"),
                        "digg_count": matched.get("digg_count"),
                        "dom_idx": dom_idx,
                        "source": str(matched.get("source") or "dom"),
                    },
                    "xhr_comment": matched.get("xhr_match"),
                    "item_nonce": item_nonce,
                    "scroll_steps": step,
                    "checked_count": checked_count,
                }

        if dom_snap.get("reached_end") or step >= max_scrolls:
            break

        sc = scroll_visible_comment_list(cdp, delta_y=620)
        cdp.pump_events(0.55 if (not sc.get("moved") and sc.get("reached_edge")) else 0.45)
        net.collect(cdp)
        if sc.get("moved"):
            stalled_edge_ticks = 0
        elif sc.get("reached_edge"):
            stalled_edge_ticks += 1
            if stalled_edge_ticks >= 2:
                break

    return {
        "found": False,
        "timed_out": timed_out,
        "target_comment": None,
        "xhr_comment": None,
        "item_nonce": None,
        "scroll_steps": steps_taken,
        "checked_count": checked_count,
        "reason": "timeout_exceeded" if timed_out else "comment_item_not_found",
    }


def read_thread_replies_for_item(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    item_nonce: str,
    target_cid: str,
) -> Dict[str, Any]:
    """Read existing sub-replies belonging specifically to the target comment thread (for scoped dedupe)."""
    net.collect(cdp)
    xhr_replies = net.get_replies_for_cid(target_cid) if target_cid else []
    raw = cdp.eval_js(f"""(() => {{
        const item = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
        if (!item) return {{exists: false, collapsed_expand_btn: false, items: []}};
        const expandBtn = item.querySelector('button.comment-reply-expand-btn');
        const expandTxt = expandBtn ? String(expandBtn.innerText || '').trim() : '';
        const collapsed = Boolean(expandBtn && /展开\\d+条回复|展开更多/.test(expandTxt));
        const nested = [...item.querySelectorAll('[data-e2e="comment-item"]')].filter(n => n !== item && !n.closest('.comment-input-container, .comment-input-inner-container'));
        const items = [];
        for (const n of nested) {{
            const clone = n.cloneNode(true);
            clone.querySelectorAll('.comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起)$/.test(l));
            if (!cleaned.length) continue;
            items.push({{
                cid: '',
                author: cleaned[0].slice(0, 60),
                text: (cleaned.slice(1).join(' ') || cleaned[0]).slice(0, 300),
                raw_text: cleaned.join(' ').slice(0, 360),
                source: 'dom',
            }});
        }}
        return {{exists: true, collapsed_expand_btn: collapsed, items}};
    }})()""")
    dom_info = raw if isinstance(raw, dict) else {"exists": False, "collapsed_expand_btn": False, "items": []}
    dom_items = dom_info.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_replies, dom_items)
    audit_reliable = bool(dom_info.get("exists") and (not dom_info.get("collapsed_expand_btn") or len(xhr_replies) > 0))
    return {
        "replies": merged,
        "dom_items": dom_items,
        "xhr_count": len(xhr_replies),
        "collapsed_expand_btn": bool(dom_info.get("collapsed_expand_btn")),
        "audit_reliable": audit_reliable,
    }


def locate_and_prepare_reply_button(
    cdp: CDPClient,
    item_nonce: str,
) -> Dict[str, Any]:
    """
    Locate & tag the comment item's own '回复' button (live DOM: wrapper div with
    <svg viewBox="0 0 36 36"> + <span>回复</span> belonging directly to the tagged comment-item),
    scroll into view, run strict occlusion check + #douyin-header compensation.
    """
    find_btn_js = f"""(() => {{
        const item = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
        if (!item) return null;
        const spans = [...item.querySelectorAll('span, div, button')].filter(el => {{
            if (el.closest('[data-e2e="comment-item"]') !== item) return false;
            if (el.closest('.comment-input-container, .comment-input-inner-container')) return false;
            if (el.children.length > 0) return false;
            const t = (el.textContent || '').trim();
            if (t !== '回复') return false;
            const r = el.getBoundingClientRect();
            return r.width > 8 && r.height > 8;
        }});
        if (!spans.length) return null;
        const sp = spans[0];
        // Prefer wrapper div containing <svg viewBox="0 0 36 36"> + <span>回复</span>
        const wrap = sp.parentElement;
        if (wrap && wrap.closest('[data-e2e="comment-item"]') === item && wrap.querySelector('svg[viewBox="0 0 36 36"]')) {{
            return wrap;
        }}
        return sp;
    }})()"""

    btn_nonce = cdpmod.tag_element_by_js(cdp, find_btn_js)
    if not btn_nonce:
        return {"found": False, "reason": "reply_button_not_found_in_comment_item"}

    rect_info = cdp.eval_js(f"""(() => {{
        const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {{
            viewport: {{width: window.innerWidth || 1280, height: window.innerHeight || 720}},
            rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right}},
        }};
    }})()""")
    if not isinstance(rect_info, dict) or not rect_info.get("rect"):
        cdpmod.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_rect_missing"}

    vp = rect_info["viewport"]
    rect_before = rect_info["rect"]
    scrolled = False
    if needs_scroll_into_view(rect_before, vp):
        cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
            if (!el) return false;
            el.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occ() -> Dict[str, Any]:
        r = cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{btn_nonce}"]');
            if (!el) return null;
            const b = el.getBoundingClientRect();
            return {{x: b.x, y: b.y, width: b.width, height: b.height, top: b.top, bottom: b.bottom, left: b.left, right: b.right}};
        }})()""")
        if not isinstance(r, dict) or r.get("width", 0) <= 0 or r.get("height", 0) <= 0:
            return {"missing": True}
        pt = {"x": round(float(r["x"]) + float(r["width"]) / 2.0, 1), "y": round(float(r["y"]) + float(r["height"]) / 2.0, 1)}
        occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=btn_nonce)
        return {"rect": r, "click_point": pt, "occlusion": occ}

    m = _measure_and_occ()
    if m.get("missing"):
        cdpmod.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    occ_cur = m.get("occlusion") or {}
    if not occ_cur.get("ok") and not occ_cur.get("hit_is_login_or_captcha"):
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
        cdpmod.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    r_after = m["rect"]
    return {
        "found": True,
        "btn_nonce": btn_nonce,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    }


def click_reply_and_wait_composer(
    cdp: CDPClient,
    item_nonce: str,
    reply_btn_loc: Dict[str, Any],
    target_author: str = "",
    timeout_sec: float = 2.5,
    page_type: str = "video",
) -> Dict[str, Any]:
    """
    Click the comment's '回复' button and wait for the reply composer to become ready:
      - Priority 1 ('inline', /video/ & /article/): .comment-input-inner-container mounted inside the tagged comment-item
      - Priority 2 ('shared'): visible .comment-input-inner-container whose placeholder contains '回复'
      - Priority 3 ('note_main', /note/ right sidebar): visible bottom main .comment-input-inner-container focused with Draft.js 3 signals ready
    """
    t0 = time.time()
    cdp.bring_to_front()
    # Blur any pre-existing focus so post-click activeElement strictly proves the '回复' click focused the composer
    try:
        cdp.eval_js("if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); true;")
    except Exception:
        pass
    time.sleep(0.08)
    pt = reply_btn_loc["click_point"]
    cdp.human_click(pt["x"], pt["y"])

    allow_note_main_js = "true" if page_type == "note" else "false"
    dl = time.time() + timeout_sec
    last_probe: Dict[str, Any] = {}
    while time.time() < dl:
        time.sleep(0.12)
        raw = cdp.eval_js(f"""(() => {{
            const allowNoteMain = {allow_note_main_js};
            const item = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
            const allInputs = [...document.querySelectorAll('.comment-input-inner-container')];
            const isVisBox = (el) => {{
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width >= {INPUT_MIN_WIDTH} && r.height >= {INPUT_MIN_HEIGHT} && r.height <= {INPUT_MAX_HEIGHT} && cs.display !== 'none' && cs.visibility !== 'hidden';
            }};
            const inspectBox = (el) => {{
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
                const phEl = container.querySelector('.public-DraftEditorPlaceholder-inner') || el.querySelector('.public-DraftEditorPlaceholder-inner');
                const placeholder = String((phEl ? phEl.innerText : '') || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
                return {{focusClass, draftMounted, activeFocused, placeholder}};
            }};
            // Priority 1: inline reply composer mounted directly inside the tagged comment-item (/video/, /article/)
            let box = null;
            let mode = '';
            if (item) {{
                const inlines = [...item.querySelectorAll('.comment-input-inner-container')].filter(isVisBox);
                if (inlines.length) {{
                    box = inlines[0];
                    mode = 'inline';
                }}
            }}
            // Priority 2: fallback visible composer whose placeholder contains '回复'
            if (!box) {{
                for (const cand of allInputs) {{
                    if (!isVisBox(cand)) continue;
                    const ph = cand.querySelector('.public-DraftEditorPlaceholder-inner');
                    const phTxt = String((ph ? ph.innerText : cand.innerText) || '').trim();
                    if (/回复/.test(phTxt)) {{
                        box = cand;
                        mode = 'shared';
                        break;
                    }}
                }}
            }}
            // Priority 3 (/note/): clicking '回复' focuses the visible bottom-right main composer
            if (!box && allowNoteMain) {{
                const visCands = allInputs.filter(isVisBox);
                for (const cand of visCands) {{
                    const st = inspectBox(cand);
                    if (st.focusClass && st.draftMounted && st.activeFocused) {{
                        box = cand;
                        mode = 'note_main';
                        break;
                    }}
                }}
            }}
            if (!box) return {{mounted: false, ready: false, focus_class: false, draft_mounted: false, active_focused: false, mode: '', placeholder: ''}};
            const idx = allInputs.indexOf(box);
            const st = inspectBox(box);
            const replyModeOk = (mode === 'inline') || /回复/.test(st.placeholder) || (mode === 'note_main' && st.focusClass && st.draftMounted && st.activeFocused);
            const r = box.getBoundingClientRect();
            const rightCt = box.querySelector('.commentInput-right-ct');
            const rr = rightCt ? rightCt.getBoundingClientRect() : null;
            return {{
                mounted: true,
                idx,
                mode,
                placeholder: st.placeholder,
                reply_mode_ok: replyModeOk,
                focus_class: st.focusClass,
                draft_mounted: st.draftMounted,
                active_focused: st.activeFocused,
                ready: Boolean(replyModeOk && st.focusClass && st.draftMounted && st.activeFocused),
                rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right}},
                right_ct_rect: rr ? {{x: rr.x, y: rr.y, width: rr.width, height: rr.height, left: rr.left, right: rr.right}} : null,
            }};
        }})()""")
        if isinstance(raw, dict):
            last_probe = raw
            if raw.get("mounted") and not raw.get("active_focused") and raw.get("rect") and (time.time() - t0) > 0.6:
                # Gently click left text zone once if inline/shared box mounted but didn't auto-focus
                pt_in = compute_safe_click_point(raw["rect"], raw.get("right_ct_rect"))
                cdp.human_click(pt_in["x"], pt_in["y"])
            if raw.get("ready"):
                idx = int(raw["idx"])
                if raw.get("mode") == "inline":
                    tag_in_js = (
                        f"(() => {{ const it = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}=\"{item_nonce}\"]');"
                        f" return (it && it.querySelector('.comment-input-inner-container')) || [...document.querySelectorAll('.comment-input-inner-container')][{idx}] || null; }})()"
                    )
                else:
                    tag_in_js = f"[...document.querySelectorAll('.comment-input-inner-container')][{idx}] || null"
                in_nonce = cdpmod.tag_element_by_js(cdp, tag_in_js)
                return {
                    **raw,
                    "target_nonce": in_nonce,
                    "click_point": compute_safe_click_point(raw["rect"], raw.get("right_ct_rect")) if raw.get("rect") else pt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "target_author": target_author,
                }

    return {
        **last_probe,
        "ready": False,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "target_author": target_author,
    }


def close_reply_composer_cleanly(
    cdp: CDPClient,
    input_idx: int,
    input_nonce: Optional[str] = None,
    item_nonce: Optional[str] = None,
    reply_btn_nonce: Optional[str] = None,
    reply_mode: str = "",
) -> Dict[str, Any]:
    """
    Dry-run cleanup for reply composer:
      1. Clear Draft.js draft text and blur
      2. Press Escape
      3. ONLY when an inline reply box is still mounted inside the tagged comment-item (not /note/ note_main),
         re-click the '回复' button to toggle it closed cleanly.
    """
    cleared = clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
    try:
        cdp.dispatch_key("Escape", "Escape", 27)
        time.sleep(0.10)
    except Exception:
        pass
    closed = True
    if item_nonce and reply_mode != "note_main":
        still_open = bool(cdp.eval_js(f"""(() => {{
            const it = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
            if (!it) return false;
            const box = it.querySelector('.comment-input-inner-container');
            if (!box) return false;
            const r = box.getBoundingClientRect();
            return r.width >= {INPUT_MIN_WIDTH} && r.height >= {INPUT_MIN_HEIGHT};
        }})()"""))
        if still_open and reply_btn_nonce:
            btn_rect = cdp.eval_js(f"""(() => {{
                const b = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{reply_btn_nonce}"]');
                if (!b) return null;
                const r = b.getBoundingClientRect();
                return (r.width > 8 && r.height > 8) ? {{x: r.x + r.width / 2, y: r.y + r.height / 2}} : null;
            }})()""")
            if isinstance(btn_rect, dict):
                occ = cdpmod.check_strict_occlusion_at_point(cdp, btn_rect["x"], btn_rect["y"], nonce=reply_btn_nonce)
                if occ.get("ok"):
                    cdp.human_click(btn_rect["x"], btn_rect["y"])
                    time.sleep(0.15)
            still_open = bool(cdp.eval_js(f"""(() => {{
                const it = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{item_nonce}"]');
                if (!it) return false;
                const box = it.querySelector('.comment-input-inner-container');
                return Boolean(box && box.getBoundingClientRect().width >= {INPUT_MIN_WIDTH});
            }})()"""))
        closed = not still_open
    return {"cleared": cleared, "closed": closed}


def count_matching_all_dom_comments(
    cdp: CDPClient,
    target_text: str,
    item_nonce: Optional[str] = None,
) -> int:
    """
    Count visible [data-e2e="comment-item"] entries (including nested sub-replies, strictly
    excluding composer input boxes) whose text matches `target_text`.
    When `item_nonce` is provided, counts inside that parent comment-item (falling back to visible comment list).
    """
    scope_js = (
        f"document.querySelector('[{cdpmod.TARGET_TAG_ATTR}=\"{item_nonce}\"]') || ({_VISIBLE_COMMENT_LIST_JS})"
        if item_nonce
        else f"({_VISIBLE_COMMENT_LIST_JS})"
    )
    raw = cdp.eval_js(f"""(() => {{
        const root = {scope_js};
        if (!root) return [];
        const nodes = [...root.querySelectorAll('[data-e2e="comment-item"]')].filter(n => !n.closest('.comment-input-container, .comment-input-inner-container'));
        const out = [];
        for (const n of nodes) {{
            const clone = n.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
            const txt = String(clone.innerText || '').replace(/\\s+/g, ' ').trim();
            if (txt) out.push(txt.slice(0, 360));
        }}
        return out;
    }})()""")
    if not isinstance(raw, list):
        return 0
    return sum(1 for t in raw if _comment_text_matches(str(t), target_text))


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
    reply_to = (getattr(args, "reply_to", None) or "").strip()
    is_reply = bool(reply_to)
    reply_to_is_cid = bool(is_reply and re.fullmatch(r"\d{15,22}", reply_to))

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

    # 2. Early ledger pre-check when task_id & deterministic ledger key are already known
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target_key = ""
    ledger_action_type = "comment_reply" if is_reply else "comment"
    can_early_ledger_check = bool(task_id and expected_id and (not is_reply or reply_to_is_cid))
    if can_early_ledger_check:
        ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
            expected_id or "", reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
        )
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if db_path.exists() else None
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
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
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
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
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
    budget = ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    enter_dispatched = False
    aweme_id = expected_id or ""
    input_idx: Optional[int] = None
    input_nonce: Optional[str] = None
    item_nonce: Optional[str] = None
    reply_btn_nonce: Optional[str] = None
    reply_target_info: Optional[Dict[str, Any]] = None
    reply_mode_info: Optional[Dict[str, Any]] = None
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

        # Wait for page hydration (strictly require visible hydrated nodes, not 0x0 SSR stubs;
        # tolerate transient navigation errors from /video/->/note/ or v.douyin.com redirects)
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("comment_hydrate", f"target={aweme_id or raw_target}")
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
                    const hasCommentList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
                    const hasPlayer = Boolean(document.querySelector('xg-icon.xgplayer-play, video'));
                    return (hasVisibleVideoInfo && hasPlayer) || hasVisibleInput || (p.startsWith('/article/') && hasCommentList);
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
            if task_id and (not is_reply or reply_to_is_cid):
                ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                    aweme_id, reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
                )
                if real_send:
                    da.init_schema(db_path)
                existing_row = da.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if db_path.exists() else None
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
                            "reply_to": reply_to or None,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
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
                            "reply_to": reply_to or None,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        if not ledger_target_key:
            ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                aweme_id, reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
            )

        # 6. Read-first playback stop & disable autoplay
        playback = read_and_stop_playback(cdp)

        # 7. Detect rendered page type and expand comment section
        budget.beat("comment_panel", f"aweme={aweme_id}")
        page_type = detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
        panel_info = expand_comment_section(cdp, net, page_type, budget=budget)

        # 7B. Pre-submit comment restriction precheck (aweme/detail + visible comment panel DOM)
        restriction = check_comment_restriction(cdp, net, aweme_id=aweme_id)
        if restriction.get("restricted"):
            if real_send and task_id:
                da.init_schema(db_path)
                da.mark(
                    task_id,
                    ledger_target_key,
                    ledger_action_type,
                    da.STATUS_FAILED_DEFINITE,
                    detail=f"comment_restricted:{restriction['reason']}",
                    upsert=True,
                    db_path=db_path,
                )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "comment_restricted",
                "reason": restriction["reason"],
                "error_code": restriction.get("error_code"),
                "error_category": "permission_denied",
                "human_message": restriction.get("human_message") or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
                "retryable": False,
                "toast_text": "",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "ledger_status": da.STATUS_FAILED_DEFINITE if (real_send and task_id) else None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "restriction": restriction,
                "playback": playback,
                "comment_panel": panel_info,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 8. Read baseline comments & run dedupe audit (or locate reply target for --reply-to)
        snap_before = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        comments_before_summary = {
            "xhr_total": snap_before["xhr_total"],
            "dom_item_count": snap_before["dom_item_count"],
            "header_count": snap_before["header_count"],
            "audit_reliable": snap_before["audit_reliable"],
            "checked_count": len(snap_before["comments"]),
        }

        if is_reply:
            # 8-REPLY: Locate & tag target comment item (scrolling comment list if needed)
            find_res = scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=reply_to, budget=budget, page_type=page_type
            )
            if not find_res.get("found"):
                is_to = bool(find_res.get("timed_out"))
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "timed_out": is_to,
                    "error": "timeout_exceeded" if is_to else "reply_target_not_found",
                    "reason": find_res.get("reason", "comment_item_not_found"),
                    "error_code": None,
                    "error_category": "timeout" if is_to else "target_missing",
                    "human_message": (
                        f"在超时预算内未找到匹配 --reply-to={reply_to!r} 的目标评论"
                        if is_to
                        else f"未在评论区找到匹配 --reply-to={reply_to!r} 的目标评论"
                    ),
                    "retryable": is_to,
                    "toast_text": "",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to,
                    "page_type": page_type,
                    "url": cur_url,
                    "comments_before": comments_before_summary,
                    "reply_search": find_res,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            item_nonce = find_res.get("item_nonce")
            reply_target_info = find_res.get("target_comment") or {}
            resolved_target_cid = (reply_target_info.get("cid") or "").strip()
            ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                aweme_id, reply_to=reply_to, target_cid=resolved_target_cid
            )

            # Deferred ledger pre-check when --reply-to was non-cid (or short URL)
            if task_id and (ledger_precheck is None or not reply_to_is_cid):
                if real_send:
                    da.init_schema(db_path)
                existing_row = da.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if db_path.exists() else None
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
                            "reply_to": reply_to,
                            "reply_target": reply_target_info,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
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
                            "reply_to": reply_to,
                            "reply_target": reply_target_info,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

            # Scoped dedupe: ONLY check replies within this target comment's thread!
            thread_snap = read_thread_replies_for_item(cdp, net, item_nonce or "", resolved_target_cid)
            dedupe = check_duplicate_comments(
                thread_snap["replies"],
                author_substr=args.author,
                target_text=text,
                mode=args.dedupe,
            )
            dedupe["scope"] = "reply_thread"
            dedupe["thread_replies_checked"] = len(thread_snap["replies"])
            comments_before_summary["thread_audit_reliable"] = thread_snap["audit_reliable"]
        else:
            dedupe = check_duplicate_comments(
                snap_before["comments"],
                author_substr=args.author,
                target_text=text,
                mode=args.dedupe,
            )

        if dedupe["duplicate"]:
            matched_cid = (dedupe.get("matched_comment") or {}).get("cid") or None
            if real_send and task_id:
                da.mark(
                    task_id, ledger_target_key, ledger_action_type, da.STATUS_CONFIRMED,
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
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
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

        # 9 & 10. Open & focus composer (sub-reply '回复' flow OR top-level input box flow)
        if is_reply:
            loc = locate_and_prepare_reply_button(cdp, item_nonce or "")
            if not loc.get("found"):
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_button_not_found",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "url": cur_url,
                    "input_locate": loc,
                    "comments_before": comments_before_summary,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            reply_btn_nonce = loc.get("btn_nonce")
            occ = loc.get("occlusion") or {}
            if not occ.get("ok"):
                occ_safety = check_safety(cdp)
                if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                    reason = (
                        "occluded_by_login_or_captcha_refused"
                        if occ.get("hit_is_login_or_captcha")
                        else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                    )
                    log_safety_pause(f"comment_reply_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "reply_to": reply_to,
                        "reply_target": reply_target_info,
                        "input_locate": loc,
                        "safety": occ_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_button_occluded",
                    "aweme_id": aweme_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "input_locate": loc,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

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

            signals = click_reply_and_wait_composer(
                cdp,
                item_nonce=item_nonce or "",
                reply_btn_loc=loc,
                target_author=str((reply_target_info or {}).get("author") or ""),
                page_type=page_type,
            )
            reply_mode_info = {
                "mode": signals.get("mode"),
                "placeholder": signals.get("placeholder"),
                "reply_mode_ok": bool(signals.get("reply_mode_ok")),
            }
            if not signals.get("ready"):
                sig_safety = check_safety(cdp)
                if sig_safety["captcha_detected"] or sig_safety["login_expired"]:
                    reason = "captcha_detected" if sig_safety["captcha_detected"] else "login_expired"
                    log_safety_pause(f"comment_reply_click_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "reply_to": reply_to,
                        "reply_target": reply_target_info,
                        "signals": signals,
                        "safety": sig_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_composer_not_ready",
                    "aweme_id": aweme_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "input_locate": loc,
                    "signals": signals,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            input_idx = int(signals.get("idx", 0))
            input_nonce = signals.get("target_nonce")
            composer_click_pt = signals.get("click_point") or loc["click_point"]
        else:
            # 9. Locate top-level input box (semantic-first + geometry-filtered), scrollIntoView center, occlusion check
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
            composer_click_pt = loc["click_point"]
            signals = click_and_wait_three_signals(cdp, input_idx, composer_click_pt, target_nonce=input_nonce)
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
        pre_state = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        if normalize_comment_text(pre_state.get("draft_text") or ""):
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            signals = click_and_wait_three_signals(cdp, input_idx, composer_click_pt, target_nonce=input_nonce)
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
        after_type_state = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        draft_check = verify_draft_text(after_type_state.get("draft_text") or "", text)
        if not draft_check["matched"]:
            if is_reply:
                close_reply_composer_cleanly(
                    cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                    reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                )
            else:
                clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "draft_text_mismatch",
                "aweme_id": aweme_id,
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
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
            reply_closed = None
            if not getattr(args, "keep_draft", False):
                if is_reply:
                    cleanup = close_reply_composer_cleanly(
                        cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                        reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                    )
                    draft_cleared = bool(cleanup.get("cleared"))
                    reply_closed = bool(cleanup.get("closed"))
                else:
                    draft_cleared = clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)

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
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
                "reply_mode": reply_mode_info,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "comment_panel": panel_info,
                "dedupe": dedupe,
                "ledger_precheck": ledger_precheck,
                "input_locate": loc,
                "signals": signals,
                "draft_verify": {**draft_check, "cleared": draft_cleared, **({"reply_closed": reply_closed} if is_reply else {})},
                "comments_before": comments_before_summary,
                "comments_after": comments_after_summary,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 13. REAL SEND PATH: audit-retry release (if requested) -> claim() -> Enter -> dual verify -> mark()
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            audit_ok = bool(comments_before_summary.get("thread_audit_reliable") if is_reply else snap_before["audit_reliable"])
            if not audit_ok:
                if is_reply:
                    close_reply_composer_cleanly(cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce)
                else:
                    clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
                    "ledger_precheck": ledger_precheck,
                    "comments_before": comments_before_summary,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code
            da.release_for_retry_after_audit(
                task_id,
                ledger_target_key,
                ledger_action_type,
                audit_detail=f"audit_absent_before_retry:{args.dedupe}",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            ledger_target_key,
            ledger_action_type,
            detail=f"sending:{normalize_comment_text(text)[:40]}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            if is_reply:
                close_reply_composer_cleanly(
                    cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                    reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                )
            else:
                clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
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
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            da.mark(task_id, ledger_target_key, ledger_action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "claim": claim_res,
                "safety": pre_send_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre_enter = pre_send_safety["url"] or str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre_enter) != aweme_id:
            da.mark(task_id, ledger_target_key, ledger_action_type, da.STATUS_FAILED_DEFINITE, detail="drifted_before_enter", db_path=db_path)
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

        pre_enter_sig = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        if not check_three_signals(pre_enter_sig) or not verify_draft_text(pre_enter_sig.get("draft_text") or "", text)["matched"]:
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            da.mark(task_id, ledger_target_key, ledger_action_type, da.STATUS_FAILED_DEFINITE, detail="lost_focus_or_text_before_enter", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "lost_focus_or_text_before_enter",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Count matching-text DOM comments before Enter so post-Enter DOM read-back checks for NEW appearance
        if is_reply:
            before_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
        else:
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
        toast_text = ""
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
                    time.sleep(0.35)
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break

            if is_reply:
                after_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
            else:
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
        if not toast_text and (not publish_res or publish_res.get("status_code") != 0):
            toast_text = cdpmod.capture_visible_toast(cdp)
        snap_post = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        if is_reply:
            after_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
        else:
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
            toast_text=toast_text,
            action=ledger_action_type,
        )

        # Persist outcome in douyin_actions ledger
        da.mark(
            task_id,
            ledger_target_key,
            ledger_action_type,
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
            "reply_to": reply_to or None,
            "reply_target": reply_target_info,
            "reply_mode": reply_mode_info,
            "ledger_target": ledger_target_key,
            "ledger_action_type": ledger_action_type,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "cid": outcome["cid"],
            "reply_id": outcome.get("reply_id"),
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_confirmed": outcome["dom_confirmed"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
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
        if claimed_row and task_id and ledger_target_key:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    ledger_target_key,
                    ledger_action_type,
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
            "reply_to": reply_to or None,
            "ledger_target": ledger_target_key or None,
            "ledger_action_type": ledger_action_type,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and enter_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        for _nonce in (input_nonce, reply_btn_nonce, item_nonce):
            if _nonce:
                cdpmod.clear_element_tag(cdp, _nonce)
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
    parser.add_argument(
        "--reply-to",
        default="",
        help="楼中楼回复指定评论（支持 cid、'作者:片段'、作者昵称或评论文本片段）",
    )
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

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
    parser.add_argument("--timeout", type=float, default=DEFAULT_COMMENT_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_COMMENT_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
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
