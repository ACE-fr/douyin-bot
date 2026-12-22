#!/opt/seestars/venv/bin/python
"""
douyin_read.py — 抖音作品全量只读阅读、长文解析与快速评论巡检工具

核心保证：
  1. 双 Tab 隔离：强制在 work Tab 操作，代码层硬拦截对 chat Tab 的非 /chat 导航，
     拒绝在 work Tab 打开 /chat；finally 必然停播、关闭多余非 chat Tab、停泊 work Tab
     至 about:blank 并把前台焦点切回 chat Tab。
  2. 统一互斥锁：默认检测是否已在 run-with-lock.sh 保护下；若直接调用且未传 --no-lock，
     自动经 /opt/seestars/bin/run-with-lock.sh --wait 排队拿锁，既防并发又不自死锁。
  3. 严守零写操作：绝不点赞/评论/收藏/关注/发私信，绝不点主站「一键登录」弹窗；
     检测验证码或掉登立即停手并记录，不硬闯。
  4. 单次加载极速自动判型（run_read_auto）：
     - 仅导航一次，在 1-3s 内综合 location.href（/note/、/slides/、/article/、/video/）、
       aweme/detail XHR（aweme_type）与可见 DOM 立即判型，杜绝错型空等 14s 与重复停泊重载。
     - 支持 --comments-only 直接走快速评论通道，跳过所有翻图与视频抽帧。
  5. 完整读取模式：
     - read-note：先读状态再停播防跳，读出总张数 x/y，逐张翻完 1..y 并核验序号与画面，
       缺任何一张或翻不动即 read_complete=false 并写明 missing。
     - read-video：读时长/文案/作者，按时长比例抽帧覆盖开头/中段/结尾（<=20s 3 帧，
       >20s 每多 30s 加 1 帧，默认上限 12 帧），优先浏览器 seek 抽帧并做黑屏检测，
       黑屏/seek 失败自动回退 ffmpeg 直抽，仍缺失即 read_complete=false。
     - read-article：原生 /article/ 长文阅读器，提取标题/作者/发布时间/结构化正文段落/
       内嵌图片 URL（可选视口截图）与热评，绝不空等 xgplayer-play 或 x/y 计数器。
     - comments：零翻图、零抽帧的快速评论巡检器，直达评论区并消费
       /aweme/v1/web/comment/list/ 与 /aweme/v1/web/comment/list/reply/ XHR（含 DOM 兜底），
       支持 --limit、--with-replies、--max-reply-threads、--replies-of、--sort 与限评识别。
  6. 超时与心跳保护：
     - --timeout（默认 read=45s, comments=25s, 0=不限）留出清理缓冲，超时前优雅退出并
       返回已采集的全部数据 + timed_out=true + missing=["timeout_exceeded"]。
     - --heartbeat（默认 5s, 0=关闭）周期向 stderr 输出心跳进度，保持 stdout 纯净 JSON。

退出码：
  0  - 读取完整（read_complete=true 或 comments 成功）
  1  - 运行时 / CDP 异常
  2  - 参数错误或拒绝非法目标（如 /chat URL）
  3  - 触发验证码或登录失效（立即停手）
  4  - 读取不完整或超时（read_complete=false / timed_out=true，详见 JSON 的 missing 字段）
  75 - 等待互斥锁超时（由 run-with-lock.sh --wait 返回）
"""

import argparse
import base64
import hashlib
import html
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import websocket
except ImportError:
    websocket = None  # type: ignore[assignment]

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))
import douyin_cdp as cdpmod  # noqa: E402

CDP_HTTP = cdpmod.CDP_HTTP
WORK_PARK_URL = cdpmod.WORK_PARK_URL
DEFAULT_OUT_DIR = cdpmod.TMP_DIR
LOCK_WRAPPER = cdpmod.LOCK_WRAPPER
DEFAULT_LOCKFILE = cdpmod.DEFAULT_LOCKFILE
STATE_DB = cdpmod.STATE_DB

DEFAULT_MAX_FRAMES = 12
HARD_MAX_FRAMES = 20
AUTO_CLEANUP_KEEP_WORKS = 5
AUTO_CLEANUP_KEEP_DIAGS = 3
AUTO_CLEANUP_MAX_AGE_SEC = 24 * 3600
AUTO_CLEANUP_MAX_BYTES = 30 * 1024 * 1024

CAPTION_MAX_BYTES = 512 * 1024
CAPTION_FETCH_TIMEOUT = 5.0
STORYBOARD_TARGET_MAX_BYTES = 120 * 1024
DEFAULT_AUDIO_MAX_SEC = 300
HARD_MAX_AUDIO_SEC = 1800
STORYBOARD_MODES = ("auto", "2x3", "3x3", "4x3", "off")
AUDIO_MODES = ("off", "auto", "always")

DEFAULT_READ_TIMEOUT = 45.0
DEFAULT_COMMENTS_TIMEOUT = 25.0
DEFAULT_HEARTBEAT_INTERVAL = 5.0
TIMEOUT_CLEANUP_BUFFER = 2.0
AUTO_DETECT_MAX_WAIT = 4.5

# Douyin aweme_type sets (verified against live Pi XHR schemas: 163 = /article/)
NOTE_AWEME_TYPES = frozenset({2, 68, 150})
VIDEO_AWEME_TYPES = frozenset({0, 4, 51, 55, 58, 61, 109, 145})
ARTICLE_AWEME_TYPES = frozenset({151, 152, 160, 163})

RESTRICTED_COMMENT_CODES = frozenset({2149, 3002039, 3002122, 3002123, 3002124})
RESTRICTED_COMMENT_TEXT_RE = re.compile(
    r"作者已关闭评论|作者仅允许.*评论|作者设置.*评论|作者限制评论|限制评论|暂不支持评论|"
    r"已关闭评论|评论已关闭|仅互关.*评论|仅粉丝.*评论|仅好友.*评论|部分用户可评|当前作品暂不支持评论"
)

ARTICLE_NOISE_LINE_RE = re.compile(
    r"^(?:展开|收起|分享|回复|点赞|收藏|评论|关注|已关注|互相关注|私信|举报|"
    r"相关推荐|大家都在搜|打开抖音|下载抖音|登录查看更多|暂无评论|抢首评|"
    r"暂时没有更多评论|留下你的精彩评论吧|\.\.\.|…)$"
)

COMMENT_LIST_REPLY_RE = re.compile(r"/aweme/v1/web/comment/list/reply/?(?:\?|$)")
COMMENT_LIST_RE = re.compile(r"/aweme/v1/web/comment/list/?(?:\?|$)")
AWEME_DETAIL_RE = re.compile(r"/aweme/v1/web/aweme/detail/?(?:\?|$)")


# ---------------------------------------------------------------------------
# Timeout Budget & Stderr Heartbeat Plumbing
# ---------------------------------------------------------------------------

def _emit_heartbeat_safe(stage: str, elapsed_s: float, detail: str = "", enabled: bool = True) -> None:
    if not enabled:
        return
    fn = getattr(cdpmod, "emit_heartbeat", None)
    if callable(fn):
        fn(stage, elapsed_s, detail, enabled=True)
        return
    suffix = f" {detail}" if detail else ""
    try:
        sys.stderr.write(f"[douyin-ctl] {elapsed_s:.1f}s {stage}{suffix}\n")
        sys.stderr.flush()
    except Exception:
        pass


class ReadBudget(cdpmod.TaskBudget):
    """Compatibility alias over cdpmod.TaskBudget (returns None for remaining() when timeout_s=0)."""

    def __init__(
        self,
        timeout_s: float = DEFAULT_READ_TIMEOUT,
        heartbeat_s: float = DEFAULT_HEARTBEAT_INTERVAL,
        cleanup_buffer_s: float = TIMEOUT_CLEANUP_BUFFER,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(
            timeout_s=timeout_s,
            heartbeat_s=heartbeat_s,
            cleanup_buffer_s=cleanup_buffer_s,
            clock=clock,
            unlimited_remaining_is_none=True,
        )


def _budget_from_args(args: argparse.Namespace, default_timeout: float) -> ReadBudget:
    timeout_val = getattr(args, "timeout", default_timeout)
    if timeout_val is None:
        timeout_val = default_timeout
    hb_val = getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)
    if hb_val is None:
        hb_val = DEFAULT_HEARTBEAT_INTERVAL
    return ReadBudget(timeout_s=float(timeout_val), heartbeat_s=float(hb_val))


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Auto-wrapping (delegated to douyin_cdp)
# ---------------------------------------------------------------------------

_get_ancestor_pids = cdpmod.get_ancestor_pids


def _already_under_lock() -> bool:
    return cdpmod.is_already_under_lock(
        lockfile=os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE),
        env_flag="DOUYIN_READ_LOCKED",
    )


def _maybe_reexec_with_lock(argv: List[str], lock_wait: float, lock_timeout: float, owner: str) -> None:
    cdpmod.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_READ_LOCKED",
        lockfile=os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE),
        argv=argv,
        entry_script=os.path.abspath(__file__),
        lock_wrapper=LOCK_WRAPPER,
    )


# ---------------------------------------------------------------------------
# URL, aweme_id & Work-Type Classification Helpers (Pure)
# ---------------------------------------------------------------------------

is_chat_url = cdpmod.is_chat_url
extract_aweme_id = cdpmod.extract_aweme_id


def infer_url_kind(url: str) -> Optional[str]:
    """Infer Douyin work kind ('article'|'note'|'video'|None) from URL path."""
    if not url:
        return None
    try:
        path = urllib.parse.urlparse(url).path or ""
    except Exception:
        path = url
    if re.search(r"/article/\d{10,25}", path) or path.startswith("/article/"):
        return "article"
    if re.search(r"/(?:note|slides)/\d{10,25}", path) or path.startswith(("/note/", "/slides/")):
        return "note"
    if re.search(r"/video/\d{10,25}", path) or path.startswith("/video/"):
        return "video"
    return None


def resolve_target(target: str, kind: str = "auto") -> Tuple[str, Optional[str]]:
    raw = (target or "").strip()
    if not raw:
        raise ValueError("empty_target")
    if is_chat_url(raw):
        raise ValueError("refused_chat_url_on_work_tab")
    if kind not in ("auto", "note", "video", "article"):
        raise ValueError(f"invalid_kind:{kind}")

    if re.fullmatch(r"\d{10,25}", raw):
        path_kind = kind if kind in ("note", "video", "article") else "video"
        return f"https://www.douyin.com/{path_kind}/{raw}", raw

    if not raw.startswith(("http://", "https://")):
        raise ValueError(f"invalid_target:{raw}")
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if not (host == "douyin.com" or host.endswith(".douyin.com")):
        raise ValueError(f"non_douyin_url:{raw}")

    aweme_id = extract_aweme_id(raw)
    if host == "v.douyin.com":
        return raw, aweme_id

    if aweme_id:
        if kind in ("note", "video", "article"):
            return f"https://www.douyin.com/{kind}/{aweme_id}", aweme_id
        url_kind = infer_url_kind(raw)
        if url_kind == "article":
            return f"https://www.douyin.com/article/{aweme_id}", aweme_id
        if url_kind == "note":
            return f"https://www.douyin.com/note/{aweme_id}", aweme_id
        return f"https://www.douyin.com/video/{aweme_id}", aweme_id
    return raw, aweme_id


def _detail_indicates_article(detail_obj: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(detail_obj, dict):
        return False
    if detail_obj.get("is_article") is True:
        return True
    for key in ("article_info", "long_article_info", "rich_text_info", "article_content"):
        val = detail_obj.get(key)
        if isinstance(val, dict) and any(val.values()):
            return True
        if isinstance(val, str) and val.strip():
            return True
    try:
        atype = int(detail_obj.get("aweme_type"))
    except (TypeError, ValueError):
        atype = -1
    if atype in ARTICLE_AWEME_TYPES:
        return True
    return False


def classify_work_type(
    url: str,
    detail_obj: Optional[Dict[str, Any]] = None,
    dom_probe: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], str]:
    """
    Pure single-load work type classifier combining location.href, aweme/detail XHR, and DOM signals.
    Returns (kind_or_None, reason_tag).
    """
    dom = dom_probe or {}
    cur_url = (dom.get("url") or url or "").strip()
    url_kind = infer_url_kind(cur_url)

    # 1. Explicit /article/ URL or XHR article markers win immediately
    if url_kind == "article":
        return "article", "url_article"
    if _detail_indicates_article(detail_obj):
        return "article", "xhr_article"

    # 2. Explicit /note/ or /slides/ URL redirect wins immediately
    if url_kind == "note":
        return "note", "url_note"

    # 3. XHR aweme/detail aweme_type / images payload
    if isinstance(detail_obj, dict):
        raw_type = detail_obj.get("aweme_type")
        try:
            atype = int(raw_type) if raw_type is not None else None
        except (TypeError, ValueError):
            atype = None
        images = detail_obj.get("images")
        has_images = isinstance(images, list) and len(images) > 0
        if atype in NOTE_AWEME_TYPES or (has_images and atype not in VIDEO_AWEME_TYPES):
            return "note", f"xhr_aweme_type_{atype}"
        if atype in VIDEO_AWEME_TYPES and (detail_obj.get("video") or url_kind == "video"):
            return "video", f"xhr_aweme_type_{atype}"

    # 4. DOM signals
    if dom.get("has_article_dom") and not dom.get("has_carousel_counter"):
        return "article", "dom_article"
    if dom.get("has_note_detail") or (dom.get("has_carousel_counter") and not dom.get("has_video_ready")):
        return "note", "dom_note"
    if dom.get("has_video_ready"):
        return "video", "dom_video"

    return None, "pending"


# ---------------------------------------------------------------------------
# Shared Raw CDP Client + Dual-Tab Isolation (canonical in douyin_cdp)
# ---------------------------------------------------------------------------

CDPClient = cdpmod.CDPClient


def list_page_tabs() -> List[Dict[str, Any]]:
    return cdpmod.list_page_tabs(cdp_http=CDP_HTTP)


def browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdpmod.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def get_work_tab() -> Dict[str, Any]:
    return cdpmod.get_work_tab()


def park_work_and_refocus_chat(cdp: CDPClient, work_target_id: str) -> Dict[str, Any]:
    return cdpmod.park_work_and_refocus_chat(cdp, work_target_id, db_path=STATE_DB)


# ---------------------------------------------------------------------------
# Passive XHR Capture (detail, comment list, comment sub-replies)
# ---------------------------------------------------------------------------

def _parse_url_query_params(url: str) -> Dict[str, str]:
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return {k: (v[0] if v else "") for k, v in qs.items()}
    except Exception:
        return {}


class NetworkCapture:
    def __init__(self) -> None:
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []
        self.comment_list_meta: List[Dict[str, Any]] = []
        self.comment_replies: List[Dict[str, Any]] = []
        self.comment_reply_meta: List[Dict[str, Any]] = []

    def reset(self) -> None:
        self.pending.clear()
        self.finished.clear()
        self.fetched.clear()
        self.details.clear()
        self.comment_lists.clear()
        self.comment_list_meta.clear()
        self.comment_replies.clear()
        self.comment_reply_meta.clear()

    def drain(self, cdp: CDPClient) -> None:
        batch, cdp.events = cdp.events, []
        for ev in batch:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.responseReceived":
                if params.get("type") == "Preflight":
                    continue
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = resp.get("status", 0)
                if rid and status == 200:
                    if AWEME_DETAIL_RE.search(url):
                        self.pending[rid] = {"kind": "detail", "url": url}
                    elif COMMENT_LIST_REPLY_RE.search(url):
                        self.pending[rid] = {"kind": "comment_reply", "url": url}
                    elif COMMENT_LIST_RE.search(url):
                        self.pending[rid] = {"kind": "comment", "url": url}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending:
                    self.finished.add(rid)

    def collect(self, cdp: CDPClient) -> None:
        self.drain(cdp)
        for rid in list(self.finished):
            if rid in self.fetched:
                continue
            meta = self.pending.get(rid)
            if not meta:
                continue
            self.fetched.add(rid)
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                if not raw:
                    continue
                payload = json.loads(raw)
                qp = _parse_url_query_params(meta["url"])
                if meta["kind"] == "detail":
                    self.details.append(payload)
                elif meta["kind"] == "comment":
                    self.comment_lists.append(payload)
                    self.comment_list_meta.append({
                        "url": meta["url"],
                        "aweme_id": qp.get("aweme_id", ""),
                        "cursor": qp.get("cursor", ""),
                        "count": qp.get("count", ""),
                    })
                elif meta["kind"] == "comment_reply":
                    self.comment_replies.append(payload)
                    self.comment_reply_meta.append({
                        "url": meta["url"],
                        "item_id": qp.get("item_id", ""),
                        "comment_id": qp.get("comment_id", ""),
                        "cursor": qp.get("cursor", ""),
                        "count": qp.get("count", ""),
                    })
            except Exception:
                pass

    def find_detail(self, aweme_id: str = "") -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            ad = d.get("aweme_detail")
            if not isinstance(ad, dict):
                continue
            if not aweme_id or str(ad.get("aweme_id", "")) in ("", str(aweme_id)):
                return ad
        return None


# ---------------------------------------------------------------------------
# Safety / Captcha / Login Check + Event Logging
# ---------------------------------------------------------------------------

def log_safety_event(action: str, detail: str) -> None:
    if not STATE_DB.exists():
        return
    cdpmod.log_safety_pause(action, detail, db_path=STATE_DB)


def _eval_js_retry(
    cdp: Any,
    expr: str,
    await_promise: bool = False,
    timeout: float = 15.0,
    retries: int = 3,
    delay: float = 0.30,
) -> Any:
    """Evaluate JS with retry on transient CDP navigation/context-destroyed errors."""
    last_exc: Optional[Exception] = None
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            return cdp.eval_js(expr, await_promise=await_promise, timeout=timeout)
        except Exception as e:
            last_exc = e
            if i + 1 < attempts and cdpmod.is_transient_nav_error(e):
                time.sleep(delay)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return None


def parse_cn_count_text(text: str) -> Optional[int]:
    """Parse UI count strings like '60022', '评论(2)', '1.2万', '3.5w' into an integer."""
    if not text:
        return None
    s = str(text).strip().replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万wW])?", s)
    if not m:
        return None
    try:
        val = float(m.group(1))
        if m.group(2):
            val *= 10000.0
        return int(round(val))
    except (TypeError, ValueError):
        return None


def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    """Delegate safety/captcha/login check to shared douyin_cdp.check_safety with nav-retry."""
    for i in range(3):
        try:
            return cdpmod.check_safety(cdp)
        except Exception as e:
            if i < 2 and cdpmod.is_transient_nav_error(e):
                time.sleep(0.30)
                continue
            raise
    return {
        "has_login_cookie": True,
        "captcha_detected": False,
        "login_expired": False,
        "visible_login_modal": False,
        "unavailable": False,
        "url": "",
        "title": "",
    }


# ---------------------------------------------------------------------------
# Playback & Autoplay State-First Stopper
# ---------------------------------------------------------------------------

def read_and_stop_playback(cdp: CDPClient) -> Dict[str, Any]:
    """Read playback & autoplay state first, then pause media and disable autoplay safely."""
    before = cdp.eval_js("""(() => {
        const playBtn = document.querySelector('xg-icon.xgplayer-play');
        const root = document.querySelector('.xgplayer');
        const media = [...document.querySelectorAll('video,audio')].map(m => ({
            tag: m.tagName, paused: m.paused, muted: m.muted,
            dur: Number.isFinite(m.duration) ? +m.duration.toFixed(2) : null,
            t: Number.isFinite(m.currentTime) ? +m.currentTime.toFixed(2) : null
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

    # Fast exit on pure-text pages (e.g. /article/) with zero media/xgplayer
    if (
        not (before.get("media") or [])
        and before.get("play_data_state") is None
        and not before.get("autoplay_exists")
    ):
        return {"before": before, "actions": actions, "after": {"all_media_paused": True}}

    # 1. Disable autoplay ONLY if explicitly observed ON
    auto_on = (
        before.get("autoplay_e2e_state") in ("video-player-auto-playing", "video-player-auto-play-on")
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

    # 2. Pause media ONLY if playing or unpaused media exists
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

        still_playing = (
            mid.get("anyPlaying")
            or (mid.get("play_data_state") == "play" and not mid.get("has_pause_cls"))
        )
        if still_playing:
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
        const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
        const autoBtn = autoEl ? autoEl.querySelector('button.xg-switch') : null;
        const allPaused = [...document.querySelectorAll('video,audio')].every(m => m.paused);
        return {
            play_data_state: playBtn ? playBtn.getAttribute('data-state') : null,
            has_pause_cls: root ? root.classList.contains('xgplayer-pause') : null,
            all_media_paused: allPaused,
            autoplay_e2e_state: autoEl ? autoEl.getAttribute('data-e2e-state') : null,
            autoplay_checked_cls: autoBtn ? autoBtn.classList.contains('xg-switch-checked') : false,
        };
    })()""") or {}

    return {"before": before, "actions": actions, "after": after}


# ---------------------------------------------------------------------------
# Output Directory Cleanup Policy
# ---------------------------------------------------------------------------

def _list_managed_artifacts(out_dir: Path) -> List[Path]:
    """List managed screenshot, storyboard, audio, and diagnostic artifacts in out_dir."""
    files: List[Path] = []
    seen = set()
    for pat in ("*.jpg", "audio_*.ogg", "audio_*.mp3"):
        for f in out_dir.glob(pat):
            if f.name in seen:
                continue
            try:
                if f.is_file():
                    seen.add(f.name)
                    files.append(f)
            except Exception:
                pass
    return files


def _extract_work_id_from_prefix(work_prefix: str) -> str:
    m = re.match(r"^(?:note|video|article)_(\d+)$", str(work_prefix or ""))
    return m.group(1) if m else ""


def _artifact_group_key(name: str) -> Optional[str]:
    """Map an artifact filename to its work group key (None for diag_*.jpg handled separately)."""
    if name.startswith("diag_") and name.endswith(".jpg"):
        return None
    m = re.match(r"^((?:note|video|article)_\d+)_\d+\.jpg$", name)
    if m:
        return m.group(1)
    m_sb = re.match(r"^storyboard_(\d+)\.jpg$", name)
    if m_sb:
        return f"video_{m_sb.group(1)}"
    m_au = re.match(r"^audio_(\d+)\.(?:ogg|mp3)$", name)
    if m_au:
        return f"video_{m_au.group(1)}"
    return name


def prepare_out_dir(
    out_dir: Path,
    work_prefix: str,
    fixed_names: bool = False,
    clean_before: bool = False,
    no_cleanup: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    removed = 0
    work_id = _extract_work_id_from_prefix(work_prefix)
    if clean_before:
        for f in _list_managed_artifacts(out_dir):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    elif fixed_names:
        if work_prefix.startswith("note_"):
            pattern = "slide_*.jpg"
        elif work_prefix.startswith("article_"):
            pattern = "article_*.jpg"
        else:
            pattern = "frame_*.jpg"
        for f in out_dir.glob(pattern):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
        if work_id:
            for extra_name in (f"storyboard_{work_id}.jpg", f"audio_{work_id}.ogg", f"audio_{work_id}.mp3"):
                ef = out_dir / extra_name
                if ef.exists():
                    try:
                        ef.unlink()
                        removed += 1
                    except Exception:
                        pass
    else:
        for f in out_dir.glob(f"{work_prefix}_*.jpg"):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
        if work_id:
            for extra_name in (f"storyboard_{work_id}.jpg", f"audio_{work_id}.ogg", f"audio_{work_id}.mp3"):
                ef = out_dir / extra_name
                if ef.exists():
                    try:
                        ef.unlink()
                        removed += 1
                    except Exception:
                        pass

    pruned = 0
    if not no_cleanup and out_dir.resolve() == DEFAULT_OUT_DIR.resolve():
        now = time.time()
        all_files = _list_managed_artifacts(out_dir)
        for f in list(all_files):
            try:
                if now - f.stat().st_mtime > AUTO_CLEANUP_MAX_AGE_SEC:
                    f.unlink()
                    all_files.remove(f)
                    pruned += 1
            except Exception:
                pass

        # Prune diag_*.jpg separately (keep latest AUTO_CLEANUP_KEEP_DIAGS) so diags never evict works
        diag_files = sorted(
            (f for f in all_files if f.name.startswith("diag_") and f.name.endswith(".jpg") and f.exists()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_diag in diag_files[AUTO_CLEANUP_KEEP_DIAGS:]:
            try:
                old_diag.unlink()
                pruned += 1
            except Exception:
                pass

        groups: Dict[str, List[Path]] = {}
        for f in all_files:
            if not f.exists():
                continue
            key = _artifact_group_key(f.name)
            if key is None:
                continue
            groups.setdefault(key, []).append(f)
        if len(groups) >= AUTO_CLEANUP_KEEP_WORKS:
            ordered = sorted(
                groups.items(),
                key=lambda kv: max((p.stat().st_mtime for p in kv[1] if p.exists()), default=0.0),
                reverse=True,
            )
            for _, files in ordered[AUTO_CLEANUP_KEEP_WORKS - 1:]:
                for f in files:
                    try:
                        f.unlink()
                        pruned += 1
                    except Exception:
                        pass
        rem_files = sorted(
            (f for f in _list_managed_artifacts(out_dir) if f.exists()),
            key=lambda p: (p.stat().st_mtime, p.name),
        )
        total_bytes = sum(f.stat().st_size for f in rem_files)
        while total_bytes > AUTO_CLEANUP_MAX_BYTES and rem_files:
            oldest = rem_files.pop(0)
            try:
                sz = oldest.stat().st_size
                oldest.unlink()
                total_bytes -= sz
                pruned += 1
            except Exception:
                pass
    return {"removed_current_stale": removed, "pruned_old": pruned}


def _maybe_capture_read_diag(
    cdp: Any,
    tag: str,
    out_dir: Optional[Path] = None,
    hint: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Safely invoke cdpmod.capture_failure_diag on fatal DOM failure paths (non-throwing, mock-safe)."""
    fn = getattr(cdpmod, "capture_failure_diag", None)
    if not callable(fn):
        return {}
    try:
        res = fn(cdp, tag, out_dir=out_dir, hint=hint)
        return res if isinstance(res, dict) and res.get("diag_screenshot") else {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Pure Comment, Sub-Reply & Comment-Restriction Parsers
# ---------------------------------------------------------------------------

def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _is_comment_by_author(
    raw: Dict[str, Any],
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> bool:
    if raw.get("label_type") == 1:
        return True
    label_text = str(raw.get("label_text") or "").strip()
    if label_text == "作者":
        return True
    for lbl in (raw.get("label_list") or []):
        if isinstance(lbl, dict) and (lbl.get("type") == 1 or str(lbl.get("text") or "").strip() == "作者"):
            return True
    user = raw.get("user") or {}
    sec_uid = str(user.get("sec_uid") or "")
    uid = str(user.get("uid") or "")
    if work_author_sec_uid and sec_uid and sec_uid == work_author_sec_uid:
        return True
    if work_author_uid and uid and uid == work_author_uid:
        return True
    return False


def _extract_comment_text(raw: Dict[str, Any], max_len: int = 500) -> str:
    text = str(raw.get("text") or "").strip()
    if not text and raw.get("sticker"):
        text = "[表情包]"
    elif not text and raw.get("image_list"):
        text = "[图片评论]"
    return cdpmod.sanitize_surrogates(text)[:max_len]


def parse_reply_item(
    raw: Dict[str, Any],
    parent_cid: str = "",
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    """Normalize a raw Douyin sub-reply JSON object into a structured dict."""
    user = raw.get("user") or {}
    cid = str(raw.get("cid") or "")
    root_cid = str(raw.get("root_comment_id") or "")
    reply_id = str(raw.get("reply_id") or "")
    if root_cid and root_cid != "0":
        resolved_parent = root_cid
    elif reply_id and reply_id != "0":
        resolved_parent = reply_id
    else:
        resolved_parent = str(parent_cid or "")
    return {
        "cid": cid,
        "reply_id": resolved_parent,
        "reply_to_reply_id": str(raw.get("reply_to_reply_id") or "0"),
        "reply_to_username": cdpmod.sanitize_surrogates(str(raw.get("reply_to_username") or "").strip()),
        "author": cdpmod.sanitize_surrogates(str(user.get("nickname") or "").strip()),
        "sec_uid": str(user.get("sec_uid") or ""),
        "text": _extract_comment_text(raw, max_len=400),
        "digg_count": _safe_int(raw.get("digg_count"), 0),
        "create_time": _safe_int(raw.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(raw.get("ip_label") or "").strip()),
        "is_author": _is_comment_by_author(raw, work_author_sec_uid, work_author_uid),
    }


def parse_comment_item(
    raw: Dict[str, Any],
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    """Normalize a raw Douyin top-level comment JSON object into a structured dict."""
    user = raw.get("user") or {}
    cid = str(raw.get("cid") or "")
    inline_replies: List[Dict[str, Any]] = []
    seen_rcids = set()
    for rr in (raw.get("reply_comment") or []):
        if not isinstance(rr, dict):
            continue
        parsed_r = parse_reply_item(rr, parent_cid=cid, work_author_sec_uid=work_author_sec_uid, work_author_uid=work_author_uid)
        rcid = parsed_r["cid"]
        if rcid and rcid in seen_rcids:
            continue
        if rcid:
            seen_rcids.add(rcid)
        inline_replies.append(parsed_r)

    return {
        "cid": cid,
        "author": cdpmod.sanitize_surrogates(str(user.get("nickname") or "").strip()),
        "sec_uid": str(user.get("sec_uid") or ""),
        "text": _extract_comment_text(raw, max_len=500),
        "digg_count": _safe_int(raw.get("digg_count"), 0),
        "reply_count": _safe_int(raw.get("reply_comment_total"), len(inline_replies)),
        "create_time": _safe_int(raw.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(raw.get("ip_label") or "").strip()),
        "is_author": _is_comment_by_author(raw, work_author_sec_uid, work_author_uid),
        "replies": inline_replies,
    }


def detect_comments_restricted(
    detail_obj: Optional[Dict[str, Any]] = None,
    comment_payloads: Optional[List[Dict[str, Any]]] = None,
    dom_hint: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Detect whether comments are disabled or restricted by author/platform."""
    if isinstance(detail_obj, dict):
        status = detail_obj.get("status") or {}
        if status.get("allow_comment") is False:
            return True, "status.allow_comment=false"

        aweme_control = detail_obj.get("aweme_control") or {}
        if aweme_control.get("can_comment") is False:
            return True, "aweme_control.can_comment=false"
        if aweme_control.get("can_show_comment") is False:
            return True, "aweme_control.can_show_comment=false"

        cpi = detail_obj.get("comment_permission_info") or status.get("comment_permission_info") or {}
        if isinstance(cpi, dict):
            if cpi.get("can_comment") is False:
                return True, "comment_permission_info.can_comment=false"
            perm_status = cpi.get("comment_permission_status")
            # Douyin comment_permission_status: 0=everyone, 1=friends/followers, 2/3=author only/closed
            if isinstance(perm_status, int) and perm_status != 0:
                label_map = {
                    1: "comment_permission_friends_only",
                    2: "comment_permission_self_only",
                    3: "comment_permission_closed",
                }
                return True, label_map.get(perm_status, f"comment_permission_status={perm_status}")

    for pl in (comment_payloads or []):
        if not isinstance(pl, dict):
            continue
        sc = pl.get("status_code")
        if sc in RESTRICTED_COMMENT_CODES:
            msg = str(pl.get("status_msg") or "").strip()
            tr_fn = getattr(cdpmod, "translate_douyin_error", None)
            if callable(tr_fn):
                tr = tr_fn(sc, status_msg=msg, action="comments")
                hmsg = str(tr.get("human_message") or msg).strip()
                return True, f"xhr_status_code={sc}" + (f":{hmsg}" if hmsg else "")
            return True, f"xhr_status_code={sc}" + (f":{msg}" if msg else "")
        smsg = str(pl.get("status_msg") or "").strip()
        if smsg and RESTRICTED_COMMENT_TEXT_RE.search(smsg):
            return True, f"xhr_status_msg:{smsg[:80]}"
        pl_cpi = pl.get("comment_permission_info") or {}
        if isinstance(pl_cpi, dict):
            if pl_cpi.get("can_comment") is False:
                return True, "xhr_comment_permission_denied"
            ps = pl_cpi.get("comment_permission_status")
            if isinstance(ps, int) and ps != 0:
                return True, f"xhr_comment_permission_status={ps}"

    if isinstance(dom_hint, dict):
        rtext = str(dom_hint.get("restricted_text") or "").strip()
        if rtext:
            return True, f"dom:{rtext[:80]}"
        full_txt = str(dom_hint.get("panel_text") or "")
        m = RESTRICTED_COMMENT_TEXT_RE.search(full_txt)
        if m:
            return True, f"dom:{m.group(0)}"

    return False, ""


def merge_comments_and_replies(
    comment_payloads: List[Dict[str, Any]],
    reply_payloads: Optional[List[Dict[str, Any]]] = None,
    aweme_id: str = "",
    limit: int = 20,
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
    dom_first_text: str = "",
    comment_list_meta: Optional[List[Dict[str, Any]]] = None,
    comment_reply_meta: Optional[List[Dict[str, Any]]] = None,
    replies_of: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Pure merger for paginated /comment/list/ payloads and /comment/list/reply/ sub-reply payloads.
    Preserves pagination order (cursor 0 -> 20 -> 40), picks best-aligned/latest response when
    duplicate page-0 responses exist, deduplicates by cid, and attaches sub-replies to parent comments.
    """
    meta_list = comment_list_meta or []
    matched: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, pl in enumerate(comment_payloads or []):
        if not isinstance(pl, dict):
            continue
        m = meta_list[idx] if idx < len(meta_list) else {}
        req_aid = str(m.get("aweme_id") or "")
        cs = pl.get("comments") or []
        if aweme_id:
            if req_aid and req_aid != str(aweme_id):
                continue
            if cs and not any(str(c.get("aweme_id", "")) in ("", str(aweme_id)) for c in cs):
                continue
        if not cs and not (pl.get("status_code") == 0 and pl.get("total") == 0):
            continue
        raw_req_cur = m.get("cursor", "")
        if str(raw_req_cur).isdigit():
            page_key = int(raw_req_cur)
        else:
            # Fallback to response cursor minus page len when request cursor is unavailable
            resp_cur = _safe_int(pl.get("cursor"), -1)
            page_key = max(0, resp_cur - len(cs)) if resp_cur >= 0 else idx
        matched.append((page_key, idx, pl))

    # Group by page_key so pagination stays ascending while duplicate page-0 responses pick best-aligned/latest
    by_page: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    for page_key, idx, pl in matched:
        by_page.setdefault(page_key, []).append((idx, pl))

    def _align_score(pl: Dict[str, Any]) -> int:
        if not dom_first_text:
            return 0
        cs = pl.get("comments") or []
        score = 0
        for c in cs[:3]:
            nick = str((c.get("user") or {}).get("nickname") or "").strip()
            txt = str(c.get("text") or "").strip()[:12]
            if nick and nick[:4] in dom_first_text:
                score += 2
            if txt and txt in dom_first_text:
                score += 3
        return score

    ordered_payloads: List[Dict[str, Any]] = []
    primary_page_payloads: List[Dict[str, Any]] = []
    for page_key in sorted(by_page.keys()):
        group = by_page[page_key]
        if len(group) > 1:
            # Highest DOM align score first, tie-break by latest arrival index
            group_sorted = sorted(group, key=lambda pair: (_align_score(pair[1]), pair[0]), reverse=True)
            primary_page_payloads.append(group_sorted[0][1])
            ordered_payloads.extend(pl for _, pl in group_sorted)
        else:
            primary_page_payloads.append(group[0][1])
            ordered_payloads.append(group[0][1])

    xhr_total: Optional[int] = None
    xhr_has_more: Optional[bool] = None
    for pl in primary_page_payloads:
        if "has_more" in pl:
            xhr_has_more = bool(pl.get("has_more"))

    all_comments: List[Dict[str, Any]] = []
    by_cid: Dict[str, Dict[str, Any]] = {}
    seen_cids = set()

    for pl in ordered_payloads:
        if isinstance(pl.get("total"), int):
            xhr_total = pl["total"] if xhr_total is None else max(xhr_total, pl["total"])
        for c in (pl.get("comments") or []):
            if not isinstance(c, dict):
                continue
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            item = parse_comment_item(c, work_author_sec_uid=work_author_sec_uid, work_author_uid=work_author_uid)
            cid = item["cid"]
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
                by_cid[cid] = item
            all_comments.append(item)

    # Index and merge sub-replies from /comment/list/reply/ payloads
    replies_by_parent: Dict[str, List[Dict[str, Any]]] = {}
    seen_reply_cids_by_parent: Dict[str, set] = {}
    rmeta_list = comment_reply_meta or []
    reply_payload_count = 0

    for ridx, rpl in enumerate(reply_payloads or []):
        if not isinstance(rpl, dict):
            continue
        rm = rmeta_list[ridx] if ridx < len(rmeta_list) else {}
        req_item_id = str(rm.get("item_id") or "")
        if aweme_id and req_item_id and req_item_id != str(aweme_id):
            continue
        req_parent_cid = str(rm.get("comment_id") or "")
        rcs = rpl.get("comments") or []
        if rcs:
            reply_payload_count += 1
        for rc in rcs:
            if not isinstance(rc, dict):
                continue
            if aweme_id and str(rc.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            parsed_r = parse_reply_item(
                rc,
                parent_cid=req_parent_cid,
                work_author_sec_uid=work_author_sec_uid,
                work_author_uid=work_author_uid,
            )
            pcid = parsed_r["reply_id"] or req_parent_cid
            if not pcid:
                continue
            seen_set = seen_reply_cids_by_parent.setdefault(pcid, set())
            rcid = parsed_r["cid"]
            if rcid and rcid in seen_set:
                continue
            if rcid:
                seen_set.add(rcid)
            replies_by_parent.setdefault(pcid, []).append(parsed_r)

    # Attach captured sub-replies to matching parent comments (deduping against inline preview replies)
    for pcid, rlist in replies_by_parent.items():
        parent = by_cid.get(pcid)
        if parent is not None:
            existing = parent.get("replies") or []
            seen_e = {r.get("cid") for r in existing if r.get("cid")}
            merged_r = list(existing)
            for r in rlist:
                if r.get("cid") and r["cid"] in seen_e:
                    continue
                if r.get("cid"):
                    seen_e.add(r["cid"])
                merged_r.append(r)
            parent["replies"] = merged_r
            if len(merged_r) > parent.get("reply_count", 0):
                parent["reply_count"] = len(merged_r)

    result_comments = all_comments[: max(0, int(limit))]

    # If replies_of was requested and that parent comment was beyond `limit`, ensure it is included
    target_replies: Optional[List[Dict[str, Any]]] = None
    if replies_of:
        rcid_str = str(replies_of)
        if rcid_str in by_cid:
            target_replies = list(by_cid[rcid_str].get("replies") or [])
            if all(c.get("cid") != rcid_str for c in result_comments):
                result_comments.append(by_cid[rcid_str])
        elif rcid_str in replies_by_parent:
            target_replies = list(replies_by_parent[rcid_str])
        else:
            target_replies = []

    returned_top_level = len(result_comments)
    attached_threads = sum(1 for c in result_comments if c.get("replies"))
    attached_replies = sum(len(c.get("replies") or []) for c in result_comments)
    more_buffered = len(all_comments) > returned_top_level
    if xhr_has_more is True or more_buffered:
        effective_has_more: Optional[bool] = True
    elif xhr_has_more is False:
        effective_has_more = False
    else:
        effective_has_more = None

    return result_comments, {
        "xhr_total": xhr_total,
        "xhr_captured_count": len(all_comments),
        "returned_top_level": returned_top_level,
        "xhr_has_more": xhr_has_more,
        "has_more": effective_has_more,
        "reply_payloads_matched": reply_payload_count,
        "reply_threads_attached": attached_threads,
        "replies_attached": attached_replies,
        "target_replies": target_replies,
    }


def _read_dom_comments_snapshot(cdp: CDPClient, limit: int = 20) -> Dict[str, Any]:
    return _eval_js_retry(cdp, f"""(() => {{
        const limit = {int(limit)};
        const allLists = [...document.querySelectorAll('[data-e2e="comment-list"]')];
        const visibleLists = allLists.filter(el => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
        }});
        const lists = visibleLists.length ? visibleLists : allLists.filter(el => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
        }});
        const panel = lists[0] || document.querySelector('#merge-all-comment-container, #comment-input-container');
        const panelText = panel ? String(panel.innerText || '').slice(0, 1500) : '';
        const restrictedMatch = panelText.match(/作者已关闭评论|作者仅允许[^\\n]{{0,20}}评论|作者设置[^\\n]{{0,20}}评论|作者限制评论|暂不支持评论|评论已关闭|当前作品暂不支持评论/);
        if (!lists.length) {{
            return {{
                found_visible_list: false,
                total_dom_items: 0,
                empty_hint: /暂时没有更多评论|暂无评论|抢首评/.test(panelText),
                restricted_text: restrictedMatch ? restrictedMatch[0] : '',
                panel_text: panelText.slice(0, 600),
                items: [],
            }};
        }}
        const readFiberComment = (el) => {{
            try {{
                const key = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
                if (!key) return null;
                let cur = el[key];
                for (let d = 0; d < 14 && cur; d++) {{
                    const p = cur.memoizedProps || cur.pendingProps || cur;
                    const ci = p && (p.commentInfo || p.comment || p.data);
                    if (ci && typeof ci === 'object' && ci.cid) {{
                        const u = (ci.user && typeof ci.user === 'object') ? ci.user : {{}};
                        return {{
                            cid: String(ci.cid),
                            author: String(u.nickname || '').trim().slice(0, 60),
                            sec_uid: String(u.sec_uid || '').trim(),
                            uid: String(u.uid || '').trim(),
                            has_text: ci.text !== undefined && ci.text !== null,
                            text: (ci.text !== undefined && ci.text !== null) ? String(ci.text).slice(0, 500) : '',
                            digg_count: typeof ci.digg_count === 'number' ? ci.digg_count : null,
                            reply_count: typeof ci.reply_comment_total === 'number'
                                ? ci.reply_comment_total
                                : (typeof ci.reply_count === 'number' ? ci.reply_count : null),
                            create_time: typeof ci.create_time === 'number' ? ci.create_time : 0,
                            ip_label: String(ci.ip_label || '').trim(),
                            reply_id: String(ci.reply_id || '').trim(),
                            reply_to_reply_id: String(ci.reply_to_reply_id || '0').trim(),
                            reply_to_username: String(ci.reply_to_username || '').trim(),
                            is_author: Boolean(ci.is_author || ci.label_type === 1),
                        }};
                    }}
                    cur = cur.return;
                }}
            }} catch (e) {{}}
            return null;
        }};
        const list = lists[0];
        const txtAll = (list.innerText || '');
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
        const parsed = [];
        for (const it of topItems.slice(0, limit)) {{
            const fi = readFiberComment(it);
            const clone = it.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多回复|收起|留下你的精彩评论吧)$/.test(l));
            if (!cleaned.length && !fi) continue;
            const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : '';
            const domRest = cleaned.length ? cleaned.slice(1).join(' ').slice(0, 260) : '';
            const isAuthor = lines.includes('作者') || Boolean(fi && fi.is_author);
            // Extract visible nested replies if already expanded in DOM
            const subNodes = [...it.querySelectorAll('[data-e2e="comment-item"]')];
            const subReplies = [];
            for (const sn of subNodes.slice(0, 20)) {{
                const sfi = readFiberComment(sn);
                const slines = (sn.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
                const sclean = slines.filter(l => !/^(分享|回复|\\.\\.\\.|收起)$/.test(l));
                if (!sclean.length && !sfi) continue;
                subReplies.push({{
                    cid: sfi ? sfi.cid : '',
                    reply_id: sfi ? (sfi.reply_id || (fi ? fi.cid : '')) : (fi ? fi.cid : ''),
                    reply_to_reply_id: sfi ? (sfi.reply_to_reply_id || '0') : '0',
                    reply_to_username: sfi ? sfi.reply_to_username : '',
                    author: (sfi && sfi.author) ? sfi.author : (sclean.length ? sclean[0].slice(0, 60) : ''),
                    sec_uid: sfi ? sfi.sec_uid : '',
                    text: (sfi && sfi.has_text) ? sfi.text : ((sclean.slice(1).join(' ') || (sclean[0] || '')).slice(0, 260)),
                    digg_count: sfi ? sfi.digg_count : null,
                    create_time: sfi ? sfi.create_time : 0,
                    ip_label: sfi ? sfi.ip_label : '',
                    is_author: slines.includes('作者') || Boolean(sfi && sfi.is_author),
                }});
            }}
            parsed.push({{
                cid: fi ? fi.cid : '',
                author: (fi && fi.author) ? fi.author : domAuthor,
                sec_uid: fi ? fi.sec_uid : '',
                uid: fi ? fi.uid : '',
                text: (fi && fi.has_text) ? fi.text : (domRest || domAuthor.slice(0, 260)),
                digg_count: fi ? fi.digg_count : null,
                reply_count: (fi && fi.reply_count !== null) ? fi.reply_count : subReplies.length,
                create_time: fi ? fi.create_time : 0,
                ip_label: fi ? fi.ip_label : '',
                is_author: isAuthor,
                replies: subReplies,
                source: fi ? 'dom_fiber' : 'dom',
            }});
        }}
        return {{
            found_visible_list: true,
            total_dom_items: topItems.length,
            empty_hint: emptyHint,
            restricted_text: restrictedMatch ? restrictedMatch[0] : '',
            panel_text: panelText.slice(0, 600),
            items: parsed,
        }};
    }})()""") or {}


def _normalize_dom_comment_item(
    it: Dict[str, Any],
    *,
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    cid = str(it.get("cid") or "").strip()
    if cid == "0":
        cid = ""
    sec_uid = str(it.get("sec_uid") or "").strip()
    uid = str(it.get("uid") or "").strip()
    is_author = bool(it.get("is_author"))
    if not is_author and work_author_sec_uid and sec_uid and sec_uid == work_author_sec_uid:
        is_author = True
    if not is_author and work_author_uid and uid and uid == work_author_uid:
        is_author = True
    raw_replies = it.get("replies") or []
    replies: List[Dict[str, Any]] = []
    for r in raw_replies:
        if not isinstance(r, dict):
            continue
        r_sec = str(r.get("sec_uid") or "").strip()
        r_is_author = bool(r.get("is_author")) or bool(work_author_sec_uid and r_sec and r_sec == work_author_sec_uid)
        replies.append({
            "cid": "" if str(r.get("cid") or "").strip() == "0" else str(r.get("cid") or "").strip(),
            "reply_id": str(r.get("reply_id") or cid or "").strip(),
            "reply_to_reply_id": str(r.get("reply_to_reply_id") or "0").strip() or "0",
            "reply_to_username": cdpmod.sanitize_surrogates(str(r.get("reply_to_username") or "")),
            "author": cdpmod.sanitize_surrogates(str(r.get("author") or "")),
            "sec_uid": r_sec,
            "text": cdpmod.sanitize_surrogates(str(r.get("text") or "")),
            "digg_count": _safe_int(r.get("digg_count"), 0) if r.get("digg_count") is not None else None,
            "create_time": _safe_int(r.get("create_time"), 0),
            "ip_label": cdpmod.sanitize_surrogates(str(r.get("ip_label") or "")),
            "is_author": r_is_author,
        })
    raw_rc = it.get("reply_count")
    reply_count = max(len(replies), _safe_int(raw_rc, 0) if raw_rc is not None else 0)
    raw_digg = it.get("digg_count")
    return {
        "cid": cid,
        "author": cdpmod.sanitize_surrogates(str(it.get("author") or "")),
        "sec_uid": sec_uid,
        "text": cdpmod.sanitize_surrogates(str(it.get("text") or "")),
        "digg_count": _safe_int(raw_digg, 0) if raw_digg is not None else None,
        "reply_count": reply_count,
        "create_time": _safe_int(it.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(it.get("ip_label") or "")),
        "is_author": is_author,
        "replies": replies,
    }


def supplement_comments_with_dom_fiber(
    xhr_comments: List[Dict[str, Any]],
    dom_items: List[Dict[str, Any]],
    *,
    limit: int,
    replies_of: str = "",
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Supplement XHR comments with any missing Fiber-backed DOM comments (identified by exact cid)
    and any expanded Fiber-backed sub-replies absent from XHR replies.
    Never overwrites XHR comments and never injects fuzzy text-only DOM items without a cid.
    """
    merged = list(xhr_comments)
    by_cid: Dict[str, Dict[str, Any]] = {}
    for c in merged:
        cid_k = str(c.get("cid") or "").strip()
        if cid_k:
            by_cid[cid_k] = c
    rcid_str = str(replies_of or "").strip()
    supplemented = 0
    for raw_it in dom_items or []:
        if not isinstance(raw_it, dict):
            continue
        cid = str(raw_it.get("cid") or "").strip()
        if not cid or cid == "0":
            continue
        if cid in by_cid:
            # Merge any expanded Fiber-backed sub-replies not yet attached from XHR
            norm_it = _normalize_dom_comment_item(
                raw_it,
                work_author_sec_uid=work_author_sec_uid,
                work_author_uid=work_author_uid,
            )
            dom_sub = [r for r in (norm_it.get("replies") or []) if r.get("cid")]
            if dom_sub:
                target_c = by_cid[cid]
                existing_r = list(target_c.get("replies") or [])
                seen_rcids = {str(r.get("cid") or "").strip() for r in existing_r if r.get("cid")}
                added_r = False
                for r in dom_sub:
                    if r["cid"] not in seen_rcids:
                        seen_rcids.add(r["cid"])
                        existing_r.append(r)
                        added_r = True
                if added_r:
                    target_c["replies"] = existing_r
                    if len(existing_r) > int(target_c.get("reply_count") or 0):
                        target_c["reply_count"] = len(existing_r)
            continue
        is_target_reply = bool(rcid_str and cid == rcid_str)
        if len(merged) >= max(0, int(limit)) and not is_target_reply:
            continue
        norm_new = _normalize_dom_comment_item(
            raw_it,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        by_cid[cid] = norm_new
        merged.append(norm_new)
        supplemented += 1
    return merged, supplemented


def extract_hot_comments(
    cdp: CDPClient,
    net: NetworkCapture,
    aweme_id: str,
    limit: int = 10,
    detail_obj: Optional[Dict[str, Any]] = None,
    replies_of: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    net.collect(cdp)
    dom_res = _read_dom_comments_snapshot(cdp, limit=max(limit, 20))

    dom_first_text = ""
    if dom_res.get("items"):
        dom_first_text = (dom_res["items"][0].get("author") or "") + " " + (dom_res["items"][0].get("text") or "")

    author_obj = (detail_obj or {}).get("author") or {}
    work_author_sec_uid = str(author_obj.get("sec_uid") or "")
    work_author_uid = str(author_obj.get("uid") or "")

    xhr_comments, merge_meta = merge_comments_and_replies(
        net.comment_lists,
        net.comment_replies,
        aweme_id=aweme_id,
        limit=limit,
        work_author_sec_uid=work_author_sec_uid,
        work_author_uid=work_author_uid,
        dom_first_text=dom_first_text,
        comment_list_meta=net.comment_list_meta,
        comment_reply_meta=net.comment_reply_meta,
        replies_of=replies_of,
    )

    restricted, restricted_reason = detect_comments_restricted(
        detail_obj=detail_obj,
        comment_payloads=net.comment_lists,
        dom_hint=dom_res,
    )

    if xhr_comments:
        merged_comments, dom_sup = supplement_comments_with_dom_fiber(
            xhr_comments,
            dom_res.get("items") or [],
            limit=limit,
            replies_of=replies_of,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        target_replies = merge_meta["target_replies"]
        if replies_of and not target_replies:
            rcid_str = str(replies_of)
            for c in merged_comments:
                if str(c.get("cid") or "") == rcid_str:
                    target_replies = list(c.get("replies") or [])
                    break
        attached_threads = sum(1 for c in merged_comments if c.get("replies"))
        attached_replies = sum(len(c.get("replies") or []) for c in merged_comments)
        return merged_comments, {
            "source": "xhr+dom_fiber" if dom_sup > 0 else "xhr",
            "xhr_total": merge_meta["xhr_total"],
            "xhr_captured_count": merge_meta["xhr_captured_count"],
            "dom_supplemented_count": dom_sup,
            "returned_top_level": len(merged_comments),
            "xhr_has_more": merge_meta["xhr_has_more"],
            "has_more": merge_meta["has_more"],
            "reply_threads_attached": attached_threads,
            "replies_attached": attached_replies,
            "target_replies": target_replies,
            "dom_visible_list": bool(dom_res.get("found_visible_list")),
            "dom_item_count": int(dom_res.get("total_dom_items") or 0),
            "comments_restricted": restricted,
            "comments_restricted_reason": restricted_reason,
        }

    dom_items = [
        _normalize_dom_comment_item(
            it,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        for it in (dom_res.get("items") or [])[:limit]
    ]
    xhr_total = merge_meta["xhr_total"]
    dom_threads = sum(1 for it in dom_items if it.get("replies"))
    dom_replies = sum(len(it.get("replies") or []) for it in dom_items)
    has_fiber_cid = any(bool(it.get("cid")) for it in dom_items)
    dom_source = ("dom_fiber" if has_fiber_cid else "dom") if dom_items else (
        "empty" if dom_res.get("empty_hint") or xhr_total == 0 else "none"
    )
    return dom_items, {
        "source": dom_source,
        "xhr_total": xhr_total,
        "xhr_captured_count": 0,
        "dom_supplemented_count": 0,
        "returned_top_level": len(dom_items),
        "xhr_has_more": merge_meta["xhr_has_more"],
        "has_more": merge_meta["has_more"],
        "reply_threads_attached": dom_threads,
        "replies_attached": dom_replies,
        "target_replies": merge_meta["target_replies"],
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        "comments_restricted": restricted,
        "comments_restricted_reason": restricted_reason,
    }


# ---------------------------------------------------------------------------
# Pure Article Text & Inline Image Helpers
# ---------------------------------------------------------------------------

def sanitize_article_text(
    paragraphs: Optional[List[str]] = None,
    raw_text: str = "",
    title: str = "",
    author: str = "",
) -> Tuple[str, List[str]]:
    """Clean and normalize article paragraphs, stripping UI noise, zero-width chars, and surrogates."""
    chunks: List[str] = []
    if paragraphs:
        for p in paragraphs:
            if p:
                chunks.append(str(p))
    elif raw_text:
        chunks.extend(str(raw_text).splitlines())

    cleaned: List[str] = []
    seen_exact = set()
    title_norm = re.sub(r"\s+", " ", (title or "")).strip()
    author_norm = (author or "").strip()

    for raw in chunks:
        s = cdpmod.sanitize_surrogates(raw)
        s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
        s = re.sub(r"[ \t\r]+", " ", s).strip()
        if not s:
            continue
        if ARTICLE_NOISE_LINE_RE.match(s):
            continue
        if re.match(r"^发布时间[:：]?", s):
            continue
        if re.match(r"^IP属地[:：]?", s):
            continue
        if author_norm and s == author_norm and not cleaned:
            continue
        if title_norm and s == title_norm and not cleaned:
            continue
        # Deduplicate adjacent identical lines (common in nested DOM containers)
        if cleaned and cleaned[-1] == s:
            continue
        if len(s) > 40 and s in seen_exact:
            continue
        seen_exact.add(s)
        cleaned.append(s)

    return "\n\n".join(cleaned), cleaned


def _strip_markdown_to_paragraphs(md_text: str) -> Tuple[List[str], List[str]]:
    """Convert article markdown body into clean readable paragraphs and extract embedded image URLs."""
    paragraphs: List[str] = []
    md_image_urls: List[str] = []
    seen_imgs = set()
    img_re = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)")
    link_re = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    for raw_line in (md_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for m in img_re.finditer(line):
            u = m.group(1).strip()
            if u and u not in seen_imgs:
                seen_imgs.add(u)
                md_image_urls.append(u)
        line = img_re.sub("", line).strip()
        if not line:
            continue
        # Remove horizontal rule / bare markdown decoration while keeping headings & text
        if re.fullmatch(r"[-*_]{3,}", line):
            continue
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^>\s*", "", line)
        line = link_re.sub(r"\1", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = re.sub(r"__(.+?)__", r"\1", line)
        line = line.strip()
        if line:
            paragraphs.append(line)
    return paragraphs, md_image_urls


def extract_article_from_detail(detail_obj: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Extract structured article fields from aweme/detail XHR (aweme_type == 163).
    Supports live Douyin schema:
      - article_info.article_title, article_info.read_time
      - article_info.article_content JSON: {"long_article_abstract": str, "markdown": str}
      - article_info.fe_data JSON: {image_list, head_poster_list: {url_list}, read_time, description, ...}
    """
    if not isinstance(detail_obj, dict):
        return {
            "title": "", "author": "", "author_sec_uid": "", "publish_time": "",
            "paragraphs": [], "inline_images": [], "markdown": "", "abstract": "", "read_time": "",
        }

    author_obj = detail_obj.get("author") or {}
    author = cdpmod.sanitize_surrogates(str(author_obj.get("nickname") or "").strip())
    author_sec_uid = str(author_obj.get("sec_uid") or "")

    create_ts = _safe_int(detail_obj.get("create_time"), 0)
    publish_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(create_ts)) if create_ts > 0 else ""

    article_info = detail_obj.get("article_info") or detail_obj.get("long_article_info") or {}
    if isinstance(article_info, str):
        try:
            article_info = json.loads(article_info)
        except Exception:
            article_info = {"article_content": article_info}
    if not isinstance(article_info, dict):
        article_info = {}

    fe_data = article_info.get("fe_data") or {}
    if isinstance(fe_data, str) and fe_data.strip():
        try:
            fe_data = json.loads(fe_data)
        except Exception:
            fe_data = {}
    if not isinstance(fe_data, dict):
        fe_data = {}

    title = cdpmod.sanitize_surrogates(
        str(
            article_info.get("article_title")
            or detail_obj.get("item_title")
            or detail_obj.get("preview_title")
            or ""
        ).strip()
    )
    read_time = str(article_info.get("read_time") or fe_data.get("read_time") or "").strip()
    abstract = ""
    markdown_body = ""
    md_img_urls: List[str] = []

    raw_paragraphs: List[str] = []
    content_raw = (
        article_info.get("article_content")
        or article_info.get("content")
        or detail_obj.get("article_content")
        or ""
    )
    if isinstance(content_raw, str) and content_raw.strip():
        trimmed = content_raw.strip()
        if trimmed.startswith(("{", "[")):
            try:
                parsed = json.loads(trimmed)
                if isinstance(parsed, dict):
                    abstract = cdpmod.sanitize_surrogates(str(parsed.get("long_article_abstract") or "").strip())
                    md = parsed.get("markdown")
                    if isinstance(md, str) and md.strip():
                        markdown_body = cdpmod.sanitize_surrogates(md.strip())
                        md_paras, md_img_urls = _strip_markdown_to_paragraphs(markdown_body)
                        raw_paragraphs.extend(md_paras)
                    if not raw_paragraphs:
                        blocks = parsed.get("blocks") or parsed.get("paragraphs") or parsed.get("content") or []
                        if isinstance(blocks, list):
                            for blk in blocks:
                                if isinstance(blk, str) and blk.strip():
                                    raw_paragraphs.append(blk.strip())
                                elif isinstance(blk, dict):
                                    txt = blk.get("text") or blk.get("content") or ""
                                    if isinstance(txt, str) and txt.strip():
                                        raw_paragraphs.append(txt.strip())
                        elif isinstance(parsed.get("text"), str):
                            raw_paragraphs.extend(parsed["text"].splitlines())
                    if not raw_paragraphs and abstract:
                        raw_paragraphs.extend(abstract.splitlines())
                elif isinstance(parsed, list):
                    for blk in parsed:
                        if isinstance(blk, str) and blk.strip():
                            raw_paragraphs.append(blk.strip())
                        elif isinstance(blk, dict):
                            txt = blk.get("text") or blk.get("content") or ""
                            if isinstance(txt, str) and txt.strip():
                                raw_paragraphs.append(txt.strip())
            except Exception:
                raw_paragraphs.extend(trimmed.splitlines())
        else:
            raw_paragraphs.extend(trimmed.splitlines())
    elif isinstance(content_raw, dict):
        abstract = cdpmod.sanitize_surrogates(str(content_raw.get("long_article_abstract") or "").strip())
        md = content_raw.get("markdown")
        if isinstance(md, str) and md.strip():
            markdown_body = cdpmod.sanitize_surrogates(md.strip())
            md_paras, md_img_urls = _strip_markdown_to_paragraphs(markdown_body)
            raw_paragraphs.extend(md_paras)
        elif abstract:
            raw_paragraphs.extend(abstract.splitlines())
    elif isinstance(content_raw, list):
        for blk in content_raw:
            if isinstance(blk, str) and blk.strip():
                raw_paragraphs.append(blk.strip())
            elif isinstance(blk, dict) and isinstance(blk.get("text"), str):
                raw_paragraphs.append(blk["text"].strip())

    desc = cdpmod.sanitize_surrogates(str(detail_obj.get("desc") or fe_data.get("description") or "").strip())
    if not title and desc:
        first_line = desc.splitlines()[0].strip()
        title = first_line[:120]
    if not raw_paragraphs and desc:
        raw_paragraphs.extend(desc.splitlines())

    inline_images: List[Dict[str, Any]] = []
    seen_urls = set()

    def _add_img_entry(u: str, w: int = 0, h: int = 0) -> None:
        u_clean = str(u or "").strip()
        if not u_clean or u_clean in seen_urls or u_clean.startswith("data:"):
            return
        seen_urls.add(u_clean)
        inline_images.append({
            "index": len(inline_images) + 1,
            "url": u_clean,
            "alt": "",
            "natural_size": [w, h],
        })

    # Collect from fe_data.head_poster_list, fe_data.image_list, markdown images, article_info.images, detail.images
    head_poster = fe_data.get("head_poster_list")
    if isinstance(head_poster, dict):
        for u in (head_poster.get("url_list") or []):
            _add_img_entry(u)
            break
    elif isinstance(head_poster, list):
        for hp in head_poster:
            if isinstance(hp, str):
                _add_img_entry(hp)
            elif isinstance(hp, dict):
                ul = hp.get("url_list") or []
                _add_img_entry(ul[0] if ul else hp.get("url", ""), _safe_int(hp.get("width")), _safe_int(hp.get("height")))

    for raw_list in (fe_data.get("image_list"), article_info.get("images"), detail_obj.get("images")):
        if not isinstance(raw_list, list):
            continue
        for img in raw_list:
            if isinstance(img, str):
                _add_img_entry(img)
            elif isinstance(img, dict):
                url_list = img.get("url_list") or img.get("download_url_list") or []
                u = url_list[0] if url_list else (img.get("url") or img.get("src") or "")
                _add_img_entry(u, _safe_int(img.get("width")), _safe_int(img.get("height")))

    for u in md_img_urls:
        _add_img_entry(u)

    return {
        "title": title,
        "author": author,
        "author_sec_uid": author_sec_uid,
        "publish_time": publish_time,
        "paragraphs": raw_paragraphs,
        "inline_images": inline_images,
        "markdown": markdown_body,
        "abstract": abstract,
        "read_time": read_time,
    }


def _is_xhr_article_complete(detail_article: Optional[Dict[str, Any]]) -> bool:
    """Return True when XHR article_info already provides complete title, author, and body text."""
    if not isinstance(detail_article, dict):
        return False
    title = (detail_article.get("title") or "").strip()
    author = (detail_article.get("author") or "").strip()
    if not title or not author:
        return False
    body_text, _ = sanitize_article_text(
        paragraphs=detail_article.get("paragraphs") or None,
        title=title,
        author=author,
    )
    return bool(body_text)


def merge_article_data(
    dom_data: Dict[str, Any],
    detail_data: Dict[str, Any],
    page_title: str = "",
) -> Dict[str, Any]:
    """Merge DOM and XHR article extractions, preferring richer/cleaner content."""
    dom = dom_data or {}
    det = detail_data or {}

    title = (dom.get("title") or det.get("title") or "").strip()
    if not title:
        title = re.sub(r"\s*-\s*抖音\s*$", "", page_title or dom.get("page_title") or "").strip()
    title = cdpmod.sanitize_surrogates(title)

    author = cdpmod.sanitize_surrogates((dom.get("author") or det.get("author") or "").strip())
    publish_time = cdpmod.sanitize_surrogates((dom.get("publish_time") or det.get("publish_time") or "").strip())

    dom_text, dom_paras = sanitize_article_text(
        paragraphs=dom.get("paragraphs") or None,
        raw_text=dom.get("raw_text") or "",
        title=title,
        author=author,
    )
    det_text, det_paras = sanitize_article_text(
        paragraphs=det.get("paragraphs") or None,
        title=title,
        author=author,
    )

    if len(dom_text) >= len(det_text) and dom_text:
        article_text, paragraphs, text_source = dom_text, dom_paras, "dom"
    elif det_text:
        article_text, paragraphs, text_source = det_text, det_paras, "xhr"
    else:
        article_text, paragraphs, text_source = "", [], "none"

    # Merge inline images (DOM first to preserve reading order, then XHR extras)
    merged_imgs: List[Dict[str, Any]] = []
    seen_img_urls = set()
    for src_list in (dom.get("inline_images") or [], det.get("inline_images") or []):
        for im in src_list:
            u = str(im.get("url") or im.get("src") or "").strip()
            if not u or u in seen_img_urls:
                continue
            seen_img_urls.add(u)
            entry = {
                "index": len(merged_imgs) + 1,
                "url": u,
                "alt": cdpmod.sanitize_surrogates(str(im.get("alt") or "").strip()),
                "natural_size": im.get("natural_size") or [0, 0],
            }
            if im.get("screenshot_path"):
                entry["screenshot_path"] = im["screenshot_path"]
                entry["bytes"] = im.get("bytes", 0)
                entry["sha256"] = im.get("sha256", "")
            merged_imgs.append(entry)

    return {
        "title": title,
        "author": author,
        "author_sec_uid": det.get("author_sec_uid") or "",
        "publish_time": publish_time,
        "article_text": article_text,
        "paragraphs": paragraphs,
        "inline_images": merged_imgs,
        "text_source": text_source,
        "markdown": det.get("markdown") or "",
        "abstract": det.get("abstract") or "",
        "read_time": det.get("read_time") or "",
    }


# ---------------------------------------------------------------------------
# Single-Load Fast Auto-Detection Probe
# ---------------------------------------------------------------------------

def _probe_page_type_dom(cdp: CDPClient) -> Dict[str, Any]:
    return cdp.eval_js("""(() => {
        const url = location.href || '';
        const pathname = location.pathname || '';
        const v = [...document.querySelectorAll('video')].find(x => {
            const r = x.getBoundingClientRect();
            return r.width > 100 && r.height > 100;
        });
        const hasVideoReady = Boolean(v && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 1);
        const pc = document.querySelector('[data-e2e="player-container"]');
        const hasNoteDetail = Boolean(document.querySelector('[data-e2e="note-detail"]'));
        let hasCarouselCounter = false;
        let hasNoteImages = false;
        if (pc) {
            hasNoteImages = [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100);
            if (pc.querySelector('.dySwiperSlide')) hasCarouselCounter = true;
            if (!hasCarouselCounter) {
                for (const el of pc.querySelectorAll('div,span')) {
                    const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                    if (/^\\d+\\/\\d+$/.test(txt)) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0 && r.width <= 180 && r.height <= 80) {
                            hasCarouselCounter = true;
                            break;
                        }
                    }
                }
            }
        }
        const articleEl = document.querySelector('article, [data-e2e="article-detail"], [data-e2e="article-content"], [class*="article-content"], [class*="articleContent"]');
        const wideParas = [...document.querySelectorAll('p')].filter(p => {
            if (p.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container')) return false;
            const r = p.getBoundingClientRect();
            return r.width >= 300 && (p.innerText || '').trim().length >= 15;
        });
        const articleTextLen = articleEl
            ? (articleEl.innerText || '').trim().length
            : wideParas.reduce((acc, p) => acc + (p.innerText || '').trim().length, 0);
        // Live gotcha: /article/ pages can still contain BGM/mini-player <video> elements!
        // Always prioritize pathname '/article/' before checking video elements.
        const hasArticleDom = Boolean(
            pathname.startsWith('/article/')
            || (articleEl && articleTextLen > 60 && !hasVideoReady && !hasNoteDetail)
        );
        return {
            url,
            ready_state: document.readyState || '',
            has_video_el: Boolean(v),
            has_video_ready: hasVideoReady,
            has_note_detail: hasNoteDetail,
            has_carousel_counter: hasCarouselCounter,
            has_note_images: hasNoteImages,
            has_article_dom: hasArticleDom,
            article_text_len: articleTextLen,
        };
    })()""") or {}


def _summarize_detect_info(detect_info: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a compact, JSON-safe summary of _detect_work_on_page (never leaks raw detail_obj)."""
    if not isinstance(detect_info, dict):
        return None
    return {
        "detected_type": detect_info.get("detected_type"),
        "reason": detect_info.get("reason"),
        "url": detect_info.get("url") or "",
        "aweme_id": detect_info.get("aweme_id") or "",
        "has_detail": isinstance(detect_info.get("detail_obj"), dict),
        "ticks": int(detect_info.get("ticks") or 0),
    }


def _extract_work_stats(
    detail_obj: Optional[Dict[str, Any]],
    publish_time_fallback: str = "",
    comments_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract compact top-level work stats, publish time, and author metadata from aweme/detail."""
    det = detail_obj if isinstance(detail_obj, dict) else {}
    stats = det.get("statistics") if isinstance(det.get("statistics"), dict) else {}
    author = det.get("author") if isinstance(det.get("author"), dict) else {}

    def _opt_int(val: Any) -> Optional[int]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    digg_count = _opt_int(stats.get("digg_count"))
    comment_count = _opt_int(stats.get("comment_count"))
    if comment_count is None and isinstance(comments_meta, dict):
        comment_count = _opt_int(comments_meta.get("xhr_total"))
    collect_count = _opt_int(stats.get("collect_count"))
    share_count = _opt_int(stats.get("share_count"))

    create_time_ts = _safe_int(det.get("create_time"), 0)
    if create_time_ts > 0:
        create_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(create_time_ts))
    else:
        clean_pt = re.sub(r"^发布时间[:：]?\s*", "", str(publish_time_fallback or "").strip())
        create_time = cdpmod.sanitize_surrogates(clean_pt)

    author_sec_uid = str(author.get("sec_uid") or "")
    author_unique_id = cdpmod.sanitize_surrogates(
        str(author.get("unique_id") or author.get("short_id") or "").strip()
    )
    raw_fc = author.get("follower_count")
    if raw_fc is None:
        raw_fc = author.get("mplatform_followers_count")
    author_follower_count = _opt_int(raw_fc)

    return {
        "digg_count": digg_count,
        "comment_count": comment_count,
        "collect_count": collect_count,
        "share_count": share_count,
        "create_time": create_time,
        "create_time_ts": create_time_ts,
        "author_sec_uid": author_sec_uid,
        "author_unique_id": author_unique_id,
        "author_follower_count": author_follower_count,
    }


def _detect_work_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    expected_id: Optional[str],
    budget: ReadBudget,
    hint_kind: str = "auto",
) -> Dict[str, Any]:
    """
    Fast 1-3s single-load detection loop.
    Inspects location.href, captured aweme/detail XHR, and visible DOM simultaneously.
    Exits immediately on confident type detection, safety trigger, or budget expiration.
    """
    detect_wait = budget.cap_timeout(AUTO_DETECT_MAX_WAIT)
    deadline = time.time() + detect_wait
    detected_kind: Optional[str] = None
    reason = "pending"
    dom_probe: Dict[str, Any] = {}
    detail_obj: Optional[Dict[str, Any]] = None
    early_safety: Optional[Dict[str, Any]] = None
    ticks = 0

    while time.time() < deadline and not budget.expired():
        ticks += 1
        cdp.pump_events(0.20)
        net.collect(cdp)
        try:
            dom_probe = _probe_page_type_dom(cdp)
        except Exception as e:
            if cdpmod.is_transient_nav_error(e):
                time.sleep(0.15)
                continue
            dom_probe = {}

        cur_url = dom_probe.get("url") or ""
        cur_id = extract_aweme_id(cur_url) or expected_id or ""
        detail_obj = net.find_detail(cur_id)
        detected_kind, reason = classify_work_type(cur_url, detail_obj, dom_probe)

        budget.maybe_heartbeat("detect", f"kind={detected_kind or 'pending'} reason={reason}")

        # Avoid prematurely locking 'video' solely from a <video> element while page is still
        # redirecting (e.g. /video/<id> -> /note/<id> or /article/<id> with BGM/live-photo <video>).
        if detected_kind == "video" and reason == "dom_video" and detail_obj is None and dom_probe.get("ready_state") != "complete" and ticks < 5:
            detected_kind = None
            reason = "pending_redirect_settle"
            continue

        if detected_kind is not None:
            break

        # Fast-abort on captcha / login / unavailable after brief initial load
        if ticks >= 4 and ticks % 3 == 0:
            try:
                s = check_safety(cdp)
                if s["captcha_detected"] or s["login_expired"] or s["unavailable"]:
                    early_safety = s
                    break
            except Exception:
                pass

    net.collect(cdp)
    cur_url = dom_probe.get("url") or ""
    cur_id = extract_aweme_id(cur_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(cur_id)
    if detected_kind is None:
        detected_kind, reason = classify_work_type(cur_url, detail_obj, dom_probe)
    if detected_kind is None:
        fallback = infer_url_kind(cur_url) or (hint_kind if hint_kind in ("note", "video", "article") else "video")
        detected_kind = fallback
        reason = f"fallback_{fallback}"

    return {
        "detected_type": detected_kind,
        "reason": reason,
        "url": cur_url,
        "aweme_id": cur_id,
        "detail_obj": detail_obj,
        "dom_probe": dom_probe,
        "early_safety": early_safety,
        "ticks": ticks,
    }


# ---------------------------------------------------------------------------
# Note Reader (_read_note_on_page / run_read_note)
# ---------------------------------------------------------------------------

def _get_note_carousel_state(cdp: CDPClient) -> Dict[str, Any]:
    return cdp.eval_js("""(() => {
        const pc = document.querySelector('[data-e2e="player-container"]');
        if (!pc) return {has_pc: false};
        const pcRect = pc.getBoundingClientRect();

        let bestCounter = null;
        for (const el of pc.querySelectorAll('div,span')) {
            const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
            const m = txt.match(/^(\\d+)\\/(\\d+)$/);
            if (!m) continue;
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0 || r.width > 180 || r.height > 80) continue;
            const p = el.parentElement;
            const has3 = Boolean(p && p.children.length === 3 && p.children[1] === el);
            const area = r.width * r.height;
            const cand = {
                cur: parseInt(m[1], 10),
                total: parseInt(m[2], 10),
                text: txt,
                has3,
                area,
                rect: [r.x, r.y, r.width, r.height],
                prev_rect: has3 ? (() => { const pr = p.children[0].getBoundingClientRect(); return [pr.x, pr.y, pr.width, pr.height]; })() : null,
                next_rect: has3 ? (() => { const nr = p.children[2].getBoundingClientRect(); return [nr.x, nr.y, nr.width, nr.height]; })() : null,
            };
            if (!bestCounter || (cand.has3 && !bestCounter.has3) || (cand.has3 === bestCounter.has3 && cand.area < bestCounter.area)) {
                bestCounter = cand;
            }
        }

        const imgs = [...pc.querySelectorAll('img')].map(img => {
            const r = img.getBoundingClientRect();
            const cx = r.x + r.width / 2;
            const inPc = cx >= pcRect.x - 10 && cx <= pcRect.x + pcRect.width + 10 && r.width > 100 && r.height > 100;
            return {
                src: img.currentSrc || img.src || '',
                complete: img.complete,
                natW: img.naturalWidth,
                natH: img.naturalHeight,
                rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                cls: String(img.className || ''),
                inPc,
            };
        }).filter(i => i.natW > 100 || i.rect[2] > 100);

        const activeImgs = imgs.filter(i => i.inPc);
        activeImgs.sort((a, b) => (b.cls ? 1 : 0) - (a.cls ? 1 : 0));
        const activeImg = activeImgs[0] || null;
        const uniqueSrcs = [...new Set(imgs.map(i => i.src).filter(Boolean))];
        const swiperSlides = pc.querySelectorAll('.dySwiperSlide').length;

        return {
            has_pc: true,
            url: location.href,
            pc_rect: {x: pcRect.x, y: pcRect.y, width: pcRect.width, height: pcRect.height},
            counter: bestCounter,
            active_img: activeImg,
            unique_img_count: uniqueSrcs.length,
            swiper_slides: swiperSlides,
        };
    })()""") or {"has_pc": False}


def _wait_slide_settled(cdp: CDPClient, expected_cur: Optional[int] = None, timeout: float = 2.5) -> Dict[str, Any]:
    deadline = time.time() + max(0.2, timeout)
    last_rect = None
    stable_ticks = 0
    state: Dict[str, Any] = {}
    while time.time() < deadline:
        state = _get_note_carousel_state(cdp)
        c = state.get("counter")
        img = state.get("active_img")
        cur_ok = (expected_cur is None) or (c and c.get("cur") == expected_cur)
        img_ok = bool(img and img.get("complete") and (img.get("natW") or 0) > 0)
        if cur_ok and img_ok:
            cur_rect = tuple(img.get("rect") or [])
            if cur_rect == last_rect:
                stable_ticks += 1
                if stable_ticks >= 2:
                    return state
            else:
                last_rect = cur_rect
                stable_ticks = 0
        time.sleep(0.12)
    return state


def _flip_note_slide(cdp: CDPClient, direction: str, cur_before: int) -> Tuple[bool, str, Dict[str, Any]]:
    """Flip carousel slide ('next' or 'prev') and verify counter actually changed."""
    state = _get_note_carousel_state(cdp)
    counter = state.get("counter") or {}
    rect_key = "next_rect" if direction == "next" else "prev_rect"
    arrow_rect = counter.get(rect_key)

    def _poll_changed(wait_s: float = 1.2) -> Tuple[bool, Dict[str, Any]]:
        dl = time.time() + wait_s
        st = state
        while time.time() < dl:
            time.sleep(0.12)
            st = _get_note_carousel_state(cdp)
            c = st.get("counter")
            if c and c.get("cur") != cur_before:
                return True, st
        return False, st

    if arrow_rect and arrow_rect[2] > 4 and arrow_rect[3] > 4:
        cx = arrow_rect[0] + arrow_rect[2] / 2.0
        cy = arrow_rect[1] + arrow_rect[3] / 2.0
        cdp.click_point(cx, cy)
        ok, st = _poll_changed(1.2)
        if ok:
            return True, f"cdp_click_{direction}", st

    st_mid = _get_note_carousel_state(cdp)
    if (st_mid.get("counter") or {}).get("cur") not in (None, cur_before):
        return True, f"cdp_click_late_{direction}", st_mid

    child_idx = 2 if direction == "next" else 0
    js_clicked = cdp.eval_js(f"""(() => {{
        const pc = document.querySelector('[data-e2e="player-container"]');
        if (!pc) return false;
        for (const el of pc.querySelectorAll('div,span')) {{
            const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
            if (/^\\d+\\/\\d+$/.test(txt) && el.parentElement && el.parentElement.children.length === 3 && el.parentElement.children[1] === el) {{
                el.parentElement.children[{child_idx}].click();
                return true;
            }}
        }}
        return false;
    }})()""")
    if js_clicked:
        ok, st = _poll_changed(1.0)
        if ok:
            return True, f"js_click_{direction}", st

    try:
        cdp.eval_js("if (document.activeElement && /^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName) || (document.activeElement && document.activeElement.isContentEditable)) document.activeElement.blur(); true;")
    except Exception:
        pass
    if direction == "next":
        cdp.press_key("ArrowRight", "ArrowRight", 39)
    else:
        cdp.press_key("ArrowLeft", "ArrowLeft", 37)
    ok, st = _poll_changed(1.2)
    if ok:
        return True, f"key_{direction}", st

    return False, f"stuck_{direction}", st


def _extract_note_meta(cdp: CDPClient) -> Dict[str, Any]:
    meta = cdp.eval_js("""(() => {
        const nd = document.querySelector('[data-e2e="note-detail"]') || document;
        const userInfo = nd.querySelector('[data-e2e="user-info"]');
        let author = '';
        if (userInfo) {
            const links = [...userInfo.querySelectorAll('a[href*="/user/"]')];
            for (const a of links) {
                const t = (a.innerText || '').trim();
                if (t) { author = t; break; }
            }
            if (!author) {
                author = ((userInfo.innerText || '').split(/\\n+/)[0] || '').trim();
            }
        }

        let desc = '';
        let descContainer = null;
        if (userInfo && userInfo.parentElement) {
            const siblings = [...userInfo.parentElement.children];
            const uiIdx = siblings.indexOf(userInfo);
            for (let i = uiIdx + 1; i < siblings.length; i++) {
                const el = siblings[i];
                const r = el.getBoundingClientRect();
                const txt = (el.innerText || '').trim();
                if (!txt || r.height <= 0) continue;
                if (/^(相关推荐|评论)/.test(txt)) break;
                descContainer = el;
                desc = txt;
                break;
            }
        }
        let expanded = false;
        if (descContainer) {
            const expBtn = [...descContainer.querySelectorAll('span,button,div')].find(el => {
                if (el.children.length > 0) return false;
                if ((el.textContent || '').trim() !== '展开') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
            if (expBtn) {
                try { expBtn.click(); expanded = true; } catch(e){}
            }
        }
        return {author, desc, expanded, page_title: document.title};
    })()""") or {}

    if meta.get("expanded"):
        time.sleep(0.25)
        desc2 = cdp.eval_js("""(() => {
            const nd = document.querySelector('[data-e2e="note-detail"]') || document;
            const userInfo = nd.querySelector('[data-e2e="user-info"]');
            if (userInfo && userInfo.parentElement) {
                const siblings = [...userInfo.parentElement.children];
                const uiIdx = siblings.indexOf(userInfo);
                for (let i = uiIdx + 1; i < siblings.length; i++) {
                    const txt = (siblings[i].innerText || '').trim();
                    if (txt && !/^(相关推荐|评论)/.test(txt)) return txt;
                }
            }
            return '';
        })()""")
        if desc2:
            meta["desc"] = desc2

    desc = (meta.get("desc") or "").strip()
    desc_lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
    publish_time = ""
    cleaned_lines = []
    for ln in desc_lines:
        if ln.startswith("发布时间"):
            publish_time = ln
            continue
        if ln in ("展开", "收起"):
            continue
        cleaned_lines.append(ln)
    title_text = "\n".join(cleaned_lines).strip()
    if title_text.endswith(("展开", "收起")):
        title_text = re.sub(r"(?:\.\.\.|…)?\s*(?:展开|收起)$", "", title_text).strip()
    if not title_text:
        title_text = re.sub(r"\s*-\s*抖音\s*$", "", meta.get("page_title") or "").strip()

    return {
        "title": cdpmod.sanitize_surrogates(title_text),
        "author": cdpmod.sanitize_surrogates((meta.get("author") or "").strip()),
        "publish_time": cdpmod.sanitize_surrogates(publish_time),
    }


def _open_note_comments_tab(
    cdp: CDPClient,
    net: NetworkCapture,
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Open the right-sidebar '评论(N)' tab on /note/ pages.
    Live DOM: right panel defaults to '相关推荐', comment tab is a plain <div> (no role/data-e2e)
    matching /^评论(?:\\(?\\d+(?:\\.\\d+)?[万wW]?\\)?)?$/, and /note/ has TWO [data-e2e="comment-list"]
    copies (Copy 0 = hidden 0x0, Copy 1 = visible right-sidebar scrollable list).
    """
    find_wait = budget.cap_timeout(9.0, floor_s=0.4) if budget else 9.0
    find_dl = time.time() + find_wait
    res: Dict[str, Any] = {"clicked": False, "reason": "tab_not_found"}

    while time.time() < find_dl and not (budget and budget.expired()):
        cdp.pump_events(0.20)
        net.collect(cdp)
        if budget:
            budget.maybe_heartbeat("note_comment_tab", "waiting_for_tab")
        try:
            res = _eval_js_retry(cdp, """(() => {
                // First check if a visible right-sidebar comment-list (>100x100) is ALREADY open
                const visLists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
                });
                const root = document.querySelector('[data-e2e="note-detail"]') || document;
                const tabRe = /^评论(?:[（(]?\\d+(?:\\.\\d+)?[万wW]?[)）]?)?$/;
                const allNodes = [...root.querySelectorAll('div,span,button')];
                const rawCands = allNodes.filter(el => {
                    const t = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, '');
                    if (!t || !tabRe.test(t)) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0 || r.width > 240 || r.height > 80) return false;
                    const hasMatchingChild = [...el.children].some(ch => {
                        const ct = (ch.innerText || ch.textContent || '').trim().replace(/\\s+/g, '');
                        return ct && tabRe.test(ct);
                    });
                    return !hasMatchingChild;
                });

                const scoreCand = (el) => {
                    const r = el.getBoundingClientRect();
                    let s = 0;
                    const p = el.parentElement;
                    const gp = p ? p.parentElement : null;
                    if (p && (p.innerText || '').includes('相关推荐')) s += 10;
                    if (gp && (gp.innerText || '').includes('相关推荐')) s += 6;
                    if (r.left > 500) s += 5;
                    if (r.top > 80 && r.top < 420) s += 3;
                    if (/\\d/.test(el.textContent || '')) s += 2;
                    return s;
                };
                rawCands.sort((a, b) => scoreCand(b) - scoreCand(a));
                const pick = rawCands[0] || null;
                const label = pick ? (pick.innerText || pick.textContent || '').trim().replace(/\\s+/g, '') : '';

                if (visLists.length) {
                    const visItems = visLists[0].querySelectorAll('[data-e2e="comment-item"]').length;
                    const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(visLists[0].innerText || '');
                    if (visItems > 0 || emptyHint) {
                        return {clicked: false, already_open: true, label, visible_comment_count: visItems};
                    }
                }
                if (!pick) return {clicked: false, reason: 'tab_not_found'};
                const pr = pick.getBoundingClientRect();
                pick.click();
                return {
                    clicked: true,
                    label,
                    x: Math.round((pr.left + pr.width / 2) * 10) / 10,
                    y: Math.round((pr.top + pr.height / 2) * 10) / 10,
                };
            })()""") or {"clicked": False, "reason": "tab_not_found"}
        except Exception as e:
            if cdpmod.is_transient_nav_error(e):
                time.sleep(0.25)
                continue
            res = {"clicked": False, "reason": f"eval_error:{str(e)[:80]}"}
            break

        if res.get("label"):
            ui_cnt = parse_cn_count_text(res["label"])
            if ui_cnt is not None:
                res["ui_comment_count"] = ui_cnt

        if res.get("clicked") or res.get("already_open"):
            break

    if res.get("clicked"):
        wait_s = budget.cap_timeout(3.5) if budget else 3.5
        deadline = time.time() + wait_s
        retried_cdp_click = False
        t_clicked = time.time()
        while time.time() < deadline and not (budget and budget.expired()):
            cdp.pump_events(0.25)
            net.collect(cdp)
            try:
                vis_count = _eval_js_retry(cdp, """(() => {
                    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
                    });
                    if (!lists.length) return -1;
                    const items = lists[0].querySelectorAll('[data-e2e="comment-item"]').length;
                    const empty = /暂时没有更多评论|暂无评论|抢首评|关闭评论|限制评论/.test(lists[0].innerText || '');
                    return items > 0 ? items : (empty ? 0 : -1);
                })()""")
            except Exception:
                vis_count = -1
            if isinstance(vis_count, int) and vis_count >= 0:
                res["visible_comment_count"] = vis_count
                break
            if not retried_cdp_click and (time.time() - t_clicked) >= 0.4 and res.get("x") and res.get("y"):
                retried_cdp_click = True
                try:
                    cdp.click_point(float(res["x"]), float(res["y"]))
                    res["cdp_click_fallback"] = True
                except Exception:
                    pass
    return res


def _read_note_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    args: argparse.Namespace,
    target_url: str,
    expected_id: Optional[str],
    budget: ReadBudget,
    t0: float,
    detail_obj: Optional[Dict[str, Any]] = None,
    detect_info: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], int]:
    out_dir = Path(getattr(args, "out_dir", DEFAULT_OUT_DIR))
    keep_page = bool(getattr(args, "keep_page", False))
    comments_limit = int(getattr(args, "comments_limit", 10))
    quality = int(getattr(args, "quality", 82))
    clip_mode = getattr(args, "clip", "player")
    fixed_names = bool(getattr(args, "fixed_names", False))
    clean_before = bool(getattr(args, "clean_before", False))
    no_cleanup = bool(getattr(args, "no_cleanup", False))

    # Wait for player-container hydration (images + controls), early-exiting on redirect/safety/timeout
    hydrated = False
    hydrate_wait = budget.cap_timeout(12.0)
    deadline = time.time() + hydrate_wait
    redirect_kind: Optional[str] = None
    while time.time() < deadline and not budget.expired():
        cdp.pump_events(0.25)
        net.drain(cdp)
        probe = cdp.eval_js("""(() => {
            const url = location.href || '';
            const pc = document.querySelector('[data-e2e="player-container"]');
            const hasImg = pc ? [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100) : false;
            const hasCtrl = pc ? Boolean(pc.querySelector('xg-icon.xgplayer-play')) : false;
            return {url, hasImg, hasCtrl};
        })()""") or {}
        cur_u = probe.get("url") or ""
        uk = infer_url_kind(cur_u)
        if uk in ("article", "video"):
            redirect_kind = uk
            break
        if probe.get("hasImg") and probe.get("hasCtrl"):
            hydrated = True
            break
        budget.maybe_heartbeat("hydrate_note", f"img={probe.get('hasImg')} ctrl={probe.get('hasCtrl')}")
        if time.time() - t0 > 2.5:
            early = check_safety(cdp)
            if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                break

    if not budget.expired():
        time.sleep(0.35)
    net.collect(cdp)

    safety = check_safety(cdp)
    actual_url = safety["url"] or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-note url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": [err],
            "captcha_detected": safety["captcha_detected"],
            "login_expired": safety["login_expired"],
            "error": err,
            "parked": not keep_page,
        }, 3

    if safety["unavailable"]:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["work_unavailable"],
            "captcha_detected": False,
            "error": "work_unavailable",
            "parked": not keep_page,
        }, 4

    drifted = bool(expected_id and actual_id and actual_id != expected_id)
    if drifted:
        return {
            "ok": False,
            "aweme_id": expected_id,
            "actual_aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    if redirect_kind == "article" or "/article/" in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_article"],
            "captcha_detected": False,
            "error": "redirected_to_article_use_read_article",
            "parked": not keep_page,
        }, 4

    if (redirect_kind == "video" or "/video/" in actual_url) and "/note/" not in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": "",
            "author": "",
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_video"],
            "captcha_detected": False,
            "error": "redirected_to_video_use_read_video",
            "parked": not keep_page,
        }, 4

    if budget.expired():
        meta = _extract_note_meta(cdp)
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": meta["title"],
            "author": meta["author"],
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": True,
            "missing": ["timeout_exceeded"],
            "captcha_detected": False,
            "drifted": False,
            "out_dir": str(out_dir),
            "parked": not keep_page,
            "meta": {"elapsed_ms": round((time.time() - t0) * 1000, 1), "hydrated": hydrated, "detect": _summarize_detect_info(detect_info)},
        }, 4

    # Step 1: Read playback state FIRST, then pause & prevent auto-advance
    playback_info = read_and_stop_playback(cdp)
    if not budget.expired():
        time.sleep(0.35)
        st_check = _get_note_carousel_state(cdp)
        time.sleep(0.40)
        st_check2 = _get_note_carousel_state(cdp)
        c1 = (st_check.get("counter") or {}).get("cur")
        c2 = (st_check2.get("counter") or {}).get("cur")
        if c1 and c2 and c1 != c2:
            playback_info["auto_advance_retry"] = read_and_stop_playback(cdp)

    cleanup_info = prepare_out_dir(
        out_dir,
        work_prefix=f"note_{actual_id or 'unknown'}",
        fixed_names=fixed_names,
        clean_before=clean_before,
        no_cleanup=no_cleanup,
    )

    # Step 2: Determine image_count (x/y)
    state = _wait_slide_settled(cdp, timeout=budget.cap_timeout(2.5, floor_s=0.3))
    counter = state.get("counter")
    single_image_mode = False
    if counter and counter.get("total", 0) >= 1:
        total = int(counter["total"])
        cur = int(counter["cur"])
    elif state.get("active_img") and state.get("unique_img_count", 0) == 1:
        total = 1
        cur = 1
        single_image_mode = True
    else:
        meta = _extract_note_meta(cdp)
        missing_list = ["timeout_exceeded"] if budget.timed_out else ["image_count_unreadable"]
        diag = (
            {}
            if budget.timed_out
            else _maybe_capture_read_diag(
                cdp, "read_note_dom", out_dir=out_dir, hint={"aweme_id": actual_id, "missing": missing_list}
            )
        )
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": meta["title"],
            "author": meta["author"],
            "image_count": 0,
            "images": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": missing_list,
            "captcha_detected": False,
            "drifted": False,
            "parked": not keep_page,
            **diag,
            "meta": {"hydrated": hydrated, "playback": playback_info, "detect": _summarize_detect_info(detect_info)},
        }, 4

    # Step 3: Rewind back to slide 1 if page auto-advanced before pausing
    rewind_steps = 0
    if not single_image_mode and cur > 1 and total > 1:
        for _ in range(total + 1):
            if cur == 1 or budget.expired():
                break
            moved, _, st_after = _flip_note_slide(cdp, "prev", cur)
            rewind_steps += 1
            if not moved:
                break
            c_after = st_after.get("counter") or {}
            cur = int(c_after.get("cur") or cur)
            budget.maybe_heartbeat("note_rewind", f"cur={cur}/{total}")
        if not budget.expired():
            state = _wait_slide_settled(cdp, expected_cur=cur, timeout=budget.cap_timeout(2.0, floor_s=0.2))

    # Step 4: Walk & screenshot every slide 1..total with strict index verification
    captured: Dict[int, Dict[str, Any]] = {}
    flip_log: List[Dict[str, Any]] = []
    consecutive_stuck = 0
    max_steps = max(2, total * 2 + 2)

    for _step in range(max_steps):
        if budget.expired():
            break
        cur_url = cdp.eval_js("location.href") or ""
        if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
            drifted = True
            break

        state = _wait_slide_settled(cdp, timeout=budget.cap_timeout(2.0, floor_s=0.2))
        if single_image_mode:
            cur_idx = 1
        else:
            c = state.get("counter")
            if not c:
                break
            cur_idx = int(c["cur"])

        if 1 <= cur_idx <= total and cur_idx not in captured:
            cdp.bring_to_front()
            time.sleep(0.08)
            fname = f"slide_{cur_idx:02d}.jpg" if fixed_names else f"note_{actual_id}_{cur_idx:02d}.jpg"
            shot_clip = state.get("pc_rect") if clip_mode == "player" else None
            shot = cdp.capture_jpeg(out_dir / fname, quality=quality, clip=shot_clip)
            active_img = state.get("active_img") or {}
            captured[cur_idx] = {
                "index": cur_idx,
                "screenshot_path": shot["screenshot_path"],
                "bytes": shot["bytes"],
                "sha256": shot["sha256"],
                "image_url": (active_img.get("src") or "")[:180],
                "natural_size": [active_img.get("natW", 0), active_img.get("natH", 0)],
            }
            budget.maybe_heartbeat("read_note", f"slides={len(captured)}/{total}")

        if len(captured) >= total or single_image_mode or budget.expired():
            break

        remaining = [i for i in range(1, total + 1) if i not in captured]
        want_next = any(i > cur_idx for i in remaining)
        direction = "next" if want_next else "prev"
        moved, method, st_after = _flip_note_slide(cdp, direction, cur_idx)
        new_cur = int(((st_after.get("counter") or {}).get("cur")) or cur_idx)
        flip_log.append({"from": cur_idx, "dir": direction, "moved": moved, "to": new_cur, "method": method})
        if not moved:
            alt_dir = "prev" if direction == "next" else "next"
            moved2, method2, st_after2 = _flip_note_slide(cdp, alt_dir, cur_idx)
            new_cur2 = int(((st_after2.get("counter") or {}).get("cur")) or cur_idx)
            flip_log.append({"from": cur_idx, "dir": alt_dir, "moved": moved2, "to": new_cur2, "method": method2})
            if not moved2:
                consecutive_stuck += 1
                if consecutive_stuck >= 2:
                    break
            else:
                consecutive_stuck = 0
        else:
            consecutive_stuck = 0

    # Step 5: Extract title, author, and hot comments
    meta = _extract_note_meta(cdp)
    tab_info: Dict[str, Any] = {}
    if not budget.expired():
        tab_info = _open_note_comments_tab(cdp, net, budget=budget)
    hot_comments, comments_meta = extract_hot_comments(
        cdp, net, actual_id, limit=comments_limit, detail_obj=detail_obj
    )

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"read-note-post url={actual_url}")

    # Step 6: Strict completeness validation
    images_sorted = [captured[i] for i in sorted(captured.keys())]
    missing: List[Any] = [i for i in range(1, total + 1) if i not in captured]
    warnings: List[str] = []

    for img_entry in images_sorted:
        if img_entry["bytes"] < 2048:
            missing.append(f"slide_{img_entry['index']}_corrupt_screenshot")
    if total > 1 and len(images_sorted) == total:
        unique_hashes = {x["sha256"] for x in images_sorted}
        if len(unique_hashes) < len(images_sorted):
            warnings.append("duplicate_screenshot_hash_detected")
            seen_h: Dict[str, int] = {}
            for x in images_sorted:
                if x["sha256"] in seen_h:
                    missing.append(f"slide_{x['index']}_identical_to_{seen_h[x['sha256']]}")
                else:
                    seen_h[x["sha256"]] = x["index"]

    if drifted:
        missing.append("url_drifted_mid_read")
    if post_safety["captcha_detected"]:
        missing.append("captcha_detected")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    read_complete = (
        total >= 1
        and len(images_sorted) == total
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(
        detail_obj,
        publish_time_fallback=meta.get("publish_time") or "",
        comments_meta=comments_meta,
    )

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "note",
        "url": actual_url,
        "title": meta["title"],
        "author": meta["author"],
        "author_sec_uid": work_stats["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "image_count": total,
        "images": images_sorted,
        "hot_comments": hot_comments,
        "read_complete": read_complete,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "out_dir": str(out_dir),
        "parked": not keep_page,
        "meta": {
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "hydrated": hydrated,
            "single_image_mode": single_image_mode,
            "rewind_steps": rewind_steps,
            "clip_mode": clip_mode,
            "publish_time": meta["publish_time"],
            "playback": playback_info,
            "flip_log": flip_log,
            "comments_tab": tab_info,
            "comments_meta": comments_meta,
            "cleanup": cleanup_info,
            "warnings": warnings,
            "detect": _summarize_detect_info(detect_info),
            "heartbeats_emitted": budget.heartbeat_count,
        },
    }
    exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
    if not read_complete and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_note_incomplete",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_note(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "note")
    except ValueError as e:
        return {"ok": False, "type": "note", "error": str(e), "read_complete": False, "timed_out": False, "missing": ["invalid_target"]}, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_note_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# Video Reader (_read_video_on_page / run_read_video)
# ---------------------------------------------------------------------------

def plan_video_timestamps(
    duration: float,
    explicit_frames: int = 0,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    cap = max(3, min(HARD_MAX_FRAMES, int(max_frames)))
    if explicit_frames > 0:
        n = max(1, min(HARD_MAX_FRAMES, int(explicit_frames)))
        rule = f"explicit({n})"
    else:
        if duration <= 20.0:
            n = 3
        else:
            n = min(cap, 3 + math.ceil((duration - 20.0) / 30.0))
        rule = f"<=20s:3; >20s:3+ceil((duration-20)/30), capped at {cap}"

    if duration < 3.0:
        start_t = max(0.05, duration * 0.10)
        end_t = max(start_t, duration * 0.90)
    else:
        start_t = min(1.0, max(0.2, duration * 0.05))
        end_t = max(start_t, duration - min(1.5, max(0.3, duration * 0.05)))

    plan: List[Dict[str, Any]] = []
    for k in range(n):
        if n == 1:
            ts = duration * 0.5
            seg = "middle"
        else:
            ts = start_t + (end_t - start_t) * (k / (n - 1))
            seg = "start" if k == 0 else ("end" if k == n - 1 else "middle")
        ratio = round(ts / duration, 3) if duration > 0 else 0.0
        plan.append({
            "index": k + 1,
            "segment": seg,
            "timestamp_sec": round(ts, 2),
            "ratio": ratio,
        })
    return plan, {"planned": n, "max_frames": cap, "rule": rule}


def _browser_seek_and_check(
    cdp: CDPClient,
    ts: float,
    prev_grid: Optional[List[int]] = None,
    timeout: float = 14.0,
) -> Dict[str, Any]:
    prev_json = json.dumps(prev_grid) if prev_grid is not None else "null"
    return cdp.eval_js(
        f"""(async () => {{
            const prevGrid = {prev_json};
            const v = [...document.querySelectorAll('video')].find(x => {{
                const r = x.getBoundingClientRect();
                return r.width > 100 && r.height > 100 && Number.isFinite(x.duration) && x.duration > 0;
            }}) || [...document.querySelectorAll('video')].find(x => Number.isFinite(x.duration) && x.duration > 0);
            if (!v) return {{ok: false, reason: 'no_video_element'}};
            v.muted = true;
            if (!v.paused) v.pause();

            function sampleCanvas() {{
                try {{
                    const c = document.createElement('canvas');
                    c.width = 32; c.height = 18;
                    const ctx = c.getContext('2d');
                    ctx.drawImage(v, 0, 0, 32, 18);
                    const data = ctx.getImageData(0, 0, 32, 18).data;
                    const grid = [];
                    let sum = 0, nz = 0;
                    for (let i = 0; i < data.length; i += 4) {{
                        const lum = Math.round((data[i] + data[i+1] + data[i+2]) / 3);
                        grid.push(lum);
                        sum += lum;
                        if (lum > 5) nz++;
                    }}
                    return {{
                        grid,
                        luma: +(sum / grid.length).toFixed(2),
                        nonZeroPct: +(nz * 100 / grid.length).toFixed(1),
                        err: null
                    }};
                }} catch(e) {{
                    return {{grid: null, luma: null, nonZeroPct: null, err: String(e).slice(0, 120)}};
                }}
            }}

            function gridMad(a, b) {{
                if (!a || !b || a.length !== b.length) return 999;
                let s = 0;
                for (let i = 0; i < a.length; i++) s += Math.abs(a[i] - b[i]);
                return +(s / a.length).toFixed(2);
            }}

            const prevT = v.currentTime;
            const target = Math.max(0.05, Math.min({float(ts):.3f}, Math.max(0.05, v.duration - 0.15)));
            const seeked = await new Promise(resolve => {{
                let done = false;
                const finish = (val) => {{ if (!done) {{ done = true; resolve(val); }} }};
                if (Math.abs(v.currentTime - target) < 0.08 && v.readyState >= 2) {{
                    finish(true);
                    return;
                }}
                v.addEventListener('seeked', () => finish(true), {{once: true}});
                setTimeout(() => finish(false), 5000);
                try {{ v.currentTime = target; }} catch(e) {{ finish(false); }}
            }});

            const tStart = Date.now();
            while (v.readyState < 2 && Date.now() - tStart < 3000) {{
                await new Promise(r => setTimeout(r, 80));
            }}
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
            if (!v.paused) v.pause();

            let sample = sampleCanvas();
            let mad = prevGrid ? gridMad(sample.grid, prevGrid) : 999;
            let kicked = false;

            if (prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.8) {{
                for (let i = 0; i < 6; i++) {{
                    await new Promise(r => setTimeout(r, 150));
                    sample = sampleCanvas();
                    mad = gridMad(sample.grid, prevGrid);
                    if (mad >= 0.8) break;
                }}
                if (mad < 0.8) {{
                    kicked = true;
                    try {{
                        v.muted = true;
                        const playPromise = v.play();
                        if (playPromise && typeof playPromise.catch === 'function') playPromise.catch(() => {{}});
                        await new Promise(resolve => {{
                            let done = false;
                            const fin = () => {{ if (!done) {{ done = true; resolve(); }} }};
                            if (typeof v.requestVideoFrameCallback === 'function') {{
                                v.requestVideoFrameCallback(() => fin());
                            }}
                            setTimeout(fin, 450);
                        }});
                        v.pause();
                        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    }} catch(e) {{}}
                    sample = sampleCanvas();
                    mad = gridMad(sample.grid, prevGrid);
                }}
            }}

            const staleFrame = Boolean(prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.5);
            const r = v.getBoundingClientRect();
            return {{
                ok: seeked && v.readyState >= 2 && v.videoWidth > 0,
                seeked,
                target_t: +target.toFixed(2),
                actual_t: +v.currentTime.toFixed(2),
                readyState: v.readyState,
                vw: v.videoWidth,
                vh: v.videoHeight,
                luma_mean: sample.luma,
                non_zero_pct: sample.nonZeroPct,
                canvas_err: sample.err,
                grid: sample.grid,
                diff_from_prev: prevGrid ? mad : null,
                kicked,
                stale_frame: staleFrame,
                rect: {{x: r.x, y: r.y, width: r.width, height: r.height}},
            }};
        }})()""",
        await_promise=True,
        timeout=max(3.0, timeout),
    ) or {"ok": False, "reason": "eval_none"}


def _ffmpeg_extract_frame(
    play_urls: List[str],
    ts: float,
    out_path: Path,
    user_agent: str,
    timeout: float = 18.0,
) -> Optional[Dict[str, Any]]:
    headers = f"Referer: https://www.douyin.com/\r\nUser-Agent: {user_agent}\r\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for url in play_urls[:4]:
        if not url or url.startswith("blob:"):
            continue
        tmp = out_path.with_suffix(".tmp.jpg")
        cmd = [
            "ffmpeg", "-loglevel", "error", "-y",
            "-headers", headers,
            "-ss", f"{ts:.2f}",
            "-i", url,
            "-frames:v", "1",
            "-vf", "scale='min(960,iw)':-2",
            "-q:v", "4",
            str(tmp),
        ]
        try:
            proc = subprocess.run(cmd, timeout=max(2.0, timeout), capture_output=True)
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 2048:
                data = tmp.read_bytes()
                tmp.replace(out_path)
                return {
                    "screenshot_path": str(out_path),
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()[:16],
                    "method": "ffmpeg",
                }
        except Exception:
            pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return None


def _collect_play_urls(detail_obj: Optional[Dict[str, Any]], dom_video: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    seen = set()

    def add(u: str) -> None:
        if u and not u.startswith("blob:") and u not in seen:
            seen.add(u)
            urls.append(u)

    if detail_obj:
        vobj = detail_obj.get("video") or {}
        h264_brs = [br for br in (vobj.get("bit_rate") or []) if int(br.get("is_h265") or 0) == 0]
        other_brs = [br for br in (vobj.get("bit_rate") or []) if int(br.get("is_h265") or 0) != 0]
        for br in h264_brs:
            for u in ((br.get("play_addr") or {}).get("url_list") or []):
                add(u)
        for u in ((vobj.get("play_addr") or {}).get("url_list") or []):
            add(u)
        for br in other_brs:
            for u in ((br.get("play_addr") or {}).get("url_list") or []):
                add(u)

    add(dom_video.get("current_src") or "")
    for u in (dom_video.get("sources") or []):
        add(u)
    return urls


# ---------------------------------------------------------------------------
# Phase 3: XHR Native Captions, Chapters, Storyboard & On-Demand Mono Audio
# ---------------------------------------------------------------------------

_CAPTION_TIME_LINE_RE = re.compile(
    r"^\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})(?:\s.*)?$"
)
_CAPTION_TAG_RE = re.compile(r"<[^>]+>")
_CAPTION_ASS_TAG_RE = re.compile(r"\{\\[^}]+\}")
_AUDIO_NETWORK_ERR_RE = re.compile(
    r"http error|403|404|410|connection|timed out|timeout|name or service|temporary failure|"
    r"end of file|invalid data found|server returned|network is unreachable",
    re.IGNORECASE,
)
_AUDIO_CODEC_ERR_RE = re.compile(
    r"unknown encoder|encoder\s+['\"]?libopus|could not find|unsupported codec|invalid argument",
    re.IGNORECASE,
)


def _is_http_url(u: Any) -> bool:
    return isinstance(u, str) and u.strip().startswith(("http://", "https://"))


def _parse_caption_timestamp(ts_str: str) -> Optional[float]:
    """Parse WebVTT/SRT timestamp ('HH:MM:SS.mmm', 'HH:MM:SS,mmm', 'MM:SS.mmm') into seconds."""
    s = str(ts_str or "").strip().replace(",", ".")
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return None
    except (TypeError, ValueError):
        return None


def _clean_caption_text(raw: str) -> str:
    s = _CAPTION_TAG_RE.sub("", str(raw or ""))
    s = _CAPTION_ASS_TAG_RE.sub("", s)
    s = html.unescape(s)
    s = cdpmod.sanitize_surrogates(s)
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_vtt_or_srt(raw_text: str) -> List[Dict[str, Any]]:
    """Parse WebVTT or SRT subtitle text into normalized [{'start', 'end', 'text'}] segments."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    segments: List[Dict[str, Any]] = []
    n = len(lines)
    i = 0

    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        # Skip WebVTT header / metadata blocks
        upper = line.upper()
        if upper.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            i += 1
            while i < n and lines[i].strip() and not _CAPTION_TIME_LINE_RE.match(lines[i]):
                i += 1
            continue

        m = _CAPTION_TIME_LINE_RE.match(line)
        if not m:
            i += 1
            continue

        start_s = _parse_caption_timestamp(m.group(1))
        end_s = _parse_caption_timestamp(m.group(2))
        i += 1

        cue_lines: List[str] = []
        while i < n:
            cur = lines[i].strip()
            if not cur:
                i += 1
                break
            if _CAPTION_TIME_LINE_RE.match(cur):
                break
            # Handle adjacent SRT cue without blank line: pure index followed by timestamp line
            if cur.isdigit() and i + 1 < n and _CAPTION_TIME_LINE_RE.match(lines[i + 1].strip()):
                i += 1
                break
            cue_lines.append(cur)
            i += 1

        if start_s is None or end_s is None:
            continue
        clean = _clean_caption_text(" ".join(cue_lines))
        if not clean:
            continue
        segments.append({
            "start": round(max(0.0, start_s), 3),
            "end": round(max(start_s, end_s), 3),
            "text": clean,
        })

    return segments


def parse_json_captions(raw_text: Any) -> List[Dict[str, Any]]:
    """Parse Douyin/ByteDance JSON caption payloads (utterances/segments/body/events) into segments."""
    obj = raw_text
    if isinstance(raw_text, str):
        trimmed = raw_text.lstrip("\ufeff").strip()
        if not trimmed or not trimmed.startswith(("{", "[")):
            return []
        try:
            obj = json.loads(trimmed)
        except Exception:
            return []

    items: Optional[List[Any]] = None
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        for key in ("utterances", "segments", "body", "captions", "subtitles", "events"):
            val = obj.get(key)
            if isinstance(val, list):
                items = val
                break
        if items is None and isinstance(obj.get("data"), dict):
            data_obj = obj["data"]
            for key in ("utterances", "segments", "body", "captions", "subtitles", "events"):
                val = data_obj.get(key)
                if isinstance(val, list):
                    items = val
                    break
    if not items:
        return []

    dict_items = [it for it in items if isinstance(it, dict)]
    if not dict_items:
        return []

    # Detect whether start_time/end_time are in milliseconds (Douyin standard) vs fractional seconds
    has_fractional_st = False
    max_st_val = 0.0
    for it in dict_items:
        for k in ("start_time", "end_time"):
            v = it.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                max_st_val = max(max_st_val, fv)
                if isinstance(v, float) and not fv.is_integer():
                    has_fractional_st = True
    start_time_is_sec = has_fractional_st and max_st_val <= 3600.0

    def _to_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    segments: List[Dict[str, Any]] = []
    for it in dict_items:
        start_s: Optional[float] = None
        end_s: Optional[float] = None

        if "start_ms" in it or "end_ms" in it:
            s_v = _to_float(it.get("start_ms"))
            e_v = _to_float(it.get("end_ms"))
            start_s = (s_v / 1000.0) if s_v is not None else 0.0
            end_s = (e_v / 1000.0) if e_v is not None else start_s
        elif "tStartMs" in it:
            s_v = _to_float(it.get("tStartMs"))
            d_v = _to_float(it.get("dDurationMs")) or 0.0
            start_s = (s_v / 1000.0) if s_v is not None else 0.0
            end_s = start_s + max(0.0, d_v / 1000.0)
        elif "start_time" in it or "end_time" in it:
            s_v = _to_float(it.get("start_time"))
            e_v = _to_float(it.get("end_time"))
            div = 1.0 if start_time_is_sec else 1000.0
            start_s = (s_v / div) if s_v is not None else 0.0
            end_s = (e_v / div) if e_v is not None else start_s
        elif "start" in it or "end" in it:
            s_v = _to_float(it.get("start"))
            e_v = _to_float(it.get("end"))
            start_s = s_v if s_v is not None else 0.0
            end_s = e_v if e_v is not None else start_s
        elif "from" in it or "to" in it:
            s_v = _to_float(it.get("from"))
            e_v = _to_float(it.get("to"))
            start_s = s_v if s_v is not None else 0.0
            end_s = e_v if e_v is not None else start_s
        else:
            start_s = 0.0
            end_s = 0.0

        raw_txt = it.get("text")
        if not isinstance(raw_txt, str) or not raw_txt.strip():
            raw_txt = it.get("content")
        if (not isinstance(raw_txt, str) or not raw_txt.strip()) and isinstance(it.get("words"), list):
            raw_txt = "".join(
                str(w.get("text") or w.get("word") or "")
                for w in it["words"]
                if isinstance(w, dict)
            )
        if (not isinstance(raw_txt, str) or not raw_txt.strip()) and isinstance(it.get("segs"), list):
            raw_txt = "".join(
                str(sg.get("utf8") or sg.get("text") or "")
                for sg in it["segs"]
                if isinstance(sg, dict)
            )
        clean = _clean_caption_text(str(raw_txt or ""))
        if not clean:
            continue
        start_s = max(0.0, float(start_s or 0.0))
        end_s = max(start_s, float(end_s if end_s is not None else start_s))
        segments.append({
            "start": round(start_s, 3),
            "end": round(end_s, 3),
            "text": clean,
        })

    return segments


def parse_caption_content(raw_text: str, fmt_hint: str = "") -> List[Dict[str, Any]]:
    """Auto-detect and parse WebVTT, SRT, or JSON caption text into normalized segments."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    trimmed = raw_text.lstrip("\ufeff").strip()
    hint = str(fmt_hint or "").lower()
    if trimmed.startswith(("{", "[")) or "json" in hint:
        segs = parse_json_captions(trimmed)
        if segs:
            return segs
    if "-->" in trimmed or any(k in hint for k in ("vtt", "webvtt", "srt")):
        segs = parse_vtt_or_srt(trimmed)
        if segs:
            return segs
    return parse_json_captions(trimmed) or parse_vtt_or_srt(trimmed)


def extract_caption_tracks(detail_obj: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Defensively extract soft caption/subtitle track descriptors from aweme/detail XHR.
    Inspects video.cla_info.caption_infos[], video.caption_infos[], caption_infos[],
    video.subtitle_infos[], and subtitle_infos[]. Pure helper, zero network calls.
    """
    if not isinstance(detail_obj, dict):
        return []
    vobj = detail_obj.get("video") if isinstance(detail_obj.get("video"), dict) else {}
    cla_info = vobj.get("cla_info") if isinstance(vobj.get("cla_info"), dict) else {}
    orig_lang_info = cla_info.get("original_language_info") if isinstance(cla_info.get("original_language_info"), dict) else {}
    orig_lang = str(
        orig_lang_info.get("lang")
        or orig_lang_info.get("language_code")
        or cla_info.get("original_language")
        or ""
    ).strip().lower()

    raw_lists = [
        cla_info.get("caption_infos"),
        vobj.get("caption_infos"),
        detail_obj.get("caption_infos"),
        vobj.get("subtitle_infos"),
        detail_obj.get("subtitle_infos"),
    ]

    tracks: List[Dict[str, Any]] = []
    seen_track_keys = set()

    def _collect_track_urls(item: Dict[str, Any]) -> List[str]:
        urls: List[str] = []
        seen_u = set()

        def _add(u: Any) -> None:
            if _is_http_url(u):
                cu = u.strip()
                if cu not in seen_u:
                    seen_u.add(cu)
                    urls.append(cu)

        for key in ("url_list", "UrlList"):
            val = item.get(key)
            if isinstance(val, list):
                for u in val:
                    _add(u)
            elif isinstance(val, dict):
                for subk in ("main_url", "backup_url", "fallback_url"):
                    _add(val.get(subk))
                if isinstance(val.get("url_list"), list):
                    for u in val["url_list"]:
                        _add(u)
        for key in ("url", "Url", "src"):
            _add(item.get(key))
        return urls

    for raw_list in raw_lists:
        if not isinstance(raw_list, list):
            continue
        for idx, raw_item in enumerate(raw_list):
            item = raw_item
            if isinstance(item, str) and item.strip().startswith("{"):
                try:
                    item = json.loads(item)
                except Exception:
                    continue
            if not isinstance(item, dict):
                continue

            urls = _collect_track_urls(item)
            inline_raw = item.get("utterances") or item.get("segments")
            inline_text = item.get("caption_text") or item.get("content") or ""
            if not urls and not inline_raw and not (isinstance(inline_text, str) and inline_text.strip()):
                continue

            lang = str(
                item.get("lang")
                or item.get("language")
                or item.get("language_code")
                or item.get("LanguageCodeName")
                or item.get("LanguageCode")
                or ""
            ).strip()
            fmt = str(
                item.get("caption_format")
                or item.get("format")
                or item.get("Format")
                or ""
            ).strip().lower()
            is_auto = bool(item.get("is_auto_generated", False))
            is_orig = bool(
                item.get("is_original_caption")
                or item.get("is_original")
                or (orig_lang and lang.lower() == orig_lang)
            )
            track_key = (tuple(urls), lang.lower(), fmt)
            if track_key in seen_track_keys:
                continue
            seen_track_keys.add(track_key)

            tracks.append({
                "urls": urls,
                "language": cdpmod.sanitize_surrogates(lang),
                "format": fmt,
                "is_auto_generated": is_auto,
                "is_original": is_orig,
                "inline_segments": inline_raw if isinstance(inline_raw, list) else None,
                "inline_text": inline_text if isinstance(inline_text, str) else "",
                "_order": len(tracks) + idx * 0.001,
            })

    def _track_priority(t: Dict[str, Any]) -> Tuple[int, int, int, int, float]:
        lang_l = (t.get("language") or "").lower()
        is_zh = 1 if (lang_l.startswith(("zh", "cmn")) or lang_l in ("cn", "chinese")) else 0
        is_orig = 1 if t.get("is_original") else 0
        not_auto = 0 if t.get("is_auto_generated") else 1
        fmt_l = t.get("format") or ""
        good_fmt = 1 if any(k in fmt_l for k in ("webvtt", "vtt", "srt", "json")) else 0
        return (-is_orig, -is_zh, -not_auto, -good_fmt, float(t.get("_order", 0)))

    tracks.sort(key=_track_priority)
    for t in tracks:
        t.pop("_order", None)
    return tracks


def _fetch_caption_text(
    url: str,
    user_agent: str = "Mozilla/5.0",
    timeout: float = CAPTION_FETCH_TIMEOUT,
    max_bytes: int = CAPTION_MAX_BYTES,
) -> str:
    """Fetch a remote soft-caption track with strict timeout (<=5s) and size (<=512KB) caps."""
    if not _is_http_url(url):
        raise ValueError("invalid_caption_url")
    eff_timeout = max(0.5, min(CAPTION_FETCH_TIMEOUT, float(timeout)))
    eff_max = max(1024, min(CAPTION_MAX_BYTES, int(max_bytes)))
    req = urllib.request.Request(
        url.strip(),
        headers={
            "User-Agent": user_agent or "Mozilla/5.0",
            "Referer": "https://www.douyin.com/",
        },
    )
    with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
        cl_hdr = resp.headers.get("Content-Length") if hasattr(resp, "headers") and resp.headers else None
        if cl_hdr is not None:
            try:
                if int(cl_hdr) > eff_max:
                    raise ValueError("caption_too_large")
            except ValueError as e:
                if str(e) == "caption_too_large":
                    raise
        raw = resp.read(eff_max + 1)
    if len(raw) > eff_max:
        raise ValueError("caption_too_large")
    return raw.decode("utf-8", errors="replace")


def fetch_xhr_transcript(
    detail_obj: Optional[Dict[str, Any]],
    user_agent: str = "Mozilla/5.0",
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Attempt to obtain spoken transcript from already-captured aweme/detail soft caption tracks.
    Zero network calls when no soft caption tracks exist (typical on Douyin CN Web).
    Returns {"source": "xhr_caption"|"none", "language": str, "text": str, "segments": [...]}.
    """
    empty: Dict[str, Any] = {
        "source": "none",
        "language": "",
        "text": "",
        "segments": [],
    }
    tracks = extract_caption_tracks(detail_obj)
    if not tracks:
        return empty

    for track in tracks[:2]:
        # Support inline utterances/text if ever embedded directly in detail_obj
        segments: List[Dict[str, Any]] = []
        if track.get("inline_segments"):
            segments = parse_json_captions(track["inline_segments"])
        elif track.get("inline_text"):
            segments = parse_caption_content(track["inline_text"], fmt_hint=track.get("format", ""))

        if not segments:
            for url in (track.get("urls") or [])[:2]:
                if budget is not None and budget.expired():
                    return empty
                req_timeout = (
                    min(CAPTION_FETCH_TIMEOUT, budget.cap_timeout(CAPTION_FETCH_TIMEOUT, floor_s=0.5))
                    if budget is not None
                    else CAPTION_FETCH_TIMEOUT
                )
                if req_timeout <= 0:
                    return empty
                try:
                    raw_text = _fetch_caption_text(
                        url,
                        user_agent=user_agent,
                        timeout=req_timeout,
                        max_bytes=CAPTION_MAX_BYTES,
                    )
                    segments = parse_caption_content(raw_text, fmt_hint=track.get("format", ""))
                    if segments:
                        break
                except Exception:
                    continue

        if segments:
            joined = "\n".join(seg["text"] for seg in segments if seg.get("text")).strip()
            if joined:
                res: Dict[str, Any] = {
                    "source": "xhr_caption",
                    "language": str(track.get("language") or ""),
                    "text": cdpmod.sanitize_surrogates(joined),
                    "segments": segments,
                }
                if track.get("format"):
                    res["format"] = track["format"]
                return res

    return empty


def _extract_interaction_sticker_texts(stickers: Any) -> List[str]:
    """Extract clean readable text strings from aweme_detail.interaction_stickers."""
    if not isinstance(stickers, list):
        return []
    texts: List[str] = []
    seen = set()

    def _add(val: Any) -> None:
        if not isinstance(val, str):
            return
        s = cdpmod.sanitize_surrogates(re.sub(r"\s+", " ", val).strip())
        if s and s not in seen:
            seen.add(s)
            texts.append(s[:300])

    def _scan_obj(obj: Any) -> None:
        if isinstance(obj, str):
            trimmed = obj.strip()
            if trimmed.startswith(("{", "[")):
                try:
                    parsed = json.loads(trimmed)
                    _scan_obj(parsed)
                    return
                except Exception:
                    pass
            _add(trimmed)
        elif isinstance(obj, dict):
            for k in ("text", "title", "content", "label", "question", "option_text", "desc"):
                if isinstance(obj.get(k), str):
                    _add(obj[k])
            for k in ("options", "texts", "items"):
                if isinstance(obj.get(k), list):
                    for sub in obj[k]:
                        _scan_obj(sub)
        elif isinstance(obj, list):
            for sub in obj:
                _scan_obj(sub)

    for st in stickers:
        if not isinstance(st, dict):
            continue
        for key in ("text_info", "vote_info", "poll_struct", "flash_mob_info"):
            if st.get(key) is not None:
                _scan_obj(st[key])
        for key in ("text", "title", "content", "label"):
            if isinstance(st.get(key), str):
                _add(st[key])

    return texts


def extract_chapters_and_metadata(detail_obj: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Pure helper (zero network calls) extracting verified Douyin CN chapter/summary metadata
    from aweme/detail: chapter_abstract, chapter_list[], recommend_chapter_info, caption,
    and interaction_stickers text.
    """
    empty: Dict[str, Any] = {
        "chapter_abstract": "",
        "chapters": [],
        "chapter_source": "",
        "caption": "",
        "sticker_texts": [],
    }
    if not isinstance(detail_obj, dict):
        return empty

    rec_info = detail_obj.get("recommend_chapter_info")
    if isinstance(rec_info, str) and rec_info.strip().startswith("{"):
        try:
            rec_info = json.loads(rec_info)
        except Exception:
            rec_info = {}
    if not isinstance(rec_info, dict):
        rec_info = {}

    chapter_abstract = cdpmod.sanitize_surrogates(
        str(detail_obj.get("chapter_abstract") or rec_info.get("chapter_abstract") or "").strip()
    )

    raw_chapters = detail_obj.get("chapter_list")
    chapter_source = "chapter_list" if isinstance(raw_chapters, list) and raw_chapters else ""
    if not chapter_source:
        rec_list = rec_info.get("recommend_chapter_list") or rec_info.get("chapter_list")
        if isinstance(rec_list, list) and rec_list:
            raw_chapters = rec_list
            chapter_source = "recommend_chapter_info"
        else:
            raw_chapters = []

    duration_ms = _safe_int(detail_obj.get("duration") or (detail_obj.get("video") or {}).get("duration"), 0)
    duration_sec = (duration_ms / 1000.0) if duration_ms > 0 else 0.0

    # Determine whether chapter timestamps are in milliseconds or seconds uniformly across the list
    numeric_ts: List[float] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        raw_t = ch.get("timestamp")
        if raw_t is None or isinstance(raw_t, bool):
            continue
        try:
            numeric_ts.append(float(raw_t))
        except (TypeError, ValueError):
            pass
    max_ts = max(numeric_ts) if numeric_ts else 0.0
    ts_in_ms = (duration_sec > 0 and max_ts > duration_sec * 1.1) or (duration_sec == 0 and max_ts > 86400.0)

    chapters: List[Dict[str, Any]] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        desc_s = cdpmod.sanitize_surrogates(str(ch.get("desc") or "").strip())
        detail_s = cdpmod.sanitize_surrogates(str(ch.get("detail") or "").strip())
        if not desc_s and not detail_s:
            continue
        raw_t = ch.get("timestamp")
        ts_sec: Optional[float] = None
        if raw_t is not None and not isinstance(raw_t, bool):
            try:
                tv = float(raw_t)
                ts_sec = round((tv / 1000.0) if ts_in_ms else tv, 2)
            except (TypeError, ValueError):
                ts_sec = None
        chapters.append({
            "index": len(chapters) + 1,
            "timestamp_sec": ts_sec,
            "desc": desc_s,
            "detail": detail_s,
        })

    caption_text = cdpmod.sanitize_surrogates(str(detail_obj.get("caption") or "").strip())
    sticker_texts = _extract_interaction_sticker_texts(detail_obj.get("interaction_stickers"))

    return {
        "chapter_abstract": chapter_abstract,
        "chapters": chapters,
        "chapter_source": chapter_source if chapters else "",
        "caption": caption_text,
        "sticker_texts": sticker_texts,
    }


def compute_storyboard_grid(frame_count: int, mode: str = "auto") -> Optional[Tuple[int, int]]:
    """
    Pure helper mapping (frame_count, mode) to (cols, rows) for ffmpeg tile filter.
    Returns None when mode=='off' or frame_count<=1.
    """
    m = str(mode or "off").strip().lower()
    if m == "off":
        return None
    n = int(frame_count or 0)
    if n <= 1:
        return None
    if m == "auto":
        if n <= 4:
            return (2, 2)
        if n <= 6:
            return (3, 2)
        if n <= 9:
            return (3, 3)
        if n <= 12:
            return (4, 3)
        if n <= 16:
            return (4, 4)
        if n <= 20:
            return (5, 4)
        return (5, math.ceil(n / 5))
    match = re.fullmatch(r"(\d+)x(\d+)", m)
    if match:
        cols, rows = int(match.group(1)), int(match.group(2))
        if cols >= 1 and rows >= 1 and cols * rows >= 2:
            return (cols, rows)
    raise ValueError(f"invalid_storyboard_mode:{mode}")


def _select_storyboard_frames(frame_paths: List[Path], capacity: int) -> List[Path]:
    """Select up to `capacity` frames evenly across start..end when explicit grid is smaller than frame count."""
    n = len(frame_paths)
    if n <= capacity or capacity <= 0:
        return list(frame_paths)
    if capacity == 1:
        return [frame_paths[0]]
    chosen_idxs: List[int] = []
    used = set()
    for i in range(capacity):
        idx = int(round(i * (n - 1) / (capacity - 1)))
        while idx in used and idx + 1 < n:
            idx += 1
        used.add(idx)
        chosen_idxs.append(idx)
    return [frame_paths[i] for i in chosen_idxs]


def _read_jpeg_size(path: Path) -> Optional[Tuple[int, int]]:
    """Read (width, height) from a JPEG SOF marker in pure Python (zero Pillow dependency)."""
    try:
        with path.open("rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                b = f.read(1)
                if not b:
                    return None
                if b != b"\xff":
                    continue
                while True:
                    marker = f.read(1)
                    if not marker:
                        return None
                    if marker != b"\xff":
                        break
                code = marker[0]
                if code in (0xD8, 0xD9, 0x01) or (0xD0 <= code <= 0xD7):
                    continue
                seg_len_b = f.read(2)
                if len(seg_len_b) < 2:
                    return None
                seg_len = int.from_bytes(seg_len_b, "big")
                if seg_len < 2:
                    return None
                if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    sof = f.read(5)
                    if len(sof) < 5:
                        return None
                    h = int.from_bytes(sof[1:3], "big")
                    w = int.from_bytes(sof[3:5], "big")
                    return (w, h) if w > 0 and h > 0 else None
                f.seek(seg_len - 2, os.SEEK_CUR)
    except Exception:
        return None


def build_storyboard_ffmpeg_cmd(
    concat_list_path: Path,
    out_path: Path,
    cols: int,
    rows: int,
    qscale: int = 5,
    frame_paths: Optional[List[Path]] = None,
    mixed_target_h: int = 0,
) -> List[str]:
    """Build lightweight ffmpeg tile command (-threads 2, scale=320:-2 + pad + tile=CxR, -q:v 5)."""
    if mixed_target_h > 0 and frame_paths:
        target_h = int(mixed_target_h)
        if target_h % 2 != 0:
            target_h += 1
        cmd: List[str] = ["ffmpeg", "-loglevel", "error", "-y", "-threads", "2"]
        for fp in frame_paths:
            cmd.extend(["-i", str(fp)])
        fc_parts: List[str] = []
        labels: List[str] = []
        for idx in range(len(frame_paths)):
            fc_parts.append(
                f"[{idx}:v]scale=320:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad=320:{target_h}:(ow-iw)/2:(oh-ih)/2[v{idx}]"
            )
            labels.append(f"[v{idx}]")
        fc_parts.append(f"{''.join(labels)}concat=n={len(frame_paths)}:v=1:a=0,tile={cols}x{rows}[out]")
        cmd.extend([
            "-filter_complex", ";".join(fc_parts),
            "-map", "[out]",
            "-frames:v", "1",
            "-q:v", str(int(qscale)),
            str(out_path),
        ])
        return cmd

    vf = (
        "scale=320:-2:force_original_aspect_ratio=decrease,"
        "pad=320:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2,"
        f"tile={cols}x{rows}"
    )
    return [
        "ffmpeg", "-loglevel", "error", "-y",
        "-threads", "2",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_list_path),
        "-vf", vf,
        "-frames:v", "1",
        "-q:v", str(int(qscale)),
        str(out_path),
    ]


def _build_video_storyboard(
    frames: List[Dict[str, Any]],
    out_dir: Path,
    aweme_id: str,
    mode: str = "auto",
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """Stitch extracted frame JPEGs into a single compact storyboard_<aweme_id>.jpg using ffmpeg tile."""
    empty: Dict[str, Any] = {"path": None, "grid": None, "bytes": 0}
    try:
        grid = compute_storyboard_grid(len(frames), mode=mode)
    except ValueError as e:
        return {**empty, "error": str(e)}
    if grid is None:
        return empty

    valid_paths = [
        Path(f["screenshot_path"])
        for f in frames
        if isinstance(f, dict) and f.get("screenshot_path") and Path(f["screenshot_path"]).exists()
    ]
    grid = compute_storyboard_grid(len(valid_paths), mode=mode)
    if grid is None:
        return empty

    cols, rows = grid
    selected = _select_storyboard_frames(valid_paths, cols * rows)
    if len(selected) < 2:
        return empty
    if budget is not None and budget.expired():
        return {**empty, "error": "timeout_exceeded"}

    # Detect mixed JPEG dimensions (e.g. mixed browser_seek + ffmpeg fallback frames)
    dims = [d for d in (_read_jpeg_size(p) for p in selected) if d is not None]
    mixed_target_h = 0
    if len(dims) >= 2 and len(set(dims)) > 1:
        scaled_hs = [max(2, int(round(h * (320.0 / w)))) for w, h in dims if w > 0]
        if scaled_hs:
            max_h = max(scaled_hs)
            mixed_target_h = max_h + (max_h % 2)

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(aweme_id or "unknown")) or "unknown"
    out_path = out_dir / f"storyboard_{safe_id}.jpg"
    tmp_path = out_dir / f"storyboard_{safe_id}.tmp.jpg"
    list_path = out_dir / f".storyboard_{safe_id}.ffconcat.txt"

    try:
        if mixed_target_h == 0:
            lines = []
            for p in selected:
                escaped = str(p.resolve()).replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = build_storyboard_ffmpeg_cmd(
            list_path,
            tmp_path,
            cols=cols,
            rows=rows,
            qscale=5,
            frame_paths=selected if mixed_target_h > 0 else None,
            mixed_target_h=mixed_target_h,
        )
        run_timeout = budget.cap_timeout(15.0, floor_s=2.0) if budget is not None else 15.0
        if run_timeout <= 0:
            return {**empty, "error": "timeout_exceeded"}
        proc = subprocess.run(cmd, timeout=max(2.0, run_timeout), capture_output=True)
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size <= 512:
            err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:160]
            return {**empty, "error": err_msg or f"ffmpeg_rc_{proc.returncode}"}

        tmp_path.replace(out_path)
        out_bytes = out_path.stat().st_size

        # If stitched JPEG exceeds 120KB target, run one fast re-encode pass at -q:v 8
        if out_bytes > STORYBOARD_TARGET_MAX_BYTES and not (budget is not None and budget.expired()):
            reenc_tmp = out_dir / f"storyboard_{safe_id}.q8.tmp.jpg"
            try:
                reenc_timeout = budget.cap_timeout(8.0, floor_s=2.0) if budget is not None else 8.0
                if reenc_timeout > 0:
                    reenc_cmd = [
                        "ffmpeg", "-loglevel", "error", "-y",
                        "-threads", "2",
                        "-i", str(out_path),
                        "-frames:v", "1",
                        "-q:v", "8",
                        str(reenc_tmp),
                    ]
                    rproc = subprocess.run(reenc_cmd, timeout=max(2.0, reenc_timeout), capture_output=True)
                    if rproc.returncode == 0 and reenc_tmp.exists():
                        nsz = reenc_tmp.stat().st_size
                        if 512 < nsz < out_bytes:
                            reenc_tmp.replace(out_path)
                            out_bytes = nsz
            except Exception:
                pass
            finally:
                if reenc_tmp.exists():
                    try:
                        reenc_tmp.unlink()
                    except Exception:
                        pass

        return {
            "path": str(out_path),
            "grid": f"{cols}x{rows}",
            "bytes": out_bytes,
            "frames_used": len(selected),
        }
    except Exception as e:
        return {**empty, "error": str(e)[:160]}
    finally:
        for cleanup_p in (tmp_path, list_path):
            if cleanup_p.exists():
                try:
                    cleanup_p.unlink()
                except Exception:
                    pass


def _empty_audio_info(skipped_reason: str = "off") -> Dict[str, Any]:
    return {
        "path": None,
        "bytes": 0,
        "duration_sec": 0.0,
        "codec": "",
        "source_kind": "",
        "skipped_reason": str(skipped_reason or ""),
    }


def _collect_audio_urls(
    detail_obj: Optional[Dict[str, Any]],
    dom_video: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """
    Pure URL prioritization helper for on-demand mono audio extraction:
      1) video.bit_rate_audio[*].audio_meta.url_list.{main_url, backup_url, fallback_url} ('dash_audio')
      2) music.play_url.url_list[] ONLY when music.is_original_sound is True ('original_music')
      3) Muxed video play_urls fallback via _collect_play_urls ('muxed_video')
    """
    candidates: List[Tuple[str, str]] = []
    seen = set()

    def _add(url: Any, kind: str) -> None:
        if not _is_http_url(url):
            return
        cu = url.strip()
        if cu not in seen:
            seen.add(cu)
            candidates.append((cu, kind))

    if isinstance(detail_obj, dict):
        # Tier 1: DASH audio-only stream (lowest bandwidth on Pi)
        vobj = detail_obj.get("video") if isinstance(detail_obj.get("video"), dict) else {}
        for bra in (vobj.get("bit_rate_audio") or []):
            if not isinstance(bra, dict):
                continue
            ameta = bra.get("audio_meta") if isinstance(bra.get("audio_meta"), dict) else {}
            ul = ameta.get("url_list")
            if isinstance(ul, dict):
                for key in ("main_url", "backup_url", "fallback_url"):
                    _add(ul.get(key), "dash_audio")
                if isinstance(ul.get("url_list"), list):
                    for u in ul["url_list"]:
                        _add(u, "dash_audio")
            elif isinstance(ul, list):
                for u in ul:
                    _add(u, "dash_audio")
            # Defensive fallback if url_list sits directly under bit_rate_audio entry
            direct_ul = bra.get("url_list") or (bra.get("play_addr") or {}).get("url_list")
            if isinstance(direct_ul, dict):
                for key in ("main_url", "backup_url", "fallback_url"):
                    _add(direct_ul.get(key), "dash_audio")
            elif isinstance(direct_ul, list):
                for u in direct_ul:
                    _add(u, "dash_audio")

        # Tier 2: Original sound MP3 ONLY when is_original_sound is strictly True
        music = detail_obj.get("music") if isinstance(detail_obj.get("music"), dict) else {}
        if music.get("is_original_sound") is True:
            play_url = music.get("play_url") if isinstance(music.get("play_url"), dict) else {}
            for u in (play_url.get("url_list") or []):
                _add(u, "original_music")
            _add(play_url.get("uri"), "original_music")

    # Tier 3: Muxed video streams fallback
    for u in _collect_play_urls(detail_obj, dom_video or {}):
        _add(u, "muxed_video")

    return candidates


def build_audio_ffmpeg_cmd(
    url: str,
    out_path: Path,
    user_agent: str,
    max_sec: int = DEFAULT_AUDIO_MAX_SEC,
    codec: str = "libopus",
) -> List[str]:
    """Build lightweight mono 16kHz 24kbps ffmpeg audio extraction command (-threads 2)."""
    headers = f"Referer: https://www.douyin.com/\r\nUser-Agent: {user_agent or 'Mozilla/5.0'}\r\n"
    clamped_sec = max(1, min(HARD_MAX_AUDIO_SEC, int(max_sec or DEFAULT_AUDIO_MAX_SEC)))
    if codec == "libopus":
        codec_args = ["-c:a", "libopus", "-b:a", "24k"]
    else:
        codec_args = ["-c:a", "libmp3lame", "-b:a", "24k"]
    return [
        "ffmpeg", "-loglevel", "error", "-y",
        "-threads", "2",
        "-headers", headers,
        "-i", url,
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-t", str(clamped_sec),
        *codec_args,
        str(out_path),
    ]


def _ffmpeg_extract_audio(
    audio_candidates: List[Tuple[str, str]],
    out_dir: Path,
    aweme_id: str,
    user_agent: str,
    max_sec: int = DEFAULT_AUDIO_MAX_SEC,
    duration_hint: float = 0.0,
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Extract tiny mono 16kHz 24kbps audio track trying libopus (.ogg) with automatic fallback
    to libmp3lame (.mp3). Bounded by budget and tries up to 2 URLs per source tier (max 6).
    """
    if not audio_candidates:
        return _empty_audio_info("no_audio_urls")
    if budget is not None and budget.expired():
        return _empty_audio_info("timeout_exceeded")

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(aweme_id or "unknown")) or "unknown"
    clamped_sec = max(1, min(HARD_MAX_AUDIO_SEC, int(max_sec or DEFAULT_AUDIO_MAX_SEC)))
    if duration_hint and duration_hint > 0:
        # Cap ffmpeg -t to the video's actual duration (+1s pad) so full-length background/original
        # music tracks don't inflate a 10s video's audio into a 300s (~940KB) download.
        clamped_sec = min(clamped_sec, max(1, math.ceil(float(duration_hint)) + 1))
    eff_dur = round(min(float(duration_hint), float(clamped_sec)), 2) if duration_hint and duration_hint > 0 else 0.0

    # Cap to at most 2 URLs per tier (max 6 total) so dead hosts in tier 1 don't starve tier 2/3
    tier_counts: Dict[str, int] = {}
    selected_cands: List[Tuple[str, str]] = []
    for url, kind in audio_candidates:
        if not _is_http_url(url):
            continue
        if tier_counts.get(kind, 0) >= 2:
            continue
        tier_counts[kind] = tier_counts.get(kind, 0) + 1
        selected_cands.append((url, kind))
        if len(selected_cands) >= 6:
            break

    if not selected_cands:
        return _empty_audio_info("no_audio_urls")

    libopus_unavailable = False
    for url, source_kind in selected_cands:
        if budget is not None and budget.expired():
            return _empty_audio_info("timeout_exceeded")

        codec_order = [("libmp3lame", ".mp3")] if libopus_unavailable else [("libopus", ".ogg"), ("libmp3lame", ".mp3")]
        for codec, ext in codec_order:
            if budget is not None and budget.expired():
                return _empty_audio_info("timeout_exceeded")
            out_path = out_dir / f"audio_{safe_id}{ext}"
            tmp_path = out_dir / f"audio_{safe_id}.tmp{ext}"
            run_timeout = budget.cap_timeout(20.0, floor_s=2.0) if budget is not None else 20.0
            if run_timeout <= 0:
                return _empty_audio_info("timeout_exceeded")
            cmd = build_audio_ffmpeg_cmd(
                url,
                tmp_path,
                user_agent=user_agent,
                max_sec=clamped_sec,
                codec=codec,
            )
            try:
                proc = subprocess.run(cmd, timeout=max(2.0, run_timeout), capture_output=True)
                if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 256:
                    sz = tmp_path.stat().st_size
                    tmp_path.replace(out_path)
                    # Clean alternate extension if stale
                    alt_ext = ".mp3" if ext == ".ogg" else ".ogg"
                    alt_path = out_dir / f"audio_{safe_id}{alt_ext}"
                    if alt_path.exists():
                        try:
                            alt_path.unlink()
                        except Exception:
                            pass
                    return {
                        "path": str(out_path),
                        "bytes": sz,
                        "duration_sec": eff_dur,
                        "codec": codec,
                        "source_kind": source_kind,
                        "skipped_reason": "",
                    }
                stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
                if codec == "libopus":
                    if _AUDIO_CODEC_ERR_RE.search(stderr_txt):
                        libopus_unavailable = True
                        continue  # Immediately fall back to libmp3lame on same URL
                    if _AUDIO_NETWORK_ERR_RE.search(stderr_txt):
                        break  # Dead URL -> move to next candidate URL instead of retrying mp3
                    # Non-network failure -> allow fallback to libmp3lame on this URL
                    continue
            except subprocess.TimeoutExpired:
                break
            except Exception:
                break
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass

    return _empty_audio_info("ffmpeg_failed")


def _read_video_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    args: argparse.Namespace,
    target_url: str,
    expected_id: Optional[str],
    budget: ReadBudget,
    t0: float,
    detail_obj: Optional[Dict[str, Any]] = None,
    detect_info: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], int]:
    out_dir = Path(getattr(args, "out_dir", DEFAULT_OUT_DIR))
    keep_page = bool(getattr(args, "keep_page", False))
    comments_limit = int(getattr(args, "comments_limit", 10))
    quality = int(getattr(args, "quality", 82))
    clip_mode = getattr(args, "clip", "player")
    fixed_names = bool(getattr(args, "fixed_names", False))
    clean_before = bool(getattr(args, "clean_before", False))
    no_cleanup = bool(getattr(args, "no_cleanup", False))
    explicit_frames = int(getattr(args, "frames", 0))
    max_frames = int(getattr(args, "max_frames", DEFAULT_MAX_FRAMES))
    storyboard_mode = str(getattr(args, "storyboard", "off") or "off")
    audio_mode = str(getattr(args, "audio", "off") or "off")
    audio_max_sec = int(getattr(args, "audio_max_sec", DEFAULT_AUDIO_MAX_SEC) or DEFAULT_AUDIO_MAX_SEC)

    # Wait for video metadata / readyState >= 2, early-exiting immediately on /note/ or /article/ redirect!
    ready = False
    redirect_kind: Optional[str] = None
    hydrate_wait = budget.cap_timeout(12.0)
    deadline = time.time() + hydrate_wait
    while time.time() < deadline and not budget.expired():
        cdp.pump_events(0.25)
        net.collect(cdp)
        v_probe = cdp.eval_js("""(() => {
            const url = location.href || '';
            const v = [...document.querySelectorAll('video')].find(x => x.getBoundingClientRect().width > 100);
            const vOk = Boolean(v && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 2);
            return {url, vOk};
        })()""") or {}
        cur_u = v_probe.get("url") or ""
        uk = infer_url_kind(cur_u)
        if uk in ("note", "article"):
            redirect_kind = uk
            break
        if v_probe.get("vOk"):
            ready = True
            break
        budget.maybe_heartbeat("hydrate_video", f"ready={v_probe.get('vOk')}")
        if time.time() - t0 > 2.5:
            early = check_safety(cdp)
            if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                break

    if not budget.expired():
        time.sleep(0.35)
    net.collect(cdp)

    safety = check_safety(cdp)
    actual_url = safety["url"] or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-video url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": [err],
            "captcha_detected": safety["captcha_detected"],
            "login_expired": safety["login_expired"],
            "error": err,
            "parked": not keep_page,
        }, 3

    if safety["unavailable"]:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["work_unavailable"],
            "captcha_detected": False,
            "error": "work_unavailable",
            "parked": not keep_page,
        }, 4

    drifted = bool(expected_id and actual_id and actual_id != expected_id)
    if drifted:
        return {
            "ok": False,
            "aweme_id": expected_id,
            "actual_aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    if redirect_kind == "article" or "/article/" in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_article"],
            "captcha_detected": False,
            "error": "redirected_to_article_use_read_article",
            "parked": not keep_page,
        }, 4

    if redirect_kind == "note" or "/note/" in actual_url or "/slides/" in actual_url:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": "",
            "author": "",
            "duration": 0.0,
            "frames": [],
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["redirected_to_note"],
            "captcha_detected": False,
            "error": "redirected_to_note_use_read_note",
            "parked": not keep_page,
        }, 4

    playback_info = read_and_stop_playback(cdp)

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    dom_video = cdp.eval_js("""(() => {
        const v = [...document.querySelectorAll('video')].find(x => x.getBoundingClientRect().width > 100)
            || document.querySelector('video');
        const descEl = document.querySelector('[data-e2e="detail-video-info"] h1, h1, [data-e2e="detail-video-info"]');
        let author = '';
        const authorEl = document.querySelector('[data-e2e="video-author-uniqueid"], [data-e2e="user-info-nickname"]');
        if (authorEl && (authorEl.innerText || '').trim()) {
            author = authorEl.innerText.trim();
        } else {
            const links = [...document.querySelectorAll('a[href*="/user/"]')].filter(a => {
                const href = a.getAttribute('href') || '';
                if (href.includes('/user/self')) return false;
                const r = a.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && r.x > 800 && r.y < 300 && (a.innerText || '').trim();
            });
            if (links.length) author = links[0].innerText.trim();
        }
        return {
            ua: navigator.userAgent,
            page_title: document.title,
            desc: descEl ? (descEl.innerText || '').trim().slice(0, 600) : '',
            author,
            duration: v && Number.isFinite(v.duration) ? +v.duration.toFixed(3) : 0,
            vw: v ? v.videoWidth : 0,
            vh: v ? v.videoHeight : 0,
            current_src: v ? (v.currentSrc || v.src || '') : '',
            sources: v ? [...v.querySelectorAll('source')].map(s => s.src || '').filter(Boolean) : [],
        };
    })()""") or {}

    duration_dom = float(dom_video.get("duration") or 0.0)
    duration_xhr = 0.0
    if detail_obj:
        dms = detail_obj.get("duration") or (detail_obj.get("video") or {}).get("duration") or 0
        if dms > 0:
            duration_xhr = round(float(dms) / 1000.0, 2)
    duration = round(duration_dom if duration_dom > 0 else duration_xhr, 2)

    if detail_obj and (detail_obj.get("desc") or "").strip():
        title = detail_obj["desc"].strip()
    elif (dom_video.get("desc") or "").strip():
        title = dom_video["desc"].strip()
    else:
        title = re.sub(r"\s*-\s*抖音\s*$", "", dom_video.get("page_title") or "").strip()
    title = cdpmod.sanitize_surrogates(title)

    if detail_obj and ((detail_obj.get("author") or {}).get("nickname") or "").strip():
        author = detail_obj["author"]["nickname"].strip()
    else:
        author = (dom_video.get("author") or "").strip()
    author = cdpmod.sanitize_surrogates(author)

    play_urls = _collect_play_urls(detail_obj, dom_video)
    user_agent = dom_video.get("ua") or "Mozilla/5.0"

    cleanup_info = prepare_out_dir(
        out_dir,
        work_prefix=f"video_{actual_id or 'unknown'}",
        fixed_names=fixed_names,
        clean_before=clean_before,
        no_cleanup=no_cleanup,
    )

    frames: List[Dict[str, Any]] = []
    missing: List[Any] = []
    frame_policy: Dict[str, Any] = {}
    ffmpeg_fallback_used = 0

    if duration <= 0:
        missing.append("duration_unknown")
    else:
        plan, frame_policy = plan_video_timestamps(
            duration,
            explicit_frames=explicit_frames,
            max_frames=max_frames,
        )
        if not budget.expired():
            cdpmod.reset_page_scroll_top(cdp)
            time.sleep(0.15)
            cdp.bring_to_front()

        prev_grid: Optional[List[int]] = None
        for item in plan:
            if budget.expired():
                break
            cur_url = cdp.eval_js("location.href") or ""
            if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
                drifted = True
                missing.append(f"frame_{item['index']}@{item['timestamp_sec']}s_drifted")
                break

            fname = (
                f"frame_{item['index']:02d}.jpg"
                if fixed_names
                else f"video_{actual_id}_{item['index']:02d}.jpg"
            )
            out_path = out_dir / fname

            seek_res = _browser_seek_and_check(
                cdp,
                item["timestamp_sec"],
                prev_grid=prev_grid,
                timeout=budget.cap_timeout(14.0, floor_s=2.0),
            )
            luma = seek_res.get("luma_mean")
            nz = seek_res.get("non_zero_pct")
            looks_black = (luma is not None and nz is not None and luma < 3.0 and nz < 2.0)
            stale_frame = bool(seek_res.get("stale_frame"))

            frame_entry: Optional[Dict[str, Any]] = None
            if seek_res.get("ok") and not looks_black and not stale_frame:
                shot_clip = seek_res.get("rect") if clip_mode == "player" else None
                shot = cdp.capture_jpeg(out_path, quality=quality, clip=shot_clip)
                if shot["bytes"] >= 2048:
                    if seek_res.get("grid"):
                        prev_grid = seek_res["grid"]
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": seek_res.get("actual_t", item["timestamp_sec"]),
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": shot["screenshot_path"],
                        "bytes": shot["bytes"],
                        "sha256": shot["sha256"],
                        "method": "browser_seek",
                        "luma_mean": luma,
                        "non_zero_pct": nz,
                    }

            if frame_entry is None and play_urls and not budget.expired():
                ff = _ffmpeg_extract_frame(
                    play_urls,
                    item["timestamp_sec"],
                    out_path,
                    user_agent,
                    timeout=budget.cap_timeout(16.0, floor_s=2.0),
                )
                if ff:
                    ffmpeg_fallback_used += 1
                    fb_reason = "black_frame" if looks_black else ("stale_browser_frame" if stale_frame else "seek_failed")
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": item["timestamp_sec"],
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": ff["screenshot_path"],
                        "bytes": ff["bytes"],
                        "sha256": ff["sha256"],
                        "method": "ffmpeg",
                        "fallback_reason": fb_reason,
                    }

            if frame_entry is None and seek_res.get("ok") and not looks_black and stale_frame:
                shot_clip = seek_res.get("rect") if clip_mode == "player" else None
                shot = cdp.capture_jpeg(out_path, quality=quality, clip=shot_clip)
                if shot["bytes"] >= 2048:
                    frame_entry = {
                        "index": item["index"],
                        "segment": item["segment"],
                        "timestamp_sec": seek_res.get("actual_t", item["timestamp_sec"]),
                        "target_timestamp_sec": item["timestamp_sec"],
                        "ratio": item["ratio"],
                        "screenshot_path": shot["screenshot_path"],
                        "bytes": shot["bytes"],
                        "sha256": shot["sha256"],
                        "method": "browser_seek",
                        "luma_mean": luma,
                        "non_zero_pct": nz,
                        "visually_unchanged": True,
                    }

            if frame_entry is not None:
                frames.append(frame_entry)
            else:
                reason = "black_frame" if looks_black else (seek_res.get("reason") or "seek_failed")
                missing.append(f"frame_{item['index']}@{item['timestamp_sec']}s({reason})")
            budget.maybe_heartbeat("read_video", f"frames={len(frames)}/{len(plan)}")

    # Step 3: Scroll to hydrate comments if time remains
    if not budget.expired():
        cdpmod.scroll_to_comment_section(cdp)
        deadline_c = time.time() + budget.cap_timeout(3.5)
        while time.time() < deadline_c and not budget.expired():
            cdp.pump_events(0.25)
            net.collect(cdp)
            c_ready = cdp.eval_js("""(() => {
                const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => el.getBoundingClientRect().height > 0);
                if (!list) return false;
                if (list.querySelectorAll('[data-e2e="comment-item"]').length > 0) return true;
                return /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
            })()""")
            if c_ready:
                break

    hot_comments, comments_meta = extract_hot_comments(
        cdp, net, actual_id, limit=comments_limit, detail_obj=detail_obj
    )

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"read-video-post url={actual_url}")
        missing.append("captcha_detected")
    if drifted:
        missing.append("url_drifted_mid_read")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    planned_n = int(frame_policy.get("planned") or 0)
    covered_segments = {f["segment"] for f in frames}
    required_segments = {"start", "middle", "end"} if planned_n >= 3 else set()
    if required_segments and not required_segments.issubset(covered_segments):
        for seg in sorted(required_segments - covered_segments):
            missing.append(f"missing_segment_{seg}")

    read_complete = (
        duration > 0
        and planned_n > 0
        and len(frames) == planned_n
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(detail_obj, comments_meta=comments_meta)

    # Phase 3.1: XHR native captions & Douyin CN chapter/summary metadata (zero-audio-transfer first)
    chapter_meta = extract_chapters_and_metadata(detail_obj)
    transcript = fetch_xhr_transcript(detail_obj, user_agent=user_agent, budget=budget)

    # Phase 3.2: Optional compact storyboard grid stitching via ffmpeg tile
    storyboard_info: Dict[str, Any] = {"path": None, "grid": None, "bytes": 0}
    if storyboard_mode != "off" and len(frames) >= 2 and not budget.expired():
        storyboard_info = _build_video_storyboard(
            frames,
            out_dir=out_dir,
            aweme_id=actual_id or "unknown",
            mode=storyboard_mode,
            budget=budget,
        )
        budget.maybe_heartbeat("read_video_storyboard", f"grid={storyboard_info.get('grid')}")

    # Phase 3.3: On-demand tiny mono 16kHz 24kbps audio track extraction
    if audio_mode == "off":
        audio_info = _empty_audio_info("off")
    elif (
        audio_mode == "auto"
        and transcript.get("source") == "xhr_caption"
        and bool((transcript.get("text") or "").strip())
    ):
        audio_info = _empty_audio_info("xhr_caption_present")
    elif budget.expired():
        audio_info = _empty_audio_info("timeout_exceeded")
    else:
        audio_candidates = _collect_audio_urls(detail_obj, dom_video)
        if not audio_candidates:
            audio_info = _empty_audio_info("no_audio_urls")
        else:
            budget.maybe_heartbeat("read_video_audio", f"candidates={len(audio_candidates)}")
            audio_info = _ffmpeg_extract_audio(
                audio_candidates,
                out_dir=out_dir,
                aweme_id=actual_id or "unknown",
                user_agent=user_agent,
                max_sec=audio_max_sec,
                duration_hint=duration,
                budget=budget,
            )

    video_meta: Dict[str, Any] = {
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
        "video_ready": ready,
        "resolution": [dom_video.get("vw", 0), dom_video.get("vh", 0)],
        "clip_mode": clip_mode,
        "play_urls_found": len(play_urls),
        "ffmpeg_fallback_used": ffmpeg_fallback_used,
        "playback": playback_info,
        "comments_meta": comments_meta,
        "cleanup": cleanup_info,
        "detect": _summarize_detect_info(detect_info),
        "heartbeats_emitted": budget.heartbeat_count,
        "chapter_source": chapter_meta["chapter_source"],
        "storyboard_mode": storyboard_mode,
        "audio_mode": audio_mode,
    }
    if storyboard_info.get("error"):
        video_meta["storyboard_error"] = storyboard_info["error"]

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "video",
        "url": actual_url,
        "title": title,
        "author": author,
        "author_sec_uid": work_stats["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "duration": duration,
        "frame_count": len(frames),
        "frame_policy": frame_policy,
        "frames": frames,
        "storyboard_path": storyboard_info["path"],
        "storyboard_grid": storyboard_info["grid"],
        "storyboard_bytes": storyboard_info["bytes"],
        "transcript": transcript,
        "chapter_abstract": chapter_meta["chapter_abstract"],
        "chapters": chapter_meta["chapters"],
        "caption": chapter_meta["caption"],
        "sticker_texts": chapter_meta["sticker_texts"],
        "audio": audio_info,
        "hot_comments": hot_comments,
        "read_complete": read_complete,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "out_dir": str(out_dir),
        "parked": not keep_page,
        "meta": video_meta,
    }
    exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
    if not read_complete and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_video_incomplete",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_video(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "video")
    except ValueError as e:
        return {"ok": False, "type": "video", "error": str(e), "read_complete": False, "timed_out": False, "missing": ["invalid_target"]}, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_video_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# Native /article/ (长文) Reader (_read_article_on_page / run_read_article)
# ---------------------------------------------------------------------------

def _extract_article_dom(cdp: CDPClient) -> Dict[str, Any]:
    """Extract structured title, author, publish_time, paragraphs, and inline images from /article/ DOM."""
    return cdp.eval_js("""(() => {
        const pickText = (sels, root = document) => {
            for (const s of sels) {
                const el = root.querySelector(s);
                if (el && (el.innerText || '').trim()) return (el.innerText || '').trim();
            }
            return '';
        };

        // Locate main article container (explicit semantic selectors first, then largest text block excluding comments/header/sidebar)
        let container = document.querySelector(
            'article, [data-e2e="article-detail"], [data-e2e="article-content"], '
            + '[class*="article-detail"], [class*="articleDetail"], [class*="article-content"], [class*="articleContent"]'
        );
        if (!container) {
            const cands = [...document.querySelectorAll('main, section, div')].filter(el => {
                if (el.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container')) return false;
                const r = el.getBoundingClientRect();
                if (r.width < 320 || r.height < 120) return false;
                const ps = el.querySelectorAll('p, h1, h2, h3');
                const txt = (el.innerText || '').trim();
                return (ps.length >= 2 || txt.length >= 180) && txt.length < 100000;
            }).sort((a, b) => {
                const pa = a.querySelectorAll('p').length, pb = b.querySelectorAll('p').length;
                if (pb !== pa) return pb - pa;
                return (a.innerText || '').length - (b.innerText || '').length;
            });
            container = cands[0] || document.body;
        }

        const title = pickText([
            '[data-e2e="article-title"]',
            '[class*="article-title"]',
            '[class*="articleTitle"]',
            'article h1',
            'h1',
        ]);

        let author = '';
        const userInfo = document.querySelector('[data-e2e="user-info"], [data-e2e="article-author"]');
        if (userInfo) {
            const a = userInfo.querySelector('a[href*="/user/"]');
            author = (a && (a.innerText || '').trim()) || ((userInfo.innerText || '').split(/\\n+/)[0] || '').trim();
        }
        if (!author) {
            const authorLink = [...document.querySelectorAll('a[href*="/user/"]')].find(a => {
                const href = a.getAttribute('href') || '';
                if (href.includes('/user/self')) return false;
                if (a.closest('[data-e2e="comment-list"], #merge-all-comment-container')) return false;
                const r = a.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && (a.innerText || '').trim().length > 0;
            });
            if (authorLink) author = (authorLink.innerText || '').trim();
        }

        // Publish time
        let publishTime = '';
        const timeEl = [...document.querySelectorAll('span, div, time')].find(el => {
            if (el.children.length > 0) return false;
            if (el.closest('[data-e2e="comment-list"], #merge-all-comment-container')) return false;
            const t = (el.textContent || '').trim();
            return /^发布时间[:：]?/.test(t) || /^\\d{4}[-/.年]\\d{1,2}[-/.月]\\d{1,2}/.test(t);
        });
        if (timeEl) publishTime = (timeEl.textContent || '').trim();

        // Extract clean body paragraphs from container while strictly excluding comment section & headers.
        // Live /article/ pages render wide body <p> elements (~802px) directly above [data-e2e="comment-list"].
        const paragraphs = [];
        let rawText = '';
        if (container) {
            const clone = container.cloneNode(true);
            clone.querySelectorAll(
                '[data-e2e="comment-list"], #merge-all-comment-container, #comment-input-container, '
                + '.comment-input-container, [data-e2e="user-info"], nav, header, footer, script, style'
            ).forEach(n => n.remove());

            const blockEls = [...clone.querySelectorAll('p, h1, h2, h3, h4, li, blockquote')].filter(el => {
                return !el.querySelector('p, h1, h2, h3, h4, blockquote');
            });
            for (const b of blockEls) {
                const t = (b.innerText || b.textContent || '').trim();
                if (t) paragraphs.push(t);
            }
            rawText = (clone.innerText || '').trim();
        }
        if (!paragraphs.length) {
            const liveParas = [...document.querySelectorAll('p')].filter(p => {
                if (p.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container, [data-e2e="user-info"]')) return false;
                const r = p.getBoundingClientRect();
                return r.width >= 260 && r.height > 0 && (p.innerText || '').trim().length > 0;
            });
            for (const p of liveParas) {
                paragraphs.push((p.innerText || '').trim());
            }
        }

        // Extract meaningful inline images (exclude avatars / icons / comment images)
        const inlineImages = [];
        const seenSrc = new Set();
        const imgRoot = container || document;
        for (const img of imgRoot.querySelectorAll('img')) {
            if (img.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container, [data-e2e="user-info"]')) {
                continue;
            }
            const src = img.currentSrc || img.src || '';
            if (!src || src.startsWith('data:') || seenSrc.has(src)) continue;
            const r = img.getBoundingClientRect();
            const nw = img.naturalWidth || 0;
            const nh = img.naturalHeight || 0;
            if (nw < 120 && r.width < 120) continue;
            if (nh > 0 && nh < 60 && r.height < 60) continue;
            seenSrc.add(src);
            inlineImages.push({
                index: inlineImages.length + 1,
                url: src,
                alt: (img.alt || '').trim(),
                natural_size: [nw, nh],
                rect: {x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height)},
            });
        }

        return {
            url: location.href,
            page_title: document.title || '',
            title,
            author,
            publish_time: publishTime,
            paragraphs,
            raw_text: rawText.slice(0, 60000),
            inline_images: inlineImages,
            has_container: Boolean(container && container !== document.body),
        };
    })()""") or {}


def _capture_article_inline_screenshots(
    cdp: CDPClient,
    inline_images: List[Dict[str, Any]],
    out_dir: Path,
    actual_id: str,
    fixed_names: bool,
    quality: int,
    budget: ReadBudget,
    max_shots: int = 10,
) -> int:
    """Optionally scroll inline article images into view and capture viewport JPEGs."""
    captured = 0
    for img in inline_images[:max_shots]:
        if budget.expired():
            break
        src = img.get("url") or ""
        if not src:
            continue
        scrolled = cdp.eval_js(f"""(() => {{
            const targetSrc = {json.dumps(src)};
            const el = [...document.querySelectorAll('img')].find(i => (i.currentSrc || i.src) === targetSrc);
            if (!el) return null;
            el.scrollIntoView({{block: 'center', inline: 'nearest'}});
            const r = el.getBoundingClientRect();
            return {{x: r.x, y: r.y, width: r.width, height: r.height}};
        }})()""")
        if not scrolled:
            continue
        time.sleep(0.25)
        cdp.bring_to_front()
        idx = img["index"]
        fname = f"article_{idx:02d}.jpg" if fixed_names else f"article_{actual_id}_{idx:02d}.jpg"
        shot = cdp.capture_jpeg(out_dir / fname, quality=quality)
        img["screenshot_path"] = shot["screenshot_path"]
        img["bytes"] = shot["bytes"]
        img["sha256"] = shot["sha256"]
        captured += 1
        budget.maybe_heartbeat("article_images", f"captured={captured}/{min(len(inline_images), max_shots)}")
    return captured


def _read_article_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    args: argparse.Namespace,
    target_url: str,
    expected_id: Optional[str],
    budget: ReadBudget,
    t0: float,
    detail_obj: Optional[Dict[str, Any]] = None,
    detect_info: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], int]:
    out_dir = Path(getattr(args, "out_dir", DEFAULT_OUT_DIR))
    keep_page = bool(getattr(args, "keep_page", False))
    comments_limit = int(getattr(args, "comments_limit", 10))
    quality = int(getattr(args, "quality", 82))
    fixed_names = bool(getattr(args, "fixed_names", False))
    clean_before = bool(getattr(args, "clean_before", False))
    no_cleanup = bool(getattr(args, "no_cleanup", False))
    capture_images = bool(getattr(args, "capture_images", False))

    # Fast hydration loop for article content (NEVER waits for xgplayer-play or <video>!)
    # Prefer complete XHR article_info to avoid heavy full-DOM querySelectorAll/cloneNode scans.
    detail_article = extract_article_from_detail(detail_obj)
    xhr_complete = _is_xhr_article_complete(detail_article)
    hydrated = xhr_complete
    dom_article: Dict[str, Any] = {}
    if not xhr_complete:
        hydrate_wait = budget.cap_timeout(6.0)
        deadline = time.time() + hydrate_wait
        while time.time() < deadline and not budget.expired():
            cdp.pump_events(0.20)
            net.collect(cdp)
            if detail_obj is None:
                detail_obj = net.find_detail(expected_id or "")
            if detail_obj is not None:
                detail_article = extract_article_from_detail(detail_obj)
                xhr_complete = _is_xhr_article_complete(detail_article)
                if xhr_complete:
                    hydrated = True
                    break
            dom_article = _extract_article_dom(cdp)
            cur_id = extract_aweme_id(dom_article.get("url") or "") or expected_id or ""
            if detail_obj is None and cur_id:
                detail_obj = net.find_detail(cur_id)
                if detail_obj is not None:
                    detail_article = extract_article_from_detail(detail_obj)
                    xhr_complete = _is_xhr_article_complete(detail_article)
            if (
                xhr_complete
                or len(dom_article.get("paragraphs") or []) >= 1
                or len(dom_article.get("raw_text") or "") >= 80
                or len(dom_article.get("inline_images") or []) >= 1
                or _detail_indicates_article(detail_obj)
            ):
                hydrated = True
                break
            budget.maybe_heartbeat("hydrate_article", f"paras={len(dom_article.get('paragraphs') or [])}")
            if time.time() - t0 > 2.5:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break

    net.collect(cdp)
    safety = check_safety(cdp)
    actual_url = safety["url"] or dom_article.get("url") or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"read-article url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": [err],
            "captcha_detected": safety["captcha_detected"],
            "login_expired": safety["login_expired"],
            "error": err,
            "parked": not keep_page,
        }, 3

    if safety["unavailable"]:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["work_unavailable"],
            "captcha_detected": False,
            "error": "work_unavailable",
            "parked": not keep_page,
        }, 4

    drifted = bool(expected_id and actual_id and actual_id != expected_id)
    if drifted:
        return {
            "ok": False,
            "aweme_id": expected_id,
            "actual_aweme_id": actual_id,
            "type": "article",
            "url": actual_url,
            "title": "",
            "author": "",
            "publish_time": "",
            "article_text": "",
            "paragraphs": [],
            "inline_images": [],
            "image_count": 0,
            "hot_comments": [],
            "read_complete": False,
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    # Pause any embedded audio/video (instant no-op on pure text article)
    playback_info = read_and_stop_playback(cdp)

    # Skip heavy DOM tree scan when XHR article_info already provides complete title/author/body text
    detail_article = extract_article_from_detail(detail_obj)
    xhr_complete = _is_xhr_article_complete(detail_article)
    if xhr_complete:
        dom_article = {}
    else:
        dom_article = _extract_article_dom(cdp)
    merged = merge_article_data(dom_article, detail_article, page_title=safety.get("title") or "")

    # Optional viewport screenshots of inline images
    cleanup_info: Dict[str, Any] = {}
    shots_taken = 0
    if capture_images and merged["inline_images"] and not budget.expired():
        cleanup_info = prepare_out_dir(
            out_dir,
            work_prefix=f"article_{actual_id or 'unknown'}",
            fixed_names=fixed_names,
            clean_before=clean_before,
            no_cleanup=no_cleanup,
        )
        shots_taken = _capture_article_inline_screenshots(
            cdp,
            merged["inline_images"],
            out_dir=out_dir,
            actual_id=actual_id or "unknown",
            fixed_names=fixed_names,
            quality=quality,
            budget=budget,
        )

    # Hydrate & extract hot comments
    if not budget.expired():
        cdpmod.scroll_to_comment_section(cdp)
        deadline_c = time.time() + budget.cap_timeout(3.0)
        while time.time() < deadline_c and not budget.expired():
            cdp.pump_events(0.25)
            net.collect(cdp)
            c_ready = cdp.eval_js("""(() => {
                const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => el.getBoundingClientRect().height > 0);
                if (!list) return false;
                if (list.querySelectorAll('[data-e2e="comment-item"]').length > 0) return true;
                return /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
            })()""")
            if c_ready:
                break

    hot_comments, comments_meta = extract_hot_comments(
        cdp, net, actual_id, limit=comments_limit, detail_obj=detail_obj
    )

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"read-article-post url={actual_url}")

    missing: List[str] = []
    if not merged["article_text"] and not merged["inline_images"]:
        missing.append("article_content_empty")
    if post_safety["captcha_detected"]:
        missing.append("captcha_detected")
    if budget.timed_out:
        missing.append("timeout_exceeded")

    read_complete = (
        bool(merged["article_text"] or merged["inline_images"])
        and len(missing) == 0
        and not drifted
        and not post_safety["captcha_detected"]
        and not budget.timed_out
    )

    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    work_stats = _extract_work_stats(
        detail_obj,
        publish_time_fallback=merged.get("publish_time") or "",
        comments_meta=comments_meta,
    )

    result = {
        "ok": read_complete,
        "aweme_id": actual_id,
        "type": "article",
        "url": actual_url,
        "title": merged["title"],
        "author": merged["author"],
        "author_sec_uid": work_stats["author_sec_uid"] or merged["author_sec_uid"],
        "author_unique_id": work_stats["author_unique_id"],
        "author_follower_count": work_stats["author_follower_count"],
        "publish_time": merged["publish_time"],
        "create_time": work_stats["create_time"],
        "create_time_ts": work_stats["create_time_ts"],
        "digg_count": work_stats["digg_count"],
        "comment_count": work_stats["comment_count"],
        "collect_count": work_stats["collect_count"],
        "share_count": work_stats["share_count"],
        "article_text": merged["article_text"],
        "paragraphs": merged["paragraphs"],
        "inline_images": merged["inline_images"],
        "image_count": len(merged["inline_images"]),
        "hot_comments": hot_comments,
        "read_complete": read_complete,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "out_dir": str(out_dir),
        "parked": not keep_page,
        "meta": {
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "hydrated": hydrated,
            "dom_fallback_skipped": xhr_complete,
            "text_source": merged["text_source"],
            "char_count": len(merged["article_text"]),
            "paragraph_count": len(merged["paragraphs"]),
            "read_time": merged.get("read_time") or "",
            "abstract": merged.get("abstract") or "",
            "has_xhr_markdown": bool(merged.get("markdown")),
            "inline_image_shots": shots_taken,
            "author_sec_uid": work_stats["author_sec_uid"] or merged["author_sec_uid"],
            "playback": playback_info,
            "comments_meta": comments_meta,
            "cleanup": cleanup_info,
            "detect": _summarize_detect_info(detect_info),
            "heartbeats_emitted": budget.heartbeat_count,
        },
    }
    exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
    if not read_complete and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_article_empty",
                out_dir=out_dir,
                hint={"aweme_id": actual_id, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_read_article(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "article")
    except ValueError as e:
        return {
            "ok": False, "type": "article", "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_article_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# Fast Comments Inspector (douyin-ctl.py comments / read --comments-only)
# ---------------------------------------------------------------------------

def _try_switch_comment_sort(cdp: CDPClient, sort_mode: str) -> Dict[str, Any]:
    """Optionally click Douyin's comment sort control ('hot' | 'time') strictly inside the comment panel."""
    if sort_mode not in ("hot", "time"):
        return {"requested": sort_mode, "applied": False, "reason": "unsupported_sort"}
    if sort_mode == "hot":
        return {"requested": "hot", "applied": True, "reason": "default_hot"}

    # Strictly scope to visible comment container (NEVER document, to avoid clicking unrelated page UI!)
    res = _eval_js_retry(cdp, """(() => {
        const visList = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
        });
        const root = (visList && visList.parentElement)
            || document.querySelector('#merge-all-comment-container');
        if (!root) return {applied: false, reason: 'comment_panel_not_found'};
        const cands = [...root.querySelectorAll('span, div, button')].filter(el => {
            if (el.children.length > 0) return false;
            if (el.closest('[data-e2e="comment-item"]')) return false;
            const t = (el.textContent || '').trim();
            if (!/^(最新|按时间|时间)$/.test(t)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && r.width < 120 && r.height < 48;
        });
        if (!cands.length) return {applied: false, reason: 'sort_not_supported_on_web'};
        cands[0].click();
        return {applied: true, label: (cands[0].textContent || '').trim()};
    })()""") or {"applied": False, "reason": "sort_not_supported_on_web"}
    if not res.get("applied"):
        return {
            "requested": sort_mode,
            "applied": False,
            "reason": "sort_not_supported_on_web",
            "note": "抖音网页版评论区当前不提供按时间排序控件",
        }
    return {"requested": sort_mode, **res}


def _scroll_visible_comment_list(cdp: CDPClient, delta_y: int = 620) -> Dict[str, Any]:
    """
    Scroll the TRUE visible comment list container.
    On /note/, Copy 0 of [data-e2e="comment-list"] is hidden 0x0 while Copy 1 (right sidebar)
    IS ITSELF the scrollable container (overflow-y: auto/scroll). On /video/ and /article/,
    walks up from visible [data-e2e="comment-list"] to .route-scroll-container.
    """
    probe_js = """(() => {
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        const visList = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
        });
        let sc = null;
        if (visList) {
            let cur = visList;
            while (cur && cur !== document.body && cur !== document.documentElement) {
                const cs = getComputedStyle(cur);
                if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {
                    sc = cur;
                    break;
                }
                cur = cur.parentElement;
            }
            if (!sc) sc = visList;
        }
        if (!sc) {
            const routeSc = document.querySelector('.parent-route-container.route-scroll-container');
            if (routeSc && routeSc.scrollHeight > routeSc.clientHeight + 4) sc = routeSc;
        }
        if (!sc) {
            return {found: false, px: vw / 2, py: vh / 2, top: window.scrollY || 0, max_top: Math.max(0, (document.documentElement.scrollHeight || 0) - vh), container: 'window'};
        }
        const r = sc.getBoundingClientRect();
        const visL = Math.max(0, r.left), visR = Math.min(vw, r.right);
        const visT = Math.max(72, r.top), visB = Math.min(vh, r.bottom);
        const px = (visR > visL + 20) ? (visL + visR) / 2 : vw / 2;
        const py = (visB > visT + 20) ? (visT + visB) / 2 : vh / 2;
        return {
            found: true,
            is_self_list: Boolean(visList && sc === visList),
            px: Math.round(px * 10) / 10,
            py: Math.round(py * 10) / 10,
            top: Math.round(sc.scrollTop || 0),
            max_top: Math.round(Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0))),
            container: (typeof sc.className === 'string' && sc.className) ? sc.className.slice(0, 60) : sc.tagName,
        };
    })()"""

    raw_before = _eval_js_retry(cdp, probe_js)
    before = raw_before if isinstance(raw_before, dict) else {"found": False, "px": 640.0, "py": 360.0, "top": 0, "max_top": 0}
    px = float(before.get("px") or 640.0)
    py = float(before.get("py") or 360.0)

    sres = cdpmod.human_scroll(cdp, int(delta_y), x=px, y=py)
    raw_after = _eval_js_retry(cdp, probe_js)
    after = raw_after if isinstance(raw_after, dict) else before
    top_before = int(before.get("top") or 0)
    top_after = int(after.get("top") or 0)
    max_top = int(after.get("max_top") or 0)
    moved = (top_after != top_before) or bool(sres.get("moved"))

    if not moved and before.get("found") and max_top > top_before + 4:
        step_res = _eval_js_retry(cdp, f"""(() => {{
            const visList = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {{
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
            }});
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
            if (!sc) return {{moved: false, top: 0, max_top: 0}};
            const before = sc.scrollTop;
            const maxT = Math.max(0, sc.scrollHeight - sc.clientHeight);
            sc.scrollTop = Math.min(maxT, before + {int(delta_y)});
            sc.dispatchEvent(new Event('scroll', {{bubbles: true}}));
            return {{moved: sc.scrollTop !== before, top: Math.round(sc.scrollTop), max_top: Math.round(maxT)}};
        }})()""") or {}
        if step_res.get("moved"):
            moved = True
            top_after = int(step_res.get("top") or top_after)
            max_top = int(step_res.get("max_top") or max_top)

    reached_edge = bool(max_top > 0 and top_after >= max_top - 4)
    return {
        "ok": True,
        "moved": moved,
        "scroll_top_before": top_before,
        "scroll_top_after": top_after,
        "scroll_delta": top_after - top_before,
        "max_top": max_top,
        "reached_edge": reached_edge,
        "container": after.get("container") or before.get("container") or "",
        "point": {"x": px, "y": py},
    }


def _reset_visible_comment_list_scroll_top(cdp: CDPClient) -> Dict[str, Any]:
    """
    Scroll the visible comment list back to top comment #1 after pagination so
    --with-replies can find and click expand buttons on top-N comments that were
    scrolled/virtualized out of view.
    """
    try:
        res = _eval_js_retry(cdp, """(() => {
            const visList = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
            });
            if (!visList) return {reset: false, reason: 'no_visible_comment_list'};
            let sc = null;
            let cur = visList;
            while (cur && cur !== document.body && cur !== document.documentElement) {
                const cs = getComputedStyle(cur);
                if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {
                    sc = cur;
                    break;
                }
                cur = cur.parentElement;
            }
            if (sc === visList) {
                const before = Math.round(sc.scrollTop || 0);
                sc.scrollTop = 0;
                sc.dispatchEvent(new Event('scroll', {bubbles: true}));
                return {reset: true, method: 'sidebar_scrollTop_0', top_before: before, top_after: Math.round(sc.scrollTop || 0)};
            }
            visList.scrollIntoView({block: 'start', inline: 'nearest', behavior: 'instant'});
            return {reset: true, method: 'comment_list_scrollIntoView'};
        })()""")
        return res if isinstance(res, dict) else {"reset": False}
    except Exception as e:
        return {"reset": False, "error": str(e)[:120]}


def _locate_expand_reply_button(
    cdp: CDPClient,
    want_cid: str = "",
    want_author: str = "",
    want_text: str = "",
    allow_more_only: bool = False,
) -> Dict[str, Any]:
    """
    Locate button.comment-reply-expand-btn inside a top-level [data-e2e="comment-item"].
    Matches by React Fiber commentInfo.cid first, then author+text fallback.
    Returns inner <span> center point (NOT the 748px full-width button midpoint!).
    """
    return _eval_js_retry(cdp, f"""(() => {{
        const wantCid = {json.dumps(str(want_cid or ""))};
        const wantAuthor = {json.dumps(str(want_author or ""))};
        const wantText = {json.dumps(str(want_text or ""))};
        const allowMoreOnly = {json.dumps(bool(allow_more_only))};

        const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
        }}) || [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => el.getBoundingClientRect().height > 0);
        if (!list) return {{found: false, reason: 'no_visible_comment_list'}};

        const topItems = [...list.querySelectorAll('[data-e2e="comment-item"]')].filter(it => {{
            return !(it.parentElement && it.parentElement.closest('[data-e2e="comment-item"]'));
        }});

        const getFiberCid = (el) => {{
            try {{
                const key = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
                if (!key) return '';
                let cur = el[key];
                for (let d = 0; d < 12 && cur; d++) {{
                    const p = cur.memoizedProps || cur.pendingProps || cur;
                    const ci = p && (p.commentInfo || p.comment || p.data);
                    if (ci && ci.cid) return String(ci.cid);
                    if (p && p.cid) return String(p.cid);
                    cur = cur.return;
                }}
            }} catch (e) {{}}
            return '';
        }};

        const findExpandBtn = (item) => {{
            // Primary live selector: button.comment-reply-expand-btn ("展开N条回复" / "展开更多")
            const cands = [
                ...item.querySelectorAll('button.comment-reply-expand-btn'),
                ...item.querySelectorAll('button, span, div'),
            ];
            const seen = new Set();
            for (const el of cands) {{
                if (seen.has(el)) continue;
                seen.add(el);
                const t = (el.textContent || '').trim();
                const isInitial = /^展开\\s*\\d+\\s*条回复$|^展开回复$/.test(t);
                const isMore = /^展开更多(?:回复)?$/.test(t);
                if (allowMoreOnly ? !isMore : !(isInitial || isMore)) continue;
                if (!el.matches('button.comment-reply-expand-btn')) {{
                    const hasMatchingChild = [...el.children].some(ch => /^展开/.test((ch.textContent || '').trim()));
                    if (hasMatchingChild) continue;
                }}
                // Live gotcha: button.comment-reply-expand-btn spans ~748px with empty right padding;
                // always target the inner <span> text box center!
                const target = el.querySelector('span') || el;
                const r = target.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 && r.height < 60) {{
                    return {{btn: el, target, label: t}};
                }}
            }}
            return null;
        }};

        let picked = null;
        // Pass 1: exact React Fiber cid match
        if (wantCid) {{
            for (const it of topItems) {{
                if (getFiberCid(it) === wantCid) {{
                    const b = findExpandBtn(it);
                    if (b) {{ picked = b; break; }}
                }}
            }}
        }}
        // Pass 2: author + text match
        if (!picked && (wantAuthor || wantText)) {{
            for (const it of topItems) {{
                const txt = (it.innerText || '');
                const authorOk = !wantAuthor || txt.includes(wantAuthor);
                const textOk = !wantText || txt.includes(wantText);
                if (authorOk && textOk) {{
                    const b = findExpandBtn(it);
                    if (b) {{ picked = b; break; }}
                }}
            }}
        }}
        // Pass 3: first expandable button if no specific hint was available
        if (!picked && !wantCid && !wantAuthor && !wantText) {{
            for (const it of topItems) {{
                const b = findExpandBtn(it);
                if (b) {{ picked = b; break; }}
            }}
        }}
        if (!picked) return {{found: false, reason: 'expand_button_not_found'}};

        const lr = list.getBoundingClientRect();
        const rBefore = picked.target.getBoundingClientRect();
        const wasOffscreen = (
            rBefore.top < Math.max(0, lr.top)
            || rBefore.bottom > Math.min(window.innerHeight || 720, lr.bottom)
        );
        picked.target.scrollIntoView({{block: 'center', inline: 'nearest', behavior: 'instant'}});
        const r = picked.target.getBoundingClientRect();
        return {{
            found: true,
            label: picked.label,
            was_offscreen: wasOffscreen,
            x: Math.round((r.left + r.width / 2) * 10) / 10,
            y: Math.round((r.top + r.height / 2) * 10) / 10,
        }};
    }})()""") or {"found": False, "reason": "eval_none"}


def _find_and_click_expand_reply_buttons(
    cdp: CDPClient,
    net: NetworkCapture,
    budget: ReadBudget,
    target_comments: List[Dict[str, Any]],
    max_threads: int = 5,
    replies_of: str = "",
) -> Dict[str, Any]:
    """
    Expand button.comment-reply-expand-btn ('展开N条回复' / '展开更多') inside visible
    [data-e2e="comment-item"] containers to trigger /aweme/v1/web/comment/list/reply/ XHRs cleanly.
    Clicks the inner <span> center via trusted CDP mouse event (avoiding 748px empty button right padding).
    """
    expanded_clicks = 0
    matched_targets: List[str] = []

    target_hints: List[Dict[str, str]] = []
    if replies_of:
        for c in target_comments:
            if str(c.get("cid") or "") == str(replies_of):
                target_hints.append({
                    "cid": str(c.get("cid") or ""),
                    "author": str(c.get("author") or "")[:30],
                    "text": str(c.get("text") or "")[:24],
                })
                break
        if not target_hints:
            target_hints.append({"cid": str(replies_of), "author": "", "text": ""})
    else:
        for c in target_comments:
            if int(c.get("reply_count") or 0) > 0:
                target_hints.append({
                    "cid": str(c.get("cid") or ""),
                    "author": str(c.get("author") or "")[:30],
                    "text": str(c.get("text") or "")[:24],
                })
                if len(target_hints) >= max(1, int(max_threads)):
                    break

    if not target_hints:
        return {"clicked": 0, "matched_cids": [], "reason": "no_comments_with_replies"}

    for hint in target_hints:
        if budget.expired():
            break
        # For --replies-of, allow clicking "展开更多" up to 4 additional times if has_more remains True
        max_pages = 5 if replies_of else 1
        for page_idx in range(max_pages):
            if budget.expired():
                break
            before_reply_cnt = len(net.comment_replies)
            loc = _locate_expand_reply_button(
                cdp,
                want_cid=hint["cid"],
                want_author=hint["author"],
                want_text=hint["text"],
                allow_more_only=(page_idx > 0),
            )
            if not loc.get("found"):
                break

            # When jumping from far away over lazy-loaded sticker/image comments, wait briefly for
            # layout to settle and re-read the button coordinates before clicking.
            if loc.get("was_offscreen"):
                time.sleep(0.30)
                cdp.pump_events(0.10)
                loc2 = _locate_expand_reply_button(
                    cdp,
                    want_cid=hint["cid"],
                    want_author=hint["author"],
                    want_text=hint["text"],
                    allow_more_only=(page_idx > 0),
                )
                if loc2.get("found"):
                    loc = loc2
            else:
                time.sleep(0.15)

            got_new_xhr = False
            for attempt in range(2):
                if attempt > 0:
                    # Retry once ONLY if the expand button is still present AND its coordinates shifted
                    # (meaning lazy image layout pushed the button after attempt 0's scrollIntoView).
                    loc_retry = _locate_expand_reply_button(
                        cdp,
                        want_cid=hint["cid"],
                        want_author=hint["author"],
                        want_text=hint["text"],
                        allow_more_only=(page_idx > 0),
                    )
                    if not loc_retry.get("found"):
                        break
                    dx = abs(float(loc_retry["x"]) - float(loc["x"]))
                    dy = abs(float(loc_retry["y"]) - float(loc["y"]))
                    if dx < 3.0 and dy < 3.0:
                        break
                    loc = loc_retry
                    time.sleep(0.15)

                cdp.click_point(float(loc["x"]), float(loc["y"]))
                expanded_clicks += 1
                if hint["cid"] and hint["cid"] not in matched_targets:
                    matched_targets.append(hint["cid"])

                wait_s = 1.6 if attempt == 0 else 2.2
                wait_dl = time.time() + budget.cap_timeout(wait_s, floor_s=0.3)
                while time.time() < wait_dl and not budget.expired():
                    cdp.pump_events(0.20)
                    net.collect(cdp)
                    if len(net.comment_replies) > before_reply_cnt:
                        got_new_xhr = True
                        break
                if got_new_xhr or budget.expired():
                    break

            budget.maybe_heartbeat("comments_replies", f"expanded={expanded_clicks}")
            if not got_new_xhr:
                break
            last_pl = net.comment_replies[-1] if net.comment_replies else {}
            if not last_pl.get("has_more"):
                break

    return {"clicked": expanded_clicks, "matched_cids": matched_targets}


def _extract_work_summary(cdp: CDPClient, detail_obj: Optional[Dict[str, Any]], actual_url: str) -> Dict[str, Any]:
    title = ""
    author = ""
    comment_count: Optional[int] = None
    ui_comment_count: Optional[int] = None

    if isinstance(detail_obj, dict):
        title = str(detail_obj.get("item_title") or detail_obj.get("desc") or "").strip()
        author = str((detail_obj.get("author") or {}).get("nickname") or "").strip()
        stats = detail_obj.get("statistics") or {}
        if stats.get("comment_count") is not None:
            comment_count = _safe_int(stats.get("comment_count"), 0)

    if not title or not author or comment_count is None:
        try:
            raw_dom = _eval_js_retry(cdp, """(() => {
                const h1 = document.querySelector('[data-e2e="article-title"], [data-e2e="detail-video-info"] h1, h1');
                let author = '';
                const ui = document.querySelector('[data-e2e="user-info"], [data-e2e="video-author-uniqueid"], [data-e2e="user-info-nickname"]');
                if (ui) {
                    const a = ui.querySelector('a[href*="/user/"]');
                    author = (a && (a.innerText || '').trim()) || ((ui.innerText || '').split(/\\n+/)[0] || '').trim();
                }
                const cIcon = document.querySelector('[data-e2e="feed-comment-icon"], [data-e2e="comment-count"]');
                const cText = cIcon ? (cIcon.innerText || cIcon.textContent || '').trim() : '';
                return {
                    title: h1 ? (h1.innerText || '').trim().slice(0, 300) : '',
                    page_title: document.title || '',
                    author,
                    ui_comment_text: cText.slice(0, 40),
                };
            })()""")
            dom_info = raw_dom if isinstance(raw_dom, dict) else {}
        except Exception:
            dom_info = {}
        if not title:
            title = (dom_info.get("title") or re.sub(r"\s*-\s*抖音\s*$", "", dom_info.get("page_title") or "")).strip()
        if not author:
            author = (dom_info.get("author") or "").strip()
        if dom_info.get("ui_comment_text"):
            ui_comment_count = parse_cn_count_text(dom_info["ui_comment_text"])

    return {
        "title": cdpmod.sanitize_surrogates(title),
        "author": cdpmod.sanitize_surrogates(author),
        "comment_count": comment_count,
        "ui_comment_count": ui_comment_count,
    }


def _read_comments_on_page(
    cdp: CDPClient,
    net: NetworkCapture,
    args: argparse.Namespace,
    target_url: str,
    expected_id: Optional[str],
    budget: ReadBudget,
    t0: float,
) -> Tuple[Dict[str, Any], int]:
    keep_page = bool(getattr(args, "keep_page", False))
    limit = int(getattr(args, "limit", None) if getattr(args, "limit", None) is not None else getattr(args, "comments_limit", 20))
    limit = max(1, min(200, limit))
    with_replies = bool(getattr(args, "with_replies", False))
    max_reply_threads = max(1, min(30, int(getattr(args, "max_reply_threads", 5))))
    replies_of = str(getattr(args, "replies_of", "") or "").strip()
    pin_cid = str(getattr(args, "cid", "") or "").strip() or replies_of
    sort_mode = str(getattr(args, "sort", "hot") or "hot")

    # Fast initial detect (typically 0.8-2.0s) — never flips slides or extracts frames!
    detect_info = _detect_work_on_page(cdp, net, expected_id, budget, hint_kind="auto")
    detected_type = detect_info["detected_type"]
    detail_obj = detect_info["detail_obj"]

    safety = detect_info["early_safety"] or check_safety(cdp)
    actual_url = safety["url"] or detect_info["url"] or target_url
    actual_id = extract_aweme_id(actual_url) or expected_id or ""
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)

    if safety["captcha_detected"] or safety["login_expired"]:
        err = "captcha_detected" if safety["captcha_detected"] else "login_expired"
        log_safety_event(err, f"comments url={actual_url}")
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": detected_type,
            "url": actual_url,
            "title": "",
            "author": "",
            "comment_count": 0,
            "comments_restricted": False,
            "comments_restricted_reason": "",
            "comments": [],
            "timed_out": budget.timed_out,
            "missing": [err],
            "captcha_detected": safety["captcha_detected"],
            "login_expired": safety["login_expired"],
            "error": err,
            "parked": not keep_page,
        }, 3

    if safety["unavailable"]:
        return {
            "ok": False,
            "aweme_id": actual_id,
            "type": detected_type,
            "url": actual_url,
            "title": "",
            "author": "",
            "comment_count": 0,
            "comments_restricted": False,
            "comments_restricted_reason": "",
            "comments": [],
            "timed_out": budget.timed_out,
            "missing": ["work_unavailable"],
            "captcha_detected": False,
            "error": "work_unavailable",
            "parked": not keep_page,
        }, 4

    drifted = bool(expected_id and actual_id and actual_id != expected_id)
    if drifted:
        return {
            "ok": False,
            "aweme_id": expected_id,
            "actual_aweme_id": actual_id,
            "type": detected_type,
            "url": actual_url,
            "title": "",
            "author": "",
            "comment_count": 0,
            "comments_restricted": False,
            "comments_restricted_reason": "",
            "comments": [],
            "timed_out": budget.timed_out,
            "missing": ["url_drifted"],
            "drifted": True,
            "captcha_detected": False,
            "error": "url_drifted",
            "parked": not keep_page,
        }, 4

    # Reconcile work type in case /video/<id> -> /note/<id> or /article/<id> redirect settled after detect
    net.collect(cdp)
    if detail_obj is None:
        detail_obj = net.find_detail(actual_id)
    recheck_type, _ = classify_work_type(actual_url, detail_obj, {})
    if recheck_type in ("note", "article") and recheck_type != detected_type:
        detected_type = recheck_type

    # Pause any media immediately so nothing plays in background
    try:
        playback_info = read_and_stop_playback(cdp)
    except Exception as e:
        if cdpmod.is_transient_nav_error(e):
            time.sleep(0.35)
            net.collect(cdp)
            playback_info = read_and_stop_playback(cdp)
        else:
            playback_info = {"error": str(e)[:120]}

    # Re-check URL once more after pause in case late SPA redirect settled
    try:
        live_url = str(_eval_js_retry(cdp, "location.href") or "")
        if live_url:
            actual_url = live_url
            actual_id = extract_aweme_id(actual_url) or actual_id
            late_type, _ = classify_work_type(actual_url, detail_obj or net.find_detail(actual_id), {})
            if late_type in ("note", "article"):
                detected_type = late_type
    except Exception:
        pass

    # Reveal comment section based on detected page type
    tab_info: Dict[str, Any] = {}
    if not budget.expired():
        if detected_type == "note" or "/note/" in actual_url or "/slides/" in actual_url:
            tab_info = _open_note_comments_tab(cdp, net, budget=budget)
            if (
                not tab_info.get("clicked")
                and not tab_info.get("already_open")
                and tab_info.get("reason") == "tab_not_found"
                and not budget.expired()
            ):
                time.sleep(0.5)
                cdp.pump_events(0.25)
                net.collect(cdp)
                tab_info = _open_note_comments_tab(cdp, net, budget=budget)
                tab_info["retried"] = True
        else:
            cdpmod.scroll_to_comment_section(cdp)

    # Wait for initial comment XHR or visible DOM comment list BEFORE attempting any sort switch
    wait_init = budget.cap_timeout(4.0)
    deadline_init = time.time() + wait_init
    while time.time() < deadline_init and not budget.expired():
        cdp.pump_events(0.25)
        net.collect(cdp)
        if detail_obj is None:
            detail_obj = net.find_detail(actual_id)
        if net.comment_lists:
            break
        try:
            c_ready = _eval_js_retry(cdp, """(() => {
                const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
                });
                if (!list) return false;
                if (list.querySelectorAll('[data-e2e="comment-item"]').length > 0) return true;
                return /暂时没有更多评论|暂无评论|抢首评|关闭评论|限制评论/.test(list.innerText || '');
            })()""")
        except Exception:
            c_ready = False
        if c_ready:
            break
        budget.maybe_heartbeat("comments_hydrate", f"xhr={len(net.comment_lists)}")

    # Optional sort switch (strictly scoped inside hydrated comment panel; safe no-op if unsupported)
    sort_info: Dict[str, Any] = {"requested": sort_mode, "applied": sort_mode == "hot"}
    if sort_mode != "hot" and not budget.expired():
        sort_info = _try_switch_comment_sort(cdp, sort_mode)
        if sort_info.get("applied"):
            time.sleep(0.4)
            cdp.pump_events(0.35)
            net.collect(cdp)

    # Check initial batch & restriction before scrolling
    comments, cmeta = extract_hot_comments(
        cdp, net, actual_id, limit=limit, detail_obj=detail_obj, replies_of=replies_of
    )
    restricted = bool(cmeta.get("comments_restricted"))

    # Scroll the TRUE visible comment list container to load additional pages (fixes 7/45 /note/ stop
    # and tall image/sticker comment lists where reaching the bottom sentinel takes >2 scroll steps!).
    scroll_rounds = 0
    edge_stagnant_rounds = 0
    mid_scroll_no_new = 0
    est_xhr_total = int(cmeta.get("xhr_total") or 0)
    has_pin_target = bool(pin_cid) and all(str(c.get("cid") or "") != pin_cid for c in comments)
    if has_pin_target and est_xhr_total > 60:
        max_scroll_rounds = 0
    else:
        max_scroll_rounds = min(36, max(10, math.ceil(limit / 10) * 4 + 4))
    while not budget.expired() and not restricted and scroll_rounds < max_scroll_rounds:
        need_more_count = len(comments) < limit
        need_target_cid = bool(pin_cid) and all(str(c.get("cid") or "") != pin_cid for c in comments)
        if not need_more_count and not need_target_cid:
            break
        if cmeta.get("xhr_has_more") is False:
            break
        if cmeta.get("source") == "empty":
            break

        prev_n = max(len(comments), int(cmeta.get("xhr_captured_count") or 0))
        before_cl_count = len(net.comment_lists)
        scroll_rounds += 1
        try:
            sres = _scroll_visible_comment_list(cdp, delta_y=900)
        except Exception:
            sres = {"moved": False}
        cdp.pump_events(0.45)
        net.collect(cdp)

        # Reaching the bottom sentinel is what triggers Douyin's next-page /comment/list/ XHR;
        # wait briefly for that async XHR to land before declaring bottom-edge stagnation.
        at_edge_or_stuck = bool(sres.get("reached_edge") or not sres.get("moved"))
        if at_edge_or_stuck and len(net.comment_lists) == before_cl_count and not budget.expired():
            settle_dl = time.time() + budget.cap_timeout(0.9, floor_s=0.1)
            while time.time() < settle_dl and not budget.expired():
                cdp.pump_events(0.25)
                net.collect(cdp)
                if len(net.comment_lists) > before_cl_count:
                    break

        comments, cmeta = extract_hot_comments(
            cdp, net, actual_id, limit=limit, detail_obj=detail_obj, replies_of=replies_of
        )
        new_n = max(len(comments), int(cmeta.get("xhr_captured_count") or 0))
        if new_n > prev_n:
            edge_stagnant_rounds = 0
            mid_scroll_no_new = 0
        elif at_edge_or_stuck:
            edge_stagnant_rounds += 1
            if edge_stagnant_rounds >= 2:
                break
        else:
            # Still actively scrolling down through tall already-loaded comments toward the bottom sentinel.
            mid_scroll_no_new += 1
            if mid_scroll_no_new >= 8:
                break
        budget.maybe_heartbeat("comments_scroll", f"collected={len(comments)}/{limit} round={scroll_rounds}")

    # Direct cid pinning fallback via native notification jump when --cid / --replies-of wasn't found in hot list
    notification_jump_info: Optional[Dict[str, Any]] = None
    if pin_cid and all(str(c.get("cid") or "") != pin_cid for c in comments) and not restricted and not budget.expired():
        try:
            import douyin_browse as _dbrowse
            notification_jump_info = _dbrowse.jump_to_comment_via_notification(
                cdp, net, aweme_id=actual_id, target_cid=pin_cid, budget=budget
            )
        except Exception as _jexc:
            notification_jump_info = {"jumped": False, "reason": f"jump_exception:{repr(_jexc)[:100]}"}
        if notification_jump_info.get("jumped"):
            actual_url = str(notification_jump_info.get("url") or actual_url)
            comments, cmeta = extract_hot_comments(
                cdp, net, actual_id, limit=limit, detail_obj=detail_obj, replies_of=replies_of or pin_cid
            )

    # Expand sub-replies when --with-replies or --replies-of requested
    reply_expand_info: Dict[str, Any] = {}
    if (with_replies or replies_of) and not budget.expired() and not restricted:
        scroll_reset_info: Optional[Dict[str, Any]] = None
        if with_replies and not replies_of and scroll_rounds > 0:
            scroll_reset_info = _reset_visible_comment_list_scroll_top(cdp)
            time.sleep(0.25)
            cdp.pump_events(0.15)
        reply_expand_info = _find_and_click_expand_reply_buttons(
            cdp,
            net,
            budget=budget,
            target_comments=comments,
            max_threads=max_reply_threads,
            replies_of=replies_of,
        )
        if scroll_reset_info is not None:
            reply_expand_info["scroll_reset"] = scroll_reset_info
        if reply_expand_info.get("clicked", 0) > 0:
            cdp.pump_events(0.35)
            net.collect(cdp)
            comments, cmeta = extract_hot_comments(
                cdp, net, actual_id, limit=limit, detail_obj=detail_obj, replies_of=replies_of
            )

    summary = _extract_work_summary(cdp, detail_obj, actual_url)
    xhr_total = cmeta.get("xhr_total")
    returned_top_level = len(comments)
    comment_count = summary["comment_count"]
    if comment_count is None:
        if isinstance(xhr_total, int):
            comment_count = xhr_total
        elif isinstance(tab_info.get("ui_comment_count"), int):
            comment_count = tab_info["ui_comment_count"]
        elif isinstance(summary.get("ui_comment_count"), int):
            comment_count = summary["ui_comment_count"]
        else:
            comment_count = returned_top_level

    post_safety = check_safety(cdp)
    if post_safety["captcha_detected"]:
        log_safety_event("captcha_detected", f"comments-post url={actual_url}")

    missing: List[str] = []
    error_tag = ""
    if post_safety["captcha_detected"]:
        missing.append("captcha_detected")
        error_tag = "captcha_detected"
    if budget.timed_out:
        missing.append("timeout_exceeded")
        if not error_tag:
            error_tag = "timeout_exceeded"

    # NEVER report ok=True with empty comments when work has comments or /note/ tab failed to open!
    if not restricted and returned_top_level == 0:
        tab_failed = (tab_info.get("reason") == "tab_not_found" and not cmeta.get("dom_visible_list"))
        if int(comment_count or 0) > 0 or (detected_type == "note" and tab_failed and cmeta.get("source") == "none"):
            if tab_failed:
                fail_reason = "comment_tab_not_found"
            elif cmeta.get("source") == "none":
                fail_reason = "comments_not_loaded"
            else:
                fail_reason = "comments_empty_despite_count"
            if fail_reason not in missing:
                missing.append(fail_reason)
            if not error_tag:
                error_tag = fail_reason

    # Accurate has_more: True whenever XHR says has_more==1, buffered > returned, or pagination stopped early while short of expected count
    stopped_early = bool(
        budget.timed_out
        or (scroll_rounds > 0 and (edge_stagnant_rounds >= 2 or mid_scroll_no_new >= 8 or scroll_rounds >= max_scroll_rounds))
    )
    xhr_says_more = bool(cmeta.get("has_more") is True or cmeta.get("xhr_has_more") is True)
    expected_cap = min(limit, xhr_total) if isinstance(xhr_total, int) else min(limit, int(comment_count or 0))
    short_of_expected = expected_cap > 0 and returned_top_level < expected_cap
    has_more = bool(
        xhr_says_more
        or (stopped_early and short_of_expected)
        or (int(cmeta.get("xhr_captured_count") or 0) > returned_top_level)
        or (cmeta.get("xhr_has_more") is None and short_of_expected and not restricted and cmeta.get("source") != "empty")
    )
    cmeta["has_more"] = has_more
    cmeta["returned_top_level"] = returned_top_level

    ok = (
        not post_safety["captcha_detected"]
        and not drifted
        and not budget.timed_out
        and len(missing) == 0
    )
    result: Dict[str, Any] = {
        "ok": ok,
        "aweme_id": actual_id,
        "type": detected_type,
        "url": actual_url,
        "title": summary["title"],
        "author": summary["author"],
        "comment_count": int(comment_count),
        "xhr_total": xhr_total,
        "returned_top_level": returned_top_level,
        "has_more": has_more,
        "comments_restricted": bool(cmeta.get("comments_restricted")),
        "comments_restricted_reason": str(cmeta.get("comments_restricted_reason") or ""),
        "comments": comments,
        "timed_out": budget.timed_out,
        "missing": missing,
        "captcha_detected": post_safety["captcha_detected"],
        "drifted": drifted,
        "parked": not keep_page,
        "meta": {
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
            "limit": limit,
            "sort": sort_info,
            "with_replies": with_replies,
            "replies_of": replies_of or None,
            "pin_cid": pin_cid or None,
            "notification_jump": notification_jump_info,
            "scroll_rounds": scroll_rounds,
            "reply_expand": reply_expand_info,
            "comments_tab": tab_info,
            "comments_meta": {k: v for k, v in cmeta.items() if k != "target_replies"},
            "playback": playback_info,
            "detect": _summarize_detect_info(detect_info),
            "heartbeats_emitted": budget.heartbeat_count,
        },
    }
    if error_tag:
        result["error"] = error_tag
    if replies_of:
        result["replies_of"] = replies_of
        result["target_replies"] = cmeta.get("target_replies") or []

    exit_code = 3 if post_safety["captcha_detected"] else (0 if ok else 4)
    if not ok and not budget.timed_out and not post_safety["captcha_detected"] and not drifted:
        result.update(
            _maybe_capture_read_diag(
                cdp,
                "read_comments_dom",
                out_dir=DEFAULT_OUT_DIR,
                hint={"aweme_id": actual_id, "error": error_tag, "missing": missing[:5]},
            )
        )
    return result, exit_code


def run_comments(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    """Fast comments-only inspector (zero slide flipping, zero video frame extraction)."""
    t0 = time.time()
    has_pin = bool(str(getattr(args, "cid", "") or "").strip() or str(getattr(args, "replies_of", "") or "").strip())
    default_to = max(DEFAULT_COMMENTS_TIMEOUT, 40.0) if has_pin else DEFAULT_COMMENTS_TIMEOUT
    # If caller left default --timeout untouched while passing --cid/--replies-of, give extra headroom for notification jump
    if has_pin and getattr(args, "timeout", None) == DEFAULT_COMMENTS_TIMEOUT:
        args = argparse.Namespace(**{**vars(args), "timeout": default_to})
    budget = _budget_from_args(args, default_to)
    try:
        target_url, expected_id = resolve_target(args.target, "auto")
    except ValueError as e:
        return {
            "ok": False, "error": str(e), "comments": [], "comment_count": 0,
            "comments_restricted": False, "comments_restricted_reason": "",
            "timed_out": False, "missing": ["invalid_target"],
        }, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))
        return _read_comments_on_page(cdp, net, args, target_url, expected_id, budget, t0)
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# Single-Load Auto-Detect Dispatcher (run_read_auto)
# ---------------------------------------------------------------------------

def run_read_auto(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    """
    Single-load auto-detect reader (entry point for `douyin-ctl.py read`).
    - If --comments-only is set, delegates straight to fast `run_comments`.
    - Otherwise navigates ONCE, runs smart 1-3s detection on URL + aweme/detail XHR + DOM,
      and hands the SAME live page directly to note / video / article reader with zero reloads.
    """
    if getattr(args, "comments_only", False):
        return run_comments(args)

    kind = getattr(args, "kind", "auto")
    if kind == "note":
        return run_read_note(args)
    if kind == "video":
        return run_read_video(args)
    if kind == "article":
        return run_read_article(args)

    t0 = time.time()
    budget = _budget_from_args(args, DEFAULT_READ_TIMEOUT)
    try:
        target_url, expected_id = resolve_target(args.target, "auto")
    except ValueError as e:
        return {
            "ok": False, "type": "auto", "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, 2

    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(20.0, floor_s=3.0))

        detect_info = _detect_work_on_page(cdp, net, expected_id, budget, hint_kind="auto")
        detected_type = detect_info["detected_type"]
        detail_obj = detect_info["detail_obj"]

        if detected_type == "article":
            return _read_article_on_page(
                cdp, net, args, target_url, expected_id, budget, t0,
                detail_obj=detail_obj, detect_info=detect_info,
            )
        if detected_type == "note":
            return _read_note_on_page(
                cdp, net, args, target_url, expected_id, budget, t0,
                detail_obj=detail_obj, detect_info=detect_info,
            )
        return _read_video_on_page(
            cdp, net, args, target_url, expected_id, budget, t0,
            detail_obj=detail_obj, detect_info=detect_info,
        )
    finally:
        if not getattr(args, "keep_page", False):
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# CLI Entry Points & Subparser Registration
# ---------------------------------------------------------------------------

def _add_comments_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("target", help="作品 aweme_id 或完整 URL（/video/、/note/、/article/、v.douyin.com）")
    p.add_argument("--limit", type=int, default=20, help="最多提取顶层评论条数（默认 20）")
    p.add_argument("--with-replies", action="store_true", default=False, help="展开并采集楼中楼子回复（reply_count > 0）")
    p.add_argument("--max-reply-threads", type=int, default=5, help="--with-replies 最多展开的父评论条数（默认 5）")
    p.add_argument("--cid", default="", help="定向置顶定位指定评论 cid（热门作品沉底评论自动通过通知卡片直达）")
    p.add_argument("--replies-of", default="", help="仅展开并采集指定评论 cid 的楼中楼子回复")
    p.add_argument("--sort", choices=["hot", "time"], default="hot", help="评论排序方式（hot|time，默认 hot）")
    p.add_argument("--keep-page", action="store_true", default=False, help="结束后不停泊 work Tab")
    p.add_argument("--timeout", type=float, default=DEFAULT_COMMENTS_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_COMMENTS_TIMEOUT)}，0=不限）")
    p.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    p.add_argument("--lock-wait", type=float, default=60.0)
    p.add_argument("--lock-timeout", type=float, default=180.0)
    p.add_argument("--no-lock", action="store_true", default=False)


def cmd_read_subcommand(args: argparse.Namespace) -> None:
    try:
        resolve_target(args.target, getattr(args, "kind", "auto"))
    except ValueError as e:
        print(json.dumps({
            "ok": False, "type": getattr(args, "kind", "auto"), "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False))
        sys.exit(2)

    if not getattr(args, "no_lock", False):
        cdpmod.ensure_locked(
            owner="read",
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 240.0)),
        )
    try:
        res, code = run_read_auto(args)
    except Exception as e:
        res = {
            "ok": False,
            "type": getattr(args, "kind", "auto"),
            "error": str(e)[:300],
            "read_complete": False,
            "timed_out": False,
            "missing": ["runtime_error"],
        }
        code = 1
    print(json.dumps(cdpmod.sanitize_surrogates(res), ensure_ascii=False))
    sys.exit(code)


def cmd_comments_subcommand(args: argparse.Namespace) -> None:
    try:
        resolve_target(args.target, "auto")
    except ValueError as e:
        print(json.dumps({
            "ok": False, "error": str(e), "comments": [], "comment_count": 0,
            "xhr_total": None, "returned_top_level": 0, "has_more": False,
            "comments_restricted": False, "comments_restricted_reason": "",
            "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False))
        sys.exit(2)

    if not getattr(args, "no_lock", False):
        cdpmod.ensure_locked(
            owner="comments",
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
        )
    try:
        res, code = run_comments(args)
    except Exception as e:
        res = {
            "ok": False,
            "error": str(e)[:300],
            "comments": [],
            "comment_count": 0,
            "xhr_total": None,
            "returned_top_level": 0,
            "has_more": False,
            "comments_restricted": False,
            "comments_restricted_reason": "",
            "timed_out": False,
            "missing": ["runtime_error"],
        }
        code = 1
    print(json.dumps(cdpmod.sanitize_surrogates(res), ensure_ascii=False))
    sys.exit(code)


def register_read_subparsers(subparsers: Any) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    p_read = subparsers.add_parser(
        "read",
        help="全量只读阅读作品（单次加载自动识别图文/视频/长文，支持 --comments-only、--timeout 与 --heartbeat）",
    )
    p_read.add_argument("target", help="作品 aweme_id 或完整 URL（/note/、/video/、/article/、v.douyin.com）")
    p_read.add_argument("--type", dest="kind", choices=["auto", "note", "video", "article"], default="auto", help="显式指定类型（默认 auto 单次加载自动识别）")
    p_read.add_argument("--comments-only", action="store_true", default=False, help="仅快速提取评论，跳过所有翻图与抽帧")
    p_read.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help=f"截图输出目录（默认 {DEFAULT_OUT_DIR}）")
    p_read.add_argument("--quality", type=int, default=82, help="JPEG 质量 40-95（默认 82）")
    p_read.add_argument("--clip", choices=["player", "full"], default="player", help="裁剪模式（默认 player）")
    p_read.add_argument("--frames", type=int, default=0, help="视频固定抽帧数（0=按时长自适应）")
    p_read.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自适应最大帧数（默认 {DEFAULT_MAX_FRAMES}）")
    p_read.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off", help="视频帧拼接总览图网格（auto|2x3|3x3|4x3|off，默认 off）")
    p_read.add_argument("--audio", choices=list(AUDIO_MODES), default="off", help="视频按需单声道音轨提取（off|auto|always，默认 off；auto 仅在无 XHR 字幕时提取）")
    p_read.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC, help=f"单声道音轨最大截取秒数（默认 {DEFAULT_AUDIO_MAX_SEC}）")
    p_read.add_argument("--comments-limit", type=int, default=5, help="热评条数（默认 5）")
    p_read.add_argument("--capture-images", action="store_true", default=False, help="长文模式可选：为内嵌图片逐张截视口图")
    p_read.add_argument("--fixed-names", action="store_true", default=False)
    p_read.add_argument("--clean-before", action="store_true", default=False)
    p_read.add_argument("--no-cleanup", action="store_true", default=False)
    p_read.add_argument("--keep-page", action="store_true", default=False, help="读完不停泊（紧接着要赞/藏/评时使用）")
    p_read.add_argument("--timeout", type=float, default=DEFAULT_READ_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_READ_TIMEOUT)}，0=不限）")
    p_read.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    p_read.add_argument("--lock-wait", type=float, default=60.0)
    p_read.add_argument("--lock-timeout", type=float, default=240.0)
    p_read.add_argument("--no-lock", action="store_true", default=False)
    p_read.set_defaults(fn=cmd_read_subcommand)

    p_comments = subparsers.add_parser(
        "comments",
        help="极速只读评论巡检（零翻图/零抽帧，支持楼中楼 --with-replies / --replies-of 与限评检测）",
    )
    _add_comments_arguments(p_comments)
    p_comments.set_defaults(fn=cmd_comments_subcommand)

    return p_read, p_comments


def register_read_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Backward-compatible alias that registers both `read` and `comments` and returns the `read` parser."""
    p_read, _ = register_read_subparsers(subparsers)
    return p_read


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="只读抖音作品全量阅读、长文解析与快速评论巡检工具（work Tab 隔离 + 停播 + 自动停泊）"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser, default_clip: str) -> None:
        sp.add_argument("target", help="aweme_id 或抖音作品 URL（拒绝 /chat）")
        sp.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录（默认 /tmp/douyin-read）")
        sp.add_argument("--fixed-names", action="store_true", help="复用固定文件名 slide_XX.jpg / frame_XX.jpg / article_XX.jpg")
        sp.add_argument("--clean-before", action="store_true", help="写入前清空输出目录下全部 .jpg")
        sp.add_argument("--no-cleanup", action="store_true", help="禁用默认目录的旧作品自动清理")
        sp.add_argument("--comments-limit", type=int, default=10, help="最多提取前排热评条数（默认 10）")
        sp.add_argument("--quality", type=int, default=82, help="JPEG 截图质量 40-95（默认 82）")
        sp.add_argument("--clip", choices=["full", "player"], default=default_clip, help="截图范围：full=全视口，player=仅播放器区域")
        sp.add_argument("--keep-page", action="store_true", help="调试用：结束后不停泊 work Tab 到 about:blank")
        sp.add_argument("--timeout", type=float, default=DEFAULT_READ_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_READ_TIMEOUT)}，0=不限）")
        sp.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
        sp.add_argument("--lock-wait", type=float, default=60.0, help="自动套 run-with-lock.sh 时的等待秒数（默认 60）")
        sp.add_argument("--lock-timeout", type=float, default=180.0, help="自动套 run-with-lock.sh 时的超时秒数（默认 180）")
        sp.add_argument("--no-lock", action="store_true", help="跳过自动互斥锁包装（仅限已持锁或离线测试）")

    p_note = sub.add_parser("read-note", help="全量只读图文/图集：停播 -> 读 x/y -> 逐张翻完截图 -> 标题/作者/热评")
    add_common(p_note, default_clip="full")

    p_video = sub.add_parser("read-video", help="全量只读视频：读时长/文案/作者 -> 开头/中段/结尾按比例抽帧 -> 热评")
    add_common(p_video, default_clip="full")
    p_video.add_argument("--frames", type=int, default=0, help="显式指定抽帧数（0=按时长自动计算）")
    p_video.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自动抽帧上限（默认 {DEFAULT_MAX_FRAMES}，最高 {HARD_MAX_FRAMES}）")
    p_video.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off", help="视频帧拼接总览图网格（auto|2x3|3x3|4x3|off，默认 off）")
    p_video.add_argument("--audio", choices=list(AUDIO_MODES), default="off", help="视频按需单声道音轨提取（off|auto|always，默认 off；auto 仅在无 XHR 字幕时提取）")
    p_video.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC, help=f"单声道音轨最大截取秒数（默认 {DEFAULT_AUDIO_MAX_SEC}）")

    p_article = sub.add_parser("read-article", help="原生 /article/ 长文阅读：提取标题/作者/发布时间/正文段落/内嵌图片与热评")
    add_common(p_article, default_clip="full")
    p_article.add_argument("--capture-images", action="store_true", default=False, help="可选：为长文内嵌图片截视口图")

    p_auto = sub.add_parser("read", help="单次加载自动判型阅读（支持 --comments-only）")
    add_common(p_auto, default_clip="player")
    p_auto.add_argument("--type", dest="kind", choices=["auto", "note", "video", "article"], default="auto")
    p_auto.add_argument("--comments-only", action="store_true", default=False)
    p_auto.add_argument("--capture-images", action="store_true", default=False)
    p_auto.add_argument("--frames", type=int, default=0)
    p_auto.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES)
    p_auto.add_argument("--storyboard", choices=list(STORYBOARD_MODES), default="off")
    p_auto.add_argument("--audio", choices=list(AUDIO_MODES), default="off")
    p_auto.add_argument("--audio-max-sec", type=int, default=DEFAULT_AUDIO_MAX_SEC)

    p_comments = sub.add_parser("comments", help="极速只读评论巡检（零翻图/零抽帧，支持楼中楼与限评检测）")
    _add_comments_arguments(p_comments)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    cmd_kind_map = {
        "read-note": "note",
        "read-video": "video",
        "read-article": "article",
        "read": getattr(args, "kind", "auto"),
        "comments": "auto",
    }
    kind = cmd_kind_map.get(args.cmd, "auto")
    try:
        resolve_target(args.target, kind)
    except ValueError as e:
        print(json.dumps({
            "ok": False, "type": kind, "error": str(e),
            "read_complete": False, "timed_out": False, "missing": ["invalid_target"],
        }, ensure_ascii=False, indent=2))
        sys.exit(2)

    if not args.no_lock:
        _maybe_reexec_with_lock(
            sys.argv[1:],
            lock_wait=args.lock_wait,
            lock_timeout=args.lock_timeout,
            owner=f"douyin-{args.cmd}",
        )

    try:
        if args.cmd == "read-note":
            result, rc = run_read_note(args)
        elif args.cmd == "read-video":
            result, rc = run_read_video(args)
        elif args.cmd == "read-article":
            result, rc = run_read_article(args)
        elif args.cmd == "comments":
            result, rc = run_comments(args)
        else:
            result, rc = run_read_auto(args)
        result["parked"] = not args.keep_page
        print(json.dumps(cdpmod.sanitize_surrogates(result), ensure_ascii=False, indent=2))
        sys.exit(rc)
    except Exception as e:
        print(json.dumps({
            "ok": False,
            "type": kind,
            "error": str(e),
            "read_complete": False,
            "timed_out": False,
            "missing": ["runtime_error"],
        }, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
