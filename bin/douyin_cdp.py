#!/opt/seestars/venv/bin/python
"""
douyin_cdp.py — 抖音自动化共享轻量 CDP 底座（零常驻内存，原生 WebSocket）

统一收口：
  - CDPClient、双 Tab 隔离（chat / work）、安全停泊（同步更新 patrol_state.parked）
  - run-with-lock.sh 祖先 PID 防死锁自动套锁
  - PrecisionTarget：一次性 DOM 临时标记防 idx 漂移、严格 elementFromPoint 遮挡检测
    （不放行任意 hit.contains(el) 祖先遮挡）、顶栏精确位移补偿
  - HumanScroll：分段缓动惯性滚轮、真实可滚容器识别、位移与 vid 切换校验
  - check_safety、read_and_stop_playback、SQLite 状态读写（零未关闭连接警告）
"""
from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import websocket

CDP_HTTP = "http://127.0.0.1:9222"
CHAT_URL = "https://www.douyin.com/chat"
WORK_PARK_URL = "about:blank"
STATE_DB = Path("/var/lib/seestars/state.db")
SEND_ENV_FILE = Path("/var/lib/seestars/send.env")
LOCK_WRAPPER = "/opt/seestars/bin/run-with-lock.sh"
DEFAULT_LOCKFILE = "/var/lib/seestars/patrol.lock"

HEADER_SAFE_TOP = 68.0
TARGET_TAG_ATTR = "data-seestars-target"

EXIT_OK = 0
EXIT_RUNTIME_ERR = 1
EXIT_INVALID_ARG = 2
EXIT_CAPTCHA_OR_AUTH = 3
EXIT_FAILED_DEFINITE = 4
EXIT_BLOCKED_GATE = 5
EXIT_UNKNOWN_AUDIT = 6

SENSITIVE_PATTERNS = [
    r"\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
    r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
    r"\b192\.168\.\d{1,3}\.\d{1,3}\b",
    r"ssh-ed25519|ssh-rsa|BEGIN [A-Z ]*PRIVATE KEY",
    r"/Users/|/var/lib/|/opt/seestars|/etc/",
    r"tskey-|ghp_|sk-[A-Za-z0-9]{16,}",
    r"password\s*[:=]|密码\s*[:：]|验证码\s*[:：]?\s*\d{4,6}",
]

CAPTCHA_MSG_RE = re.compile(r"验证|滑块|安全|风控|登录|未登录|请先登录", re.IGNORECASE)
RATE_LIMIT_MSG_RE = re.compile(
    r"频繁|太快|稍后再试|操作过快|休息一下|限流|rate\s*limit|too\s*fast|too\s*many",
    re.IGNORECASE,
)
AUTH_ERROR_CODES = {8, 9, 2002, 2003, 2145, 2146, 3001, 3002, 10008, 10009}
RATE_LIMIT_ERROR_CODES = {2032, 2154, 2155, 2166, 3002057, 3002060}

KEY_SPECS: Dict[str, Tuple[str, int]] = {
    "Enter": ("Enter", 13),
    "Escape": ("Escape", 27),
    "Tab": ("Tab", 9),
    "Backspace": ("Backspace", 8),
    "Space": ("Space", 32),
    " ": ("Space", 32),
    "ArrowUp": ("ArrowUp", 38),
    "ArrowDown": ("ArrowDown", 40),
    "ArrowLeft": ("ArrowLeft", 37),
    "ArrowRight": ("ArrowRight", 39),
    "PageUp": ("PageUp", 33),
    "PageDown": ("PageDown", 34),
    "Home": ("Home", 36),
    "End": ("End", 35),
    "Delete": ("Delete", 46),
}


# ---------------------------------------------------------------------------
# Pure Helpers (Text / URL / Geometry / Occlusion / Scroll Math)
# ---------------------------------------------------------------------------

def sanitize_surrogates(obj: Any) -> Any:
    """Recursively strip/replace lone UTF-16 surrogates so JSON/stdout UTF-8 never crashes."""
    if isinstance(obj, str):
        return obj.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(obj, list):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_surrogates(v) for v in obj]
    if isinstance(obj, dict):
        return {sanitize_surrogates(k): sanitize_surrogates(v) for k, v in obj.items()}
    return obj


def out_json(obj: Any, code: int = 0) -> None:
    print(json.dumps(sanitize_surrogates(obj), ensure_ascii=False))
    sys.exit(code)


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


def extract_aweme_id(url: str) -> Optional[str]:
    if not url:
        return None
    m = re.search(r"/(?:note|video|slides)/(\d{15,22})", url)
    if m:
        return m.group(1)
    m = re.search(r"[?&]modal_id=(\d{15,22})", url)
    if m:
        return m.group(1)
    return None


def is_transient_nav_error(exc: Exception) -> bool:
    msg = str(exc)
    return any(
        k in msg
        for k in (
            "Cannot find context with specified id",
            "Execution context was destroyed",
            "Inspected target navigated or closed",
            "Target closed",
        )
    )


def human_pause(min_s: float = 0.45, max_s: float = 1.25) -> float:
    dur = random.uniform(min_s, max_s)
    time.sleep(dur)
    return dur


def get_default_self_author(send_env_file: Path = SEND_ENV_FILE) -> str:
    """Resolve default self nickname for comment dedupe from env or gitignored send.env."""
    v = (os.environ.get("DOUYIN_SELF_NICKNAME") or "").strip()
    if v:
        return v
    return (load_send_env(send_env_file).get("DOUYIN_SELF_NICKNAME") or "").strip()


def load_send_env(send_env_file: Path = SEND_ENV_FILE) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if send_env_file.exists():
        for line in send_env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def compute_scroll_steps(total_delta: int, steps: Optional[int] = None) -> List[int]:
    """
    Split a scroll delta into 3..6 eased inertial steps whose exact integer sum equals total_delta.
    Uses a sine bell-curve ease-in-out profile mimicking real wheel/trackpad inertia.
    """
    total = int(total_delta)
    if total == 0:
        return []
    sign = 1 if total > 0 else -1
    mag = abs(total)
    if mag < 30:
        return [total]

    if steps is None:
        if mag <= 180:
            n = 3
        elif mag <= 480:
            n = 4
        elif mag <= 900:
            n = 5
        else:
            n = 6
    else:
        n = max(1, min(10, int(steps)))
    n = min(n, mag)

    weights = [math.sin(math.pi * (i + 0.5) / n) for i in range(n)]
    wsum = sum(weights)
    raw = [mag * w / wsum for w in weights]
    ints = [max(1, int(math.floor(x))) for x in raw]
    diff = mag - sum(ints)
    order = sorted(range(n), key=lambda i: raw[i] - math.floor(raw[i]), reverse=True)
    idx = 0
    while diff > 0:
        ints[order[idx % n]] += 1
        diff -= 1
        idx += 1
    while diff < 0:
        for i in reversed(order):
            if ints[i] > 1 and diff < 0:
                ints[i] -= 1
                diff += 1
        if diff < 0:
            break
    return [sign * x for x in ints]


def evaluate_occlusion_flags(
    hit_is_self: bool,
    el_contains_hit: bool,
    hit_is_allowed_parent: bool,
    in_header: bool,
    hit_is_login_or_captcha: bool,
) -> Dict[str, Any]:
    """
    Pure occlusion predicate.
    IMPORTANT: Never allows arbitrary ancestor occlusion (hit.contains(el) is intentionally excluded).
    Only permits hit === el, el.contains(hit), or an explicit immediate allowed parent wrapper.
    """
    inside = bool(hit_is_self or el_contains_hit or hit_is_allowed_parent)
    ok = bool(inside and not in_header and not hit_is_login_or_captcha)
    return {
        "ok": ok,
        "inside": inside,
        "in_header": bool(in_header),
        "hit_is_login_or_captcha": bool(hit_is_login_or_captcha),
    }


def compute_header_compensation_delta(
    rect_top: float,
    header_bottom: float = HEADER_SAFE_TOP,
    margin: float = 24.0,
) -> float:
    """
    Compute scrollTop delta (negative = scroll up so element moves down below header).
    Returns 0.0 if element is already clear of header_bottom + margin.
    """
    safe_y = max(HEADER_SAFE_TOP, float(header_bottom)) + float(margin)
    if rect_top >= safe_y:
        return 0.0
    return round(rect_top - safe_y, 1)


# ---------------------------------------------------------------------------
# Lock Re-entrancy & Auto-Wrap
# ---------------------------------------------------------------------------

def get_ancestor_pids() -> set:
    pids = set()
    pid = os.getpid()
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        pids.add(pid)
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            rp = stat_text.rfind(")")
            fields = stat_text[rp + 2:].split()
            ppid = int(fields[1])
            if ppid <= 1:
                break
            pid = ppid
        except Exception:
            break
    return pids


def is_already_under_lock(lockfile: str = DEFAULT_LOCKFILE) -> bool:
    meta_path = Path(f"{lockfile}.meta")
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        holder_pid = int(meta.get("pid") or 0)
    except Exception:
        return False
    if holder_pid <= 1:
        return False
    return holder_pid in get_ancestor_pids()


def ensure_locked(
    owner: str,
    lock_wait: float = 60.0,
    lock_timeout: float = 180.0,
    env_flag: str = "DOUYIN_CTL_LOCKED",
    lockfile: str = DEFAULT_LOCKFILE,
) -> None:
    if os.environ.get(env_flag) == "1":
        return
    if is_already_under_lock(lockfile):
        return
    if not os.path.exists(LOCK_WRAPPER):
        return
    env = os.environ.copy()
    env[env_flag] = "1"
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
# SQLite State Helpers (cleanly closed connections)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def open_db(db_path: Path = STATE_DB):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def db_get_state(key: str, default: str = "", db_path: Path = STATE_DB) -> str:
    if not db_path.exists():
        return default
    try:
        with open_db(db_path) as con:
            row = con.execute("SELECT value FROM patrol_state WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default
    except Exception:
        return default


def db_set_state(key: str, value: str, db_path: Path = STATE_DB) -> None:
    try:
        with open_db(db_path) as con:
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES(?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (key, str(value)),
            )
    except Exception:
        pass


def log_event(level: str, action: str, detail: str, db_path: Path = STATE_DB) -> None:
    try:
        with open_db(db_path) as con:
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES(?, ?, ?)",
                (level, action, detail[:500]),
            )
    except Exception:
        pass


def log_safety_pause(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    try:
        with open_db(db_path) as con:
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES('fsm_state', 'PAUSED_FOR_HUMAN', datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value='PAUSED_FOR_HUMAN', updated_at=datetime('now')"
            )
            con.execute(
                "INSERT INTO patrol_state(key, value, updated_at) VALUES('last_error', ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
                (action,),
            )
            con.execute(
                "INSERT INTO events(level, action, detail) VALUES('WARN', ?, ?)",
                (action, detail[:500]),
            )
    except Exception:
        pass


def log_info_event(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    log_event("INFO", action, detail, db_path=db_path)


# ---------------------------------------------------------------------------
# CDP Client & Dual-Tab Isolation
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

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        if self.role == "chat" and method == "Page.navigate":
            target_url = (params or {}).get("url", "")
            if not is_chat_url(target_url):
                raise RuntimeError(f"Blocked navigation of chat tab to non-/chat URL: {target_url}")
        self.seq += 1
        req_id = self.seq
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def bring_to_front(self) -> None:
        try:
            self.call("Page.bringToFront", timeout=5.0)
        except Exception:
            pass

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

    def human_click(
        self,
        x: float,
        y: float,
        button: str = "left",
        click_count: int = 1,
        jitter: bool = True,
    ) -> None:
        jx = float(x) + (random.uniform(-2.0, 2.0) if jitter else 0.0)
        jy = float(y) + (random.uniform(-1.5, 1.5) if jitter else 0.0)
        jx = max(0.0, jx)
        jy = max(0.0, jy)
        ax = max(0.0, jx - random.uniform(8.0, 14.0))
        ay = max(0.0, jy - random.uniform(5.0, 9.0))
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": ax, "y": ay})
        time.sleep(random.uniform(0.035, 0.085))
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
        time.sleep(random.uniform(0.04, 0.10))
        self.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": jx, "y": jy, "button": button, "clickCount": click_count
        })
        time.sleep(random.uniform(0.035, 0.085))
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": jx, "y": jy, "button": button, "clickCount": click_count
        })

    def human_right_click(self, x: float, y: float) -> None:
        self.human_click(x, y, button="right", click_count=1, jitter=True)

    def dispatch_key(
        self,
        key: str,
        code: Optional[str] = None,
        key_code: Optional[int] = None,
        modifiers: int = 0,
    ) -> None:
        spec_code, spec_vk = KEY_SPECS.get(key, (code or key, key_code or 0))
        final_code = code if code is not None else spec_code
        final_vk = key_code if key_code is not None else spec_vk
        base: Dict[str, Any] = {
            "key": " " if key == "Space" else key,
            "code": final_code,
            "windowsVirtualKeyCode": final_vk,
            "nativeVirtualKeyCode": final_vk,
        }
        if modifiers:
            base["modifiers"] = modifiers
        self.call("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        time.sleep(random.uniform(0.03, 0.06))
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", **base})

    def pause_media(self) -> int:
        try:
            n = self.eval_js(
                "(() => { let n=0; document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted=true; n++; } catch(e){} }); return n; })()",
                timeout=5.0,
            )
            return int(n or 0)
        except Exception:
            return 0

    def capture_jpeg(
        self,
        out_path: Path,
        quality: int = 75,
        clip: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"format": "jpeg", "quality": max(40, min(95, quality))}
        if clip:
            params["clip"] = {
                "x": float(clip["x"]),
                "y": float(clip["y"]),
                "width": float(clip["width"]),
                "height": float(clip["height"]),
                "scale": float(clip.get("scale", 1.0)),
            }
        res = self.call("Page.captureScreenshot", params, timeout=15.0)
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


def _create_tab(url: str) -> Dict[str, Any]:
    res = browser_cdp_call("Target.createTarget", {"url": url})
    target_id = res.get("targetId")
    if not target_id:
        raise RuntimeError(f"Failed to create tab for {url}")
    deadline = time.time() + 4.0
    while time.time() < deadline:
        for t in list_page_tabs():
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        time.sleep(0.1)
    raise RuntimeError(f"Created tab {target_id} did not appear in /json/list")


def get_chat_tab(create_if_missing: bool = True) -> Dict[str, Any]:
    pages = list_page_tabs()
    chat_pages = [t for t in pages if is_chat_url(t.get("url", ""))]
    if chat_pages:
        return chat_pages[0]
    if not create_if_missing:
        raise RuntimeError("No chat tab found")
    return _create_tab(CHAT_URL)


def get_work_tab(create_if_missing: bool = True) -> Dict[str, Any]:
    pages = list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]
    if work_pages:
        for t in work_pages:
            if "douyin.com" in (t.get("url") or ""):
                return t
        for t in work_pages:
            if (t.get("url") or "") == WORK_PARK_URL:
                return t
        return work_pages[0]
    if not create_if_missing:
        raise RuntimeError("No work tab found")
    return _create_tab(WORK_PARK_URL)


def park_work_and_refocus_chat(
    cdp: CDPClient,
    work_target_id: str,
    db_path: Path = STATE_DB,
    keep_focus: bool = False,
) -> Dict[str, Any]:
    info: Dict[str, Any] = {"parked": False, "closed_extra_tabs": 0, "chat_refocused": False}
    cdp.pause_media()
    try:
        cdp.call("Page.navigate", {"url": WORK_PARK_URL}, timeout=8.0)
        time.sleep(0.30)
        info["parked"] = True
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
    if not keep_focus:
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
    if info["parked"]:
        db_set_state("parked", "1", db_path=db_path)
    return info


# ---------------------------------------------------------------------------
# PrecisionTarget (Temporary Tagging, Strict Occlusion, Scroll Compensation)
# ---------------------------------------------------------------------------

def make_target_nonce() -> str:
    return "t" + uuid.uuid4().hex[:11]


def tag_element_by_js(cdp: CDPClient, find_el_js: str) -> Optional[str]:
    """Find an element via JS expression and attach a unique temporary attribute to prevent idx drift."""
    nonce = make_target_nonce()
    ok = cdp.eval_js(f"""(() => {{
        const el = ({find_el_js});
        if (!el || !el.setAttribute) return false;
        el.setAttribute('{TARGET_TAG_ATTR}', '{nonce}');
        return true;
    }})()""")
    return nonce if ok else None


def clear_element_tag(cdp: CDPClient, nonce: Optional[str]) -> None:
    if not nonce:
        return
    try:
        cdp.eval_js(f"""(() => {{
            const el = document.querySelector('[{TARGET_TAG_ATTR}="{nonce}"]');
            if (el) el.removeAttribute('{TARGET_TAG_ATTR}');
            return true;
        }})()""", timeout=3.0)
    except Exception:
        pass


def check_strict_occlusion_at_point(
    cdp: CDPClient,
    x: float,
    y: float,
    target_selector: Optional[str] = None,
    nonce: Optional[str] = None,
    allow_parent_selector: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Strict elementFromPoint occlusion check.
    Does NOT permit arbitrary ancestor hit.contains(el) (which falsely passes clipped/overlay masks).
    """
    if nonce:
        sel_js = json.dumps(f'[{TARGET_TAG_ATTR}="{nonce}"]')
    elif target_selector:
        sel_js = json.dumps(target_selector)
    else:
        return {"ok": False, "reason": "no_target_selector"}

    parent_sel_js = json.dumps(allow_parent_selector) if allow_parent_selector else "null"
    res = cdp.eval_js(f"""(() => {{
        const el = document.querySelector({sel_js});
        if (!el) return {{ok: false, reason: 'element_disappeared'}};
        const hit = document.elementFromPoint({float(x)}, {float(y)});
        if (!hit) return {{ok: false, reason: 'no_element_at_point'}};
        const allowParent = {parent_sel_js} ? el.closest({parent_sel_js}) : null;
        const hitIsSelf = (hit === el);
        const elContainsHit = el.contains(hit);
        const hitIsAllowedParent = Boolean(allowParent && hit === allowParent);
        const inside = hitIsSelf || elContainsHit || hitIsAllowedParent;
        const hdr = document.querySelector('#douyin-header, header');
        const headerBottom = hdr ? hdr.getBoundingClientRect().bottom : {HEADER_SAFE_TOP};
        const inHeader = Boolean(hit.closest('#douyin-header, header'));
        const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
        const hitText = Array.from(String(hit.innerText || '').trim()).slice(0, 80).join('');
        const ancText = modalAnc ? Array.from(String(modalAnc.innerText || '').trim()).slice(0, 120).join('') : '';
        const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
        const r = el.getBoundingClientRect();
        return {{
            ok: inside && !inHeader && !hitIsLoginOrCaptcha,
            inside,
            hit_is_self: hitIsSelf,
            el_contains_hit: elContainsHit,
            hit_is_allowed_parent: hitIsAllowedParent,
            in_header: inHeader,
            header_bottom: Math.round(headerBottom * 10) / 10,
            el_top: Math.round(r.top * 10) / 10,
            hit_is_login_or_captcha: hitIsLoginOrCaptcha,
            hit_tag: hit.tagName,
            hit_id: hit.id || '',
            hit_cls: String(typeof hit.className === 'string' ? hit.className : '').slice(0, 80),
            hit_text: hitText,
        }};
    }})()""")
    return res or {"ok": False, "reason": "occlusion_eval_failed"}


def compensate_header_occlusion(
    cdp: CDPClient,
    nonce: Optional[str] = None,
    target_selector: Optional[str] = None,
    margin: float = 24.0,
) -> Dict[str, Any]:
    """
    When an element is still occluded by #douyin-header after scrollIntoView({block:'center'}),
    scroll its true nearest scrollable container by exact pixel delta so it clears headerBottom + margin.
    """
    if nonce:
        sel_js = json.dumps(f'[{TARGET_TAG_ATTR}="{nonce}"]')
    elif target_selector:
        sel_js = json.dumps(target_selector)
    else:
        return {"adjusted": False, "reason": "no_selector"}

    res = cdp.eval_js(f"""(() => {{
        const el = document.querySelector({sel_js});
        if (!el) return {{adjusted: false, reason: 'missing'}};
        const hdr = document.querySelector('#douyin-header, header');
        const headerBottom = hdr ? Math.max({HEADER_SAFE_TOP}, hdr.getBoundingClientRect().bottom) : {HEADER_SAFE_TOP};
        const rBefore = el.getBoundingClientRect();
        const safeY = headerBottom + {float(margin)};
        if (rBefore.top >= safeY) return {{adjusted: false, reason: 'already_clear', top: rBefore.top, safe_y: safeY}};
        const delta = rBefore.top - safeY;

        let sc = el.parentElement;
        while (sc && sc !== document.body && sc !== document.documentElement) {{
            const cs = getComputedStyle(sc);
            if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) {{
                break;
            }}
            sc = sc.parentElement;
        }}
        if (!sc || sc === document.body || sc === document.documentElement) {{
            sc = document.querySelector('.parent-route-container.route-scroll-container') || null;
        }}
        let used = 'window';
        if (sc && sc.scrollHeight > sc.clientHeight + 4) {{
            const before = sc.scrollTop;
            sc.scrollTop = Math.max(0, before + delta);
            used = (sc.className && typeof sc.className === 'string') ? sc.className.slice(0, 60) : sc.tagName;
        }} else {{
            window.scrollBy(0, delta);
        }}
        const rAfter = el.getBoundingClientRect();
        return {{
            adjusted: Math.abs(rAfter.top - rBefore.top) > 1,
            container: used,
            delta: Math.round(delta * 10) / 10,
            top_before: Math.round(rBefore.top * 10) / 10,
            top_after: Math.round(rAfter.top * 10) / 10,
            safe_y: Math.round(safeY * 10) / 10,
        }};
    }})()""") or {"adjusted": False}
    if res.get("adjusted"):
        time.sleep(0.25)
    return res


# ---------------------------------------------------------------------------
# HumanScroll (Multi-step Inertial Wheel + Real Container Targeting + Verify)
# ---------------------------------------------------------------------------

def scroll_to_comment_section(cdp: CDPClient) -> Dict[str, Any]:
    """
    Scroll /video/ detail page to hydrate comment section.
    Handles Douyin's real inner scroll container (.parent-route-container.route-scroll-container)
    instead of relying solely on window.scrollTo.
    """
    res = cdp.eval_js("""(() => {
        const el = document.querySelector('#comment-input-container .comment-input-inner-container')
            || document.querySelector('#comment-input-container')
            || document.querySelector('[data-e2e="comment-list"]')
            || [...document.querySelectorAll('.comment-input-inner-container')].find(e => e.getBoundingClientRect().width >= 120);
        if (el) {
            el.scrollIntoView({block: 'center', inline: 'nearest'});
            return {scrolled: true, method: 'scrollIntoView'};
        }
        const sc = document.querySelector('.parent-route-container.route-scroll-container');
        if (sc && sc.scrollHeight > sc.clientHeight + 4) {
            const targetTop = Math.min(sc.scrollHeight - sc.clientHeight, Math.max(480, Math.round(sc.clientHeight * 0.72)));
            sc.scrollTop = targetTop;
            return {scrolled: true, method: 'route-scroll-container', scroll_top: sc.scrollTop};
        }
        window.scrollTo(0, 520);
        return {scrolled: true, method: 'window.scrollTo', scroll_top: window.scrollY};
    })()""") or {"scrolled": False}
    time.sleep(0.30)
    return res


def reset_page_scroll_top(cdp: CDPClient) -> None:
    """Reset both .route-scroll-container and window back to top (0)."""
    try:
        cdp.eval_js("""(() => {
            const sc = document.querySelector('.parent-route-container.route-scroll-container');
            if (sc) sc.scrollTop = 0;
            window.scrollTo(0, 0);
            return true;
        })()""", timeout=5.0)
    except Exception:
        pass


def human_scroll(
    cdp: CDPClient,
    delta_y: int,
    x: Optional[float] = None,
    y: Optional[float] = None,
    target_selector: Optional[str] = None,
    steps: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Human-like multi-step inertial mouseWheel scroll with real container targeting and verification.
    """
    sel_js = json.dumps(target_selector) if target_selector else "null"
    probe_js = f"""(() => {{
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        let sc = null;
        if ({sel_js}) {{
            const t = document.querySelector({sel_js});
            if (t) {{
                let cur = t;
                while (cur && cur !== document.body) {{
                    const cs = getComputedStyle(cur);
                    if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {{
                        sc = cur;
                        break;
                    }}
                    cur = cur.parentElement;
                }}
                if (!sc) sc = t;
            }}
        }}
        if (!sc) {{
            const routeSc = document.querySelector('.parent-route-container.route-scroll-container');
            if (routeSc && routeSc.scrollHeight > routeSc.clientHeight + 4) {{
                sc = routeSc;
            }}
        }}
        if (!sc) {{
            const cands = [...document.querySelectorAll('div')].filter(e => {{
                const cs = getComputedStyle(e);
                const r = e.getBoundingClientRect();
                return r.width > 240 && r.height > 180 && /(auto|scroll)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 10;
            }}).sort((a, b) => {{
                const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                return (rb.width * rb.height) - (ra.width * ra.height);
            }});
            sc = cands[0] || null;
        }}
        let px = vw / 2, py = vh / 2, top = window.scrollY || 0, maxTop = Math.max(0, (document.documentElement.scrollHeight || 0) - vh);
        let cname = 'window';
        if (sc) {{
            const r = sc.getBoundingClientRect();
            const visL = Math.max(0, r.left), visR = Math.min(vw, r.right);
            const visT = Math.max({HEADER_SAFE_TOP}, r.top), visB = Math.min(vh, r.bottom);
            if (visR > visL + 20 && visB > visT + 20) {{
                px = (visL + visR) / 2;
                py = (visT + visB) / 2;
            }}
            top = sc.scrollTop || 0;
            maxTop = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
            cname = (typeof sc.className === 'string' && sc.className) ? sc.className.slice(0, 60) : sc.tagName;
        }}
        const activeVidEl = document.querySelector('[data-e2e="feed-active-video"]');
        const vid = activeVidEl ? (activeVidEl.getAttribute('data-e2e-vid') || '') : '';
        return {{px: Math.round(px), py: Math.round(py), top: Math.round(top), max_top: Math.round(maxTop), container: cname, vid, url: location.href}};
    }})()"""

    before = cdp.eval_js(probe_js) or {"px": 640, "py": 360, "top": 0, "max_top": 0, "container": "window", "vid": "", "url": ""}
    px = float(x) if x is not None else float(before["px"])
    py = float(y) if y is not None else float(before["py"])

    cdp.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved",
        "x": max(0.0, px + random.uniform(-6.0, 6.0)),
        "y": max(0.0, py + random.uniform(-4.0, 4.0)),
    })
    time.sleep(random.uniform(0.03, 0.07))

    step_deltas = compute_scroll_steps(delta_y, steps=steps)
    for sd in step_deltas:
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseWheel",
            "x": max(0.0, px + random.uniform(-3.0, 3.0)),
            "y": max(0.0, py + random.uniform(-3.0, 3.0)),
            "deltaX": 0,
            "deltaY": sd,
        })
        time.sleep(random.uniform(0.025, 0.055))

    time.sleep(0.28)
    after = cdp.eval_js(probe_js) or before
    scroll_delta = int(after["top"]) - int(before["top"])
    vid_switched = bool(before.get("vid") and after.get("vid") and before["vid"] != after["vid"])
    url_changed = bool(before.get("url") and after.get("url") and before["url"] != after["url"])
    moved = (abs(scroll_delta) > 0) or vid_switched or url_changed
    reached_edge = False
    if delta_y > 0 and after.get("max_top", 0) > 0 and after["top"] >= after["max_top"] - 2:
        reached_edge = True
    elif delta_y < 0 and after["top"] <= 2:
        reached_edge = True

    return {
        "ok": True,
        "moved": moved,
        "requested_delta_y": int(delta_y),
        "steps": step_deltas,
        "point": {"x": round(px, 1), "y": round(py, 1)},
        "container": after.get("container") or before.get("container"),
        "scroll_top_before": before["top"],
        "scroll_top_after": after["top"],
        "scroll_delta": scroll_delta,
        "reached_edge": reached_edge,
        "vid_before": before.get("vid") or None,
        "vid_after": after.get("vid") or None,
        "vid_switched": vid_switched,
    }


# ---------------------------------------------------------------------------
# Shared Safety & Playback Stop Helpers
# ---------------------------------------------------------------------------

def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    try:
        cookies_res = cdp.call("Network.getCookies", {"urls": ["https://www.douyin.com"]}, timeout=5.0)
        names = {c.get("name", "") for c in cookies_res.get("cookies", [])}
        has_login = any(k in names for k in ("sessionid", "sessionid_ss", "sid_tt", "uid_tt"))
    except Exception:
        has_login = True

    info = cdp.eval_js("""(() => {
        const body = document.body ? Array.from(String(document.body.innerText || '')).slice(0, 4000).join('') : "";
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
            !document.querySelector("video") &&
            !document.querySelector(".messageMessageListlist");
        const unavailable = /你要观看的视频不存在|该作品已被删除|作品已删除|当前视频暂无法观看|私密账号|设为私密/.test(body);
        return {
            url: location.href,
            title: Array.from(String(document.title || '')).slice(0, 80).join(''),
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
    if before.get("autoplay_exists") and (
        before.get("autoplay_e2e_state") == "video-player-auto-play-on"
        or before.get("autoplay_checked_cls")
    ):
        cdp.eval_js("""(() => {
            const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
            const btn = autoEl ? autoEl.querySelector('button.xg-switch') : null;
            if (btn) { btn.click(); return true; }
            return false;
        })()""")
        actions.append("disabled_autoplay")
        time.sleep(0.25)

    need_pause = (
        before.get("play_data_state") == "play"
        or before.get("has_pause_cls") is False
        or any(not m.get("paused", True) for m in (before.get("media") or []))
    )
    if need_pause:
        cdp.pause_media()
        actions.append("media_dom_pause")
        time.sleep(0.30)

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
            time.sleep(0.30)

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
