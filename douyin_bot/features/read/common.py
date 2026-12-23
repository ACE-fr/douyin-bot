#!/usr/bin/env python3
"""douyin_bot.features.read.common — Shared constants, budget, lock, URL helpers, NetworkCapture & artifacts."""
from __future__ import annotations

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

import douyin_cdp as cdpmod  # noqa: E402
from douyin_bot.adapters.douyin import endpoints as dy_endpoints
from douyin_bot.js import call_js_asset
from douyin_bot.runtime import network as rt_network
from douyin_bot.runtime import safety as rt_safety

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
NOTE_AWEME_TYPES = dy_endpoints.NOTE_AWEME_TYPES
VIDEO_AWEME_TYPES = dy_endpoints.VIDEO_AWEME_TYPES
ARTICLE_AWEME_TYPES = dy_endpoints.ARTICLE_AWEME_TYPES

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

COMMENT_LIST_REPLY_RE = dy_endpoints.COMMENT_LIST_REPLY_RE
COMMENT_LIST_RE = dy_endpoints.COMMENT_LIST_RE
AWEME_DETAIL_RE = dy_endpoints.AWEME_DETAIL_RE

_get_ancestor_pids = cdpmod.get_ancestor_pids
is_chat_url = cdpmod.is_chat_url
extract_aweme_id = cdpmod.extract_aweme_id
CDPClient = cdpmod.CDPClient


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


def _already_under_lock() -> bool:
    return cdpmod.is_already_under_lock(
        lockfile=DEFAULT_LOCKFILE,
        env_flag="DOUYIN_READ_LOCKED",
    )


def _maybe_reexec_with_lock(argv: List[str], lock_wait: float, lock_timeout: float, owner: str) -> None:
    cdpmod.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_READ_LOCKED",
        lockfile=cdpmod._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default=str(DEFAULT_LOCKFILE)),
        argv=argv,
        entry_script=os.path.abspath(__file__),
        lock_wrapper=LOCK_WRAPPER,
    )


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


def list_page_tabs() -> List[Dict[str, Any]]:
    return cdpmod.list_page_tabs(cdp_http=CDP_HTTP)


def browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdpmod.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def get_work_tab() -> Dict[str, Any]:
    return cdpmod.get_work_tab()


def park_work_and_refocus_chat(cdp: CDPClient, work_target_id: str) -> Dict[str, Any]:
    return cdpmod.park_work_and_refocus_chat(cdp, work_target_id, db_path=STATE_DB)


def _parse_url_query_params(url: str) -> Dict[str, str]:
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        return {k: (v[0] if v else "") for k, v in qs.items()}
    except Exception:
        return {}


def log_safety_event(action: str, detail: str) -> None:
    if not STATE_DB.exists():
        return
    cdpmod.log_safety_pause(action, detail, db_path=STATE_DB)


def _call_js_asset_retry(
    cdp: Any,
    js_name: str,
    args: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 15.0,
    retries: int = 3,
    delay: float = 0.30,
    prefer_eval_for_stub: bool = False,
) -> Any:
    """Invoke `douyin_bot/js/<js_name>` via `call_js_asset` with retry on transient nav errors."""
    last_exc: Optional[Exception] = None
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            return call_js_asset(
                cdp,
                js_name,
                args=args,
                timeout=timeout,
                prefer_eval_for_stub=prefer_eval_for_stub,
            )
        except Exception as e:
            last_exc = e
            if i + 1 < attempts and cdpmod.is_transient_nav_error(e):
                time.sleep(delay)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return None


def _call_js_fn_retry(
    cdp: Any,
    fn_decl: str,
    args: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
    retries: int = 3,
    delay: float = 0.30,
) -> Any:
    """Invoke Runtime.callFunctionOn via cdp.call_js_fn with retry on transient nav errors."""
    last_exc: Optional[Exception] = None
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            return cdp.call_js_fn(fn_decl, args=args, timeout=timeout)
        except Exception as e:
            last_exc = e
            if i + 1 < attempts and cdpmod.is_transient_nav_error(e):
                time.sleep(delay)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return None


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


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


class NetworkCapture(rt_network.CDPNetworkTap):
    """Domain adapter over unified CDPNetworkTap preserving historical read API."""

    def __init__(self) -> None:
        super().__init__(
            routes={
                "detail": AWEME_DETAIL_RE,
                "comment_reply": COMMENT_LIST_REPLY_RE,
                "comment": COMMENT_LIST_RE,
            },
            immediate_fetch=True,
            ignore_non_api_types=True,
            body_timeout=4.0,
        )
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []
        self.comment_list_meta: List[Dict[str, Any]] = []
        self.comment_replies: List[Dict[str, Any]] = []
        self.comment_reply_meta: List[Dict[str, Any]] = []

    def reset(self) -> None:
        self.reset_all()
        self.details.clear()
        self.comment_lists.clear()
        self.comment_list_meta.clear()
        self.comment_replies.clear()
        self.comment_reply_meta.clear()

    def _sync_views(self) -> None:
        if len(self.payloads["detail"]) > len(self.details):
            self.details.extend(self.payloads["detail"][len(self.details):])
        if len(self.payloads["comment"]) > len(self.comment_lists):
            start = len(self.comment_lists)
            recs = self.records["comment"]
            for i in range(start, len(self.payloads["comment"])):
                p = self.payloads["comment"][i]
                rec = recs[i] if i < len(recs) else {}
                url = str(rec.get("url") or "")
                qp = _parse_url_query_params(url)
                self.comment_lists.append(p)
                self.comment_list_meta.append({
                    "url": url,
                    "aweme_id": qp.get("aweme_id", ""),
                    "cursor": qp.get("cursor", ""),
                    "count": qp.get("count", ""),
                })
        if len(self.payloads["comment_reply"]) > len(self.comment_replies):
            start = len(self.comment_replies)
            recs = self.records["comment_reply"]
            for i in range(start, len(self.payloads["comment_reply"])):
                p = self.payloads["comment_reply"][i]
                rec = recs[i] if i < len(recs) else {}
                url = str(rec.get("url") or "")
                qp = _parse_url_query_params(url)
                self.comment_replies.append(p)
                self.comment_reply_meta.append({
                    "url": url,
                    "item_id": qp.get("item_id", ""),
                    "comment_id": qp.get("comment_id", ""),
                    "cursor": qp.get("cursor", ""),
                    "count": qp.get("count", ""),
                })

    def _wrap_cdp(self, cdp: Any) -> Any:
        de = getattr(cdp, "drain_events", None)
        if de is not None and type(de).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            class _Shim:
                def __getattr__(self, k: str) -> Any:
                    return getattr(cdp, k)
                def drain_events(self) -> list:
                    ev = list(getattr(cdp, "events", None) or [])
                    cdp.events = []
                    return ev
            return _Shim()
        return cdp

    def drain(self, cdp: Any) -> int:
        cnt = super().drain(self._wrap_cdp(cdp))
        self._sync_views()
        return cnt

    def collect(self, cdp: Any) -> int:
        cnt = super().collect(self._wrap_cdp(cdp))
        self._sync_views()
        return cnt

    def find_detail(self, aweme_id: str = "") -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            ad = d.get("aweme_detail") if isinstance(d, dict) else None
            if not isinstance(ad, dict):
                continue
            if not aweme_id or str(ad.get("aweme_id", "")) in ("", str(aweme_id)):
                return ad
        return None


def read_and_stop_playback(cdp: Any) -> Dict[str, Any]:
    """Delegate to unified runtime.safety.stop_playback (dual autoplay enum, NO aria-checked trust)."""
    return rt_safety.stop_playback(cdp)


__all__ = [
    "cdpmod",
    "websocket",
    "CDP_HTTP",
    "WORK_PARK_URL",
    "DEFAULT_OUT_DIR",
    "LOCK_WRAPPER",
    "DEFAULT_LOCKFILE",
    "STATE_DB",
    "DEFAULT_MAX_FRAMES",
    "HARD_MAX_FRAMES",
    "AUTO_CLEANUP_KEEP_WORKS",
    "AUTO_CLEANUP_KEEP_DIAGS",
    "AUTO_CLEANUP_MAX_AGE_SEC",
    "AUTO_CLEANUP_MAX_BYTES",
    "CAPTION_MAX_BYTES",
    "CAPTION_FETCH_TIMEOUT",
    "STORYBOARD_TARGET_MAX_BYTES",
    "DEFAULT_AUDIO_MAX_SEC",
    "HARD_MAX_AUDIO_SEC",
    "STORYBOARD_MODES",
    "AUDIO_MODES",
    "DEFAULT_READ_TIMEOUT",
    "DEFAULT_COMMENTS_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "TIMEOUT_CLEANUP_BUFFER",
    "AUTO_DETECT_MAX_WAIT",
    "NOTE_AWEME_TYPES",
    "VIDEO_AWEME_TYPES",
    "ARTICLE_AWEME_TYPES",
    "RESTRICTED_COMMENT_CODES",
    "RESTRICTED_COMMENT_TEXT_RE",
    "ARTICLE_NOISE_LINE_RE",
    "COMMENT_LIST_REPLY_RE",
    "COMMENT_LIST_RE",
    "AWEME_DETAIL_RE",
    "_get_ancestor_pids",
    "is_chat_url",
    "extract_aweme_id",
    "CDPClient",
    "NetworkCapture",
    "read_and_stop_playback",
    "_emit_heartbeat_safe",
    "ReadBudget",
    "_budget_from_args",
    "_already_under_lock",
    "_maybe_reexec_with_lock",
    "infer_url_kind",
    "resolve_target",
    "_detail_indicates_article",
    "classify_work_type",
    "list_page_tabs",
    "browser_cdp_call",
    "get_work_tab",
    "park_work_and_refocus_chat",
    "_parse_url_query_params",
    "log_safety_event",
    "_eval_js_retry",
    "_call_js_fn_retry",
    "_call_js_asset_retry",
    "parse_cn_count_text",
    "check_safety",
    "_list_managed_artifacts",
    "_extract_work_id_from_prefix",
    "_artifact_group_key",
    "prepare_out_dir",
    "_maybe_capture_read_diag",
    "_safe_int",
]
