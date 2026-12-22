#!/opt/seestars/venv/bin/python
"""
douyin-ctl.py — 超轻量抖音网页版原生 CDP 控制 CLI（零常驻内存，毫秒级响应）
借鉴：
  - PinchTab / agent-browser: Accessibility Tree 快照 + @e1 短引用 + JSON 精简输出（省 90%+ Token）
  - dsh-douyin: 默认 dry-run + 三道闸发送模型（--send + send.env 总闸 + 白名单 + 频控 + 敏感信息拦截）
  - MediaCrawler: 被动监听 XHR/Fetch JSON 响应 + 写操作后端验真（杜绝乐观 UI 假成功）
  - OpenClaw / Stagehand: SQLite 状态机（IDLE/PATROLLING/WAIT_DECISION/SEND_VERIFY/PAUSED_FOR_HUMAN）
  - 双 Tab 隔离：Tab 1 (chat) 守卫 /chat 登录真源与私信，Tab 2 (work) 专职看作品/浏览/停泊 about:blank
"""
import argparse
import base64
import contextlib
import json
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
from typing import Any, Dict, List, Optional, Tuple

try:
    import websocket
except ImportError:  # pragma: no cover - allows offline CLI --help & unit tests without websocket-client
    websocket = None  # type: ignore

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod
import douyin_comment
import douyin_react
import douyin_read
import douyin_chat
import douyin_browse
import douyin_share

CDP_HTTP = cdpmod.CDP_HTTP
CHAT_URL = cdpmod.CHAT_URL
WORK_PARK_URL = cdpmod.WORK_PARK_URL
STATE_DB = cdpmod.STATE_DB
REFS_DIR = cdpmod.REFS_DIR
REFS_FILE = REFS_DIR / "last_refs.json"
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE

INTERACTIVE_ROLES = {
    "button", "link", "textbox", "searchbox", "tab", "menuitem",
    "checkbox", "radio", "combobox", "switch", "option"
}

SENSITIVE_PATTERNS = cdpmod.SENSITIVE_PATTERNS
is_chat_url = cdpmod.is_chat_url
CDPClient = cdpmod.CDPClient


def list_page_tabs() -> List[Dict[str, Any]]:
    return cdpmod.list_page_tabs(cdp_http=CDP_HTTP)


def _browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdpmod.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def create_page_tab(url: str, wait_sec: float = 4.0) -> Dict[str, Any]:
    res = _browser_cdp_call("Target.createTarget", {"url": url})
    target_id = res.get("targetId")
    if not target_id:
        raise RuntimeError(f"Target.createTarget did not return targetId for {url}")
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        for t in list_page_tabs():
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        time.sleep(0.1)
    raise RuntimeError(f"Newly created tab {target_id} did not appear in /json/list")


def close_page_tab(target_id: str) -> bool:
    if not target_id:
        return False
    try:
        res = _browser_cdp_call("Target.closeTarget", {"targetId": target_id})
        return bool(res.get("success", True))
    except Exception:
        return False


def activate_page_tab(target_id: str) -> bool:
    if not target_id:
        return False
    try:
        _browser_cdp_call("Target.activateTarget", {"targetId": target_id})
        return True
    except Exception:
        return False


def _ensure_chat_tab(wait_hydrated: bool = True, timeout: float = 12.0) -> Dict[str, Any]:
    """Delegate chat Tab self-healing & hydration wait to cdpmod.ensure_chat_tab."""
    return cdpmod.ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)


def get_page_tab(role: str = "chat", create_if_missing: bool = True) -> Dict[str, Any]:
    if role not in ("chat", "work"):
        raise ValueError(f"Invalid tab role: {role!r} (expected 'chat' or 'work')")
    pages = list_page_tabs()
    chat_pages = [t for t in pages if is_chat_url(t.get("url", ""))]
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]
    if role == "chat":
        if chat_pages:
            return chat_pages[0]
        if create_if_missing:
            ensured = _ensure_chat_tab(wait_hydrated=True)
            if not ensured.get("ok"):
                raise RuntimeError(ensured.get("error") or "Failed to ensure /chat tab")
            refreshed = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
            target_id = ensured.get("target_id", "")
            for t in refreshed:
                if target_id and t.get("id") == target_id:
                    return t
            if refreshed:
                return refreshed[0]
            raise RuntimeError("Newly ensured /chat tab did not appear in /json/list")
        raise RuntimeError("No chat tab (/chat) found on CDP 127.0.0.1:9222")
    # role == "work"
    if work_pages:
        for t in work_pages:
            if "douyin.com" in (t.get("url") or ""):
                return t
        for t in work_pages:
            if (t.get("url") or "") == WORK_PARK_URL:
                return t
        return work_pages[0]
    if create_if_missing:
        return create_page_tab(WORK_PARK_URL)
    raise RuntimeError("No work tab found on CDP 127.0.0.1:9222")


def connect_chat_hydrated(bring_to_front: bool = True, timeout: float = 12.0) -> Tuple[CDPClient, Dict[str, Any]]:
    """Ensure the /chat tab exists and is hydrated via cdpmod.ensure_chat_tab, then connect to it."""
    ensured = _ensure_chat_tab(wait_hydrated=True, timeout=timeout)
    if not ensured.get("ok"):
        raise RuntimeError(ensured.get("error") or "ensure_chat_tab_failed")
    cdp = connect(role="chat", bring_to_front=bring_to_front, create_if_missing=False)
    return cdp, ensured


def connect(role: str = "chat", bring_to_front: bool = False, create_if_missing: bool = True) -> CDPClient:
    tab = get_page_tab(role=role, create_if_missing=create_if_missing)
    cdp = CDPClient(
        tab["webSocketDebuggerUrl"],
        role=role,
        target_id=tab.get("id", ""),
        tab_url=tab.get("url", ""),
    )
    if bring_to_front:
        cdp.bring_to_front()
    return cdp


def refs_file_for_role(role: str) -> Path:
    if role not in ("chat", "work"):
        raise ValueError(f"Invalid tab role for refs: {role!r}")
    return REFS_DIR / f"last_refs_{role}.json"


def save_refs(role: str, target_id: str, url: str, refs_map: Dict[str, Any]):
    path = refs_file_for_role(role)
    payload = {
        "role": role,
        "target_id": target_id,
        "url": url,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "refs": refs_map,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_refs(role: str, expected_target_id: str = "") -> Dict[str, Any]:
    path = refs_file_for_role(role)
    if not path.exists():
        raise RuntimeError(
            f"No snapshot refs cached for '{role}' tab; run 'douyin-ctl.py snapshot --tab {role}' first."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "refs" in raw and isinstance(raw["refs"], dict):
        saved_tid = raw.get("target_id", "")
        if expected_target_id and saved_tid and saved_tid != expected_target_id:
            raise RuntimeError(
                f"Cached refs for '{role}' tab belong to a different tab instance; re-run 'douyin-ctl.py snapshot --tab {role}'."
            )
        return raw["refs"]
    return raw


@contextlib.contextmanager
def db_conn():
    """Context manager yielding a SQLite connection that is always closed on exit (zero ResourceWarning)."""
    with cdpmod.open_db(STATE_DB) as con:
        yield con


def db_get(key: str, default: str = "") -> str:
    with db_conn() as con:
        row = con.execute("SELECT value FROM patrol_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def db_set(key: str, value: str):
    with db_conn() as con:
        con.execute(
            "INSERT INTO patrol_state(key, value, updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
            (key, value),
        )


def log_event(level: str, action: str, detail: str):
    with db_conn() as con:
        con.execute("INSERT INTO events(level, action, detail) VALUES(?,?,?)", (level, action, detail[:500]))
        con.execute("DELETE FROM events WHERE id < (SELECT MAX(id) - 500 FROM events)")


def load_send_env() -> Dict[str, str]:
    return cdpmod.load_send_env(SEND_ENV_FILE)


def run_sh(cmd: str) -> str:
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()


def out_json(data: Dict[str, Any], exit_code: int = 0):
    print(json.dumps(data, ensure_ascii=False))
    sys.exit(exit_code)


def check_page_health(cdp: CDPClient) -> Dict[str, Any]:
    has_login = bool(cdpmod.check_login_cookies(cdp, retry_delay=0.4, fail_open=False))
    info = cdp.eval_js(f"""(() => {{
        const body = document.body ? document.body.innerText.slice(0, 4000) : "";
        const hasCaptchaText = /请完成下列验证|向右拖动滑块|点击.*验证|安全验证/.test(body);
        const visibleCaptchaBoxes = [...document.querySelectorAll("[class*=captcha],[id*=captcha],[class*=verify]")]
            .filter(e => {{
                const r = e.getBoundingClientRect();
                const cs = getComputedStyle(e);
                return r.width > 120 && r.height > 120 && cs.visibility !== "hidden" && cs.display !== "none" && parseFloat(cs.opacity || "1") > 0;
            }}).length;
        // Bug 6: delegate to shared visible-modal detector (verified via elementFromPoint, never background text).
        const loginModal = Boolean({cdpmod.VISIBLE_LOGIN_MODAL_JS});
        const videos = [...document.querySelectorAll("video")];
        const playingVideos = videos.filter(v => !v.paused && v.readyState >= 2).length;
        return {{
            url: location.href,
            title: document.title,
            hasCaptchaText,
            visibleCaptchaBoxes,
            loginModal,
            videoCount: videos.length,
            playingVideos
        }};
    }})()""") or {}
    captcha_hit = bool(info.get("hasCaptchaText") or (info.get("visibleCaptchaBoxes") or 0) > 0)
    effective_logged_in = bool(has_login and not info.get("loginModal"))
    db_set("login_ok", "1" if effective_logged_in else "0")
    if captcha_hit:
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", "captcha_detected")
        log_event("WARN", "captcha", f"url={info.get('url', '')}")
    elif not effective_logged_in:
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", "login_expired")
        log_event("WARN", "login_expired", f"url={info.get('url', '')}")
    return {
        "logged_in": effective_logged_in,
        "has_login_cookie": has_login,
        "captcha_detected": captcha_hit,
        **info,
    }


def human_move_and_click(cdp: CDPClient, x: float, y: float):
    jx = max(0.0, float(x) + random.uniform(-2.2, 2.2))
    jy = max(0.0, float(y) + random.uniform(-1.8, 1.8))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, jx - 12.0), "y": max(0.0, jy - 8.0)})
    time.sleep(random.uniform(0.04, 0.10))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
    time.sleep(random.uniform(0.05, 0.11))
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": jx, "y": jy, "button": "left", "clickCount": 1})
    time.sleep(random.uniform(0.04, 0.09))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": jx, "y": jy, "button": "left", "clickCount": 1})


def resolve_target_point(cdp: CDPClient, target: str) -> Dict[str, Any]:
    if target.startswith("@e"):
        refs = load_refs(cdp.role, cdp.target_id)
        item = refs.get(target)
        if not item:
            raise RuntimeError(f"Unknown ref {target} on '{cdp.role}' tab; re-run snapshot --tab {cdp.role}.")
        node_id = item.get("backendDOMNodeId")
        if node_id:
            try:
                resolved = cdp.call("DOM.resolveNode", {"backendNodeId": node_id})
                obj_id = resolved["object"]["objectId"]
                fn_res = cdp.call("Runtime.callFunctionOn", {
                    "objectId": obj_id,
                    "returnByValue": True,
                    "functionDeclaration": """function() {
                        let r = this.getBoundingClientRect();
                        const inVp = r.width > 0 && r.height > 0 &&
                            r.top >= 68 && r.bottom <= window.innerHeight - 8 &&
                            r.left >= 0 && r.right <= window.innerWidth;
                        if (!inVp) {
                            this.scrollIntoView({block: 'center', inline: 'center'});
                        }
                        r = this.getBoundingClientRect();
                        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                        const hit = document.elementFromPoint(cx, cy);
                        const occluded = Boolean(hit && hit !== this && !this.contains(hit));
                        const inHeader = Boolean(hit && hit.closest('#douyin-header, header'));
                        return {x: cx, y: cy, w: r.width, h: r.height, in_viewport: inVp, occluded, in_header: inHeader};
                    }"""
                })
                val = fn_res.get("result", {}).get("value")
                if val and val.get("w", 0) > 0 and val.get("h", 0) > 0:
                    if not val.get("in_viewport"):
                        time.sleep(0.25)
                        re_res = cdp.call("Runtime.callFunctionOn", {
                            "objectId": obj_id,
                            "returnByValue": True,
                            "functionDeclaration": """function() {
                                const r = this.getBoundingClientRect();
                                const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                                const hit = document.elementFromPoint(cx, cy);
                                return {x: cx, y: cy, w: r.width, h: r.height, in_viewport: true, occluded: Boolean(hit && hit !== this && !this.contains(hit))};
                            }"""
                        })
                        val = re_res.get("result", {}).get("value") or val
                    return val
            except Exception:
                pass
        raise RuntimeError(f"Ref {target} on '{cdp.role}' tab is stale (DOM updated); re-run snapshot --tab {cdp.role}.")
    # CSS selector fallback: prefer visible in-viewport candidate (avoids off-screen feed duplicates)
    sel_json = json.dumps(target)
    val = cdp.eval_js(f"""(() => {{
        const nodes = [...document.querySelectorAll({sel_json})];
        if (!nodes.length) return null;
        const vw = window.innerWidth, vh = window.innerHeight;
        const visible = [];
        for (const el of nodes) {{
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.pointerEvents === 'none' || parseFloat(cs.opacity || '1') <= 0) continue;
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            const cx = r.x + r.width / 2;
            const cy = r.y + r.height / 2;
            const inVp = cx >= 0 && cx <= vw && cy >= 68 && cy <= vh - 8 && r.bottom > 68 && r.top < vh;
            visible.push({{el, r, cx, cy, inVp, dist: Math.abs(cy - vh / 2)}});
        }}
        if (!visible.length) return null;
        const inVpList = visible.filter(v => v.inVp).sort((a, b) => a.dist - b.dist);
        if (inVpList.length) {{
            const pick = inVpList[0];
            return {{
                x: pick.cx, y: pick.cy, w: pick.r.width, h: pick.r.height,
                matched_total: nodes.length, in_viewport: true
            }};
        }}
        visible.sort((a, b) => a.dist - b.dist);
        const pick = visible[0];
        pick.el.scrollIntoView({{block: 'center', inline: 'center'}});
        const r = pick.el.getBoundingClientRect();
        return {{
            x: r.x + r.width/2, y: r.y + r.height/2, w: r.width, h: r.height,
            matched_total: nodes.length, in_viewport: false, scrolled: true
        }};
    }})()""")
    if not val or val.get("w", 0) == 0:
        raise RuntimeError(f"Selector not found or hidden: {target}")
    if val.get("scrolled"):
        time.sleep(0.25)
        re_val = cdp.eval_js(f"""(() => {{
            const nodes = [...document.querySelectorAll({sel_json})];
            const vw = window.innerWidth, vh = window.innerHeight;
            for (const el of nodes) {{
                const r = el.getBoundingClientRect();
                const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                if (r.width > 0 && r.height > 0 && cy >= 68 && cy <= vh - 8 && cx >= 0 && cx <= vw) {{
                    return {{x: cx, y: cy, w: r.width, h: r.height, matched_total: nodes.length, in_viewport: true}};
                }}
            }}
            return null;
        }})()""")
        if re_val:
            val = re_val
    return val


def ensure_target_focused(cdp: CDPClient, target: str) -> bool:
    """Ensure the clicked target (ref or selector) holds DOM focus before insertText."""
    if target.startswith("@e"):
        try:
            refs = load_refs(cdp.role, cdp.target_id)
        except Exception:
            refs = {}
        node_id = (refs.get(target) or {}).get("backendDOMNodeId")
        if node_id:
            try:
                resolved = cdp.call("DOM.resolveNode", {"backendNodeId": node_id})
                obj_id = resolved["object"]["objectId"]
                res = cdp.call("Runtime.callFunctionOn", {
                    "objectId": obj_id,
                    "returnByValue": True,
                    "functionDeclaration": """function() {
                        const ae = document.activeElement;
                        if (ae !== this && !this.contains(ae)) {
                            try { this.focus({preventScroll: true}); } catch (e) { try { this.focus(); } catch (_) {} }
                        }
                        const ae2 = document.activeElement;
                        return ae2 === this || this.contains(ae2);
                    }"""
                })
                return bool(res.get("result", {}).get("value"))
            except Exception:
                return False
    sel_json = json.dumps(target)
    return bool(cdp.eval_js(f"""(() => {{
        const vw = window.innerWidth, vh = window.innerHeight;
        const nodes = [...document.querySelectorAll({sel_json})].filter(el => {{
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
        }});
        const el = nodes[0] || document.querySelector({sel_json});
        if (!el) return false;
        const ae = document.activeElement;
        if (ae && (ae === el || el.contains(ae))) return true;
        try {{ el.focus({{preventScroll: true}}); }} catch (e) {{ try {{ el.focus(); }} catch (_) {{}} }}
        return document.activeElement === el || el.contains(document.activeElement);
    }})()"""))


def focus_chat_input(cdp: CDPClient, click: bool = True, move_caret_end: bool = False) -> Dict[str, Any]:
    """Locate, focus, and verify DOM focus on the active Douyin chat composer box."""
    def _locate_and_focus(do_dom_focus: bool, caret_end: bool) -> Dict[str, Any]:
        return cdp.eval_js(f"""(() => {{
            const vw = window.innerWidth, vh = window.innerHeight;
            const cands = [...document.querySelectorAll('[contenteditable="true"], textarea')].filter(e => {{
                const cs = getComputedStyle(e);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
                const ph = (e.getAttribute('placeholder') || e.getAttribute('aria-label') || '').trim();
                if (/搜索/.test(ph)) return false;
                const r = e.getBoundingClientRect();
                return r.width > 80 && r.height > 20 && r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
            }});
            if (!cands.length) return {{found: false, focused: false}};
            // Prefer lowest visible composer box (and largest area on tie)
            cands.sort((a, b) => {{
                const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                return (rb.bottom - ra.bottom) || (rb.width * rb.height - ra.width * ra.height);
            }});
            const box = cands[0];
            const r = box.getBoundingClientRect();
            if ({'true' if do_dom_focus else 'false'}) {{
                try {{ box.focus({{preventScroll: true}}); }} catch (e) {{ try {{ box.focus(); }} catch (_) {{}} }}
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
                    }} catch (e) {{}}
                }}
            }}
            const ae = document.activeElement;
            const focused = Boolean(ae && (ae === box || box.contains(ae)));
            return {{
                found: true,
                focused,
                x: r.x + r.width / 2,
                y: r.y + r.height / 2,
                rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                tag: box.tagName
            }};
        }})()""") or {"found": False, "focused": False}

    info = _locate_and_focus(do_dom_focus=not click, caret_end=move_caret_end)
    if not info.get("found"):
        return info
    if click:
        human_move_and_click(cdp, info["x"], info["y"])
        time.sleep(0.12)
        info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
        if not info.get("focused"):
            human_move_and_click(cdp, info["x"], info["y"])
            time.sleep(0.12)
            info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
    elif not info.get("focused"):
        info = _locate_and_focus(do_dom_focus=True, caret_end=move_caret_end)
    return info


def cmd_ensure_chat(args):
    """Ensure the /chat Tab exists and is hydrated via cdpmod.ensure_chat_tab."""
    t0 = time.time()
    wait_hydrated = bool(getattr(args, "wait_hydrated", True))
    timeout = float(getattr(args, "timeout", 12.0))
    res = _ensure_chat_tab(wait_hydrated=wait_hydrated, timeout=timeout)
    payload = {
        "ok": bool(res.get("ok")),
        "tab_role": "chat",
        "created": bool(res.get("created", False)),
        "hydrated": bool(res.get("hydrated", False)),
        "safety_hit": bool(res.get("safety_hit", False)),
        "target_id": str(res.get("target_id") or ""),
        "url": str(res.get("url") or ""),
        "ms": round(float(res.get("ms") if res.get("ms") is not None else (time.time() - t0) * 1000), 1),
    }
    if res.get("error"):
        payload["error"] = res["error"]
    out_json(payload, 0 if payload["ok"] else 1)


def cmd_status(args):
    t0 = time.time()
    role = getattr(args, "tab", "chat")
    ensure_res = None
    if getattr(args, "ensure_chat", False):
        ensure_res = _ensure_chat_tab(wait_hydrated=True)

    all_pages = list_page_tabs()
    chat_pages = [t for t in all_pages if is_chat_url(t.get("url", ""))]
    work_pages = [t for t in all_pages if not is_chat_url(t.get("url", ""))]
    chat_tab_missing = len(chat_pages) == 0

    # Pure read-only status (unless --ensure-chat was explicitly passed): prefer requested tab without spawning
    actual_role = role
    try:
        cdp = connect(role=role, bring_to_front=False, create_if_missing=False)
    except RuntimeError:
        fallback_role = "work" if role == "chat" else "chat"
        actual_role = fallback_role
        cdp = connect(role=fallback_role, bring_to_front=False, create_if_missing=False)
    try:
        health = check_page_health(cdp)
        db_set("last_ok_ts", time.strftime("%Y-%m-%dT%H:%M:%S+08:00"))
        mem = run_sh("free -m | awk 'NR==2{print $3\"/\"$2\"MB (avail \"$7\"MB)\"}'")
        swap = run_sh("free -m | awk 'NR==3{print $3\"/\"$2\"MB\"}'")
        temp = run_sh("vcgencmd measure_temp 2>/dev/null || true")
        throttled = run_sh("vcgencmd get_throttled 2>/dev/null || true")
        with db_conn() as con:
            allowed = [r["chat_name"] for r in con.execute("SELECT chat_name FROM allowed_chats").fetchall()]
            sends_1h = con.execute("SELECT COUNT(*) c FROM send_log WHERE sent_at >= datetime('now', '-1 hour')").fetchone()["c"]
        payload = {
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": actual_role,
            "target_id": cdp.target_id,
            "chat_tab_missing": chat_tab_missing,
            "tabs": {
                "count": len(all_pages),
                "chat": [{"id": t.get("id", ""), "url": t.get("url", ""), "title": t.get("title", "")} for t in chat_pages],
                "work": [{"id": t.get("id", ""), "url": t.get("url", ""), "title": t.get("title", "")} for t in work_pages],
            },
            "fsm_state": db_get("fsm_state", "IDLE"),
            "allow_send_env": load_send_env().get("SEESTARS_ALLOW_SEND", "0") == "1",
            "allowed_chats": allowed,
            "sends_last_1h": sends_1h,
            "account_lock": cdpmod.get_bound_account_fingerprint(db_path=STATE_DB),
            "cooldown": cdpmod.check_write_cooldown(db_path=STATE_DB),
            "write_fuse": cdpmod.get_write_fuse_summary(db_path=STATE_DB, send_env_file=SEND_ENV_FILE),
            "page": health,
            "pi": {"mem": mem, "swap": swap, "temp": temp, "throttled": throttled},
        }
        if ensure_res is not None:
            payload["ensure_chat"] = ensure_res
        out_json(payload)
    finally:
        cdp.close()


def cmd_snapshot(args):
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        ax_nodes = cdp.call("Accessibility.getFullAXTree").get("nodes", [])
        in_viewport = bool(getattr(args, "in_viewport", False))
        vp = None
        if in_viewport:
            vp = cdp.eval_js("({w: window.innerWidth, h: window.innerHeight})") or {"w": 1280, "h": 720}
        refs_map: Dict[str, Dict[str, Any]] = {}
        items: List[Dict[str, Any]] = []
        idx = 0
        for n in ax_nodes:
            if n.get("ignored"):
                continue
            ax_role = n.get("role", {}).get("value", "")
            name = (n.get("name", {}).get("value", "") or "").strip()
            name = re.sub(r"\s+", " ", name)[:80]
            if args.interactive and ax_role not in INTERACTIVE_ROLES:
                continue
            if not name and ax_role not in ("textbox", "searchbox"):
                continue
            if not args.interactive and ax_role not in INTERACTIVE_ROLES and ax_role not in ("heading", "StaticText"):
                continue
            rect_out = None
            if in_viewport:
                bid = n.get("backendDOMNodeId")
                if not bid:
                    continue
                try:
                    bm = cdp.call("DOM.getBoxModel", {"backendNodeId": bid})
                    quad = bm.get("model", {}).get("border") or bm.get("model", {}).get("content")
                    if not quad or len(quad) < 8:
                        continue
                    xs = quad[0::2]
                    ys = quad[1::2]
                    x0, x1 = min(xs), max(xs)
                    y0, y1 = min(ys), max(ys)
                    w, h = x1 - x0, y1 - y0
                    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
                    if w <= 0 or h <= 0 or cx < 0 or cx > vp["w"] or cy < 0 or cy > vp["h"]:
                        continue
                    rect_out = [round(x0), round(y0), round(w), round(h)]
                except Exception:
                    continue
            idx += 1
            if idx > args.limit:
                break
            ref = f"@e{idx}"
            entry: Dict[str, Any] = {"ref": ref, "role": ax_role, "name": name}
            if rect_out is not None:
                entry["rect"] = rect_out
            if n.get("backendDOMNodeId"):
                refs_map[ref] = {"role": ax_role, "name": name, "backendDOMNodeId": n["backendDOMNodeId"]}
            items.append(entry)
        url = cdp.eval_js("location.href")
        title = cdp.eval_js("document.title")
        save_refs(cdp.role, cdp.target_id, url or "", refs_map)
        payload = {
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "target_id": cdp.target_id,
            "refs_file": str(refs_file_for_role(cdp.role)),
            "url": url,
            "title": title,
            "ax_total_nodes": len(ax_nodes),
            "in_viewport_only": in_viewport,
            "returned": len(items),
            "refs": items,
        }
        out_json(payload)
    finally:
        cdp.close()


def cmd_open(args):
    shortcuts = {
        "home": "https://www.douyin.com/",
        "self": "https://www.douyin.com/user/self",
        "follow": "https://www.douyin.com/follow",
        "friend": "https://www.douyin.com/friend",
        "blank": WORK_PARK_URL,
    }
    url = shortcuts.get(args.target, args.target)
    if is_chat_url(url):
        out_json({
            "ok": False,
            "error": "refused_chat_url_on_work_tab",
            "detail": "/chat is reserved for the chat tab; use check-inbox/reply/say instead.",
        }, 2)
    t0 = time.time()
    cdp = connect(role="work", bring_to_front=True)
    try:
        try:
            cdp.pause_media()
        except Exception:
            pass
        cdp.call("Page.navigate", {"url": url})
        time.sleep(args.wait)
        if args.pause_media and url != WORK_PARK_URL:
            try:
                cdp.pause_media()
            except Exception:
                pass
        db_set("parked", "1" if (args.target in ("blank", "self") or url == WORK_PARK_URL) else "0")
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "target_id": cdp.target_id,
            "url": cdp.eval_js("location.href"),
            "title": cdp.eval_js("document.title"),
        })
    finally:
        cdp.close()


def cmd_click(args):
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        pt = resolve_target_point(cdp, args.target)
        human_move_and_click(cdp, pt["x"], pt["y"])
        time.sleep(args.wait)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "clicked": args.target,
            "at": [round(pt["x"], 1), round(pt["y"], 1)],
            "url": cdp.eval_js("location.href"),
        })
    finally:
        cdp.close()


def cmd_fill(args):
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        pt = resolve_target_point(cdp, args.target)
        human_move_and_click(cdp, pt["x"], pt["y"])
        time.sleep(0.15)
        focused = ensure_target_focused(cdp, args.target)
        if not focused:
            human_move_and_click(cdp, pt["x"], pt["y"])
            time.sleep(0.12)
            focused = ensure_target_focused(cdp, args.target)
        if args.clear:
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "windowsVirtualKeyCode": 8})
            time.sleep(0.08)
        cdp.call("Input.insertText", {"text": args.text})
        time.sleep(0.15)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "filled_chars": len(args.text),
            "focused": focused,
        })
    finally:
        cdp.close()


def cmd_press(args):
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        code, vk = cdpmod.KEY_SPECS.get(args.key, (args.key, 0))
        key_val = " " if args.key == "Space" else args.key
        base = {"key": key_val, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        time.sleep(0.05)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **base})
        time.sleep(args.wait)
        out_json({"ok": True, "ms": round((time.time() - t0) * 1000, 1), "tab_role": cdp.role, "key": args.key, "code": code})
    finally:
        cdp.close()


def cmd_scroll(args):
    t0 = time.time()
    role = getattr(args, "tab", "work")
    cdp = connect(role=role, bring_to_front=True)
    try:
        dy = args.px if args.direction == "down" else -args.px
        px = py = None
        if getattr(args, "at", None):
            parts = [p.strip() for p in str(args.at).split(",")]
            if len(parts) == 2:
                px, py = float(parts[0]), float(parts[1])
        target_sel = getattr(args, "target", None)
        if target_sel and target_sel.startswith("@e"):
            pt = resolve_target_point(cdp, target_sel)
            px, py = pt["x"], pt["y"]
            target_sel = None
        res = cdpmod.human_scroll(
            cdp,
            delta_y=dy,
            x=px,
            y=py,
            target_selector=target_sel,
            steps=getattr(args, "steps", None),
        )
        res.update({"ms": round((time.time() - t0) * 1000, 1), "tab_role": cdp.role, "direction": args.direction, "px": args.px})
        out_json(res)
    finally:
        cdp.close()


def cmd_pause_media(args):
    role = getattr(args, "tab", "work")
    try:
        cdp = connect(role=role, bring_to_front=False, create_if_missing=False)
    except RuntimeError:
        out_json({"ok": True, "tab_role": role, "paused_media_elements": 0, "note": "no_tab"})
    try:
        n = cdp.pause_media()
        out_json({"ok": True, "tab_role": cdp.role, "target_id": cdp.target_id, "paused_media_elements": n})
    finally:
        cdp.close()


def cmd_park_work(args):
    """Stop media on work Tab, close extra non-/chat tabs, navigate work Tab to about:blank (or self), and refocus chat Tab."""
    t0 = time.time()
    park_url = WORK_PARK_URL if args.target == "blank" else "https://www.douyin.com/user/self"
    pages = list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]

    paused_total = 0
    closed_extra = 0
    work_url = None
    primary_id = ""

    if work_pages:
        primary = get_page_tab(role="work", create_if_missing=False)
        primary_id = primary.get("id", "")
        for extra in work_pages:
            eid = extra.get("id", "")
            if eid == primary_id:
                continue
            try:
                ecdp = CDPClient(extra["webSocketDebuggerUrl"], role="work", target_id=eid, tab_url=extra.get("url", ""))
                try:
                    paused_total += ecdp.pause_media()
                finally:
                    ecdp.close()
            except Exception:
                pass
            if close_page_tab(eid):
                closed_extra += 1

        cdp = CDPClient(primary["webSocketDebuggerUrl"], role="work", target_id=primary_id, tab_url=primary.get("url", ""))
        try:
            try:
                paused_total += cdp.pause_media()
            except Exception:
                pass
            cdp.call("Page.navigate", {"url": park_url})
            time.sleep(0.5 if park_url == WORK_PARK_URL else 1.5)
            work_url = cdp.eval_js("location.href")
        finally:
            cdp.close()
        save_refs("work", primary_id, work_url or park_url, {})

    chat_brought_to_front = False
    chat_url = None
    if not args.keep_focus:
        chat_pages = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
        if chat_pages:
            ctab = chat_pages[0]
            chat_url = ctab.get("url", "")
            activate_page_tab(ctab.get("id", ""))
            try:
                ccdp = CDPClient(ctab["webSocketDebuggerUrl"], role="chat", target_id=ctab.get("id", ""), tab_url=chat_url)
                try:
                    ccdp.bring_to_front()
                    chat_brought_to_front = True
                finally:
                    ccdp.close()
            except Exception:
                pass

    db_set("parked", "1")
    remaining = list_page_tabs()
    out_json({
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
        "tabs": [{"id": t.get("id", ""), "url": t.get("url", "")} for t in remaining],
    })


def cmd_screenshot(args):
    t0 = time.time()
    role = getattr(args, "tab", "chat")
    cdp = connect(role=role, bring_to_front=True)
    try:
        time.sleep(0.15)
        res = cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": args.quality})
        data = base64.b64decode(res["data"])
        out_path = Path(args.out)
        out_path.write_bytes(data)
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": cdp.role,
            "target_id": cdp.target_id,
            "url": cdp.eval_js("location.href"),
            "path": str(out_path),
            "bytes": len(data),
        })
    finally:
        cdp.close()


def open_im_drawer(cdp: CDPClient) -> bool:
    """Click the Douyin top-bar '消息' / private-message entry if not on /chat and drawer is not open."""
    opened = cdp.eval_js("""(() => {
        if (location.pathname.startsWith("/chat")) return {already: true};
        const drawer = [...document.querySelectorAll("[class*=conversation],[class*=chat-list],[class*=im-panel]")]
            .find(e => { const r = e.getBoundingClientRect(); return r.width > 180 && r.height > 200; });
        if (drawer) return {already: true};
        const candidates = [...document.querySelectorAll("header div, header span, header a, header button")];
        for (const el of candidates) {
            const t = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("title") || "").trim();
            if (t === "消息" || t === "私信") {
                const r = el.getBoundingClientRect();
                if (r.width >= 16 && r.height >= 16 && r.left > 700 && r.top < 100) {
                    return {x: r.x + r.width/2, y: r.y + r.height/2};
                }
            }
        }
        return null;
    })()""")
    if not opened:
        return False
    if opened.get("already"):
        return True
    human_move_and_click(cdp, opened["x"], opened["y"])
    time.sleep(1.5)
    return True


def evaluate_chat_send_gates(chat: str, send_flag: bool, text: str = "") -> Dict[str, Any]:
    """
    Evaluate all 3 chat write gates (--send, send.env SEESTARS_ALLOW_SEND=1, allowed_chats whitelist)
    plus sensitive content patterns. Shared by reply/say, chat-react, and chat-recall.
    """
    env = load_send_env()
    blocked_by: List[str] = []
    if not send_flag:
        blocked_by.append("missing_--send_flag")
    if env.get("SEESTARS_ALLOW_SEND", "0") != "1":
        blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    if text:
        hit = cdpmod.check_sensitive_text(text, send_env_file=SEND_ENV_FILE)
        if hit:
            blocked_by.append(hit)
    last_sec = None
    with db_conn() as con:
        allowed = con.execute("SELECT 1 FROM allowed_chats WHERE chat_name IN (?, '*')", (chat,)).fetchone()
        if not allowed:
            blocked_by.append(f"chat_not_in_whitelist:{chat}")
        row = con.execute("SELECT CAST((julianday('now') - julianday(MAX(sent_at))) * 86400 AS INT) s FROM send_log").fetchone()
        last_sec = row["s"] if row else None
    return {"blocked_by": blocked_by, "env": env, "last_sec": last_sec}


def cmd_check_inbox(args):
    t0 = time.time()
    cdp, chat_ensured = connect_chat_hydrated(bring_to_front=True)
    db_set("fsm_state", "PATROLLING")
    try:
        health = check_page_health(cdp)
        if not health["logged_in"] or health["captcha_detected"]:
            out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 2)

        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        if not is_chat_url(health["url"]):
            cdp.call("Page.navigate", {"url": CHAT_URL})
            _ensure_chat_tab(wait_hydrated=True, timeout=12.0)
            health = check_page_health(cdp)
            if not health["logged_in"] or health["captcha_detected"]:
                out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 2)

        clicked = open_im_drawer(cdp)
        # Self-heal sticky /chat search mode (.searchSearchInputsearch_cancel) so conversation list is visible
        search_mode_exited = douyin_chat.exit_chat_search_mode_if_open(cdp)
        cdp.pump_events(1.5)

        # Passively harvest XHR response bodies related to IM / notice / conversation
        im_urls = []
        batch, cdp.events = cdp.events, []
        for ev in batch:
            if ev.get("method") == "Network.responseReceived":
                resp = ev["params"].get("response", {})
                u = resp.get("url", "")
                if any(k in u for k in ("/im/", "conversation", "message", "notice", "unread")):
                    im_urls.append({
                        "status": resp.get("status"),
                        "url": u.split("?")[0][-70:],
                    })

        # Extract deduplicated structured conversations from /chat left list OR IM drawer.
        # Item 1 fix: on /chat, query [data-e2e="conversation-item"] directly and read semantic child
        # selectors (.conversationConversationItemtitle, .ConversationItemTagNextToTitletimeStr,
        # .ConversationItemDeschintWrapper) on the LIVE node (never detached clone.innerText!).
        # Real unread comes ONLY from .ConversationItemUnReadCount* badges; 🔥 streak stays in `heat_days`.
        dom_info = cdp.eval_js(r"""(() => {
            const noise = /^(保存登录信息|批量管理|日期筛选|消息|友情链接|站点地图|下载抖音|抖音电商|电子营业执照|京ICP|｜)/;
            const timeRe = /(刚刚|\d+秒前|\d+分钟前|\d+小时前|\d+天前|\d{2}:\d{2}|昨天(\s*\d{2}:\d{2})?|前天(\s*\d{2}:\d{2})?|\d{2}-\d{2})/;
            const isVis = (el) => {
                if (!el) return false;
                const cs = getComputedStyle(el);
                if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const extractBadges = (root) => {
                let unread = "";
                const badgeWrap = root.querySelector('.ConversationItemUnReadCountim-saas-unreadCountBadge');
                if (badgeWrap && isVis(badgeWrap)) {
                    const numEl = badgeWrap.querySelector('.semi-badge-count, .ConversationItemUnReadCountdigitsNumberPop') || badgeWrap;
                    const txt = (numEl.innerText || "").trim();
                    if (/^[1-9]\d{0,2}\+?$|^99\+$/.test(txt)) unread = txt;
                } else {
                    // Drawer fallback: explicit unread badge only (strictly excluding 🔥 streak container)
                    const altBadge = [...root.querySelectorAll('[class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], .semi-badge-count')]
                        .find(b => isVis(b) && !b.closest('.commonStreakstreakContainer'));
                    if (altBadge) {
                        const txt = (altBadge.innerText || "").trim();
                        if (/^[1-9]\d{0,2}\+?$|^99\+$/.test(txt)) unread = txt;
                    }
                }
                const mutedDot = root.querySelector('.ConversationItemUnReadCountmutedUnreadBadge, [class*="mutedUnreadBadge"]');
                const mutedUnread = Boolean(mutedDot && isVis(mutedDot));
                let heatDays = null;
                let heatRaw = "";
                const streakEl = root.querySelector('.commonStreaknormalText') || root.querySelector('.commonStreakstreakContainer');
                if (streakEl && isVis(streakEl)) {
                    heatRaw = (streakEl.innerText || "").trim();
                    const m = heatRaw.match(/\d+/);
                    if (m) heatDays = parseInt(m[0], 10);
                }
                return {unread, mutedUnread, heatDays, heatRaw};
            };
            const extractLiveFallbackLines = (root, badges) => {
                // Use LIVE node innerText (preserves CSS block line breaks) and strip only exact badge lines
                const rawLines = (root.innerText || "").split("\n").map(s => s.trim()).filter(Boolean);
                let skippedHeat = false;
                let skippedUnread = false;
                const out = [];
                for (const ln of rawLines) {
                    if (!skippedHeat && badges.heatDays !== null && (ln === String(badges.heatDays) || (badges.heatRaw && ln === badges.heatRaw))) {
                        skippedHeat = true;
                        continue;
                    }
                    if (!skippedUnread && badges.unread && ln === badges.unread) {
                        skippedUnread = true;
                        continue;
                    }
                    out.push(ln);
                }
                return out;
            };
            const readIsGroupFromFiber = (root) => {
                try {
                    const fk = Object.keys(root).find(k => k.startsWith('__reactFiber'));
                    let f = fk ? root[fk] : null;
                    for (let d = 0; d < 12 && f; d++, f = f.return) {
                        const p = f.memoizedProps || {};
                        const conv = p.conversation || (p.data && p.data.conversation) || null;
                        if (conv && typeof conv === 'object' && conv.bizType !== undefined) {
                            return conv.bizType === 2;
                        }
                    }
                } catch (_) {}
                return null;
            };

            const isChatPage = location.pathname.startsWith("/chat");
            const convItems = [...document.querySelectorAll('.conversationConversationItemwrapper[data-e2e="conversation-item"]')]
                .filter(e => {
                    const r = e.getBoundingClientRect();
                    return isVis(e) && r.width >= 150 && r.height >= 40 && r.top >= 40;
                })
                .sort((a, b) => a.getBoundingClientRect().y - b.getBoundingClientRect().y);

            let convs = [];
            if (convItems.length) {
                convs = convItems.slice(0, 15).map(el => {
                    const badges = extractBadges(el);
                    const titleEl = el.querySelector('.conversationConversationItemtitle');
                    const timeEl = el.querySelector('.ConversationItemTagNextToTitletimeStr');
                    const previewEl = el.querySelector('.ConversationItemDeschintWrapper, .ConversationItemHintHint, .ConversationItemDescleft');
                    let name = titleEl ? (titleEl.innerText || "").trim() : "";
                    let timeStr = timeEl ? (timeEl.innerText || "").trim() : "";
                    let preview = previewEl ? (previewEl.innerText || "").replace(/\s+/g, " ").trim() : "";
                    if (!name || (!timeStr && !preview)) {
                        const l = extractLiveFallbackLines(el, badges);
                        const timeIdx = l.findIndex(x => timeRe.test(x));
                        if (!name) name = l[0] || "";
                        if (!timeStr && timeIdx >= 0) timeStr = l[timeIdx];
                        if (!preview) preview = timeIdx >= 0 ? l.slice(timeIdx + 1).join(" ") : l.slice(1).join(" ");
                    }
                    const isGroup = readIsGroupFromFiber(el);
                    return {
                        name,
                        unread: badges.unread,
                        muted_unread: badges.mutedUnread,
                        heat_days: badges.heatDays,
                        is_group: isGroup,
                        time: timeStr,
                        preview: preview.slice(0, 90),
                    };
                }).filter(c => c.name && !noise.test(c.name));
            } else {
                const rows = [...document.querySelectorAll("div,li")]
                    .filter(e => {
                        const r = e.getBoundingClientRect();
                        const inZone = isChatPage
                            ? (r.left >= 0 && r.left < 360 && r.top >= 50 && r.width >= 180 && r.height >= 48 && r.height <= 96)
                            : (r.left > 780 && r.top > 60 && r.width >= 200 && r.height >= 48 && r.height <= 96);
                        if (!inZone) return false;
                        const t = (e.innerText || "").trim();
                        return t && timeRe.test(t) && !noise.test(t) && !t.includes("隐私设置");
                    })
                    .map(e => {
                        const r = e.getBoundingClientRect();
                        const badges = extractBadges(e);
                        const lines = extractLiveFallbackLines(e, badges);
                        return {y: Math.round(r.y), lines, badges, raw: lines.join(" | ").slice(0, 140)};
                    });
                const byY = new Map();
                for (const row of rows) {
                    const key = Math.round(row.y / 20);
                    const prev = byY.get(key);
                    if (!prev || (row.lines.length >= prev.lines.length && row.raw.length <= prev.raw.length + 20)) {
                        byY.set(key, row);
                    }
                }
                convs = [...byY.values()].sort((a,b) => a.y - b.y).slice(0, 15).map(row => {
                    const l = row.lines;
                    const timeIdx = l.findIndex(x => timeRe.test(x));
                    const name = l[0] || "";
                    const timeStr = timeIdx >= 0 ? l[timeIdx] : "";
                    const preview = timeIdx >= 0 ? l.slice(timeIdx + 1).join(" ") : l.slice(1).join(" ");
                    return {
                        name,
                        unread: row.badges.unread,
                        muted_unread: row.badges.mutedUnread,
                        heat_days: row.badges.heatDays,
                        time: timeStr,
                        preview: preview.slice(0, 90),
                    };
                }).filter(c => c.name && !noise.test(c.name));
            }
            const headerBadges = [...document.querySelectorAll("header *")].filter(e => {
                const t = (e.innerText || "").trim();
                const r = e.getBoundingClientRect();
                return /^[1-9]\d{0,2}$|^99\+$/.test(t) && r.left > 1000 && r.top < 80;
            }).map(e => (e.innerText || "").trim());
            return {headerBadges: [...new Set(headerBadges)], conversations: convs};
        })()""") or {"headerBadges": [], "conversations": []}
        norm_convs = []
        for raw_c in (dom_info.get("conversations") or []):
            nc = douyin_chat.normalize_inbox_conversation(raw_c)
            if nc:
                norm_convs.append(nc)

        if args.park_after:
            cdp.pause_media()

        db_set("fsm_state", "IDLE")
        db_set("last_ok_ts", time.strftime("%Y-%m-%dT%H:%M:%S+08:00"))
        db_set("consecutive_failures", "0")
        out_json({
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": "chat",
            "target_id": cdp.target_id,
            "chat_tab_created": bool(chat_ensured.get("created", False)),
            "url": health["url"],
            "drawer_opened": clicked,
            "search_mode_exited": bool(search_mode_exited),
            "im_xhr_seen": im_urls[:12],
            "unread_badges": dom_info.get("headerBadges") or [],
            "conversations": norm_convs,
        })
    except Exception as e:
        db_set("last_error", str(e)[:200])
        fails = int(db_get("consecutive_failures", "0") or "0") + 1
        db_set("consecutive_failures", str(fails))
        log_event("ERROR", "check_inbox", str(e))
        out_json({"ok": False, "tab_role": "chat", "error": str(e)}, 1)
    finally:
        cdp.close()


def cmd_read_chat(args):
    """Read-only structured messages & shared work URLs from a specific private/group conversation."""
    t0 = time.time()
    scroll_up = douyin_chat.clamp_scroll_up_steps(getattr(args, "scroll_up", 0))
    raw_limit = getattr(args, "limit", None)
    if raw_limit is None:
        effective_limit = 200 if scroll_up > 0 else 15
    else:
        effective_limit = max(1, int(raw_limit))

    cdp, chat_ensured = connect_chat_hydrated(bring_to_front=True)
    try:
        health = check_page_health(cdp)
        if not health["logged_in"] or health["captcha_detected"]:
            out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 3)
        if not is_chat_url(health["url"]):
            cdp.call("Page.navigate", {"url": CHAT_URL})
            _ensure_chat_tab(wait_hydrated=True, timeout=12.0)
        opened = douyin_chat.ensure_conversation_open(cdp, args.chat)
        if not opened.get("ok"):
            diag = {} if "diag_screenshot" in opened else cdpmod.capture_failure_diag(
                cdp, "read_chat_open_failed", hint={"chat": args.chat}
            )
            out_json({"ok": False, "tab_role": "chat", "error": opened.get("error"), "chat": args.chat, **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened}, **diag}, 4)
        if scroll_up > 0:
            res = douyin_chat.scroll_chat_history_up(
                cdp, steps=scroll_up, chat_name=args.chat, limit=effective_limit
            )
        else:
            res = douyin_chat.collect_chat_messages(cdp, args.chat, limit=effective_limit)
            res["scroll_up_steps"] = 0
            res["loaded_more"] = False
        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat_tab_created"] = bool(chat_ensured.get("created", False))
        res["found_via"] = opened.get("found_via")
        out_json(cdpmod.sanitize_surrogates(res), 0 if res.get("ok") else 4)
    finally:
        cdp.close()


def cmd_reply(args):
    """
    Natural human-paced DM/group reply with optional single-message quote (--quote),
    group @mentions (--mention), and local image (--image).
    """
    text = getattr(args, "text", "") or ""
    image_path = (getattr(args, "image", "") or "").strip()
    if not text and not image_path:
        out_json({
            "ok": False,
            "tab_role": "chat",
            "error": "missing_text_and_image",
            "detail": "请至少提供 --text（或 say 的文本）或 --image 本地图片路径。",
        }, 2)

    img_check = None
    if image_path:
        img_check = douyin_chat.validate_local_image(image_path)
        if not img_check.get("ok"):
            out_json({
                "ok": False,
                "tab_role": "chat",
                "error": img_check.get("error") or "invalid_image",
                "image": img_check,
            }, 2)

    gate_info = evaluate_chat_send_gates(args.chat, bool(args.send), text=text)
    blocked_by = gate_info["blocked_by"]
    last_sec = gate_info["last_sec"]
    # Light human-like spacing only when firing back-to-back within 2.5s (no rigid hourly quota wall)
    if args.send and not blocked_by and last_sec is not None and 0 <= last_sec < 3:
        time.sleep(random.uniform(1.2, 2.6))

    mentions = [m for m in (getattr(args, "mention", None) or []) if (m or "").strip()]
    quote_query = (getattr(args, "quote", None) or "").strip()

    cdp, chat_ensured = connect_chat_hydrated(bring_to_front=True)
    try:
        health = check_page_health(cdp)
        if not health["logged_in"] or health["captcha_detected"]:
            out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 3)
        if not is_chat_url(health["url"]):
            out_json({"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health['url']}"}, 1)

        # Phase 2 safety guards on real --send BEFORE any DOM clicks (even opening conversation)
        if not blocked_by:
            guard = cdpmod.evaluate_write_safety_guards(
                "chat_send",
                cdp=cdp,
                db_path=STATE_DB,
                send_env_file=SEND_ENV_FILE,
            )
            if not guard["ok"]:
                out_json(cdpmod.sanitize_surrogates({
                    "ok": False,
                    "tab_role": "chat",
                    "dry_run": False,
                    "sent": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": args.chat,
                }), cdpmod.EXIT_BLOCKED_GATE)

        opened = douyin_chat.ensure_conversation_open(cdp, args.chat)
        if not opened.get("ok"):
            diag = {} if "diag_screenshot" in opened else cdpmod.capture_failure_diag(
                cdp, "reply_open_chat_failed", hint={"chat": args.chat}
            )
            out_json({
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **diag,
            }, 4)

        # Dry-run image verification (NEVER calls DOM.setFileInputFiles when blocked_by is non-empty!)
        image_dryrun_info = None
        if image_path and blocked_by:
            image_dryrun_info = douyin_chat.send_chat_image(cdp, img_check["path"], dry_run=True)
            if not image_dryrun_info.get("ok"):
                diag = cdpmod.capture_failure_diag(
                    cdp, "reply_image_input_check_failed", hint={"chat": args.chat}
                )
                out_json({
                    "ok": False,
                    "tab_role": "chat",
                    "error": image_dryrun_info.get("error") or "image_input_check_failed",
                    "image": img_check,
                    "image_check": image_dryrun_info,
                    "blocked_by": blocked_by,
                    **diag,
                }, 4)

        has_text_payload = bool(text or quote_query or mentions)

        quote_info = None
        mention_info = None
        composer_preview = ""

        # If dry-run, stage quote/mentions/text preview in composer (never image upload!) and clean up
        if blocked_by:
            if has_text_payload:
                if quote_query:
                    quote_info = douyin_chat.quote_message_in_open_chat(cdp, args.chat, quote_query)
                    if not quote_info.get("ok"):
                        diag = {} if "diag_screenshot" in quote_info else cdpmod.capture_failure_diag(
                            cdp, "reply_quote_failed", hint={"chat": args.chat}
                        )
                        out_json({"ok": False, "tab_role": "chat", "error": quote_info.get("error"), "quote": quote_info, "blocked_by": blocked_by, **diag}, 4)

                focus_pre = focus_chat_input(cdp, click=True, move_caret_end=True)
                if not focus_pre.get("found"):
                    if quote_info:
                        douyin_chat.clear_quote_bar(cdp)
                    out_json({"ok": False, "tab_role": "chat", "error": "chat_input_not_found", "blocked_by": blocked_by}, 1)
                if not focus_pre.get("focused"):
                    if quote_info:
                        douyin_chat.clear_quote_bar(cdp)
                    out_json({"ok": False, "tab_role": "chat", "error": "chat_input_focus_failed", "blocked_by": blocked_by}, 1)

                if mentions:
                    mention_info = douyin_chat.insert_group_mentions(cdp, mentions)
                    if not mention_info.get("ok"):
                        diag = {} if "diag_screenshot" in mention_info else cdpmod.capture_failure_diag(
                            cdp, "reply_mention_failed", hint={"chat": args.chat}
                        )
                        douyin_chat.clear_chat_composer(cdp)
                        if quote_info:
                            douyin_chat.clear_quote_bar(cdp)
                        out_json({"ok": False, "tab_role": "chat", "error": mention_info.get("error"), "mentions": mention_info, "blocked_by": blocked_by, **diag}, 4)

                if text:
                    cdp.call("Input.insertText", {"text": text})
                    time.sleep(min(2.6, 0.40 + len(text) * 0.03) + random.uniform(0.15, 0.55))

                composer_preview = str(cdp.eval_js("""(document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\\u200b/g, '').trim()""") or "")

            cdp.bring_to_front()
            time.sleep(0.1)
            shot = (
                str(cdpmod.TMP_DIR / "douyin-dryrun.jpg")
                if (os.environ.get("SEESTARS_TMP_DIR") or "").strip()
                else "/tmp/douyin-dryrun.jpg"
            )
            res = cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 65})
            Path(shot).parent.mkdir(parents=True, exist_ok=True)
            Path(shot).write_bytes(base64.b64decode(res["data"]))
            cleaned_composer = False
            cleaned_quote = False
            if has_text_payload and not getattr(args, "keep_draft", False):
                cleaned_composer = douyin_chat.clear_chat_composer(cdp)
                if quote_info:
                    cleaned_quote = douyin_chat.clear_quote_bar(cdp)
            log_event("INFO", "reply_dryrun", f"chat={args.chat} has_img={bool(image_path)} blocked={blocked_by}")
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "tab_role": "chat",
                "dry_run": True,
                "sent": False,
                "blocked_by": blocked_by,
                "chat": args.chat,
                "image": img_check,
                "image_input": (image_dryrun_info or {}).get("image_input"),
                "image_staged": False,
                "quote": quote_info,
                "mentions": mention_info,
                "composer_preview": composer_preview[:200],
                "preview_chars": len(text),
                "cleaned_up": {"composer": cleaned_composer, "quote_bar": cleaned_quote},
                "screenshot": shot,
            }))

        # All 3 gates + Phase 2 safety guards open -> LIVE SEND
        db_set("fsm_state", "SEND_VERIFY")
        image_send_info = None
        image_verified = True
        if image_path:
            image_send_info = douyin_chat.send_chat_image(cdp, img_check["path"], dry_run=False)
            image_verified = bool(image_send_info.get("ok"))
            if not image_verified and not has_text_payload:
                if image_send_info.get("sent"):
                    try:
                        cdpmod.record_write_fuse_event("chat_send", target_key=args.chat, db_path=STATE_DB)
                    except Exception:
                        pass
                db_set("fsm_state", "IDLE")
                log_event("WARN", "reply_image_failed", f"chat={args.chat} err={image_send_info.get('error')}")
                out_json(cdpmod.sanitize_surrogates({
                    "ok": False,
                    "tab_role": "chat",
                    "dry_run": False,
                    "sent": bool(image_send_info.get("sent")),
                    "verified": False,
                    "chat": args.chat,
                    "image": img_check,
                    "image_send": image_send_info,
                    "error": image_send_info.get("error") or "image_send_unverified",
                }), 3)
            if has_text_payload:
                time.sleep(random.uniform(0.6, 1.2))

        text_verified = True
        focus_post: Dict[str, Any] = {}
        send_xhrs: List[Dict[str, Any]] = []
        dom_present: Optional[bool] = None

        if has_text_payload:
            if quote_query:
                quote_info = douyin_chat.quote_message_in_open_chat(cdp, args.chat, quote_query)
                if not quote_info.get("ok"):
                    db_set("fsm_state", "IDLE")
                    out_json({"ok": False, "tab_role": "chat", "error": quote_info.get("error"), "quote": quote_info, "image_send": image_send_info}, 4)

            focus_pre = focus_chat_input(cdp, click=True, move_caret_end=True)
            if not focus_pre.get("found"):
                if quote_info:
                    douyin_chat.clear_quote_bar(cdp)
                db_set("fsm_state", "IDLE")
                out_json({"ok": False, "tab_role": "chat", "error": "chat_input_not_found", "image_send": image_send_info}, 1)
            if not focus_pre.get("focused"):
                if quote_info:
                    douyin_chat.clear_quote_bar(cdp)
                db_set("fsm_state", "IDLE")
                out_json({"ok": False, "tab_role": "chat", "error": "chat_input_focus_failed", "image_send": image_send_info}, 1)

            if mentions:
                mention_info = douyin_chat.insert_group_mentions(cdp, mentions)
                if not mention_info.get("ok"):
                    douyin_chat.clear_chat_composer(cdp)
                    if quote_info:
                        douyin_chat.clear_quote_bar(cdp)
                    db_set("fsm_state", "IDLE")
                    out_json({"ok": False, "tab_role": "chat", "error": mention_info.get("error"), "mentions": mention_info, "image_send": image_send_info}, 4)

            if text:
                cdp.call("Input.insertText", {"text": text})
                time.sleep(min(2.6, 0.40 + len(text) * 0.03) + random.uniform(0.15, 0.55))

            focus_send = focus_chat_input(cdp, click=False, move_caret_end=True)
            if not focus_send.get("focused"):
                db_set("fsm_state", "IDLE")
                out_json({"ok": False, "tab_role": "chat", "error": "chat_input_lost_focus_before_send", "image_send": image_send_info}, 1)

            cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
            cdp.events.clear()
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "windowsVirtualKeyCode": 13})
            time.sleep(0.05)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "windowsVirtualKeyCode": 13})
            cdp.pump_events(2.0)

            focus_post = focus_chat_input(cdp, click=True, move_caret_end=True)

            batch, cdp.events = cdp.events, []
            for ev in batch:
                if ev.get("method") == "Network.responseReceived":
                    resp = ev["params"].get("response", {})
                    u = resp.get("url", "")
                    if any(k in u for k in ("send_message", "message/send", "/im/", "im_api")):
                        send_xhrs.append({"status": resp.get("status"), "url": u.split("?")[0][-70:]})

            probe_text = text[:20] if text else (mentions[0][:20] if mentions else "")
            if probe_text:
                text_json = json.dumps(probe_text)
                dom_present = bool(cdp.eval_js(f"""(() => document.body.innerText.includes({text_json}))()"""))
            else:
                dom_present = True
            http_ok = any(x.get("status") == 200 for x in send_xhrs) if send_xhrs else None
            text_verified = bool(dom_present and (http_ok is True or http_ok is None))

        verified = bool(image_verified and text_verified)
        with db_conn() as con:
            con.execute("INSERT INTO send_log(chat_name) VALUES(?)", (args.chat,))
        try:
            cdpmod.record_write_fuse_event("chat_send", target_key=args.chat, db_path=STATE_DB)
        except Exception:
            pass
        cooldown_info = None
        rate_limited = False
        if verified:
            cdpmod.reset_cooldown_streak_on_success(db_path=STATE_DB)
        else:
            toast = cdpmod.capture_visible_toast(cdp)
            if toast and cdpmod.RATE_LIMIT_MSG_RE.search(toast):
                rate_limited = True
                try:
                    cooldown_info = cdpmod.record_rate_limit_cooldown(f"chat_send:{toast}", db_path=STATE_DB)
                except Exception:
                    pass
        db_set("fsm_state", "IDLE")
        log_event("INFO", "reply_sent", f"chat={args.chat} has_img={bool(image_path)} verified={verified} xhr={len(send_xhrs)}")
        out_json(cdpmod.sanitize_surrogates({
            "ok": verified,
            "tab_role": "chat",
            "chat_tab_created": bool(chat_ensured.get("created", False)),
            "dry_run": False,
            "sent": True,
            "verified": verified,
            "rate_limited": rate_limited,
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "input_refocused": bool(focus_post.get("focused")) if has_text_payload else None,
            "dom_present": dom_present,
            "send_xhrs": send_xhrs[:8],
            "chat": args.chat,
            "image": img_check,
            "image_send": image_send_info,
            "quote": quote_info,
            "mentions": mention_info,
        }), 0 if verified else 3)
    finally:
        cdp.close()


def cmd_chat_react(args):
    """React with an emoji to a specific message in a /chat conversation (default dry-run, --send executes)."""
    t0 = time.time()
    gate_info = evaluate_chat_send_gates(args.chat, bool(args.send))
    blocked_by = gate_info["blocked_by"]

    cdp, chat_ensured = connect_chat_hydrated(bring_to_front=True)
    try:
        health = check_page_health(cdp)
        if not health["logged_in"] or health["captcha_detected"]:
            out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 3)
        if not is_chat_url(health["url"]):
            out_json({"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health['url']}"}, 1)

        if not blocked_by:
            guard = cdpmod.evaluate_write_safety_guards(
                "chat_react",
                cdp=cdp,
                db_path=STATE_DB,
                send_env_file=SEND_ENV_FILE,
            )
            if not guard["ok"]:
                out_json(cdpmod.sanitize_surrogates({
                    "ok": False,
                    "ms": round((time.time() - t0) * 1000, 1),
                    "tab_role": "chat",
                    "dry_run": False,
                    "reacted": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": args.chat,
                }), cdpmod.EXIT_BLOCKED_GATE)

        opened = douyin_chat.ensure_conversation_open(cdp, args.chat)
        if not opened.get("ok"):
            diag = {} if "diag_screenshot" in opened else cdpmod.capture_failure_diag(
                cdp, "chat_react_open_failed", hint={"chat": args.chat}
            )
            out_json({
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **diag,
            }, 4)

        res = douyin_chat.react_to_message_in_open_chat(
            cdp,
            chat_name=args.chat,
            target_query=args.target,
            emoji_query=args.emoji,
            dry_run=bool(blocked_by),
        )
        if not blocked_by:
            if res.get("ok") or res.get("reacted"):
                try:
                    cdpmod.record_write_fuse_event("chat_react", target_key=args.chat, db_path=STATE_DB)
                except Exception:
                    pass
            if res.get("ok"):
                cdpmod.reset_cooldown_streak_on_success(db_path=STATE_DB)
            else:
                toast = cdpmod.capture_visible_toast(cdp)
                if toast and cdpmod.RATE_LIMIT_MSG_RE.search(toast):
                    res["rate_limited"] = True
                    try:
                        res["cooldown"] = cdpmod.record_rate_limit_cooldown(f"chat_react:{toast}", db_path=STATE_DB)
                    except Exception:
                        pass
        if not res.get("ok") and "diag_screenshot" not in res:
            res.update(cdpmod.capture_failure_diag(cdp, "chat_react_failed", hint={"chat": args.chat, "error": res.get("error", "")}))
        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat"] = args.chat
        res["chat_tab_created"] = bool(chat_ensured.get("created", False))
        if blocked_by:
            res["blocked_by"] = blocked_by
        log_event(
            "INFO" if res.get("ok") else "WARN",
            "chat_react_dryrun" if blocked_by else "chat_react",
            f"chat={args.chat} target={args.target} emoji={args.emoji} ok={res.get('ok')}",
        )
        out_json(cdpmod.sanitize_surrogates(res), 0 if res.get("ok") else 4)
    finally:
        cdp.close()


def cmd_chat_recall(args):
    """Recall one of OUR OWN messages in a /chat conversation (default dry-run, --send executes)."""
    t0 = time.time()
    gate_info = evaluate_chat_send_gates(args.chat, bool(args.send))
    blocked_by = gate_info["blocked_by"]

    cdp, chat_ensured = connect_chat_hydrated(bring_to_front=True)
    try:
        health = check_page_health(cdp)
        if not health["logged_in"] or health["captcha_detected"]:
            out_json({"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, 3)
        if not is_chat_url(health["url"]):
            out_json({"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health['url']}"}, 1)

        if not blocked_by:
            guard = cdpmod.evaluate_write_safety_guards(
                "chat_recall",
                cdp=cdp,
                db_path=STATE_DB,
                send_env_file=SEND_ENV_FILE,
            )
            if not guard["ok"]:
                out_json(cdpmod.sanitize_surrogates({
                    "ok": False,
                    "ms": round((time.time() - t0) * 1000, 1),
                    "tab_role": "chat",
                    "dry_run": False,
                    "recalled": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": args.chat,
                }), cdpmod.EXIT_BLOCKED_GATE)

        opened = douyin_chat.ensure_conversation_open(cdp, args.chat)
        if not opened.get("ok"):
            diag = {} if "diag_screenshot" in opened else cdpmod.capture_failure_diag(
                cdp, "chat_recall_open_failed", hint={"chat": args.chat}
            )
            out_json({
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **diag,
            }, 4)

        res = douyin_chat.recall_message_in_open_chat(
            cdp,
            chat_name=args.chat,
            target_query=args.target,
            dry_run=bool(blocked_by),
        )
        if not blocked_by:
            if res.get("ok") or res.get("recalled"):
                try:
                    cdpmod.record_write_fuse_event("chat_recall", target_key=args.chat, db_path=STATE_DB)
                except Exception:
                    pass
            if res.get("ok"):
                cdpmod.reset_cooldown_streak_on_success(db_path=STATE_DB)
            elif res.get("error") != "cannot_recall_other_users_message":
                toast = cdpmod.capture_visible_toast(cdp)
                if toast and cdpmod.RATE_LIMIT_MSG_RE.search(toast):
                    res["rate_limited"] = True
                    try:
                        res["cooldown"] = cdpmod.record_rate_limit_cooldown(f"chat_recall:{toast}", db_path=STATE_DB)
                    except Exception:
                        pass
        exit_code = 0 if res.get("ok") else (2 if res.get("error") == "cannot_recall_other_users_message" else 4)
        if exit_code == 4 and "diag_screenshot" not in res:
            res.update(cdpmod.capture_failure_diag(cdp, "chat_recall_failed", hint={"chat": args.chat, "error": res.get("error", "")}))
        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat"] = args.chat
        res["chat_tab_created"] = bool(chat_ensured.get("created", False))
        if blocked_by:
            res["blocked_by"] = blocked_by
        log_event(
            "INFO" if res.get("ok") else "WARN",
            "chat_recall_dryrun" if blocked_by else "chat_recall",
            f"chat={args.chat} target={args.target} ok={res.get('ok')} err={res.get('error', '')}",
        )
        out_json(cdpmod.sanitize_surrogates(res), exit_code)
    finally:
        cdp.close()


def cmd_dm_user(args):
    """
    Initiate a DM thread from a creator's profile (/user/<sec_uid>) while strictly preserving
    dual-Tab isolation (NEVER leaves or navigates work Tab onto /chat).
    """
    t0 = time.time()
    try:
        profile_url = douyin_chat.normalize_dm_profile_url(args.target)
    except ValueError as e:
        out_json({"ok": False, "tab_role": "work", "error": str(e), "target": args.target}, 2)

    cdp = connect(role="work", bring_to_front=True)
    work_tid = cdp.target_id
    should_park = not bool(getattr(args, "no_park", False))
    try:
        cdp.pause_media()
        cdp.call("Page.navigate", {"url": profile_url})
        wait_base = max(0.8, float(getattr(args, "wait", 2.5)))
        time.sleep(min(2.0, wait_base))
        cdp.pause_media()

        safety = cdpmod.check_safety(cdp)
        if safety.get("captcha_detected") or safety.get("login_expired"):
            cdpmod.log_safety_pause("dm_user_safety", f"url={safety.get('url')}")
            out_json({"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": safety}, 3)

        # Poll for profile SPA hydration (Douyin SSR renders a dead '私信' button without React onClick
        # before unmounting and re-hydrating the real interactive button around ~4.5s on Raspberry Pi 5).
        btn = douyin_chat.locate_profile_dm_button(cdp)
        hydrate_dl = time.time() + max(9.0, wait_base + 6.5)
        while (not btn.get("found") or not btn.get("hydrated", True)) and time.time() < hydrate_dl:
            time.sleep(0.45)
            cdp.pause_media()
            btn = douyin_chat.locate_profile_dm_button(cdp)
        if not btn.get("found"):
            safety_post = cdpmod.check_safety(cdp)
            if safety_post.get("captcha_detected") or safety_post.get("login_expired"):
                cdpmod.log_safety_pause("dm_user_safety", f"url={safety_post.get('url')}")
                out_json({"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": safety_post}, 3)

        profile_title = str(cdp.eval_js("document.title || ''") or "").strip()
        if not btn.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp, "dm_user_button_not_found", hint={"profile_url": profile_url}
            )
            out_json({
                "ok": False,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "work",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "error": "profile_dm_button_not_found",
                **diag,
            }, 4)

        href = str(btn.get("href") or "").strip()
        target_attr = str(btn.get("target_attr") or "").strip()
        # Guard dual-Tab isolation: if button is a same-tab <a href="/chat...">, DO NOT navigate work Tab to /chat!
        if href and is_chat_url(urllib.parse.urljoin("https://www.douyin.com", href)) and target_attr != "_blank":
            dm_url = urllib.parse.urljoin("https://www.douyin.com", href)
            chat_cdp, _ = connect_chat_hydrated(bring_to_front=True)
            try:
                chat_cdp.call("Page.navigate", {"url": dm_url})
                _ensure_chat_tab(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "chat_tab_navigated",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_url": cur_chat_url,
                "chat_title": cur_chat_title,
            }))

        tabs_before = {t.get("id", "") for t in list_page_tabs()}
        human_move_and_click(cdp, btn["x"], btn["y"])

        new_chat_tabs = []
        work_url_after = ""
        drawer: Dict[str, Any] = {"open": False}
        click_dl = time.time() + 3.5
        while True:
            time.sleep(0.5)
            tabs_after = list_page_tabs()
            new_tabs = [t for t in tabs_after if t.get("id", "") not in tabs_before]
            new_chat_tabs = [t for t in new_tabs if is_chat_url(t.get("url", ""))]
            work_url_after = str(cdp.eval_js("location.href") or "").strip()
            if is_chat_url(work_url_after) or new_chat_tabs:
                break
            drawer = douyin_chat.inspect_inline_dm_drawer(cdp)
            if drawer.get("open") or time.time() >= click_dl:
                break

        # Enforce dual-Tab isolation if clicking 私信 navigated work Tab itself to /chat
        if is_chat_url(work_url_after):
            # Park work Tab back to about:blank FIRST so work_tid is no longer on /chat
            # when connect_chat_hydrated() scans /json/list (prevents connecting to work_tid
            # and then destroying it in finally).
            cdpmod.park_work_and_refocus_chat(cdp, work_target_id=work_tid)
            should_park = False
            chat_cdp, _ = connect_chat_hydrated(bring_to_front=True)
            try:
                if work_url_after != chat_cdp.tab_url:
                    chat_cdp.call("Page.navigate", {"url": work_url_after})
                    _ensure_chat_tab(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "handed_off_to_chat_tab",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_url": cur_chat_url,
                "chat_title": cur_chat_title,
            }))

        if new_chat_tabs:
            ntab = new_chat_tabs[0]
            # Wait briefly for new /chat tab title & hand off cleanly
            time.sleep(1.0)
            refreshed = next((t for t in list_page_tabs() if t.get("id") == ntab.get("id")), ntab)
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "new_chat_tab_opened",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_target_id": refreshed.get("id", ""),
                "chat_url": refreshed.get("url", ""),
                "chat_title": refreshed.get("title", ""),
            }))

        if drawer.get("open"):
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "work",
                "mode": drawer.get("kind") or "im_dialog",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "drawer": drawer,
                "note": "私信弹窗 [data-e2e=im-dialog] 已在个人主页打开（work Tab 未跳转 /chat）；如需继续发消息请传 --no-park 或切回 chat Tab。",
            }))

        toast = cdpmod.capture_visible_toast(cdp) if hasattr(cdpmod, "capture_visible_toast") else ""
        diag = cdpmod.capture_failure_diag(
            cdp, "dm_thread_not_opened", hint={"profile_url": profile_url}
        )
        out_json(cdpmod.sanitize_surrogates({
            "ok": False,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": "work",
            "profile_url": profile_url,
            "profile_title": profile_title,
            "dm_button": btn,
            "toast_text": toast,
            "error": "dm_thread_not_opened_after_click",
            **diag,
        }), 4)
    finally:
        try:
            if should_park:
                cdpmod.park_work_and_refocus_chat(cdp, work_target_id=work_tid)
        except Exception:
            pass
        cdp.close()


def cmd_account(args):
    """Account fingerprint lock management: status | bind | reset (read-only chat Tab probe, never navigates)."""
    t0 = time.time()
    action = args.action
    if action == "reset":
        res = cdpmod.reset_account_fingerprint(db_path=STATE_DB)
        out_json({
            "ok": True,
            "action": "reset",
            "ms": round((time.time() - t0) * 1000, 1),
            **res,
        })

    if action == "bind":
        cdp = connect(role="chat", bring_to_front=False, create_if_missing=False)
        try:
            detail = cdpmod.probe_current_account_detail(cdp)
            account_id = detail.get("account_id")
            if not account_id:
                has_login = bool(cdpmod.check_login_cookies(cdp, retry_delay=0.2, fail_open=False))
                code = cdpmod.EXIT_CAPTCHA_OR_AUTH if not has_login else cdpmod.EXIT_FAILED_DEFINITE
                out_json({
                    "ok": False,
                    "action": "bind",
                    "tab_role": "chat",
                    "error": "login_expired" if not has_login else "account_id_unreadable",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, code)
            bound = cdpmod.bind_account_fingerprint(
                account_id,
                db_path=STATE_DB,
                source=str(detail.get("source") or ""),
            )
            out_json(cdpmod.sanitize_surrogates({
                "ok": True,
                "action": "bind",
                "tab_role": "chat",
                "ms": round((time.time() - t0) * 1000, 1),
                **bound,
            }))
        finally:
            cdp.close()

    # action == "status"
    bound_info = cdpmod.get_bound_account_fingerprint(db_path=STATE_DB)
    live_probe_ok = False
    probe_error = None
    verification: Optional[Dict[str, Any]] = None
    current_masked = None
    current_fp_short = None
    source = None
    cdp = None
    try:
        cdp = connect(role="chat", bring_to_front=False, create_if_missing=False)
        detail = cdpmod.probe_current_account_detail(cdp)
        account_id = detail.get("account_id")
        source = detail.get("source") or None
        live_probe_ok = bool(account_id)
        if account_id:
            current_masked = cdpmod.mask_account_id(account_id)
            current_fp_short = cdpmod.compute_account_fingerprint(account_id)[:12]
        verification = cdpmod.verify_account_fingerprint(account_id, db_path=STATE_DB)
    except Exception as exc:
        probe_error = str(cdpmod.sanitize_surrogates(str(exc)))[:160]
    finally:
        if cdp is not None:
            cdp.close()

    out_json(cdpmod.sanitize_surrogates({
        "ok": True,
        "action": "status",
        "tab_role": "chat",
        "ms": round((time.time() - t0) * 1000, 1),
        "account_lock": bound_info,
        "live_probe_ok": live_probe_ok,
        "current_masked_account": current_masked,
        "current_fingerprint_short": current_fp_short,
        "source": source,
        "verification": verification,
        **({"probe_error": probe_error} if probe_error else {}),
    }))


def cmd_fsm(args):
    if args.action == "show":
        with db_conn() as con:
            rows = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM patrol_state").fetchall()}
            allowed = [r["chat_name"] for r in con.execute("SELECT chat_name FROM allowed_chats").fetchall()]
            events = [dict(r) for r in con.execute("SELECT level, action, detail, created_at FROM events ORDER BY id DESC LIMIT 10").fetchall()]
        out_json({
            "ok": True,
            "state": rows,
            "allowed_chats": allowed,
            "account_lock": cdpmod.get_bound_account_fingerprint(db_path=STATE_DB),
            "cooldown": cdpmod.check_write_cooldown(db_path=STATE_DB),
            "recent_events": events,
        })
    elif args.action == "pause":
        db_set("fsm_state", "PAUSED_FOR_HUMAN")
        db_set("last_error", args.value or "manual_pause")
        log_event("WARN", "manual_pause", args.value or "")
        out_json({"ok": True, "fsm_state": "PAUSED_FOR_HUMAN"})
    elif args.action == "resume":
        db_set("fsm_state", "IDLE")
        db_set("last_error", "")
        db_set("consecutive_failures", "0")
        log_event("INFO", "manual_resume", args.value or "")
        out_json({"ok": True, "fsm_state": "IDLE"})
    elif args.action == "allow-chat":
        if not args.value:
            raise RuntimeError("Provide chat name")
        with db_conn() as con:
            con.execute("INSERT OR IGNORE INTO allowed_chats(chat_name, note) VALUES(?, 'added')", (args.value,))
        log_event("INFO", "allow_chat", args.value)
        out_json({"ok": True, "added_chat": args.value})
    elif args.action == "clear-cooldown":
        cd = cdpmod.clear_rate_limit_cooldown(db_path=STATE_DB)
        out_json({"ok": True, "cooldown": cd})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fast raw-CDP Douyin Web control CLI (dual-Tab isolated)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="状态体检（默认检查 chat Tab，不新建标签；可选 --ensure-chat 自愈）")
    p_status.add_argument("--tab", choices=["chat", "work"], default="chat")
    p_status.add_argument("--ensure-chat", action="store_true", default=False, help="体检前若 chat Tab 缺失则自动创建并等待水合")
    p_status.set_defaults(fn=cmd_status)

    p_echat = sub.add_parser("ensure-chat", help="确保 /chat Tab 存在并完成 DOM 水合（返回 created/hydrated/target_id/url）")
    p_echat.add_argument("--timeout", type=float, default=12.0, help="等待 /chat DOM 水合超时秒数（默认 12.0）")
    p_echat.add_argument("--no-wait-hydrated", dest="wait_hydrated", action="store_false", default=True, help="仅确保标签页存在，不等待 DOM 水合")
    p_echat.set_defaults(fn=cmd_ensure_chat)

    p_snap = sub.add_parser("snapshot", help="无障碍树快照并保存按 Tab 隔离的 @eN 引用（默认 work Tab）")
    p_snap.add_argument("--tab", choices=["chat", "work"], default="work")
    p_snap.add_argument("--interactive", action="store_true", default=True)
    p_snap.add_argument("--all", dest="interactive", action="store_false")
    p_snap.add_argument("--in-viewport", action="store_true", default=False, help="仅保留当前视口内可见元素（规避同 DOM 多视频重复按钮）")
    p_snap.add_argument("--limit", type=int, default=80)
    p_snap.set_defaults(fn=cmd_snapshot)

    p_open = sub.add_parser("open", help="在 work Tab 打开页面（绝不动 chat Tab）")
    p_open.add_argument("target")
    p_open.add_argument("--wait", type=float, default=2.5)
    p_open.add_argument("--pause-media", action="store_true", default=True)
    p_open.add_argument("--no-pause-media", dest="pause_media", action="store_false")
    p_open.set_defaults(fn=cmd_open)

    p_click = sub.add_parser("click", help="点击 @eN 或 CSS 选择器（默认 work Tab，交互前 bringToFront）")
    p_click.add_argument("--tab", choices=["chat", "work"], default="work")
    p_click.add_argument("target")
    p_click.add_argument("--wait", type=float, default=0.6)
    p_click.set_defaults(fn=cmd_click)

    p_fill = sub.add_parser("fill", help="向输入框填文本（默认 work Tab，交互前 bringToFront）")
    p_fill.add_argument("--tab", choices=["chat", "work"], default="work")
    p_fill.add_argument("target")
    p_fill.add_argument("text")
    p_fill.add_argument("--clear", action="store_true")
    p_fill.set_defaults(fn=cmd_fill)

    p_press = sub.add_parser("press", help="发送按键（默认 work Tab，交互前 bringToFront）")
    p_press.add_argument("--tab", choices=["chat", "work"], default="work")
    p_press.add_argument("key")
    p_press.add_argument("--wait", type=float, default=0.4)
    p_press.set_defaults(fn=cmd_press)

    p_scroll = sub.add_parser("scroll", help="拟人分段惯性滚动（默认 work Tab，自动识别可滚容器并校验位移）")
    p_scroll.add_argument("--tab", choices=["chat", "work"], default="work")
    p_scroll.add_argument("direction", choices=["up", "down"])
    p_scroll.add_argument("px", nargs="?", type=int, default=420)
    p_scroll.add_argument("--at", default=None, help="指定滚轮落点 x,y（如 960,400）")
    p_scroll.add_argument("--target", default=None, help="指定滚动目标元素（CSS 选择器或 @eN）")
    p_scroll.add_argument("--steps", type=int, default=None, help="分段步数（默认按距离自动 3-6 步）")
    p_scroll.set_defaults(fn=cmd_scroll)

    p_pause = sub.add_parser("pause-media", help="停播静音媒体元素（默认 work Tab）")
    p_pause.add_argument("--tab", choices=["chat", "work"], default="work")
    p_pause.set_defaults(fn=cmd_pause_media)

    p_park = sub.add_parser("park-work", help="停播并停泊 work Tab 到 about:blank（清理多余 work Tab 并切回 chat Tab）")
    p_park.add_argument("--target", choices=["blank", "self"], default="blank")
    p_park.add_argument("--keep-focus", action="store_true", default=False, help="停泊后不切回 chat Tab 前台焦点")
    p_park.set_defaults(fn=cmd_park_work)

    p_shot = sub.add_parser("screenshot", help="截小图（默认 chat Tab，截图前 bringToFront）")
    p_shot.add_argument("--tab", choices=["chat", "work"], default="chat")
    default_shot_out = (
        str(cdpmod.TMP_DIR / "douyin-shot.jpg")
        if (os.environ.get("SEESTARS_TMP_DIR") or "").strip()
        else "/tmp/douyin-shot.jpg"
    )
    p_shot.add_argument("--out", default=default_shot_out)
    p_shot.add_argument("--quality", type=int, default=70)
    p_shot.set_defaults(fn=cmd_screenshot)

    p_inbox = sub.add_parser("check-inbox", help="只读巡检私信（强制绑定 chat Tab，缺失自动水合恢复）")
    p_inbox.add_argument("--park-after", action="store_true", default=True)
    p_inbox.set_defaults(fn=cmd_check_inbox)

    p_rchat = sub.add_parser("read-chat", help="只读提取指定私聊/群聊最近消息、msg_id 与分享作品链接（chat Tab）")
    p_rchat.add_argument("chat", help="会话名称（如 示例群聊）")
    p_rchat.add_argument("--limit", type=int, default=None, help="读取最近消息条数（默认 15；指定 --scroll-up 时默认最多返回 200 条已加载消息）")
    p_rchat.add_argument("--scroll-up", type=int, default=0, help="向上惯性滚动加载更多历史消息的步数（0-10，默认 0）")
    p_rchat.set_defaults(fn=cmd_read_chat)

    p_reply = sub.add_parser("reply", help="私聊/群聊回复（支持 --text、--image 发图、--quote 引用与 --mention 艾特，默认 dry-run）")
    p_reply.add_argument("--chat", required=True)
    p_reply.add_argument("--text", default="", help="回复文本内容（可与 --image 同时使用，或仅传 --image）")
    p_reply.add_argument("--image", default="", help="发送本地图片路径（.jpg/.jpeg/.png/.webp/.gif，<=20MB；dry-run 绝不自动上传）")
    p_reply.add_argument("--quote", default="", help="引用单条消息（传 read-chat 返回的 msg_id、消息片段、last、last_other 或 last_me）")
    p_reply.add_argument("--mention", action="append", default=[], help="群聊艾特指定成员昵称（可重复传多次）")
    p_reply.add_argument("--keep-draft", action="store_true", default=False, help="dry-run 后保留草稿与引用栏不清空")
    p_reply.add_argument("--send", action="store_true")
    p_reply.set_defaults(fn=cmd_reply)

    p_say = sub.add_parser("say", help="便捷直接发送私聊/群聊（支持文本与 --image 发图、--quote、--mention，三道闸 + 后端验真）")
    p_say.add_argument("chat")
    p_say.add_argument("text", nargs="?", default="", help="回复文本内容（传 --image 时可省略）")
    p_say.add_argument("--image", default="", help="发送本地图片路径（.jpg/.jpeg/.png/.webp/.gif，<=20MB）")
    p_say.add_argument("--quote", default="", help="引用单条消息（msg_id / 消息片段 / last / last_other / last_me）")
    p_say.add_argument("--mention", action="append", default=[], help="群聊艾特指定成员昵称（可重复传多次）")
    p_say.set_defaults(fn=cmd_reply, send=True)

    p_creact = sub.add_parser("chat-react", help="对私聊/群聊中单条消息进行表情回应（右键气泡，默认 dry-run，--send 执行）")
    p_creact.add_argument("chat", help="会话名称")
    p_creact.add_argument("--target", default="last_other", help="目标消息（msg_id / 片段 / last / last_other / last_me，默认 last_other）")
    p_creact.add_argument("--emoji", required=True, help="表情名称或别名（如 赞/爱心/笑哭/like/heart/👍）")
    p_creact.add_argument("--send", action="store_true", default=False, help="真实执行点击（仍受 send.env 与白名单门禁保护）")
    p_creact.set_defaults(fn=cmd_chat_react)

    p_crecall = sub.add_parser("chat-recall", help="撤回自己在私聊/群聊中发出的消息（仅允许撤回本人消息，默认 dry-run，--send 执行）")
    p_crecall.add_argument("chat", help="会话名称")
    p_crecall.add_argument("--target", default="last_me", help="目标消息（msg_id / 片段 / last_me，默认 last_me）")
    p_crecall.add_argument("--send", action="store_true", default=False, help="真实执行撤回（仍受 send.env 与白名单门禁保护）")
    p_crecall.set_defaults(fn=cmd_chat_recall)

    p_dm = sub.add_parser("dm-user", help="从创作者主页发起私信会话（严守双 Tab 隔离，绝不让 work Tab 停留在 /chat）")
    p_dm.add_argument("target", help="创作者 sec_uid 或 /user/... 主页 URL")
    p_dm.add_argument("--wait", type=float, default=2.5, help="主页加载等待秒数（默认 2.5）")
    p_dm.add_argument("--no-park", action="store_true", default=False, help="结束后不自动停泊 work Tab（仅当未跳转到 /chat 时生效）")
    p_dm.set_defaults(fn=cmd_dm_user)

    if hasattr(douyin_read, "register_read_subparsers"):
        douyin_read.register_read_subparsers(sub)
    else:
        douyin_read.register_read_subparser(sub)
    douyin_comment.register_comment_subparser(sub)
    douyin_react.register_react_subparsers(sub)
    douyin_browse.register_browse_subparsers(sub)
    douyin_share.register_share_subparser(sub)

    p_acct = sub.add_parser("account", help="账号指纹锁管理（status / bind / reset；仅保存 SHA-256 哈希与脱敏预览）")
    p_acct.add_argument("action", choices=["status", "bind", "reset"])
    p_acct.set_defaults(fn=cmd_account)

    p_fsm = sub.add_parser("fsm")
    p_fsm.add_argument("action", choices=["show", "pause", "resume", "allow-chat", "clear-cooldown"])
    p_fsm.add_argument("value", nargs="?", default="")
    p_fsm.set_defaults(fn=cmd_fsm)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
