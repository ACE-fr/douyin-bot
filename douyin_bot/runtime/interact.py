#!/usr/bin/env python3
"""
douyin_bot.runtime.interact — PrecisionTarget, HumanScroll, dynamic header occlusion
compensation, and Accessibility Tree (@eN) snapshot/ref resolution.

Anti-detection & clean JS invariant:
  - ZERO dynamic JS string interpolation! All parameterized DOM probes use pure
    anonymous functions executed via `CDPClient.call_js_fn(fn, args={...})`.
  - Dynamic `#douyin-header, header` bottom measurement (`measure_header_safe_top`, fallback 72.0).
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import cdp as cdp_mod
from . import config
from .cdp import KEY_SPECS

INTERACTIVE_ROLES = frozenset({
    "button",
    "link",
    "textbox",
    "searchbox",
    "tab",
    "menuitem",
    "checkbox",
    "radio",
    "combobox",
    "switch",
    "option",
})

_CLEAR_TAG_FN = """(function(args) {
    "use strict";
    const sel = '[' + args.attr + '="' + args.nonce + '"]';
    const el = document.querySelector(sel);
    if (el) el.removeAttribute(args.attr);
    return true;
})"""

_CHECK_STRICT_OCCLUSION_FN = """(function(args) {
    "use strict";
    const el = document.querySelector(args.selector);
    if (!el) return {ok: false, reason: 'element_disappeared'};
    const hit = document.elementFromPoint(args.x, args.y);
    if (!hit) return {ok: false, reason: 'no_element_at_point'};
    const allowParent = args.allow_parent_selector ? el.closest(args.allow_parent_selector) : null;
    const hitIsSelf = (hit === el);
    const elContainsHit = el.contains(hit);
    const hitIsAllowedParent = Boolean(allowParent && hit === allowParent);
    const inside = hitIsSelf || elContainsHit || hitIsAllowedParent;
    const hdr = document.querySelector('#douyin-header, header');
    const headerBottom = hdr ? hdr.getBoundingClientRect().bottom : args.header_safe_top;
    const inHeader = Boolean(hit.closest('#douyin-header, header'));
    const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
    const hitText = Array.from(String(hit.innerText || '').trim()).slice(0, 80).join('');
    const ancText = modalAnc ? Array.from(String(modalAnc.innerText || '').trim()).slice(0, 120).join('') : '';
    const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
    const r = el.getBoundingClientRect();
    return {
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
    };
})"""

_COMPENSATE_HEADER_FN = """(function(args) {
    "use strict";
    const el = document.querySelector(args.selector);
    if (!el) return {adjusted: false, reason: 'missing'};
    const hdr = document.querySelector('#douyin-header, header');
    const headerBottom = hdr ? Math.max(args.header_safe_top, hdr.getBoundingClientRect().bottom) : args.header_safe_top;
    const rBefore = el.getBoundingClientRect();
    const safeY = headerBottom + args.margin;
    if (rBefore.top >= safeY) return {adjusted: false, reason: 'already_clear', top: rBefore.top, safe_y: safeY};
    const delta = rBefore.top - safeY;

    let sc = el.parentElement;
    while (sc && sc !== document.body && sc !== document.documentElement) {
        const cs = getComputedStyle(sc);
        if (/(auto|scroll)/.test(cs.overflowY) && sc.scrollHeight > sc.clientHeight + 4) {
            break;
        }
        sc = sc.parentElement;
    }
    if (!sc || sc === document.body || sc === document.documentElement) {
        sc = document.querySelector('.parent-route-container.route-scroll-container') || null;
    }
    let used = 'window';
    if (sc && sc.scrollHeight > sc.clientHeight + 4) {
        const before = sc.scrollTop;
        sc.scrollTop = Math.max(0, before + delta);
        used = (sc.className && typeof sc.className === 'string') ? sc.className.slice(0, 60) : sc.tagName;
    } else {
        window.scrollBy(0, delta);
    }
    const rAfter = el.getBoundingClientRect();
    return {
        adjusted: Math.abs(rAfter.top - rBefore.top) > 1,
        container: used,
        delta: Math.round(delta * 10) / 10,
        top_before: Math.round(rBefore.top * 10) / 10,
        top_after: Math.round(rAfter.top * 10) / 10,
        safe_y: Math.round(safeY * 10) / 10,
    };
})"""

_SCROLL_TO_COMMENTS_FN = """(function() {
    "use strict";
    const isVis = (e, minW, minH) => {
        if (!e) return false;
        const cs = getComputedStyle(e);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
        const r = e.getBoundingClientRect();
        return r.width >= minW && r.height >= minH;
    };
    const el = [...document.querySelectorAll('#comment-input-container .comment-input-inner-container')].find(e => isVis(e, 120, 20))
        || [...document.querySelectorAll('#comment-input-container')].find(e => isVis(e, 120, 20))
        || [...document.querySelectorAll('[data-e2e="comment-list"]')].find(e => isVis(e, 100, 80))
        || [...document.querySelectorAll('.comment-input-inner-container')].find(e => isVis(e, 120, 20));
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
})"""

_RESET_SCROLL_TOP_FN = """(function() {
    "use strict";
    const sc = document.querySelector('.parent-route-container.route-scroll-container');
    if (sc) sc.scrollTop = 0;
    window.scrollTo(0, 0);
    return true;
})"""

_HUMAN_SCROLL_PROBE_FN = """(function(args) {
    "use strict";
    const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
    const hdr = document.querySelector('#douyin-header, header');
    const safeTop = hdr ? Math.max(args.header_safe_top, hdr.getBoundingClientRect().bottom) : args.header_safe_top;
    let sc = null;
    if (args.target_selector) {
        const matches = [...document.querySelectorAll(args.target_selector)];
        const visMatches = matches.filter(e => {
            const cs = getComputedStyle(e);
            const r = e.getBoundingClientRect();
            return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0 && r.width > 20 && r.height > 20;
        }).sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return (rb.width * rb.height) - (ra.width * ra.height);
        });
        const t = visMatches[0] || null;
        if (t) {
            let cur = t;
            while (cur && cur !== document.body) {
                const cs = getComputedStyle(cur);
                if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {
                    sc = cur;
                    break;
                }
                cur = cur.parentElement;
            }
            if (!sc) sc = t;
        }
    }
    if (!sc) {
        const routeSc = document.querySelector('.parent-route-container.route-scroll-container');
        if (routeSc && routeSc.scrollHeight > routeSc.clientHeight + 4) {
            sc = routeSc;
        }
    }
    if (!sc) {
        const cands = [...document.querySelectorAll('div')].filter(e => {
            const cs = getComputedStyle(e);
            const r = e.getBoundingClientRect();
            return r.width > 240 && r.height > 180 && /(auto|scroll)/.test(cs.overflowY) && e.scrollHeight > e.clientHeight + 10;
        }).sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return (rb.width * rb.height) - (ra.width * ra.height);
        });
        sc = cands[0] || null;
    }
    let px = vw / 2, py = vh / 2, top = window.scrollY || 0, maxTop = Math.max(0, (document.documentElement.scrollHeight || 0) - vh);
    let cname = 'window';
    if (sc) {
        const r = sc.getBoundingClientRect();
        const visL = Math.max(0, r.left), visR = Math.min(vw, r.right);
        const visT = Math.max(safeTop, r.top), visB = Math.min(vh, r.bottom);
        if (visR > visL + 20 && visB > visT + 20) {
            px = (visL + visR) / 2;
            py = (visT + visB) / 2;
        }
        top = sc.scrollTop || 0;
        maxTop = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
        cname = (typeof sc.className === 'string' && sc.className) ? sc.className.slice(0, 60) : sc.tagName;
    }
    const activeVidEl = document.querySelector('[data-e2e="feed-active-video"]');
    const vid = activeVidEl ? (activeVidEl.getAttribute('data-e2e-vid') || '') : '';
    return {px: Math.round(px), py: Math.round(py), top: Math.round(top), max_top: Math.round(maxTop), container: cname, vid, url: location.href};
})"""

_RESOLVE_NODE_POINT_FN = """(function(args) {
    "use strict";
    const hdr = document.querySelector('#douyin-header, header');
    const safeTop = hdr ? Math.max(args.header_safe_top, hdr.getBoundingClientRect().bottom) : args.header_safe_top;
    let r = this.getBoundingClientRect();
    const inVp = r.width > 0 && r.height > 0 &&
        r.top >= safeTop && r.bottom <= window.innerHeight - 8 &&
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
})"""

_REMEASURE_NODE_POINT_FN = """(function() {
    "use strict";
    const r = this.getBoundingClientRect();
    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    return {x: cx, y: cy, w: r.width, h: r.height, in_viewport: true, occluded: Boolean(hit && hit !== this && !this.contains(hit))};
})"""

_RESOLVE_CSS_POINT_FN = """(function(args) {
    "use strict";
    const el = document.querySelector(args.selector);
    if (!el) return null;
    const hdr = document.querySelector('#douyin-header, header');
    const safeTop = hdr ? Math.max(args.header_safe_top, hdr.getBoundingClientRect().bottom) : args.header_safe_top;
    let r = el.getBoundingClientRect();
    const inVp = r.width > 0 && r.height > 0 &&
        r.top >= safeTop && r.bottom <= window.innerHeight - 8 &&
        r.left >= 0 && r.right <= window.innerWidth;
    if (!inVp) {
        el.scrollIntoView({block: 'center', inline: 'center'});
        r = el.getBoundingClientRect();
    }
    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    return {
        x: cx, y: cy, w: r.width, h: r.height,
        in_viewport: inVp,
        occluded: Boolean(hit && hit !== el && !el.contains(hit)),
        in_header: Boolean(hit && hit.closest('#douyin-header, header')),
    };
})"""

_CHECK_NODE_FOCUSED_FN = """(function() {
    "use strict";
    const ae = document.activeElement;
    return Boolean(ae && (ae === this || this.contains(ae)));
})"""

_CHECK_CSS_FOCUSED_FN = """(function(args) {
    "use strict";
    const el = document.querySelector(args.selector);
    const ae = document.activeElement;
    return Boolean(el && ae && (ae === el || el.contains(ae)));
})"""

_TAG_ELEMENT_TEMPLATE = (
    "(() => { const el = (__EXPR__); "
    "if (!el || !el.setAttribute) return false; "
    "el.setAttribute(__ATTR__, __NONCE__); return true; })()"
)


def _invoke_js_fn(
    cdp: Any,
    fn_decl: str,
    args: Optional[Dict[str, Any]] = None,
    *,
    object_id: Optional[str] = None,
    timeout: float = 15.0,
) -> Any:
    call_js = getattr(cdp, "call_js_fn", None)
    if callable(call_js):
        return call_js(fn_decl, args=args, object_id=object_id, timeout=timeout)
    if object_id is not None:
        res = cdp.call(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": fn_decl,
                "arguments": [{"value": {} if args is None else args}],
                "returnByValue": True,
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        return ((res or {}).get("result") or {}).get("value")
    payload = json.dumps({} if args is None else args, ensure_ascii=False)
    expr = "(" + fn_decl + ")(" + payload + ")"
    return cdp.eval_js(expr, timeout=timeout)


# ---------------------------------------------------------------------------
# Pure Math & Occlusion Predicates
# ---------------------------------------------------------------------------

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
    header_bottom: float = config.HEADER_SAFE_TOP,
    margin: float = 24.0,
) -> float:
    """
    Compute scrollTop delta (negative = scroll up so element moves down below header).
    Returns 0.0 if element is already clear of header_bottom + margin.
    """
    safe_y = max(config.HEADER_SAFE_TOP, float(header_bottom)) + float(margin)
    if rect_top >= safe_y:
        return 0.0
    return round(rect_top - safe_y, 1)


# ---------------------------------------------------------------------------
# PrecisionTarget (Temporary Tagging, Strict Occlusion, Header Compensation)
# ---------------------------------------------------------------------------

def make_target_nonce() -> str:
    return "t" + uuid.uuid4().hex[:11]


def tag_element_by_js(cdp: Any, find_el_js: str) -> Optional[str]:
    """Legacy compat helper: attach a unique temporary attribute to prevent DOM idx drift."""
    nonce = make_target_nonce()
    expr = (
        _TAG_ELEMENT_TEMPLATE.replace("__EXPR__", str(find_el_js))
        .replace("__ATTR__", json.dumps(config.TARGET_TAG_ATTR))
        .replace("__NONCE__", json.dumps(nonce))
    )
    ok = cdp.eval_js(expr)
    return nonce if ok else None


def clear_element_tag(cdp: Any, nonce: Optional[str]) -> None:
    if not nonce:
        return
    try:
        _invoke_js_fn(
            cdp,
            _CLEAR_TAG_FN,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": str(nonce)},
            timeout=3.0,
        )
    except Exception:
        pass


def check_strict_occlusion_at_point(
    cdp: Any,
    x: float,
    y: float,
    target_selector: Optional[str] = None,
    nonce: Optional[str] = None,
    allow_parent_selector: Optional[str] = None,
) -> Dict[str, Any]:
    """Strict elementFromPoint occlusion check (no arbitrary ancestor pass-through)."""
    if nonce:
        selector = f'[{config.TARGET_TAG_ATTR}="{nonce}"]'
    elif target_selector:
        selector = target_selector
    else:
        return {"ok": False, "reason": "no_target_selector"}

    res = _invoke_js_fn(
        cdp,
        _CHECK_STRICT_OCCLUSION_FN,
        args={
            "selector": selector,
            "x": float(x),
            "y": float(y),
            "allow_parent_selector": allow_parent_selector or "",
            "header_safe_top": float(config.HEADER_SAFE_TOP),
        },
    )
    return res if isinstance(res, dict) else {"ok": False, "reason": "occlusion_eval_failed"}


def compensate_header_occlusion(
    cdp: Any,
    nonce: Optional[str] = None,
    target_selector: Optional[str] = None,
    margin: float = 24.0,
) -> Dict[str, Any]:
    """Two-stage scroll compensation when an element remains occluded by #douyin-header."""
    if nonce:
        selector = f'[{config.TARGET_TAG_ATTR}="{nonce}"]'
    elif target_selector:
        selector = target_selector
    else:
        return {"adjusted": False, "reason": "no_selector"}

    res = _invoke_js_fn(
        cdp,
        _COMPENSATE_HEADER_FN,
        args={
            "selector": selector,
            "margin": float(margin),
            "header_safe_top": float(config.HEADER_SAFE_TOP),
        },
    )
    out = res if isinstance(res, dict) else {"adjusted": False}
    if out.get("adjusted"):
        time.sleep(0.25)
    return out


# ---------------------------------------------------------------------------
# HumanScroll & Comment-Section Scroll
# ---------------------------------------------------------------------------

def scroll_to_comment_section(cdp: Any) -> Dict[str, Any]:
    """Scroll detail page to hydrate comment section (handles .route-scroll-container & skips 0x0)."""
    res = _invoke_js_fn(cdp, _SCROLL_TO_COMMENTS_FN, args={})
    out = res if isinstance(res, dict) else {"scrolled": False}
    time.sleep(0.30)
    return out


def reset_page_scroll_top(cdp: Any) -> None:
    """Reset both .route-scroll-container and window back to top (0)."""
    try:
        _invoke_js_fn(cdp, _RESET_SCROLL_TOP_FN, args={}, timeout=5.0)
    except Exception:
        pass


def human_scroll(
    cdp: Any,
    delta_y: int,
    x: Optional[float] = None,
    y: Optional[float] = None,
    target_selector: Optional[str] = None,
    steps: Optional[int] = None,
) -> Dict[str, Any]:
    """Human-like multi-step inertial mouseWheel scroll with real container targeting and verification."""
    probe_args = {
        "target_selector": target_selector or "",
        "header_safe_top": float(config.HEADER_SAFE_TOP),
    }
    default_probe = {
        "px": 640,
        "py": 360,
        "top": 0,
        "max_top": 0,
        "container": "window",
        "vid": "",
        "url": "",
    }
    raw_before = _invoke_js_fn(cdp, _HUMAN_SCROLL_PROBE_FN, args=probe_args)
    before = raw_before if isinstance(raw_before, dict) else default_probe
    px = float(x) if x is not None else float(before["px"])
    py = float(y) if y is not None else float(before["py"])

    cdp.call(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseMoved",
            "x": max(0.0, px + random.uniform(-6.0, 6.0)),
            "y": max(0.0, py + random.uniform(-4.0, 4.0)),
        },
    )
    time.sleep(random.uniform(0.03, 0.07))

    step_deltas = compute_scroll_steps(delta_y, steps=steps)
    for sd in step_deltas:
        cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": max(0.0, px + random.uniform(-3.0, 3.0)),
                "y": max(0.0, py + random.uniform(-3.0, 3.0)),
                "deltaX": 0,
                "deltaY": sd,
            },
        )
        time.sleep(random.uniform(0.025, 0.055))

    time.sleep(0.28)
    raw_after = _invoke_js_fn(cdp, _HUMAN_SCROLL_PROBE_FN, args=probe_args)
    after = raw_after if isinstance(raw_after, dict) else before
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


def human_move_and_click(cdp: Any, x: float, y: float) -> None:
    """Two-step mouse approach + click with subtle human jitter."""
    jx = max(0.0, float(x) + random.uniform(-2.2, 2.2))
    jy = max(0.0, float(y) + random.uniform(-1.8, 1.8))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, jx - 12.0), "y": max(0.0, jy - 8.0)})
    time.sleep(random.uniform(0.04, 0.10))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
    time.sleep(random.uniform(0.05, 0.11))
    cdp.call(
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": jx, "y": jy, "button": "left", "clickCount": 1},
    )
    time.sleep(random.uniform(0.04, 0.09))
    cdp.call(
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": jx, "y": jy, "button": "left", "clickCount": 1},
    )


# ---------------------------------------------------------------------------
# AXTree (@eN) Snapshot & Per-Tab Refs Cache
# ---------------------------------------------------------------------------

def refs_file_for_role(role: str, refs_dir: Optional[Path] = None) -> Path:
    if role not in ("chat", "work"):
        raise ValueError(f"Invalid tab role for refs: {role!r}")
    base = refs_dir if refs_dir is not None else config.REFS_DIR
    return Path(base) / f"last_refs_{role}.json"


def save_refs(
    role: str,
    target_id: str,
    url: str,
    refs_map: Dict[str, Any],
    refs_dir: Optional[Path] = None,
) -> Path:
    path = refs_file_for_role(role, refs_dir=refs_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "role": role,
        "target_id": target_id,
        "url": url,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "refs": refs_map,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def load_refs(
    role: str,
    expected_target_id: str = "",
    refs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    path = refs_file_for_role(role, refs_dir=refs_dir)
    if not path.exists():
        raise RuntimeError(
            f"No snapshot refs cached for '{role}' tab; run 'douyin-ctl.py snapshot --tab {role}' first."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "refs" in raw and isinstance(raw["refs"], dict):
        saved_tid = raw.get("target_id", "")
        if expected_target_id and saved_tid and saved_tid != expected_target_id:
            raise RuntimeError(
                f"Cached refs for '{role}' tab belong to a different tab instance; "
                f"re-run 'douyin-ctl.py snapshot --tab {role}'."
            )
        return raw["refs"]
    return raw


def capture_ax_snapshot(
    cdp: Any,
    *,
    interactive: bool = True,
    in_viewport: bool = False,
    limit: int = 80,
    refs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Capture Accessibility Tree snapshot and persist tab-isolated @eN references."""
    t0 = time.time()
    ax_nodes = (cdp.call("Accessibility.getFullAXTree") or {}).get("nodes", [])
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
        if interactive and ax_role not in INTERACTIVE_ROLES:
            continue
        if not name and ax_role not in ("textbox", "searchbox"):
            continue
        if not interactive and ax_role not in INTERACTIVE_ROLES and ax_role not in ("heading", "StaticText"):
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
        if idx > limit:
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
    refs_path = save_refs(cdp.role, cdp.target_id, url or "", refs_map, refs_dir=refs_dir)
    return {
        "ok": True,
        "ms": round((time.time() - t0) * 1000, 1),
        "tab_role": cdp.role,
        "target_id": cdp.target_id,
        "refs_file": str(refs_path),
        "url": url,
        "title": title,
        "ax_total_nodes": len(ax_nodes),
        "in_viewport_only": in_viewport,
        "returned": len(items),
        "refs": items,
    }


def resolve_target_point(
    cdp: Any,
    target: str,
    refs_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Resolve an `@eN` AXTree ref or CSS selector to clickable viewport coordinates."""
    if target.startswith("@e"):
        refs = load_refs(cdp.role, cdp.target_id, refs_dir=refs_dir)
        item = refs.get(target)
        if not item:
            raise RuntimeError(f"Unknown ref {target} on '{cdp.role}' tab; re-run snapshot --tab {cdp.role}.")
        node_id = item.get("backendDOMNodeId")
        if node_id:
            try:
                resolved = cdp.call("DOM.resolveNode", {"backendNodeId": node_id})
                obj_id = resolved["object"]["objectId"]
                val = _invoke_js_fn(
                    cdp,
                    _RESOLVE_NODE_POINT_FN,
                    args={"header_safe_top": float(config.HEADER_SAFE_TOP)},
                    object_id=obj_id,
                )
                if isinstance(val, dict) and val.get("w", 0) > 0 and val.get("h", 0) > 0:
                    if not val.get("in_viewport"):
                        time.sleep(0.25)
                        re_val = _invoke_js_fn(cdp, _REMEASURE_NODE_POINT_FN, args={}, object_id=obj_id)
                        if isinstance(re_val, dict):
                            val = re_val
                    return val
            except Exception:
                pass
        raise RuntimeError(
            f"Ref {target} on '{cdp.role}' tab is stale (DOM updated); re-run snapshot --tab {cdp.role}."
        )

    val = _invoke_js_fn(
        cdp,
        _RESOLVE_CSS_POINT_FN,
        args={"selector": target, "header_safe_top": float(config.HEADER_SAFE_TOP)},
    )
    if not isinstance(val, dict) or val.get("w", 0) <= 0 or val.get("h", 0) <= 0:
        raise RuntimeError(f"Target not found or invisible: {target}")
    return val


def ensure_target_focused(
    cdp: Any,
    target: str,
    refs_dir: Optional[Path] = None,
) -> bool:
    """Verify whether an `@eN` ref or CSS selector currently holds DOM focus."""
    if target.startswith("@e"):
        refs = load_refs(cdp.role, cdp.target_id, refs_dir=refs_dir)
        item = refs.get(target)
        node_id = (item or {}).get("backendDOMNodeId")
        if not node_id:
            return False
        try:
            resolved = cdp.call("DOM.resolveNode", {"backendNodeId": node_id})
            obj_id = resolved["object"]["objectId"]
            return bool(_invoke_js_fn(cdp, _CHECK_NODE_FOCUSED_FN, args={}, object_id=obj_id))
        except Exception:
            return False
    try:
        return bool(_invoke_js_fn(cdp, _CHECK_CSS_FOCUSED_FN, args={"selector": target}))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Shared Feature Helpers (Dynamic Header Safe Top, JS Adapters, Geometry, Target & Count Parsers)
# ---------------------------------------------------------------------------

def measure_header_safe_top(cdp: Any, fallback: float = 72.0) -> float:
    """Measure live sticky header bottom via locator.js with safe fallback (default 72.0)."""
    fb = float(fallback)
    if cdp is None:
        return fb
    try:
        fn = getattr(cdp, "call_js_file", None)
        if not callable(fn):
            return fb
        res = fn("locator.js", {"action": "measure_header", "fallback_header_top": fb})
        if isinstance(res, dict):
            val = res.get("safe_top")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0:
                return float(val)
    except Exception:
        pass
    return fb


def call_js_file(
    cdp: Any,
    js_name: str,
    args: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Any:
    """Invoke a packaged JS asset under douyin_bot/js/ via structured JSON arguments (mock-friendly)."""
    fn = getattr(cdp, "call_js_file", None)
    if callable(fn):
        return fn(js_name, args=args or {}, timeout=timeout)
    call_fn = getattr(cdp, "call_js_fn", None)
    if callable(call_fn):
        src = cdp_mod.load_js_fn(js_name)
        return call_fn(src, args=args or {}, timeout=timeout)
    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        return eval_fn(js_name)
    return None


def call_js_fn(
    cdp: Any,
    fn_decl: str,
    args: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
    *,
    strict: bool = False,
) -> Any:
    """Invoke a static JS function declaration with structured JSON arguments (mock-friendly)."""
    fn = getattr(cdp, "call_js_fn", None)
    if callable(fn):
        return fn(fn_decl, args=args, timeout=timeout)
    if strict:
        raise RuntimeError("CDP client does not implement call_js_fn")
    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        return eval_fn(fn_decl)
    return None


def click_point(cdp: Any, x: float, y: float, *, human: bool = True) -> None:
    """Left-click a viewport point using human_click when available, else raw Input.dispatchMouseEvent."""
    fx, fy = float(x), float(y)
    if human and hasattr(cdp, "human_click") and callable(cdp.human_click):
        cdp.human_click(fx, fy)
        return
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx, "y": fy})
    time.sleep(0.03)
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": fx, "y": fy, "button": "left", "clickCount": 1})
    time.sleep(0.03)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": fx, "y": fy, "button": "left", "clickCount": 1})


def drain_network_tap(tap: Any, cdp: Any) -> int:
    """Drain CDPNetworkTap safely on both real CDPClient and unittest mocks with cdp.events lists."""
    count = int(tap.drain(cdp) or 0)
    raw_events = getattr(cdp, "events", None)
    if isinstance(raw_events, list) and raw_events:
        batch = list(raw_events)
        raw_events.clear()
        for ev in batch:
            count += int(tap._process_event(cdp, ev) or 0)
    return count


def default_dryrun_shot_path(filename: str) -> str:
    """Resolve default dry-run screenshot path respecting DOUYIN_BOT_TMP_DIR / SEESTARS_TMP_DIR."""
    if (config._read_env("DOUYIN_BOT_TMP_DIR", legacy="SEESTARS_TMP_DIR", default="") or "").strip():
        return str(config.TMP_DIR / filename)
    return f"/tmp/{filename}"


def normalize_whitespace_text(text: str) -> str:
    """Strip zero-width characters and collapse runs of whitespace into single spaces."""
    if not text:
        return ""
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(text))
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\s+", " ", s).strip()


def parse_work_target(target: str, work_type: str = "auto") -> Tuple[str, Optional[str], str]:
    """Parse bare aweme_id or Douyin URL into (canonical_url, expected_aweme_id, type_hint)."""
    if work_type not in ("auto", "note", "video", "article"):
        raise ValueError(f"invalid_work_type:{work_type}")
    raw = (target or "").strip()
    if not raw:
        raise ValueError("empty_target")
    if cdp_mod.is_chat_url(raw):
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
    aweme_id = cdp_mod.extract_aweme_id(raw)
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
        return f"https://www.douyin.com/video/{aweme_id}", aweme_id, "auto"
    raise ValueError(f"cannot_extract_aweme_id:{raw}")


def rect_is_visible(
    rect: Optional[Dict[str, Any]],
    min_w: float = 16.0,
    min_h: float = 16.0,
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


def rect_center(rect: Dict[str, Any]) -> Dict[str, float]:
    x = float(rect.get("x", rect.get("left", 0.0)))
    y = float(rect.get("y", rect.get("top", 0.0)))
    w = float(rect.get("width", 0.0))
    h = float(rect.get("height", 0.0))
    return {"x": round(x + w / 2.0, 1), "y": round(y + h / 2.0, 1)}


def needs_scroll_into_view(
    rect: Dict[str, float],
    viewport: Dict[str, float],
    header_safe_top: float = 72.0,
) -> bool:
    vw = float(viewport.get("width", 1280.0))
    vh = float(viewport.get("height", 720.0))
    top = float(rect.get("top", rect.get("y", 0.0)))
    bottom = float(rect.get("bottom", top + float(rect.get("height", 0.0))))
    left = float(rect.get("left", rect.get("x", 0.0)))
    right = float(rect.get("right", left + float(rect.get("width", 0.0))))
    return top < header_safe_top or bottom > vh - 16.0 or left < 0.0 or right > vw


def parse_count_text(text: str, zero_label: str = "") -> Dict[str, Any]:
    raw = (text or "").strip().replace(",", "").replace(" ", "")
    if not raw:
        return {"raw": "", "value": None, "exact": False, "abbreviated": False}
    if zero_label and raw == zero_label:
        return {"raw": raw, "value": 0, "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+", raw):
        return {"raw": raw, "value": int(raw), "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+(?:\.\d+)?[万wWkK亿]", raw):
        return {"raw": raw, "value": None, "exact": False, "abbreviated": True}
    return {"raw": raw, "value": None, "exact": False, "abbreviated": False}


def compare_counts(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    b = before or {}
    a = after or {}
    b_raw, a_raw = b.get("raw", ""), a.get("raw", "")
    if b.get("exact") and a.get("exact") and isinstance(b.get("value"), int) and isinstance(a.get("value"), int):
        delta = a["value"] - b["value"]
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": b["value"],
            "after_value": a["value"],
            "delta": delta,
            "increased": delta > 0,
            "exact": True,
            "note": "exact_integer_diff",
        }
    if b.get("abbreviated") or a.get("abbreviated"):
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": None,
            "after_value": None,
            "delta": None,
            "increased": None,
            "exact": False,
            "note": "abbreviated_count_cannot_detect_plus_1",
        }
    return {
        "before_raw": b_raw,
        "after_raw": a_raw,
        "before_value": b.get("value"),
        "after_value": a.get("value"),
        "delta": None,
        "increased": None,
        "exact": False,
        "note": "non_numeric_or_missing_count",
    }


__all__ = [
    "KEY_SPECS",
    "INTERACTIVE_ROLES",
    "compute_scroll_steps",
    "evaluate_occlusion_flags",
    "compute_header_compensation_delta",
    "make_target_nonce",
    "tag_element_by_js",
    "clear_element_tag",
    "check_strict_occlusion_at_point",
    "compensate_header_occlusion",
    "scroll_to_comment_section",
    "reset_page_scroll_top",
    "human_scroll",
    "human_move_and_click",
    "refs_file_for_role",
    "save_refs",
    "load_refs",
    "capture_ax_snapshot",
    "resolve_target_point",
    "ensure_target_focused",
    "measure_header_safe_top",
    "call_js_file",
    "call_js_fn",
    "click_point",
    "drain_network_tap",
    "default_dryrun_shot_path",
    "normalize_whitespace_text",
    "parse_work_target",
    "rect_is_visible",
    "rect_center",
    "needs_scroll_into_view",
    "parse_count_text",
    "compare_counts",
]
