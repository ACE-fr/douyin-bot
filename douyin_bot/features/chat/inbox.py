#!/usr/bin/env python3
"""
douyin_bot.features.chat.inbox — /chat sidebar navigation, sticky search self-heal, & check-inbox.

Key v2.1 invariants:
  - ZERO CSS Modules primary paths (anchored on native [data-e2e="conversation-item"],
    [data-e2e="msg-item-content"], [data-e2e="msg-input"] + chat_probe.js + locator.js).
  - ZERO hardcoded 1280x720 pixel coordinates (all geometry checks use viewport ratios).
  - ZERO dynamic JS string interpolation and ZERO CDP Runtime domain enable.
  - 100% preserves sticky /chat search-mode auto-exit ("取消") and 🔥 heat_days vs unread separation.
"""
from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import selectors
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, diag, interact, safety
from douyin_bot.runtime.io_contract import EXIT_CAPTCHA_OR_AUTH
from douyin_bot.runtime.network import CDPNetworkTap
from .helpers import (
    call_js_file,
    call_js_fn,
    click_point,
    drain_network_tap,
    human_move_and_click,
    normalize_inbox_conversation,
)

_FIND_VISIBLE_CONV_JS = """(function(args) {
  "use strict";
  const target = String((args && args.target) || "");
  if (!target) return null;
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const isVis = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 10 && r.height > 10 && r.top >= 30 && r.bottom <= vh - 4;
  };
  // 1. Primary: native [data-e2e="conversation-item"] anchor (zero CSS Modules lock)
  const convItems = Array.from(document.querySelectorAll('[data-e2e="conversation-item"]'));
  for (const item of convItems) {
    if (!isVis(item)) continue;
    const r = item.getBoundingClientRect();
    const lines = String(item.innerText || "").split("\\n").map(s => s.trim()).filter(Boolean);
    const exactChild = Array.from(item.querySelectorAll("div,span,p"))
      .some(c => String(c.innerText || "").trim() === target);
    if ((lines.length && lines[0] === target) || exactChild) {
      return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
    }
  }
  // 2. Fallback: left sidebar & search result popover leaf nodes (relative viewport ratio)
  const els = Array.from(document.querySelectorAll("div,span,p,li")).filter(e => {
    if (!isVis(e)) return false;
    const t = String(e.innerText || "").trim();
    const r = e.getBoundingClientRect();
    return t === target && r.left < vw * 0.42;
  });
  if (!els.length) return null;
  els.sort((a, b) => a.children.length - b.children.length);
  const r = els[0].getBoundingClientRect();
  return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
})"""

_PROBE_OPEN_CHAT_JS = """(function() {
  "use strict";
  const msgCount = document.querySelectorAll('[data-e2e="msg-item-content"]').length;
  const msgInput = document.querySelector('[data-e2e="msg-input"]');
  let hasInput = false;
  if (msgInput) {
    const r = msgInput.getBoundingClientRect();
    hasInput = r.width > 80 && r.height > 20;
  }
  return {
    title: String(document.title || "").trim(),
    has_list: Boolean(msgCount > 0 || hasInput),
    msg_count: msgCount,
    has_input: hasInput
  };
})"""

_CLICK_CANCEL_FALLBACK_JS = """(function() {
  "use strict";
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const nodes = Array.from(document.querySelectorAll('button, [role="button"], span, div'));
  const btn = nodes.find(el => {
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 12 || r.height < 12 || r.width > 100 || r.height > 54) return false;
    if (r.left > vw * 0.45 || r.top > vh * 0.25) return false;
    return String(el.innerText || el.textContent || "").trim() === "取消";
  });
  if (btn) {
    btn.click();
    return true;
  }
  return false;
})"""

_OPEN_IM_DRAWER_JS = """(function() {
  "use strict";
  if (window.location && String(window.location.pathname || "").startsWith("/chat")) {
    return { already: true };
  }
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const existingConv = Array.from(document.querySelectorAll('[data-e2e="conversation-item"], [data-e2e="im-dialog"]'))
    .find(e => {
      const r = e.getBoundingClientRect();
      return r.width > 140 && r.height > 40;
    });
  if (existingConv) return { already: true };
  const headerRoot = document.querySelector("#douyin-header, header");
  if (!headerRoot) return null;
  const candidates = Array.from(headerRoot.querySelectorAll('div, span, a, button, [role="button"]'));
  for (const el of candidates) {
    const t = String(el.innerText || el.getAttribute("aria-label") || el.getAttribute("title") || "").trim();
    if (t === "消息" || t === "私信") {
      const r = el.getBoundingClientRect();
      if (r.width >= 16 && r.height >= 16 && r.left >= vw * 0.55 && r.top < vh * 0.16) {
        return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
      }
    }
  }
  return null;
})"""


def _find_visible_conversation_point(cdp: Any, chat_name: str) -> Optional[Dict[str, Any]]:
    """Locate a currently visible conversation entry matching chat_name in the /chat left sidebar."""
    res = call_js_fn(cdp, _FIND_VISIBLE_CONV_JS, args={"target": chat_name})
    return res if isinstance(res, dict) and res.get("x") is not None else None


def _click_and_wait_conversation_open(cdp: Any, pt: Dict[str, Any], chat_name: str) -> Dict[str, Any]:
    click_point(cdp, pt["x"], pt["y"], human=True)

    dl = time.time() + 4.0
    while time.time() < dl:
        time.sleep(0.20)
        st = call_js_fn(cdp, _PROBE_OPEN_CHAT_JS) or {}
        if st.get("has_list") and (st.get("title") == chat_name or st.get("msg_count", 0) > 0):
            time.sleep(0.25)
            return {"ok": True, "already_open": False, "title": st.get("title")}
    d = diag.capture_failure_diag(cdp, "chat_open_timeout", hint={"chat": chat_name})
    return {"ok": False, "error": f"chat_open_timeout:{chat_name}", **d}


def _probe_left_conversation_scroller(cdp: Any) -> Optional[Dict[str, Any]]:
    """Find the scrollable left-sidebar conversation list container via chat_probe.js (3rd ancestor of [data-e2e])."""
    res = call_js_file(cdp, "chat_probe.js", args={"action": "scroller"})
    if isinstance(res, dict) and res.get("px") is not None and res.get("py") is not None:
        if res.get("found", True) is False:
            return None
        return res
    return None


def _dispatch_inertial_wheel(cdp: Any, x: float, y: float, delta_y: int) -> None:
    """Dispatch smooth multi-step inertial mouseWheel events at (x, y)."""
    cdp.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved",
        "x": max(0.0, float(x) + random.uniform(-4.0, 4.0)),
        "y": max(0.0, float(y) + random.uniform(-3.0, 3.0)),
    })
    time.sleep(random.uniform(0.03, 0.06))
    for sd in interact.compute_scroll_steps(int(delta_y)):
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseWheel",
            "x": max(0.0, float(x) + random.uniform(-2.0, 2.0)),
            "y": max(0.0, float(y) + random.uniform(-2.0, 2.0)),
            "deltaX": 0,
            "deltaY": sd,
        })
        time.sleep(random.uniform(0.025, 0.055))


def exit_chat_search_mode_if_open(cdp: Any) -> bool:
    """
    Exit Douyin /chat sidebar search mode if active by clicking the visible "取消" button.
    In Douyin Web /chat, pressing Escape or clearing the search box leaves the search panel
    masking the conversation list (0x0 items) until "取消" is clicked.
    Returns True if search mode was active and exited cleanly, False otherwise.
    """
    try:
        st = call_js_file(cdp, "chat_probe.js", args={"action": "search_mode"})
    except Exception:
        return False
    if not isinstance(st, dict) or not st.get("in_search_mode"):
        return False

    pt = st.get("cancel_point") or st.get("cancel_pt")
    try:
        if isinstance(pt, dict) and pt.get("x") is not None and pt.get("y") is not None:
            click_point(cdp, pt["x"], pt["y"], human=True)
        else:
            call_js_fn(cdp, _CLICK_CANCEL_FALLBACK_JS)
    except Exception:
        pass

    dl = time.time() + 1.0
    while time.time() < dl:
        time.sleep(0.12)
        try:
            after = call_js_file(cdp, "chat_probe.js", args={"action": "search_mode"})
        except Exception:
            break
        if isinstance(after, dict) and not after.get("in_search_mode"):
            return True

    # Final classless JS .click() fallback if mouse click didn't exit search mode
    try:
        call_js_fn(cdp, _CLICK_CANCEL_FALLBACK_JS)
        time.sleep(0.20)
        after2 = call_js_file(cdp, "chat_probe.js", args={"action": "search_mode"})
        return bool(isinstance(after2, dict) and not after2.get("in_search_mode"))
    except Exception:
        return False


def _locate_chat_search_input(cdp: Any) -> Optional[Dict[str, Any]]:
    spec = selectors.get_selector_spec("chat_search_input")
    loc = call_js_file(cdp, "locator.js", args=spec.to_locator_args(stop_at_first_tier=True))
    if isinstance(loc, dict):
        if loc.get("found") and isinstance(loc.get("match"), dict):
            center = loc["match"].get("center")
            if isinstance(center, dict) and center.get("x") is not None:
                return {"x": float(center["x"]), "y": float(center["y"])}
        if loc.get("x") is not None and loc.get("y") is not None:
            return {"x": float(loc["x"]), "y": float(loc["y"])}
    return None


def _try_search_conversation(cdp: Any, chat_name: str) -> Optional[Dict[str, Any]]:
    """
    Fallback: if /chat exposes a sidebar search input, type chat_name, locate matching entry,
    click it, and return the open result. Always exits /chat search mode via "取消" cleanly.
    """
    inp = _locate_chat_search_input(cdp)
    if not inp:
        return None

    opened_result: Optional[Dict[str, Any]] = None
    try:
        click_point(cdp, inp["x"], inp["y"], human=True)
        time.sleep(0.10)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        time.sleep(0.08)
        cdp.call("Input.insertText", {"text": chat_name})
        time.sleep(0.60)

        pt = _find_visible_conversation_point(cdp, chat_name)
        if pt:
            opened = _click_and_wait_conversation_open(cdp, pt, chat_name)
            if opened.get("ok"):
                opened["found_via"] = "search"
                opened_result = opened
                return opened_result

        # Clear input text on miss before exiting search mode via "取消"
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
    except Exception:
        pass
    finally:
        exit_chat_search_mode_if_open(cdp)
    return opened_result


def ensure_conversation_open(
    cdp: Any,
    chat_name: str,
    max_scroll_steps: int = 8,
) -> Dict[str, Any]:
    """
    Ensure the specified conversation is open on the /chat tab.
    Lookup order:
      1. Already open check
      2. Self-heal any sticky /chat search mode ("取消")
      3. Visible left sidebar list (fast path via [data-e2e="conversation-item"])
      4. Smooth inertial scroll of left sidebar conversation list (down, and back up if scrolled)
      5. /chat sidebar search input fallback (if present)
    """
    probe_open = call_js_fn(cdp, _PROBE_OPEN_CHAT_JS) or {}
    cur_title = str(probe_open.get("title") or "").strip()
    has_list = bool(probe_open.get("has_list"))
    if cur_title == chat_name and has_list:
        return {"ok": True, "already_open": True, "found_via": "already_open", "title": cur_title}

    # Self-heal sticky search mode so left conversation list is visible again
    exit_chat_search_mode_if_open(cdp)

    # Fast path: currently visible in left sidebar
    pt = _find_visible_conversation_point(cdp, chat_name)
    if pt:
        res = _click_and_wait_conversation_open(cdp, pt, chat_name)
        if res.get("ok"):
            res["found_via"] = "visible"
        return res

    # Scrollable lookup in left conversation list
    scrolled_steps = 0
    scroller = _probe_left_conversation_scroller(cdp)
    if scroller and max_scroll_steps > 0:
        initial_top = int(scroller.get("scroll_top") or 0)
        step_px = max(240, int((scroller.get("client_height") or 400) * 0.72))

        # Phase A: scroll down from current position
        prev_top = initial_top
        stalled = 0
        for _ in range(max_scroll_steps):
            _dispatch_inertial_wheel(cdp, scroller["px"], scroller["py"], delta_y=step_px)
            scrolled_steps += 1
            time.sleep(0.32)
            pt = _find_visible_conversation_point(cdp, chat_name)
            if pt:
                res = _click_and_wait_conversation_open(cdp, pt, chat_name)
                if res.get("ok"):
                    res["found_via"] = "scroll"
                    res["scrolled_steps"] = scrolled_steps
                return res
            cur_sc = _probe_left_conversation_scroller(cdp) or scroller
            cur_top = int(cur_sc.get("scroll_top") or 0)
            if abs(cur_top - prev_top) < 2 or (cur_sc.get("max_top", 0) > 0 and cur_top >= cur_sc["max_top"] - 2):
                stalled += 1
                if stalled >= 2:
                    break
            else:
                stalled = 0
            prev_top = cur_top

        # Phase B: if list wasn't at top originally, scroll back up to check entries above initial scrollTop
        if initial_top > 20:
            stalled_up = 0
            for _ in range(max_scroll_steps):
                _dispatch_inertial_wheel(cdp, scroller["px"], scroller["py"], delta_y=-step_px)
                scrolled_steps += 1
                time.sleep(0.32)
                pt = _find_visible_conversation_point(cdp, chat_name)
                if pt:
                    res = _click_and_wait_conversation_open(cdp, pt, chat_name)
                    if res.get("ok"):
                        res["found_via"] = "scroll_up"
                        res["scrolled_steps"] = scrolled_steps
                    return res
                cur_sc = _probe_left_conversation_scroller(cdp) or scroller
                cur_top = int(cur_sc.get("scroll_top") or 0)
                if cur_top <= 2 or abs(cur_top - prev_top) < 2:
                    stalled_up += 1
                    if stalled_up >= 2:
                        break
                else:
                    stalled_up = 0
                prev_top = cur_top

    # Fallback: sidebar search box if available
    searched = _try_search_conversation(cdp, chat_name)
    if searched and searched.get("ok"):
        searched["scrolled_steps"] = scrolled_steps
        return searched

    d = diag.capture_failure_diag(
        cdp,
        "chat_not_visible",
        hint={"chat": chat_name, "scrolled_steps": scrolled_steps},
    )
    return {
        "ok": False,
        "error": f"chat_not_visible:{chat_name}",
        "scrolled_steps": scrolled_steps,
        **d,
    }


def open_im_drawer(cdp: Any) -> bool:
    """Click the Douyin top-bar '消息' / private-message entry if not on /chat and drawer is not open."""
    opened = call_js_fn(cdp, _OPEN_IM_DRAWER_JS)
    if not isinstance(opened, dict):
        return False
    if opened.get("already"):
        return True
    if opened.get("x") is None or opened.get("y") is None:
        return False
    human_move_and_click(cdp, opened["x"], opened["y"])
    time.sleep(1.5)
    return True


def _default_health_check(cdp: Any, db_path: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    health = safety.check_page_health(cdp)
    db.db_set_state("login_ok", "1" if health.get("logged_in") else "0", db_path=db_path)
    if health.get("captcha_detected"):
        db.log_safety_pause("captcha_detected", f"url={health.get('url', '')}", db_path=db_path)
    elif not health.get("logged_in"):
        db.log_safety_pause("login_expired", f"url={health.get('url', '')}", db_path=db_path)
    return health


def run_check_inbox(
    *,
    park_after: bool = True,
    limit: int = 15,
    db_path: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    ensure_chat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    open_drawer_fn: Optional[Callable[[Any], bool]] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Read-only /chat inbox patrol using chat_probe.js (native [data-e2e="conversation-item"] + Fiber).
    Zero CSS Modules primary paths, strict 🔥 heat_days vs real unread separation.
    """
    t0 = time.time()
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_chat = ensure_chat_fn or cdp_rt.ensure_chat_tab
    _open_drawer = open_drawer_fn or open_im_drawer

    cdp, chat_ensured = _connect_chat(bring_to_front=True)
    db.db_set_state("fsm_state", "PATROLLING", db_path=db_path)
    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH

        tap = CDPNetworkTap(
            routes={"im_activity": r"(?:/im/|conversation|message|notice|unread)"},
            immediate_fetch=False,
        )
        tap.enable(cdp)
        if not cdp_rt.is_chat_url(health.get("url", "")):
            cdp.call("Page.navigate", {"url": config.CHAT_URL})
            _ensure_chat(wait_hydrated=True, timeout=12.0)
            health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
            if not health.get("logged_in") or health.get("captcha_detected"):
                return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH

        clicked = _open_drawer(cdp)
        search_mode_exited = exit_chat_search_mode_if_open(cdp)
        cdp.pump_events(1.5)
        drain_network_tap(tap, cdp)

        im_urls: List[Dict[str, Any]] = []
        for meta in tap.pending.values():
            u = str(meta.get("url") or "")
            if u:
                im_urls.append({"status": meta.get("status"), "url": u.split("?")[0][-70:]})

        dom_info = call_js_file(cdp, "chat_probe.js", args={"action": "inbox", "limit": int(limit)})
        if not isinstance(dom_info, dict):
            dom_info = {"header_badges": [], "conversations": []}

        norm_convs = []
        for raw_c in (dom_info.get("conversations") or []):
            nc = normalize_inbox_conversation(raw_c)
            if nc:
                norm_convs.append(nc)

        if park_after and hasattr(cdp, "pause_media"):
            cdp.pause_media()

        db.db_set_state("fsm_state", "IDLE", db_path=db_path)
        db.db_set_state("last_ok_ts", time.strftime("%Y-%m-%dT%H:%M:%S+08:00"), db_path=db_path)
        db.db_set_state("consecutive_failures", "0", db_path=db_path)
        header_badges = dom_info.get("header_badges")
        if header_badges is None:
            header_badges = dom_info.get("headerBadges") or []
        return {
            "ok": True,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": "chat",
            "target_id": getattr(cdp, "target_id", ""),
            "chat_tab_created": bool((chat_ensured or {}).get("created", False)),
            "url": health.get("url", ""),
            "drawer_opened": clicked,
            "search_mode_exited": bool(search_mode_exited),
            "degraded": bool(dom_info.get("degraded", False)),
            "degraded_via": dom_info.get("degraded_via"),
            "im_xhr_seen": im_urls[:12],
            "unread_badges": list(header_badges),
            "conversations": norm_convs,
        }, 0
    except Exception as e:
        db.db_set_state("last_error", str(e)[:200], db_path=db_path)
        fails = int(db.db_get_state("consecutive_failures", "0", db_path=db_path) or "0") + 1
        db.db_set_state("consecutive_failures", str(fails), db_path=db_path)
        db.log_event("ERROR", "check_inbox", str(e), db_path=db_path)
        return {"ok": False, "tab_role": "chat", "error": str(e)}, 1
    finally:
        cdp.close()


__all__ = [
    "_find_visible_conversation_point",
    "_click_and_wait_conversation_open",
    "_probe_left_conversation_scroller",
    "_dispatch_inertial_wheel",
    "exit_chat_search_mode_if_open",
    "_try_search_conversation",
    "ensure_conversation_open",
    "open_im_drawer",
    "run_check_inbox",
]
