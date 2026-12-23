#!/usr/bin/env python3
"""
douyin_bot.runtime.cdp — Native CDPClient and unified dual-Tab routing/parking.

Critical anti-detection & memory invariants:
  - NEVER calls `Runtime.enable` (avoids V8 Inspector anti-bot detection vectors).
  - `CDPClient.events` is bounded via `collections.deque(maxlen=2000)`.
  - `call_js_fn()` lazily caches `globalThis` `objectId` via `Runtime.evaluate("globalThis", returnByValue=False)`
    (invalidated on Page.navigate, auto-refreshed once on CDP -32000 / stale context errors)
    and invokes `Runtime.callFunctionOn` with structured JSON arguments.
  - `load_js_fn()` / `call_js_file()` load pure anonymous functions from `douyin_bot/js/*.js`.
  - Strict dual-Tab isolation: `chat` tab cannot leave `/chat`; `work` tab cannot open `/chat`.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import json
import random
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple, Union

try:
    import websocket  # type: ignore
except ImportError:
    websocket = None  # type: ignore

from . import config, db
from .io_contract import sanitize_surrogates

MAX_CDP_EVENTS = 2000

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

# Reusable JS IIFE detecting an actual visible, viewport-overlaying login dialog/modal.
# Never triggers on background/footer/search-card/chat text when cookies are present.
VISIBLE_LOGIN_MODAL_JS = """(() => {
    const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
    const loginRe = /扫码登录|验证码登录|手机号登录|密码登录|一键登录|登录后免费畅享|登录后即可/;
    const modalSels = [
        '[role="dialog"]',
        '[aria-modal="true"]',
        '[id*="login-full"]',
        '[id*="login_modal"]',
        '[class*="login-modal"]',
        '[class*="loginModal"]',
        '[class*="LoginModal"]',
        '[class*="login-guide"]',
        '[class*="loginGuide"]',
        '[class*="web-login"]',
        '.semi-modal',
        '[class*="modal-mask"]',
    ].join(',');
    const nodes = [...document.querySelectorAll(modalSels)];
    for (const el of nodes) {
        if (el.closest('.search-result-card, [data-e2e="comment-list"], [data-e2e="comment-item"], .messageMessageListlist')) {
            continue;
        }
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.1) continue;
        if (cs.pointerEvents === 'none') continue;
        const r = el.getBoundingClientRect();
        if (r.width < 200 || r.height < 160) continue;
        if (r.right <= 0 || r.left >= vw || r.bottom <= 0 || r.top >= vh) continue;
        let isOverlay = el.getAttribute('role') === 'dialog' || el.getAttribute('aria-modal') === 'true';
        let cur = el;
        while (cur && cur !== document.body && cur !== document.documentElement && !isOverlay) {
            const ccs = getComputedStyle(cur);
            const zi = parseInt(ccs.zIndex || '0', 10);
            if (ccs.position === 'fixed' || (ccs.position === 'absolute' && zi >= 50) || zi >= 100) {
                isOverlay = true;
                break;
            }
            cur = cur.parentElement;
        }
        if (!isOverlay) continue;
        const txt = Array.from(String(el.innerText || '')).slice(0, 600).join('');
        if (!loginRe.test(txt)) continue;
        const cx = Math.min(vw - 2, Math.max(2, (Math.max(0, r.left) + Math.min(vw, r.right)) / 2));
        const cy = Math.min(vh - 2, Math.max(2, (Math.max(0, r.top) + Math.min(vh, r.bottom)) / 2));
        const hit = document.elementFromPoint(cx, cy);
        if (hit && (hit === el || el.contains(hit))) {
            return true;
        }
    }
    return false;
})()"""

_CHAT_HYDRATION_PROBE_JS = (
    """(() => {
        const readyState = document.readyState || '';
        const href = location.href || '';
        const isChatPath = location.pathname === '/chat' || location.pathname.startsWith('/chat/');
        const body = document.body ? Array.from(String(document.body.innerText || '')).slice(0, 3000).join('') : '';
        const hasCaptcha = /请完成下列验证|向右拖动滑块|点击.*验证|安全验证|验证后继续访问/.test(body);
        const hasLoginModal = Boolean("""
    + VISIBLE_LOGIN_MODAL_JS
    + """);
        const hasMsgList = Boolean(document.querySelector('.messageMessageListlist, [class*="messageList"], [class*="MessageList"]'));
        const hasComposer = Boolean(document.querySelector('.messageEditorinputArea, [contenteditable="true"], textarea'));
        const hasConvContainer = Boolean(document.querySelector('[data-e2e="conversation-item"], [class*="conversation"], [class*="Conversation"], [class*="chat-list"], [class*="ChatList"], [class*="im-panel"], [class*="session"]'));
        let layoutReady = Boolean(hasMsgList || hasComposer || hasConvContainer);
        if (!layoutReady) {
            layoutReady = [...document.querySelectorAll('div,li')].some(e => {
                const r = e.getBoundingClientRect();
                return r.left >= 0 && r.left < 360 && r.top >= 40 && r.width >= 160 && r.height >= 44 && r.height <= 110 && (e.innerText || '').trim().length > 0;
            });
        }
        return {
            ready_state: readyState,
            url: href,
            is_chat_path: isChatPath,
            layout_ready: layoutReady,
            safety_hit: Boolean(hasCaptcha || hasLoginModal),
        };
    })()"""
)

_PAUSE_MEDIA_JS = (
    "(() => { let n=0; document.querySelectorAll('video,audio').forEach(m => { "
    "try { m.pause(); m.muted=true; n++; } catch(e){} }); return n; })()"
)

# ---------------------------------------------------------------------------
# JS Function Asset Loader (douyin_bot/js/*.js)
# ---------------------------------------------------------------------------

DEFAULT_JS_DIR: Path = Path(__file__).resolve().parent.parent / "js"
_JS_FN_CACHE: Dict[Path, Tuple[int, str]] = {}


def clear_js_fn_cache() -> None:
    """Clear in-memory JS source cache (intended for unit tests)."""
    _JS_FN_CACHE.clear()


def load_js_fn(js_name: str, js_dir: Optional[Union[Path, str]] = None) -> str:
    """
    Load an anonymous JS function expression from `douyin_bot/js/<js_name>`.
    Strips whitespace and trailing semicolons so `(function(args){...})` passes both
    `node --check` and V8 `Runtime.callFunctionOn`.
    """
    raw_name = str(js_name or "").strip()
    if not raw_name:
        raise ValueError("js_name must be non-empty")
    if "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        raise ValueError(f"Invalid js_name (path traversal forbidden): {js_name!r}")
    if not raw_name.endswith(".js"):
        raw_name = f"{raw_name}.js"

    base_dir = Path(js_dir).resolve() if js_dir is not None else DEFAULT_JS_DIR.resolve()
    target = (base_dir / raw_name).resolve()
    if target.parent != base_dir:
        raise ValueError(f"JS asset escapes js_dir: {js_name!r}")
    if not target.is_file():
        raise FileNotFoundError(f"JS function asset not found: {target}")

    mtime_ns = target.stat().st_mtime_ns
    cached = _JS_FN_CACHE.get(target)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]

    source = target.read_text(encoding="utf-8").strip().rstrip(";").strip()
    if not source:
        raise ValueError(f"JS function asset is empty: {target}")
    _JS_FN_CACHE[target] = (mtime_ns, source)
    return source


# ---------------------------------------------------------------------------
# URL & Transient Navigation Helpers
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
    s = str(text).strip()
    if not s:
        return None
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


def _is_stale_object_error(exc: Exception) -> bool:
    msg = str(exc)
    return (
        "Cannot find context" in msg
        or "Cannot find object" in msg
        or "-32000" in msg
    )


# ---------------------------------------------------------------------------
# Pure Native CDPClient (Zero Runtime.enable, Bounded Deque, call_js_fn)
# ---------------------------------------------------------------------------

class CDPClient:
    def __init__(
        self,
        ws_url: str,
        timeout: float = 15.0,
        role: str = "work",
        target_id: str = "",
        tab_url: str = "",
    ) -> None:
        if websocket is None:
            raise RuntimeError("Missing 'websocket-client' package; install via requirements.txt")
        self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self.seq = 0
        self._events: Deque[Dict[str, Any]] = collections.deque(maxlen=MAX_CDP_EVENTS)
        self._global_obj_id: Optional[str] = None
        self.role = role
        self.target_id = target_id
        self.tab_url = tab_url

    @property
    def events(self) -> Deque[Dict[str, Any]]:
        ev = getattr(self, "_events", None)
        if ev is None:
            ev = collections.deque(maxlen=MAX_CDP_EVENTS)
            self._events = ev
        return ev

    @events.setter
    def events(self, value: Any) -> None:
        if isinstance(value, collections.deque) and value.maxlen == MAX_CDP_EVENTS:
            self._events = value
        else:
            self._events = collections.deque(value or (), maxlen=MAX_CDP_EVENTS)

    def drain_events(self) -> List[Dict[str, Any]]:
        """Atomically pop and return all buffered CDP events while keeping the bounded deque."""
        ev = self.events
        batch = list(ev)
        ev.clear()
        return batch

    def __enter__(self) -> "CDPClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def call(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        if method == "Runtime.enable":
            raise RuntimeError("Forbidden CDP call: Runtime.enable is strictly prohibited for anti-detection")
        role = getattr(self, "role", "work")
        if role == "chat" and method == "Page.navigate":
            target_url = (params or {}).get("url", "")
            if not is_chat_url(target_url):
                raise RuntimeError(f"Blocked navigation of chat tab to non-/chat URL: {target_url}")
        if role == "work" and method == "Page.navigate":
            target_url = (params or {}).get("url", "")
            if is_chat_url(target_url):
                raise RuntimeError(f"Blocked navigation of work tab to /chat URL: {target_url}")
        if method == "Page.navigate":
            self._global_obj_id = None

        self.seq = getattr(self, "seq", 0) + 1
        req_id = self.seq
        self.ws.settimeout(timeout)
        self.ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        ev_queue = self.events
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError(f"CDP timeout on {method}")
            self.ws.settimeout(rem)
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                ev_queue.append(msg)

    def navigate(self, url: str, timeout: float = 15.0) -> Dict[str, Any]:
        """Navigate current page and invalidate any cached globalThis objectId."""
        self._global_obj_id = None
        return self.call("Page.navigate", {"url": url}, timeout=timeout)

    def _get_global_object_id(self, force_refresh: bool = False) -> str:
        cached = getattr(self, "_global_obj_id", None)
        if cached and not force_refresh:
            return cached
        # Lazily fetch globalThis handle without ever invoking Runtime.enable.
        res = self.call("Runtime.evaluate", {"expression": "globalThis", "returnByValue": False})
        obj_id = ((res or {}).get("result") or {}).get("objectId")
        if not obj_id:
            raise RuntimeError(f"Failed to resolve globalThis objectId: {res}")
        self._global_obj_id = str(obj_id)
        return self._global_obj_id

    def call_js_fn(
        self,
        fn_declaration: str,
        args: Optional[Dict[str, Any]] = None,
        object_id: Optional[str] = None,
        timeout: float = 15.0,
    ) -> Any:
        """
        Execute a pure anonymous JS function via `Runtime.callFunctionOn` with structured JSON args.
        Lazily caches globalThis objectId when `object_id` is None and retries once on -32000 stale context.
        """
        target_obj = object_id or self._get_global_object_id()
        call_params: Dict[str, Any] = {
            "objectId": target_obj,
            "functionDeclaration": fn_declaration,
            "arguments": [{"value": {} if args is None else args}],
            "returnByValue": True,
            "awaitPromise": True,
        }
        try:
            res = self.call("Runtime.callFunctionOn", call_params, timeout=timeout)
        except RuntimeError as exc:
            if object_id is None and _is_stale_object_error(exc):
                call_params["objectId"] = self._get_global_object_id(force_refresh=True)
                res = self.call("Runtime.callFunctionOn", call_params, timeout=timeout)
            else:
                raise
        if isinstance(res, dict) and res.get("exceptionDetails"):
            exc_details = res["exceptionDetails"]
            desc = (exc_details.get("exception") or {}).get("description") or exc_details.get("text") or str(exc_details)
            raise RuntimeError(f"JS execution error: {str(desc)[:300]}")
        return ((res or {}).get("result") or {}).get("value")

    def call_js_file(
        self,
        js_name: str,
        args: Optional[Dict[str, Any]] = None,
        object_id: Optional[str] = None,
        timeout: float = 15.0,
        js_dir: Optional[Union[Path, str]] = None,
    ) -> Any:
        """Convenience wrapper: load `douyin_bot/js/<js_name>` and execute via `call_js_fn`."""
        fn_decl = load_js_fn(js_name, js_dir=js_dir)
        return self.call_js_fn(fn_decl, args=args, object_id=object_id, timeout=timeout)

    def bring_to_front(self) -> None:
        try:
            self.call("Page.bringToFront", timeout=5.0)
        except Exception:
            pass

    def pump_events(self, duration: float = 0.25) -> None:
        ws_timeout_exc = getattr(websocket, "WebSocketTimeoutException", TimeoutError)
        end = time.time() + duration
        ev_queue = self.events
        while time.time() < end:
            rem = max(0.03, end - time.time())
            self.ws.settimeout(rem)
            try:
                raw = self.ws.recv()
                msg = json.loads(raw)
                if "method" in msg:
                    ev_queue.append(msg)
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
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": jx, "y": jy, "button": button, "clickCount": click_count},
        )
        time.sleep(random.uniform(0.035, 0.085))
        self.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": jx, "y": jy, "button": button, "clickCount": click_count},
        )

    def click_point(self, x: float, y: float) -> None:
        self.human_click(x, y, button="left", click_count=1, jitter=True)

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

    def press_key(
        self,
        key: str,
        code: Optional[str] = None,
        key_code: Optional[int] = None,
        modifiers: int = 0,
    ) -> None:
        self.dispatch_key(key, code=code, key_code=key_code, modifiers=modifiers)

    def pause_media(self) -> int:
        try:
            n = self.eval_js(_PAUSE_MEDIA_JS, timeout=5.0)
            return int(n or 0)
        except Exception:
            return 0

    def capture_jpeg(
        self,
        out_path: Union[Path, str],
        quality: int = 75,
        clip: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        out_p = Path(out_path)
        params: Dict[str, Any] = {"format": "jpeg", "quality": max(15, min(95, int(quality)))}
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
        out_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_p.with_suffix(out_p.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out_p)
        out_str = str(out_p)
        return {
            "path": out_str,
            "screenshot_path": out_str,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()[:16],
        }

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Unified Dual-Tab Routing, Self-Healing & Safe Parking
# ---------------------------------------------------------------------------

def list_page_tabs(cdp_http: Optional[str] = None) -> List[Dict[str, Any]]:
    base = config.validate_cdp_http_endpoint((cdp_http or config.CDP_HTTP).rstrip("/"))
    with urllib.request.urlopen(f"{base}/json/list", timeout=4) as r:
        tabs = json.loads(r.read().decode())
    return [
        t
        for t in tabs
        if t.get("type") == "page"
        and not (t.get("url") or "").startswith(("devtools://", "chrome://", "chrome-extension://"))
    ]


def browser_cdp_call(
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 8.0,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    base = config.validate_cdp_http_endpoint((cdp_http or config.CDP_HTTP).rstrip("/"))
    with urllib.request.urlopen(f"{base}/json/version", timeout=4) as r:
        ver = json.loads(r.read().decode())
    bclient = CDPClient(ver["webSocketDebuggerUrl"], timeout=timeout, role="browser")
    try:
        return bclient.call(method, params or {}, timeout=timeout)
    finally:
        bclient.close()


def create_page_tab(
    url: str,
    wait_sec: float = 4.0,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    res = browser_cdp_call("Target.createTarget", {"url": url}, cdp_http=cdp_http)
    target_id = res.get("targetId")
    if not target_id:
        raise RuntimeError(f"Failed to create tab for {url}")
    deadline = time.time() + float(wait_sec)
    while time.time() < deadline:
        for t in list_page_tabs(cdp_http=cdp_http):
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        time.sleep(0.1)
    raise RuntimeError(f"Created tab {target_id} did not appear in /json/list")


def _create_tab(url: str, cdp_http: Optional[str] = None) -> Dict[str, Any]:
    return create_page_tab(url, wait_sec=4.0, cdp_http=cdp_http)


def close_page_tab(target_id: str, cdp_http: Optional[str] = None) -> bool:
    if not target_id:
        return False
    try:
        res = browser_cdp_call("Target.closeTarget", {"targetId": target_id}, cdp_http=cdp_http)
        return bool(res.get("success", True))
    except Exception:
        return False


def activate_page_tab(target_id: str, cdp_http: Optional[str] = None) -> bool:
    if not target_id:
        return False
    try:
        browser_cdp_call("Target.activateTarget", {"targetId": target_id}, cdp_http=cdp_http)
        return True
    except Exception:
        return False


def get_chat_tab(
    create_if_missing: bool = True,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    pages = list_page_tabs(cdp_http=cdp_http) if cdp_http is not None else list_page_tabs()
    chat_pages = [t for t in pages if is_chat_url(t.get("url", ""))]
    if chat_pages:
        return chat_pages[0]
    if not create_if_missing:
        raise RuntimeError("No chat tab found")
    return _create_tab(config.CHAT_URL, cdp_http=cdp_http) if cdp_http is not None else _create_tab(config.CHAT_URL)


def ensure_chat_tab(
    wait_hydrated: bool = True,
    timeout: float = 12.0,
    poll_interval: float = 0.25,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Ensure a dedicated Douyin /chat tab exists and (when wait_hydrated=True) wait until
    its DOM layout is hydrated or a login/captcha safety condition is detected.
    """
    t0 = time.time()
    created = False
    try:
        pages = list_page_tabs(cdp_http=cdp_http) if cdp_http is not None else list_page_tabs()
        chat_pages = [t for t in pages if is_chat_url(t.get("url", ""))]
        if chat_pages:
            tab = chat_pages[0]
        else:
            tab = (
                _create_tab(config.CHAT_URL, cdp_http=cdp_http)
                if cdp_http is not None
                else _create_tab(config.CHAT_URL)
            )
            created = True
    except Exception as exc:
        return {
            "ok": False,
            "created": created,
            "hydrated": False,
            "safety_hit": False,
            "target_id": "",
            "url": "",
            "ms": round((time.time() - t0) * 1000, 1),
            "error": str(sanitize_surrogates(str(exc)))[:200],
        }

    target_id = str(tab.get("id") or "")
    url = str(tab.get("url") or config.CHAT_URL)
    ws_url = str(tab.get("webSocketDebuggerUrl") or "")

    if not wait_hydrated:
        return {
            "ok": bool(target_id),
            "created": created,
            "hydrated": False,
            "safety_hit": False,
            "target_id": target_id,
            "url": url,
            "ms": round((time.time() - t0) * 1000, 1),
        }

    if not ws_url:
        return {
            "ok": False,
            "created": created,
            "hydrated": False,
            "safety_hit": False,
            "target_id": target_id,
            "url": url,
            "ms": round((time.time() - t0) * 1000, 1),
            "error": "missing_ws_url",
        }

    hydrated = False
    safety_hit = False
    deadline = time.time() + max(0.1, float(timeout))
    sleep_step = max(0.01, float(poll_interval))
    cdp: Optional[CDPClient] = None
    try:
        cdp = CDPClient(
            ws_url,
            timeout=min(8.0, max(2.0, float(timeout))),
            role="chat",
            target_id=target_id,
            tab_url=url,
        )
        while True:
            try:
                probe = cdp.eval_js(_CHAT_HYDRATION_PROBE_JS, timeout=4.0) or {}
                if probe.get("url"):
                    url = str(probe["url"])
                if probe.get("safety_hit"):
                    safety_hit = True
                    break
                if (
                    probe.get("ready_state") == "complete"
                    and probe.get("is_chat_path")
                    and probe.get("layout_ready")
                ):
                    hydrated = True
                    break
            except Exception:
                pass
            if time.time() >= deadline:
                break
            time.sleep(min(sleep_step, max(0.01, deadline - time.time())))
    except Exception as exc:
        return {
            "ok": False,
            "created": created,
            "hydrated": False,
            "safety_hit": False,
            "target_id": target_id,
            "url": url,
            "ms": round((time.time() - t0) * 1000, 1),
            "error": str(sanitize_surrogates(str(exc)))[:200],
        }
    finally:
        if cdp is not None:
            cdp.close()

    return {
        "ok": bool(target_id and (hydrated or safety_hit or is_chat_url(url))),
        "created": created,
        "hydrated": hydrated,
        "safety_hit": safety_hit,
        "target_id": target_id,
        "url": url,
        "ms": round((time.time() - t0) * 1000, 1),
    }


def get_work_tab(
    create_if_missing: bool = True,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    pages = list_page_tabs(cdp_http=cdp_http) if cdp_http is not None else list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]
    if work_pages:
        for t in work_pages:
            if "douyin.com" in (t.get("url") or ""):
                return t
        for t in work_pages:
            if (t.get("url") or "") == config.WORK_PARK_URL:
                return t
        return work_pages[0]
    if not create_if_missing:
        raise RuntimeError("No work tab found")
    return (
        _create_tab(config.WORK_PARK_URL, cdp_http=cdp_http)
        if cdp_http is not None
        else _create_tab(config.WORK_PARK_URL)
    )


def get_page_tab(
    role: str = "chat",
    create_if_missing: bool = True,
    cdp_http: Optional[str] = None,
) -> Dict[str, Any]:
    """Unified dual-tab selector consolidating bin/douyin-ctl.py and bin/douyin_cdp.py."""
    if role not in ("chat", "work"):
        raise ValueError(f"Invalid tab role: {role!r} (expected 'chat' or 'work')")
    if role == "chat":
        pages = list_page_tabs(cdp_http=cdp_http) if cdp_http is not None else list_page_tabs()
        chat_pages = [t for t in pages if is_chat_url(t.get("url", ""))]
        if chat_pages:
            return chat_pages[0]
        if create_if_missing:
            ensured = (
                ensure_chat_tab(wait_hydrated=True, cdp_http=cdp_http)
                if cdp_http is not None
                else ensure_chat_tab(wait_hydrated=True)
            )
            if not ensured.get("ok"):
                raise RuntimeError(ensured.get("error") or "Failed to ensure /chat tab")
            refreshed_all = list_page_tabs(cdp_http=cdp_http) if cdp_http is not None else list_page_tabs()
            refreshed = [t for t in refreshed_all if is_chat_url(t.get("url", ""))]
            target_id = ensured.get("target_id", "")
            for t in refreshed:
                if target_id and t.get("id") == target_id:
                    return t
            if refreshed:
                return refreshed[0]
            raise RuntimeError("Newly ensured /chat tab did not appear in /json/list")
        raise RuntimeError(f"No chat tab (/chat) found on CDP {cdp_http or config.CDP_HTTP}")
    return (
        get_work_tab(create_if_missing=create_if_missing, cdp_http=cdp_http)
        if cdp_http is not None
        else get_work_tab(create_if_missing=create_if_missing)
    )


def connect_tab(
    role: str = "chat",
    bring_to_front: bool = False,
    create_if_missing: bool = True,
    timeout: float = 15.0,
    cdp_http: Optional[str] = None,
) -> CDPClient:
    """Connect to the requested 'chat' or 'work' tab and return an open CDPClient."""
    tab = (
        get_page_tab(role=role, create_if_missing=create_if_missing, cdp_http=cdp_http)
        if cdp_http is not None
        else get_page_tab(role=role, create_if_missing=create_if_missing)
    )
    cdp = CDPClient(
        tab["webSocketDebuggerUrl"],
        timeout=timeout,
        role=role,
        target_id=tab.get("id", ""),
        tab_url=tab.get("url", ""),
    )
    if bring_to_front:
        cdp.bring_to_front()
    return cdp


def connect_chat_hydrated(
    bring_to_front: bool = True,
    timeout: float = 12.0,
    cdp_http: Optional[str] = None,
) -> Tuple[CDPClient, Dict[str, Any]]:
    """Ensure the /chat tab exists & is hydrated, then open and return a CDPClient."""
    ensured = (
        ensure_chat_tab(wait_hydrated=True, timeout=timeout, cdp_http=cdp_http)
        if cdp_http is not None
        else ensure_chat_tab(wait_hydrated=True, timeout=timeout)
    )
    if not ensured.get("ok"):
        raise RuntimeError(ensured.get("error") or "ensure_chat_tab_failed")
    cdp = (
        connect_tab(role="chat", bring_to_front=bring_to_front, create_if_missing=False, cdp_http=cdp_http)
        if cdp_http is not None
        else connect_tab(role="chat", bring_to_front=bring_to_front, create_if_missing=False)
    )
    return cdp, ensured


def park_work_and_refocus_chat(
    cdp: CDPClient,
    work_target_id: str,
    db_path: Optional[Union[Path, str]] = None,
    keep_focus: bool = False,
) -> Dict[str, Any]:
    info: Dict[str, Any] = {"parked": False, "closed_extra_tabs": 0, "chat_refocused": False}
    cdp.pause_media()
    try:
        cdp.call("Page.navigate", {"url": config.WORK_PARK_URL}, timeout=8.0)
        time.sleep(0.30)
        info["parked"] = True
    except Exception:
        pass
    try:
        for t in list_page_tabs():
            tid = t.get("id", "")
            if tid and tid != work_target_id and not is_chat_url(t.get("url", "")):
                if close_page_tab(tid):
                    info["closed_extra_tabs"] += 1
    except Exception:
        pass
    if not keep_focus:
        try:
            chat_pages = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
            if chat_pages:
                ctab = chat_pages[0]
                activate_page_tab(ctab["id"])
                cws = CDPClient(
                    ctab["webSocketDebuggerUrl"],
                    timeout=5.0,
                    role="chat",
                    target_id=ctab["id"],
                )
                try:
                    cws.bring_to_front()
                    info["chat_refocused"] = True
                finally:
                    cws.close()
        except Exception:
            pass
    if info["parked"]:
        db.db_set_state("parked", "1", db_path=db_path)
    return info


def park_work(
    target: str = "blank",
    keep_focus: bool = False,
    db_path: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Standalone work-tab parker (consolidates bin/douyin-ctl.py:cmd_park_work):
    pauses media on all non-/chat tabs, closes extra work tabs, navigates primary work tab
    to about:blank (or /user/self), refocuses /chat, and marks patrol_state.parked=1.
    """
    t0 = time.time()
    park_url = config.WORK_PARK_URL if target == "blank" else "https://www.douyin.com/user/self"
    pages = list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]

    paused_total = 0
    closed_extra = 0
    work_url: Optional[str] = None
    primary_id = ""

    if work_pages:
        primary = get_page_tab(role="work", create_if_missing=False)
        primary_id = primary.get("id", "")
        for extra in work_pages:
            eid = extra.get("id", "")
            if eid == primary_id:
                continue
            try:
                ecdp = CDPClient(
                    extra["webSocketDebuggerUrl"],
                    role="work",
                    target_id=eid,
                    tab_url=extra.get("url", ""),
                )
                try:
                    paused_total += ecdp.pause_media()
                finally:
                    ecdp.close()
            except Exception:
                pass
            if close_page_tab(eid):
                closed_extra += 1

        cdp = CDPClient(
            primary["webSocketDebuggerUrl"],
            role="work",
            target_id=primary_id,
            tab_url=primary.get("url", ""),
        )
        try:
            try:
                paused_total += cdp.pause_media()
            except Exception:
                pass
            cdp.navigate(park_url, timeout=10.0)
            time.sleep(0.5 if park_url == config.WORK_PARK_URL else 1.5)
            work_url = str(cdp.eval_js("location.href") or park_url)
        finally:
            cdp.close()

    chat_brought_to_front = False
    chat_url: Optional[str] = None
    if not keep_focus:
        chat_pages = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
        if chat_pages:
            ctab = chat_pages[0]
            chat_url = ctab.get("url", "")
            activate_page_tab(ctab.get("id", ""))
            try:
                ccdp = CDPClient(
                    ctab["webSocketDebuggerUrl"],
                    role="chat",
                    target_id=ctab.get("id", ""),
                    tab_url=chat_url or "",
                )
                try:
                    ccdp.bring_to_front()
                    chat_brought_to_front = True
                finally:
                    ccdp.close()
            except Exception:
                pass

    db.db_set_state("parked", "1", db_path=db_path)
    remaining = list_page_tabs()
    return {
        "ok": True,
        "ms": round((time.time() - t0) * 1000, 1),
        "tab_role": "work",
        "target_id": primary_id,
        "paused_media_elements": paused_total,
        "closed_extra_tabs": closed_extra,
        "work_url": work_url,
        "chat_url": chat_url,
        "chat_brought_to_front": chat_brought_to_front,
        "total_tabs": len(remaining),
    }


__all__ = [
    "MAX_CDP_EVENTS",
    "KEY_SPECS",
    "VISIBLE_LOGIN_MODAL_JS",
    "DEFAULT_JS_DIR",
    "clear_js_fn_cache",
    "load_js_fn",
    "is_chat_url",
    "extract_aweme_id",
    "is_transient_nav_error",
    "CDPClient",
    "list_page_tabs",
    "browser_cdp_call",
    "create_page_tab",
    "_create_tab",
    "close_page_tab",
    "activate_page_tab",
    "get_chat_tab",
    "ensure_chat_tab",
    "get_work_tab",
    "get_page_tab",
    "connect_tab",
    "connect_chat_hydrated",
    "park_work_and_refocus_chat",
    "park_work",
]
