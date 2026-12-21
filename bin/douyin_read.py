#!/opt/seestars/venv/bin/python
"""
douyin_read.py — 抖音作品全量只读阅读辅助工具（Phase 3）

核心保证：
  1. 双 Tab 隔离：强制在 work Tab 操作，代码层硬拦截对 chat Tab 的非 /chat 导航，
     拒绝在 work Tab 打开 /chat；finally 必然停播、关闭多余非 chat Tab、停泊 work Tab
     至 about:blank 并把前台焦点切回 chat Tab。
  2. 统一互斥锁：默认检测是否已在 run-with-lock.sh 保护下；若直接调用且未传 --no-lock，
     自动经 /opt/seestars/bin/run-with-lock.sh --wait 排队拿锁，既防并发又不自死锁。
  3. 严守零写操作：绝不点赞/评论/收藏/关注/发私信，绝不点主站「一键登录」弹窗；
     检测验证码或掉登立即停手并记录，不硬闯。
  4. 杜绝假装读完：
     - read-note：先读状态再停播防跳，读出总张数 x/y，逐张翻完 1..y 并核验序号与画面，
       缺任何一张或翻不动即 read_complete=false 并写明 missing。
     - read-video：读时长/文案/作者，按时长比例抽帧覆盖开头/中段/结尾（<=20s 3 帧，
       >20s 每多 30s 加 1 帧，默认上限 12 帧），优先浏览器 seek 抽帧并做黑屏检测，
       黑屏/seek 失败自动回退 ffmpeg 直抽，仍缺失即 read_complete=false。
     - 评论提取：优先消费评论列表 XHR，兜底仅读取可见 [data-e2e="comment-list"] 容器，
       严格排除评论输入框。

退出码：
  0  - 读取完整（read_complete=true）
  1  - 运行时 / CDP 异常
  2  - 参数错误或拒绝非法目标（如 /chat URL）
  3  - 触发验证码或登录失效（立即停手）
  4  - 读取不完整（read_complete=false，详见 JSON 的 missing 字段）
  75 - 等待互斥锁超时（由 run-with-lock.sh --wait 返回）
"""

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import random
import websocket

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))
import douyin_cdp as cdpmod  # noqa: E402

CDP_HTTP = "http://127.0.0.1:9222"
WORK_PARK_URL = "about:blank"
DEFAULT_OUT_DIR = Path("/tmp/douyin-read")
LOCK_WRAPPER = "/opt/seestars/bin/run-with-lock.sh"
DEFAULT_LOCKFILE = "/var/lib/seestars/patrol.lock"
STATE_DB = Path("/var/lib/seestars/state.db")

DEFAULT_MAX_FRAMES = 12
HARD_MAX_FRAMES = 20
AUTO_CLEANUP_KEEP_WORKS = 5
AUTO_CLEANUP_MAX_AGE_SEC = 24 * 3600
AUTO_CLEANUP_MAX_BYTES = 30 * 1024 * 1024


# ---------------------------------------------------------------------------
# Lock re-entrancy & auto-wrapping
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
            ppid = int(fields[1])
            pid = ppid
        except Exception:
            break
    return pids


def _already_under_lock() -> bool:
    if os.environ.get("DOUYIN_READ_LOCKED") == "1":
        return True
    lockfile = os.environ.get("SEESTARS_LOCKFILE", DEFAULT_LOCKFILE)
    meta_path = Path(f"{lockfile}.meta")
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        holder_pid = int(meta.get("pid", -1))
        return holder_pid in _get_ancestor_pids()
    except Exception:
        return False


def _maybe_reexec_with_lock(argv: List[str], lock_wait: float, lock_timeout: float, owner: str) -> None:
    if _already_under_lock():
        return
    if not os.path.exists(LOCK_WRAPPER):
        return
    env = os.environ.copy()
    env["DOUYIN_READ_LOCKED"] = "1"
    cmd = [
        LOCK_WRAPPER,
        "--wait", str(lock_wait),
        "--timeout", str(lock_timeout),
        "--owner", owner,
        "--",
        sys.executable,
        os.path.abspath(__file__),
        *argv,
    ]
    os.execve(LOCK_WRAPPER, cmd, env)


# ---------------------------------------------------------------------------
# URL & aweme_id helpers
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


def resolve_target(target: str, kind: str) -> Tuple[str, Optional[str]]:
    raw = target.strip()
    if is_chat_url(raw):
        raise ValueError("refused_chat_url_on_work_tab")
    if re.fullmatch(r"\d{10,25}", raw):
        return f"https://www.douyin.com/{kind}/{raw}", raw
    if not raw.startswith(("http://", "https://")):
        raise ValueError(f"invalid_target:{raw}")
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if not (host == "douyin.com" or host.endswith(".douyin.com")):
        raise ValueError(f"non_douyin_url:{raw}")
    aweme_id = extract_aweme_id(raw)
    # Normalize modal_id or alternate path to canonical /note/ or /video/ when id is known
    if aweme_id and host != "v.douyin.com":
        return f"https://www.douyin.com/{kind}/{aweme_id}", aweme_id
    return raw, aweme_id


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

    def click_point(self, x: float, y: float) -> None:
        jx = max(0.0, float(x) + random.uniform(-1.8, 1.8))
        jy = max(0.0, float(y) + random.uniform(-1.5, 1.5))
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, jx - 8.0), "y": max(0.0, jy - 5.0)})
        time.sleep(random.uniform(0.03, 0.06))
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
        time.sleep(random.uniform(0.03, 0.06))
        self.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": jx, "y": jy, "button": "left", "clickCount": 1
        })
        time.sleep(random.uniform(0.03, 0.06))
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": jx, "y": jy, "button": "left", "clickCount": 1
        })

    def press_key(self, key: str, code: str, key_code: int) -> None:
        self.call("Input.dispatchKeyEvent", {
            "type": "keyDown", "key": key, "code": code,
            "windowsVirtualKeyCode": key_code, "nativeVirtualKeyCode": key_code,
        })
        time.sleep(0.04)
        self.call("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key, "code": code,
            "windowsVirtualKeyCode": key_code, "nativeVirtualKeyCode": key_code,
        })

    def capture_jpeg(self, out_path: Path, quality: int = 82, clip: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"format": "jpeg", "quality": max(40, min(95, quality))}
        if clip:
            params["clip"] = {
                "x": float(clip["x"]),
                "y": float(clip["y"]),
                "width": float(clip["width"]),
                "height": float(clip["height"]),
                "scale": 1.0,
            }
        res = self.call("Page.captureScreenshot", params, timeout=15.0)
        data = base64.b64decode(res["data"])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out_path)
        return {
            "screenshot_path": str(out_path),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()[:16],
        }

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
    # Close any stray extra non-chat tabs so total tabs stay <= 2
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
    # Refocus chat Tab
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
# Passive XHR Capture (detail & comment list)
# ---------------------------------------------------------------------------

class NetworkCapture:
    def __init__(self) -> None:
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []

    def reset(self) -> None:
        self.pending.clear()
        self.finished.clear()
        self.fetched.clear()
        self.details.clear()
        self.comment_lists.clear()

    def drain(self, cdp: CDPClient) -> None:
        while cdp.events:
            ev = cdp.events.pop(0)
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = resp.get("status", 0)
                if rid and status == 200:
                    if "/aweme/v1/web/aweme/detail" in url:
                        self.pending[rid] = {"kind": "detail", "url": url}
                    elif "/aweme/v1/web/comment/list" in url:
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
                if meta["kind"] == "detail":
                    self.details.append(payload)
                elif meta["kind"] == "comment":
                    self.comment_lists.append(payload)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Safety / Captcha / Login Check + Event Logging
# ---------------------------------------------------------------------------

def log_safety_event(action: str, detail: str) -> None:
    if not STATE_DB.exists():
        return
    try:
        con = sqlite3.connect(str(STATE_DB), timeout=5)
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

    # 1. Disable autoplay ONLY if explicitly observed ON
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
        # Wait for xgplayer React state to reflect pause event (avoids toggling back to play!)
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

def prepare_out_dir(
    out_dir: Path,
    work_prefix: str,
    fixed_names: bool = False,
    clean_before: bool = False,
    no_cleanup: bool = False,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    removed = 0
    if clean_before:
        for f in out_dir.glob("*.jpg"):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    elif fixed_names:
        pattern = "slide_*.jpg" if work_prefix.startswith("note_") else "frame_*.jpg"
        for f in out_dir.glob(pattern):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass
    else:
        # Remove stale files from earlier runs of this exact work_prefix
        for f in out_dir.glob(f"{work_prefix}_*.jpg"):
            try:
                f.unlink()
                removed += 1
            except Exception:
                pass

    # Bounded LRU/TTL pruning on default /tmp/douyin-read/
    pruned = 0
    if not no_cleanup and out_dir.resolve() == DEFAULT_OUT_DIR.resolve():
        now = time.time()
        all_jpgs = list(out_dir.glob("*.jpg"))
        # 1. Remove files older than 24h
        for f in list(all_jpgs):
            try:
                if now - f.stat().st_mtime > AUTO_CLEANUP_MAX_AGE_SEC:
                    f.unlink()
                    all_jpgs.remove(f)
                    pruned += 1
            except Exception:
                pass
        # 2. Keep at most AUTO_CLEANUP_KEEP_WORKS - 1 existing distinct work prefixes before writing current
        groups: Dict[str, List[Path]] = {}
        for f in all_jpgs:
            m = re.match(r"^((?:note|video)_\d+)_\d+\.jpg$", f.name)
            key = m.group(1) if m else f.name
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
        # 3. Enforce max byte cap
        rem_files = sorted(
            (f for f in out_dir.glob("*.jpg") if f.exists()),
            key=lambda p: p.stat().st_mtime,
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


# ---------------------------------------------------------------------------
# Comment Extraction (XHR primary + visible comment-list DOM fallback)
# ---------------------------------------------------------------------------

def extract_hot_comments(
    cdp: CDPClient,
    net: NetworkCapture,
    aweme_id: str,
    limit: int = 10,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    net.collect(cdp)

    # First read visible DOM comment-list (strictly excluding input boxes!)
    dom_res = cdp.eval_js(f"""(() => {{
        const limit = {int(limit)};
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {{
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
        }});
        if (!lists.length) return {{found_visible_list: false, items: [], empty_hint: false}};
        const list = lists[0];
        const txtAll = (list.innerText || '');
        const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(txtAll);
        const allItems = [...list.querySelectorAll('[data-e2e="comment-item"]')];
        // Filter to top-level comment items and strictly exclude any composer/input subtree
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
            const clone = it.cloneNode(true);
            // Strip nested child comment-items and input containers
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|收起|留下你的精彩评论吧)$/.test(l));
            if (!cleaned.length) continue;
            const author = cleaned[0].slice(0, 60);
            const rest = cleaned.slice(1).join(' ').slice(0, 260);
            parsed.push({{author, text: rest || cleaned[0].slice(0, 260), source: 'dom'}});
        }}
        return {{
            found_visible_list: true,
            total_dom_items: topItems.length,
            empty_hint: emptyHint,
            items: parsed,
        }};
    }})()""") or {}

    # Prefer structured comments from /aweme/v1/web/comment/list/ XHR matching aweme_id
    # Iterate in reverse so the latest response (e.g. after clicking comment tab) takes precedence
    xhr_comments: List[Dict[str, Any]] = []
    seen_cids = set()
    xhr_total: Optional[int] = None
    matched_payloads = []
    for payload in net.comment_lists:
        cs = payload.get("comments") or []
        if not cs:
            if payload.get("status_code") == 0 and payload.get("total") == 0:
                matched_payloads.append(payload)
            continue
        if any(str(c.get("aweme_id", "")) == str(aweme_id) for c in cs):
            matched_payloads.append(payload)

    # If multiple payloads matched for the same aweme_id, choose the one whose top comment aligns
    # best with visible DOM (handles preview vs hot-sorted comment tab responses), else latest.
    dom_first_text = ""
    if dom_res.get("items"):
        dom_first_text = (dom_res["items"][0].get("author") or "") + " " + (dom_res["items"][0].get("text") or "")

    ordered_payloads = list(reversed(matched_payloads))
    if len(ordered_payloads) > 1 and dom_first_text:
        def _align_score(pl: Dict[str, Any]) -> int:
            cs = pl.get("comments") or []
            if not cs:
                return 0
            score = 0
            for c in cs[:3]:
                nick = ((c.get("user") or {}).get("nickname") or "").strip()
                txt = (c.get("text") or "").strip()[:12]
                if nick and nick[:4] in dom_first_text:
                    score += 2
                if txt and txt in dom_first_text:
                    score += 3
            return score
        ordered_payloads.sort(key=_align_score, reverse=True)

    for pl in ordered_payloads:
        if xhr_total is None and isinstance(pl.get("total"), int):
            xhr_total = pl["total"]
        for c in (pl.get("comments") or []):
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "")
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
            user = c.get("user") or {}
            text = (c.get("text") or "").strip()
            if not text and c.get("sticker"):
                text = "[表情包]"
            elif not text and c.get("image_list"):
                text = "[图片评论]"
            xhr_comments.append({
                "author": (user.get("nickname") or "").strip(),
                "text": text[:300],
                "digg_count": int(c.get("digg_count") or 0),
                "ip_label": (c.get("ip_label") or "").strip(),
                "reply_count": int(c.get("reply_comment_total") or 0),
                "cid": cid,
            })
            if len(xhr_comments) >= limit:
                break
        if len(xhr_comments) >= limit:
            break

    if xhr_comments:
        return xhr_comments[:limit], {
            "source": "xhr",
            "xhr_total": xhr_total,
            "dom_visible_list": bool(dom_res.get("found_visible_list")),
            "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        }

    dom_items = [
        {"author": it["author"], "text": it["text"], "digg_count": None, "ip_label": "", "reply_count": None, "cid": ""}
        for it in (dom_res.get("items") or [])[:limit]
    ]
    return dom_items, {
        "source": "dom" if dom_items else ("empty" if dom_res.get("empty_hint") or xhr_total == 0 else "none"),
        "xhr_total": xhr_total,
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
    }


# ---------------------------------------------------------------------------
# Note Reader (read-note)
# ---------------------------------------------------------------------------

def _get_note_carousel_state(cdp: CDPClient) -> Dict[str, Any]:
    return cdp.eval_js("""(() => {
        const pc = document.querySelector('[data-e2e="player-container"]');
        if (!pc) return {has_pc: false};
        const pcRect = pc.getBoundingClientRect();

        // 1. Locate x/y counter pill inside player-container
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

        // 2. Inspect visible active image(s) inside player-container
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
        // Prefer foreground image (usually has className, smaller/aspect-fitted vs full bg)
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
    deadline = time.time() + timeout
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

    # Strategy 1: Trusted CDP mouse click on the arrow button inside counter pill
    if arrow_rect and arrow_rect[2] > 4 and arrow_rect[3] > 4:
        cx = arrow_rect[0] + arrow_rect[2] / 2.0
        cy = arrow_rect[1] + arrow_rect[3] / 2.0
        cdp.click_point(cx, cy)
        ok, st = _poll_changed(1.2)
        if ok:
            return True, f"cdp_click_{direction}", st

    # Re-check once right before Strategy 2 to avoid double-flipping a slow Strategy 1 render
    st_mid = _get_note_carousel_state(cdp)
    if (st_mid.get("counter") or {}).get("cur") not in (None, cur_before):
        return True, f"cdp_click_late_{direction}", st_mid

    # Strategy 2: JS click directly on the arrow DOM element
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

    # Strategy 3: Keyboard ArrowRight / ArrowLeft (blur any focused input first)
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
    # First check if there is a visible '展开' inside the right description area (not near login/comment)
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

        // Right panel description sits directly below [data-e2e="user-info"]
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
        // Check if description visually truncated with visible 展开 button inside descContainer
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
    # Clean trailing publish-time & 展开/收起 UI artifacts cleanly while preserving full body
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
        "title": title_text,
        "author": (meta.get("author") or "").strip(),
        "publish_time": publish_time,
    }


def _open_note_comments_tab(cdp: CDPClient, net: NetworkCapture) -> Dict[str, Any]:
    res = cdp.eval_js("""(() => {
        const root = document.querySelector('[data-e2e="note-detail"]') || document;
        const cands = [...root.querySelectorAll('div,span,button')].filter(el => {
            if (el.children.length > 0) return false;
            const t = (el.textContent || '').trim();
            if (!/^评论(\\s*\\(\\d+\\)|\\s*\\d+)?$/.test(t)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        if (!cands.length) return {clicked: false, reason: 'tab_not_found'};
        // Prefer candidate whose parent also contains '相关推荐'
        let pick = cands.find(el => {
            const p = el.parentElement;
            return p && (p.innerText || '').includes('相关推荐');
        }) || cands[0];
        pick.click();
        return {clicked: true, label: (pick.textContent || '').trim()};
    })()""") or {}

    if res.get("clicked"):
        deadline = time.time() + 3.5
        while time.time() < deadline:
            cdp.pump_events(0.25)
            net.collect(cdp)
            vis_count = cdp.eval_js("""(() => {
                const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                if (!lists.length) return -1;
                const items = lists[0].querySelectorAll('[data-e2e="comment-item"]').length;
                const empty = /暂时没有更多评论|暂无评论|抢首评/.test(lists[0].innerText || '');
                return items > 0 ? items : (empty ? 0 : -1);
            })()""")
            if isinstance(vis_count, int) and vis_count >= 0:
                res["visible_comment_count"] = vis_count
                break
    return res


def run_read_note(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    try:
        target_url, expected_id = resolve_target(args.target, "note")
    except ValueError as e:
        return {"ok": False, "type": "note", "error": str(e), "read_complete": False, "missing": ["invalid_target"]}, 2

    out_dir = Path(args.out_dir)
    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    park_info: Dict[str, Any] = {"parked": False}
    try:
        cdp.call("Network.enable")
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for player-container hydration (images + controls)
        hydrated = False
        deadline = time.time() + 14.0
        while time.time() < deadline:
            cdp.pump_events(0.25)
            net.drain(cdp)
            ready = cdp.eval_js("""(() => {
                const pc = document.querySelector('[data-e2e="player-container"]');
                if (!pc) return false;
                const hasImg = [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100);
                const hasCtrl = Boolean(pc.querySelector('xg-icon.xgplayer-play'));
                return hasImg && hasCtrl;
            })()""")
            if ready:
                hydrated = True
                break
            # Fast-abort if captcha or unavailable appeared early
            if time.time() - t0 > 3.0:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break

        time.sleep(0.5)
        net.collect(cdp)

        safety = check_safety(cdp)
        actual_url = safety["url"] or target_url
        actual_id = extract_aweme_id(actual_url) or expected_id or ""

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
                "missing": [err],
                "captcha_detected": safety["captcha_detected"],
                "login_expired": safety["login_expired"],
                "error": err,
                "parked": not args.keep_page,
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
                "missing": ["work_unavailable"],
                "captcha_detected": False,
                "error": "work_unavailable",
                "parked": not args.keep_page,
            }, 4

        # Check URL drift or redirect to /video/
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
                "missing": ["url_drifted"],
                "drifted": True,
                "captcha_detected": False,
                "error": "url_drifted",
                "parked": not args.keep_page,
            }, 4

        if "/video/" in actual_url and "/note/" not in actual_url:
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
                "missing": ["redirected_to_video"],
                "captcha_detected": False,
                "error": "redirected_to_video_use_read_video",
                "parked": not args.keep_page,
            }, 4

        # Step 1: Read playback state FIRST, then pause & prevent auto-advance
        playback_info = read_and_stop_playback(cdp)
        # Re-check after short settle in case late media-canplay restarted playback
        time.sleep(0.4)
        st_check = _get_note_carousel_state(cdp)
        time.sleep(0.45)
        st_check2 = _get_note_carousel_state(cdp)
        c1 = (st_check.get("counter") or {}).get("cur")
        c2 = (st_check2.get("counter") or {}).get("cur")
        if c1 and c2 and c1 != c2:
            playback_info["auto_advance_retry"] = read_and_stop_playback(cdp)

        cleanup_info = prepare_out_dir(
            out_dir,
            work_prefix=f"note_{actual_id or 'unknown'}",
            fixed_names=args.fixed_names,
            clean_before=args.clean_before,
            no_cleanup=args.no_cleanup,
        )

        # Step 2: Determine image_count (x/y)
        state = _wait_slide_settled(cdp, timeout=2.5)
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
                "missing": ["image_count_unreadable"],
                "captcha_detected": False,
                "drifted": False,
                "parked": not args.keep_page,
                "meta": {"hydrated": hydrated, "playback": playback_info},
            }, 4

        # Step 3: If page auto-advanced past slide 1 before pausing, rewind back to slide 1
        rewind_steps = 0
        if not single_image_mode and cur > 1 and total > 1:
            for _ in range(total + 1):
                if cur == 1:
                    break
                moved, _, st_after = _flip_note_slide(cdp, "prev", cur)
                rewind_steps += 1
                if not moved:
                    break
                c_after = st_after.get("counter") or {}
                cur = int(c_after.get("cur") or cur)
            state = _wait_slide_settled(cdp, expected_cur=cur, timeout=2.0)

        # Step 4: Walk & screenshot every slide 1..total with strict index verification
        captured: Dict[int, Dict[str, Any]] = {}
        flip_log: List[Dict[str, Any]] = []
        consecutive_stuck = 0
        max_steps = max(2, total * 2 + 2)

        for step in range(max_steps):
            # Guard URL drift & captcha on every step
            cur_url = cdp.eval_js("location.href") or ""
            if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
                drifted = True
                break

            state = _wait_slide_settled(cdp, timeout=2.0)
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
                fname = f"slide_{cur_idx:02d}.jpg" if args.fixed_names else f"note_{actual_id}_{cur_idx:02d}.jpg"
                shot_clip = state.get("pc_rect") if args.clip == "player" else None
                shot = cdp.capture_jpeg(out_dir / fname, quality=args.quality, clip=shot_clip)
                active_img = state.get("active_img") or {}
                captured[cur_idx] = {
                    "index": cur_idx,
                    "screenshot_path": shot["screenshot_path"],
                    "bytes": shot["bytes"],
                    "sha256": shot["sha256"],
                    "image_url": (active_img.get("src") or "")[:180],
                    "natural_size": [active_img.get("natW", 0), active_img.get("natH", 0)],
                }

            if len(captured) >= total:
                break

            if single_image_mode:
                break

            # Choose direction toward remaining uncaptured indices
            remaining = [i for i in range(1, total + 1) if i not in captured]
            want_next = any(i > cur_idx for i in remaining)
            direction = "next" if want_next else "prev"
            moved, method, st_after = _flip_note_slide(cdp, direction, cur_idx)
            new_cur = int(((st_after.get("counter") or {}).get("cur")) or cur_idx)
            flip_log.append({"from": cur_idx, "dir": direction, "moved": moved, "to": new_cur, "method": method})
            if not moved:
                # Try opposite direction once (handles non-wrapping carousel at ends)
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
        tab_info = _open_note_comments_tab(cdp, net)
        hot_comments, comments_meta = extract_hot_comments(cdp, net, actual_id, limit=args.comments_limit)

        # Post-read safety check (catch late captcha)
        post_safety = check_safety(cdp)
        if post_safety["captcha_detected"]:
            log_safety_event("captcha_detected", f"read-note-post url={actual_url}")

        # Step 6: Strict completeness validation (never fake read_complete!)
        images_sorted = [captured[i] for i in sorted(captured.keys())]
        missing: List[Any] = [i for i in range(1, total + 1) if i not in captured]
        warnings: List[str] = []

        # Validate non-empty files and distinct screenshots across slides
        for img_entry in images_sorted:
            if img_entry["bytes"] < 2048:
                missing.append(f"slide_{img_entry['index']}_corrupt_screenshot")
        if total > 1 and len(images_sorted) == total:
            unique_hashes = {x["sha256"] for x in images_sorted}
            if len(unique_hashes) < len(images_sorted):
                warnings.append("duplicate_screenshot_hash_detected")
                # Find which indices duplicated an earlier hash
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

        read_complete = (
            total >= 1
            and len(images_sorted) == total
            and len(missing) == 0
            and not drifted
            and not post_safety["captcha_detected"]
        )

        result = {
            "ok": read_complete,
            "aweme_id": actual_id,
            "type": "note",
            "url": actual_url,
            "title": meta["title"],
            "author": meta["author"],
            "image_count": total,
            "images": images_sorted,
            "hot_comments": hot_comments,
            "read_complete": read_complete,
            "missing": missing,
            "captcha_detected": post_safety["captcha_detected"],
            "drifted": drifted,
            "out_dir": str(out_dir),
            "meta": {
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "hydrated": hydrated,
                "single_image_mode": single_image_mode,
                "rewind_steps": rewind_steps,
                "clip_mode": args.clip,
                "publish_time": meta["publish_time"],
                "playback": playback_info,
                "flip_log": flip_log,
                "comments_tab": tab_info,
                "comments_meta": comments_meta,
                "cleanup": cleanup_info,
                "warnings": warnings,
            },
        }
        exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
        return result, exit_code
    finally:
        if not args.keep_page:
            park_info = park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()
        # Note: park_info attached by wrapper below if needed


# ---------------------------------------------------------------------------
# Video Reader (read-video)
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

            // Detect stale browser surface after far seek (common near unbuffered end of MSE/long videos)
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
        timeout=14.0,
    ) or {"ok": False, "reason": "eval_none"}


def _ffmpeg_extract_frame(
    play_urls: List[str],
    ts: float,
    out_path: Path,
    user_agent: str,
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
            proc = subprocess.run(cmd, timeout=18, capture_output=True)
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
        # Prefer H.264 streams first (fastest, widest compatibility), then play_addr, then any H.265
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


def run_read_video(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    try:
        target_url, expected_id = resolve_target(args.target, "video")
    except ValueError as e:
        return {"ok": False, "type": "video", "error": str(e), "read_complete": False, "missing": ["invalid_target"]}, 2

    out_dir = Path(args.out_dir)
    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = NetworkCapture()
    try:
        cdp.call("Network.enable")
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for video metadata / readyState >= 2 or aweme/detail XHR
        ready = False
        deadline = time.time() + 14.0
        while time.time() < deadline:
            cdp.pump_events(0.25)
            net.collect(cdp)
            v_ok = cdp.eval_js("""(() => {
                const v = [...document.querySelectorAll('video')].find(x => x.getBoundingClientRect().width > 100);
                return Boolean(v && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 2);
            })()""")
            if v_ok:
                ready = True
                break
            if time.time() - t0 > 3.0:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break

        time.sleep(0.5)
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
                "missing": [err],
                "captcha_detected": safety["captcha_detected"],
                "login_expired": safety["login_expired"],
                "error": err,
                "parked": not args.keep_page,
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
                "missing": ["work_unavailable"],
                "captcha_detected": False,
                "error": "work_unavailable",
                "parked": not args.keep_page,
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
                "missing": ["url_drifted"],
                "drifted": True,
                "captcha_detected": False,
                "error": "url_drifted",
                "parked": not args.keep_page,
            }, 4

        if "/note/" in actual_url:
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
                "missing": ["redirected_to_note"],
                "captcha_detected": False,
                "error": "redirected_to_note_use_read_note",
                "parked": not args.keep_page,
            }, 4

        # Step 1: Read playback & autoplay state first, then pause & disable autoplay
        playback_info = read_and_stop_playback(cdp)

        # Match aweme/detail XHR if captured
        detail_obj: Optional[Dict[str, Any]] = None
        for d in reversed(net.details):
            ad = d.get("aweme_detail")
            if ad and (not actual_id or str(ad.get("aweme_id", "")) == str(actual_id)):
                detail_obj = ad
                break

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

        title = ""
        if detail_obj and (detail_obj.get("desc") or "").strip():
            title = detail_obj["desc"].strip()
        elif (dom_video.get("desc") or "").strip():
            title = dom_video["desc"].strip()
        else:
            title = re.sub(r"\s*-\s*抖音\s*$", "", dom_video.get("page_title") or "").strip()

        author = ""
        if detail_obj and ((detail_obj.get("author") or {}).get("nickname") or "").strip():
            author = detail_obj["author"]["nickname"].strip()
        else:
            author = (dom_video.get("author") or "").strip()

        play_urls = _collect_play_urls(detail_obj, dom_video)
        user_agent = dom_video.get("ua") or "Mozilla/5.0"

        cleanup_info = prepare_out_dir(
            out_dir,
            work_prefix=f"video_{actual_id or 'unknown'}",
            fixed_names=args.fixed_names,
            clean_before=args.clean_before,
            no_cleanup=args.no_cleanup,
        )

        # Step 2: Plan & extract frames covering start / middle / end
        frames: List[Dict[str, Any]] = []
        missing: List[Any] = []
        frame_policy: Dict[str, Any] = {}
        ffmpeg_fallback_used = 0

        if duration <= 0:
            missing.append("duration_unknown")
        else:
            plan, frame_policy = plan_video_timestamps(
                duration,
                explicit_frames=args.frames,
                max_frames=args.max_frames,
            )
            cdpmod.reset_page_scroll_top(cdp)
            time.sleep(0.15)
            cdp.bring_to_front()

            prev_grid: Optional[List[int]] = None
            for item in plan:
                # Guard drift on every frame
                cur_url = cdp.eval_js("location.href") or ""
                if expected_id and extract_aweme_id(cur_url) not in (None, expected_id):
                    drifted = True
                    missing.append(f"frame_{item['index']}@{item['timestamp_sec']}s_drifted")
                    break

                fname = (
                    f"frame_{item['index']:02d}.jpg"
                    if args.fixed_names
                    else f"video_{actual_id}_{item['index']:02d}.jpg"
                )
                out_path = out_dir / fname

                seek_res = _browser_seek_and_check(cdp, item["timestamp_sec"], prev_grid=prev_grid)
                luma = seek_res.get("luma_mean")
                nz = seek_res.get("non_zero_pct")
                looks_black = (luma is not None and nz is not None and luma < 3.0 and nz < 2.0)
                stale_frame = bool(seek_res.get("stale_frame"))

                frame_entry: Optional[Dict[str, Any]] = None
                if seek_res.get("ok") and not looks_black and not stale_frame:
                    shot_clip = seek_res.get("rect") if args.clip == "player" else None
                    shot = cdp.capture_jpeg(out_path, quality=args.quality, clip=shot_clip)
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

                # Fallback to ffmpeg if browser seek failed, rendered black, or froze on stale frame
                if frame_entry is None and play_urls:
                    ff = _ffmpeg_extract_frame(play_urls, item["timestamp_sec"], out_path, user_agent)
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

                # Last resort for truly static videos without direct play_urls (blob-only MSE)
                if frame_entry is None and seek_res.get("ok") and not looks_black and stale_frame:
                    shot_clip = seek_res.get("rect") if args.clip == "player" else None
                    shot = cdp.capture_jpeg(out_path, quality=args.quality, clip=shot_clip)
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

        # Step 3: Scroll real scroll container (.route-scroll-container / #comment-input-container) to hydrate comments
        cdpmod.scroll_to_comment_section(cdp)
        deadline_c = time.time() + 3.5
        while time.time() < deadline_c:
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

        hot_comments, comments_meta = extract_hot_comments(cdp, net, actual_id, limit=args.comments_limit)

        post_safety = check_safety(cdp)
        if post_safety["captcha_detected"]:
            log_safety_event("captcha_detected", f"read-video-post url={actual_url}")
            missing.append("captcha_detected")
        if drifted:
            missing.append("url_drifted_mid_read")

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
        )

        result = {
            "ok": read_complete,
            "aweme_id": actual_id,
            "type": "video",
            "url": actual_url,
            "title": title,
            "author": author,
            "duration": duration,
            "frame_count": len(frames),
            "frame_policy": frame_policy,
            "frames": frames,
            "hot_comments": hot_comments,
            "read_complete": read_complete,
            "missing": missing,
            "captcha_detected": post_safety["captcha_detected"],
            "drifted": drifted,
            "out_dir": str(out_dir),
            "meta": {
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "video_ready": ready,
                "resolution": [dom_video.get("vw", 0), dom_video.get("vh", 0)],
                "clip_mode": args.clip,
                "play_urls_found": len(play_urls),
                "ffmpeg_fallback_used": ffmpeg_fallback_used,
                "playback": playback_info,
                "comments_meta": comments_meta,
                "cleanup": cleanup_info,
            },
        }
        exit_code = 3 if post_safety["captcha_detected"] else (0 if read_complete else 4)
        return result, exit_code
    finally:
        if not args.keep_page:
            park_work_and_refocus_chat(cdp, work_tab.get("id", ""))
        cdp.close()


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="只读抖音作品全量阅读辅助工具（work Tab 隔离 + 停播 + 全图/抽帧 + 热评 + 自动停泊）"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser, default_clip: str) -> None:
        sp.add_argument("target", help="aweme_id 或抖音作品 URL（拒绝 /chat）")
        sp.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录（默认 /tmp/douyin-read）")
        sp.add_argument("--fixed-names", action="store_true", help="复用固定文件名 slide_XX.jpg / frame_XX.jpg")
        sp.add_argument("--clean-before", action="store_true", help="写入前清空输出目录下全部 .jpg")
        sp.add_argument("--no-cleanup", action="store_true", help="禁用默认目录的旧作品自动清理")
        sp.add_argument("--comments-limit", type=int, default=10, help="最多提取前排热评条数（默认 10）")
        sp.add_argument("--quality", type=int, default=82, help="JPEG 截图质量 40-95（默认 82）")
        sp.add_argument("--clip", choices=["full", "player"], default=default_clip, help="截图范围：full=全视口，player=仅播放器区域")
        sp.add_argument("--keep-page", action="store_true", help="调试用：结束后不停泊 work Tab 到 about:blank")
        sp.add_argument("--lock-wait", type=float, default=60.0, help="自动套 run-with-lock.sh 时的等待秒数（默认 60）")
        sp.add_argument("--lock-timeout", type=float, default=180.0, help="自动套 run-with-lock.sh 时的超时秒数（默认 180）")
        sp.add_argument("--no-lock", action="store_true", help="跳过自动互斥锁包装（仅限已持锁或离线测试）")

    p_note = sub.add_parser("read-note", help="全量只读图文/图集：停播 -> 读 x/y -> 逐张翻完截图 -> 标题/作者/热评")
    add_common(p_note, default_clip="full")

    p_video = sub.add_parser("read-video", help="全量只读视频：读时长/文案/作者 -> 开头/中段/结尾按比例抽帧 -> 热评")
    add_common(p_video, default_clip="full")
    p_video.add_argument("--frames", type=int, default=0, help="显式指定抽帧数（0=按时长自动计算）")
    p_video.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自动抽帧上限（默认 {DEFAULT_MAX_FRAMES}，最高 {HARD_MAX_FRAMES}）")

    return p


def run_read_auto(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    """Auto-detect note vs video and dispatch cleanly (single entry point for `douyin-ctl.py read`)."""
    raw = str(args.target or "").strip()
    kind = getattr(args, "kind", "auto")
    if kind == "note":
        return run_read_note(args)
    if kind == "video":
        return run_read_video(args)
    if "/note/" in raw or "/slides/" in raw:
        return run_read_note(args)
    res, code = run_read_video(args)
    if not res.get("ok") and any(seg in str(res.get("url") or "") for seg in ("/note/", "/slides/", "/article/")):
        args2 = argparse.Namespace(**vars(args))
        args2.target = res["url"]
        args2.clip = getattr(args, "clip", "player")
        return run_read_note(args2)
    return res, code


def cmd_read_subcommand(args: argparse.Namespace) -> None:
    if not getattr(args, "no_lock", False):
        cdpmod.ensure_locked(
            owner="read",
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 240.0)),
        )
    res, code = run_read_auto(args)
    print(json.dumps(cdpmod.sanitize_surrogates(res), ensure_ascii=False))
    sys.exit(code)


def register_read_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "read",
        help="全量只读阅读作品（自动识别图文/视频，work Tab + 停播 + 全图/抽帧 + 热评 + 自动停泊）",
    )
    p.add_argument("target", help="作品 aweme_id 或完整 URL（/note/、/video/、v.douyin.com）")
    p.add_argument("--type", dest="kind", choices=["auto", "note", "video"], default="auto", help="显式指定类型（默认 auto 自动识别）")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help=f"截图输出目录（默认 {DEFAULT_OUT_DIR}）")
    p.add_argument("--quality", type=int, default=82, help="JPEG 质量 40-95（默认 82）")
    p.add_argument("--clip", choices=["player", "full"], default="player", help="裁剪模式（默认 player）")
    p.add_argument("--frames", type=int, default=0, help="视频固定抽帧数（0=按时长自适应）")
    p.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES, help=f"自适应最大帧数（默认 {DEFAULT_MAX_FRAMES}）")
    p.add_argument("--comments-limit", type=int, default=5, help="热评条数（默认 5）")
    p.add_argument("--fixed-names", action="store_true", default=False)
    p.add_argument("--clean-before", action="store_true", default=False)
    p.add_argument("--no-cleanup", action="store_true", default=False)
    p.add_argument("--keep-page", action="store_true", default=False, help="读完不停泊（紧接着要赞/藏/评时使用）")
    p.add_argument("--lock-wait", type=float, default=60.0)
    p.add_argument("--lock-timeout", type=float, default=240.0)
    p.add_argument("--no-lock", action="store_true", default=False)
    p.set_defaults(fn=cmd_read_subcommand)
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Validate target before taking lock (fast-fail on /chat or malformed URL)
    kind = "note" if args.cmd == "read-note" else "video"
    try:
        resolve_target(args.target, kind)
    except ValueError as e:
        print(json.dumps({
            "ok": False, "type": kind, "error": str(e),
            "read_complete": False, "missing": ["invalid_target"],
        }, ensure_ascii=False, indent=2))
        sys.exit(2)

    if not args.no_lock:
        _maybe_reexec_with_lock(
            sys.argv[1:],
            lock_wait=args.lock_wait,
            lock_timeout=args.lock_timeout,
            owner=f"douyin-read-{kind}",
        )

    try:
        if args.cmd == "read-note":
            result, rc = run_read_note(args)
        else:
            result, rc = run_read_video(args)
        result["parked"] = not args.keep_page
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(rc)
    except Exception as e:
        print(json.dumps({
            "ok": False,
            "type": kind,
            "error": str(e),
            "read_complete": False,
            "missing": ["runtime_error"],
        }, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
