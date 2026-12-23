#!/usr/bin/env python3
"""douyin_bot.features.react.comment_like_helpers — Comment-item scoped locating & tiered arbitration."""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import evidence as dy_evidence
from .work_react_helpers import _rect_center
from .common import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
    ReactNetworkCapture,
    cdpmod,
    classify_comment_like_color,
    classify_comment_like_persistence,
    dc,
    get_action_spec,
    parse_count_text,
)


def evaluate_comment_like_state(
    dom_btn: Optional[Dict[str, Any]],
    xhr_comment: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Tiered evidence arbitration for comment-like:
      Tier A: passive comment/list or reply XHR `user_digged`
      Tier B: DOM `aria-pressed` / `data-e2e-state` / explicit attr signal
      Tier C: React Fiber `isDigged` / `commentInfo.userDigged`
      Tier D: SVG fill/stroke color (advisory only; NEVER vetoes Tier A/B/C!)
    """
    spec = get_action_spec("comment_like")
    if not dom_btn:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "comment_like_button_missing",
            "dom_state": "missing",
            "attr_state": "missing",
            "color_state": "no_color",
            "xhr_state": None,
            "degraded_warnings": [],
            "count": parse_count_text("", spec["zero_label"]),
        }

    act_sig = dom_btn.get("active_signal")
    inact_sig = dom_btn.get("inactive_signal")
    if act_sig is True and inact_sig is True:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "contradictory_comment_like_attrs",
            "dom_state": "unknown",
            "attr_state": "conflict",
            "color_state": "unknown",
            "svg_fills": list(dom_btn.get("svg_fills") or [])[:4],
            "xhr_state": None,
            "xhr_raw": None,
            "degraded_warnings": [],
            "count": parse_count_text(str(dom_btn.get("text") or ""), spec["zero_label"]),
        }

    fills = list(dom_btn.get("svg_fills") or [])
    xhr_raw_val = None
    xhr_count: Optional[int] = None
    if check_xhr and isinstance(xhr_comment, dict):
        if "user_digged" in xhr_comment and xhr_comment["user_digged"] is not None:
            xhr_raw_val = xhr_comment["user_digged"]
        if isinstance(xhr_comment.get("digg_count"), int):
            xhr_count = xhr_comment["digg_count"]

    count_parsed = parse_count_text(str(dom_btn.get("text") or ""), spec["zero_label"])
    if not count_parsed["exact"] and xhr_count is not None:
        count_parsed["xhr_count"] = xhr_count

    # Extract Tier C Fiber signal if present (handles camelCase userDigged & legacy snake_case user_digged)
    fiber_comment = dom_btn.get("fiber_comment") if isinstance(dom_btn.get("fiber_comment"), dict) else None
    if fiber_comment is None and dom_btn.get("fiber_is_digged") is not None:
        fiber_comment = {"is_digged": dom_btn.get("fiber_is_digged")}

    arb = dy_evidence.arbitrate_comment_like_state(
        dom_btn=dom_btn,
        xhr_comment=xhr_comment if check_xhr else None,
        fiber_comment=fiber_comment,
        check_xhr=check_xhr,
    )
    reason = str(arb.get("reason") or "")
    if reason.startswith("tier_a_b_conflict"):
        reason = f"xhr_dom_conflict:dom={arb.get('attr_state')},xhr={arb.get('xhr_state')}"
    elif not arb.get("reliable") and arb.get("attr_state") == "unknown":
        reason = "comment_like_dom_state_unknown"

    dom_state = arb.get("attr_state") if arb.get("attr_state") in ("active", "inactive") else (
        arb.get("fiber_state") if arb.get("fiber_state") in ("active", "inactive") else (
            arb.get("color_state") if arb.get("color_state") in ("active", "inactive") else "unknown"
        )
    )
    return {
        "state": arb["state"],
        "reliable": bool(arb["reliable"]),
        "winning_tier": arb.get("winning_tier"),
        "reason": reason,
        "degraded_warnings": list(arb.get("degraded_warnings") or []),
        "dom_state": dom_state,
        "attr_state": arb.get("attr_state"),
        "fiber_state": arb.get("fiber_state"),
        "color_state": arb.get("color_state"),
        "svg_fills": fills[:4],
        "xhr_state": arb.get("xhr_state"),
        "xhr_raw": xhr_raw_val,
        "count": count_parsed,
    }


def tag_comment_like_button(cdp: dc.CDPClient, item_nonce: str) -> Optional[str]:
    """
    Find & tag the comment item's own like button strictly scoped inside the tagged
    [data-e2e="comment-item"]. Prefers semantic attributes ([data-e2e="comment-item-like"],
    [aria-label*="赞"]), then the first action <p> with an SVG inside the item so the
    sibling dislike/bury <p> is NEVER targeted (no hardcoded SVG viewBox/path locks).
    """
    res = cdp.call_js_fn(
        """(function(args) {
            const attr = String(args.tag_attr || 'data-douyin-target');
            const itemNonce = String(args.item_nonce || '');
            const btnNonce = String(args.btn_nonce || '');
            const item = document.querySelector('[' + attr + '="' + itemNonce + '"]');
            if (!item) return null;
            const excludeComposer = (el) => Boolean(el.closest && el.closest('.comment-input-container, .comment-input-inner-container'));
            const insideThisItem = (el) => Boolean(el.closest && el.closest('[data-e2e="comment-item"]') === item);
            const isVis = (el) => {
                const r = el.getBoundingClientRect();
                return r.width > 8 && r.height > 8;
            };
            const semantic = [...item.querySelectorAll('[data-e2e="comment-item-like"], [aria-label*="赞"]')].filter(
                el => insideThisItem(el) && !excludeComposer(el) && isVis(el)
            );
            let target = semantic[0] || null;
            if (!target) {
                const ps = [...item.querySelectorAll('p')].filter(
                    p => insideThisItem(p) && !excludeComposer(p) && Boolean(p.querySelector('svg')) && isVis(p)
                );
                // First <p> with SVG is like; second sibling is bury/dislike.
                target = ps[0] || null;
            }
            if (!target) return null;
            target.setAttribute(attr, btnNonce);
            return btnNonce;
        })""",
        args={
            "tag_attr": cdpmod.TARGET_TAG_ATTR,
            "item_nonce": str(item_nonce or ""),
            "btn_nonce": cdpmod.make_target_nonce(),
        },
    )
    return str(res) if res else None


def inspect_tagged_comment_like_button(cdp: dc.CDPClient, btn_nonce: str) -> Optional[Dict[str, Any]]:
    """
    Read live DOM + React Fiber (isDigged, otherDiggCount, commentInfo.cid / camelCase userDigged)
    + SVG computed fill/stroke color (Tier D advisory only) from the tagged comment-like button.
    """
    raw = cdp.call_js_fn(
        """(function(args) {
        const btn = document.querySelector('[' + args.tag_attr + '="' + args.nonce + '"]');
        if (!btn) return null;
        const r = btn.getBoundingClientRect();
        const svg = btn.querySelector('svg');
        const sr = svg ? svg.getBoundingClientRect() : null;
        const paths = svg ? [...svg.querySelectorAll('path')] : [];
        const fills = [];
        const strokes = [];
        for (const p of paths.slice(0, 6)) {
            const cs = getComputedStyle(p);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
            if (cs.fill && cs.fill !== 'none') fills.push(cs.fill);
            if (cs.stroke && cs.stroke !== 'none') strokes.push(cs.stroke);
        }
        let fiberIsDigged = null;
        let fiberDiggCount = null;
        let fiberCid = '';
        try {
            const fk = Object.keys(btn).find(k => k.startsWith('__reactFiber'));
            let f = fk ? btn[fk] : null;
            for (let d = 0; d < 14 && f; d++, f = f.return) {
                const pr = f.memoizedProps || {};
                if (typeof pr.isDigged === 'boolean') {
                    fiberIsDigged = pr.isDigged;
                    if (typeof pr.otherDiggCount === 'number') fiberDiggCount = pr.otherDiggCount;
                    if (pr.commentInfo && pr.commentInfo.cid) fiberCid = String(pr.commentInfo.cid);
                    break;
                }
                if (pr.commentInfo && typeof pr.commentInfo === 'object') {
                    if (pr.commentInfo.cid && !fiberCid) fiberCid = String(pr.commentInfo.cid);
                    if (typeof pr.commentInfo.userDigged === 'number' && fiberIsDigged === null) {
                        fiberIsDigged = (pr.commentInfo.userDigged === 1);
                    } else if (typeof pr.commentInfo.user_digged === 'number' && fiberIsDigged === null) {
                        fiberIsDigged = (pr.commentInfo.user_digged === 1);
                    }
                    if (fiberDiggCount === null && typeof pr.commentInfo.diggCount === 'number') {
                        fiberDiggCount = pr.commentInfo.diggCount;
                    }
                }
            }
        } catch (_) {}
        const cls = String(btn.className || '');
        const ariaPressed = btn.getAttribute('aria-pressed');
        const e2eState = btn.getAttribute('data-e2e-state') || '';
        let activeSignal = null;
        let inactiveSignal = null;
        if (ariaPressed === 'true' || /is-digged|digged|liked|active/i.test(e2eState)) activeSignal = true;
        else if (ariaPressed === 'false' || /no-digged/i.test(e2eState)) inactiveSignal = true;
        return {
            text: String(btn.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
            class_name: cls.slice(0, 80),
            e2e_state: e2eState || null,
            aria_pressed: ariaPressed,
            fiber_is_digged: fiberIsDigged,
            fiber_digg_count: fiberDiggCount,
            fiber_cid: fiberCid,
            fiber_comment: {
                cid: fiberCid || null,
                is_digged: fiberIsDigged,
                digg_count: fiberDiggCount,
            },
            active_signal: activeSignal,
            inactive_signal: inactiveSignal,
            svg_fills: fills,
            svg_strokes: strokes,
            svg_path_count: paths.length,
            is_lottie: paths.length > 3,
            rect: {x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right},
            svg_rect: sr ? {x: sr.x, y: sr.y, width: sr.width, height: sr.height, top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right} : null,
            viewport: {width: window.innerWidth || 1280, height: window.innerHeight || 720},
        };
    })""",
        args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(btn_nonce or "")},
    )
    return raw if isinstance(raw, dict) else None


def read_comment_like_state(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    btn_nonce: str,
    target_cid: str = "",
    aweme_id: str = "",
    check_xhr: bool = True,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    net.collect(cdp)
    dom_btn = inspect_tagged_comment_like_button(cdp, btn_nonce)
    cid = target_cid or ((dom_btn or {}).get("fiber_cid") or "")
    xhr_comment = net.get_comment_by_cid(cid, aweme_id=aweme_id) if (check_xhr and cid) else None
    state_eval = evaluate_comment_like_state(dom_btn, xhr_comment=xhr_comment, check_xhr=check_xhr)
    return state_eval, dom_btn


def prepare_comment_like_button(
    cdp: dc.CDPClient,
    btn_nonce: str,
    dom_btn: Optional[Dict[str, Any]] = None,
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    """Scroll tagged comment-like <p> into view if needed, run strict occlusion check + header compensation."""
    info = dom_btn or inspect_tagged_comment_like_button(cdp, btn_nonce)
    if not info or not info.get("rect"):
        return {"found": False, "reason": "comment_like_button_missing"}

    vp = info.get("viewport") or {"width": 1280.0, "height": 720.0}
    rect_before = info["rect"]
    scrolled = False
    if allow_scroll and dc.needs_scroll_into_view(rect_before, vp):
        cdp.call_js_fn(
            "(function(a) { const el = document.querySelector('[' + a.tag_attr + '=\"' + a.nonce + '\"]'); if (!el) return false; el.scrollIntoView({block: 'center', inline: 'nearest'}); return true; })",
            args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(btn_nonce or "")},
        )
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occ() -> Dict[str, Any]:
        cur = inspect_tagged_comment_like_button(cdp, btn_nonce)
        if not cur or not cur.get("rect"):
            return {"missing": True}
        sr = cur.get("svg_rect")
        use_r = sr if (sr and float(sr.get("width") or 0) >= 12.0 and float(sr.get("height") or 0) >= 12.0) else cur["rect"]
        pt = _rect_center(use_r)
        occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=btn_nonce)
        return {"rect": cur["rect"], "svg_rect": sr, "click_point": pt, "occlusion": occ}

    m = _measure_and_occ()
    if m.get("missing"):
        return {"found": False, "reason": "comment_like_button_disappeared_after_scroll"}

    occ_cur = m.get("occlusion") or {}
    if allow_scroll and not occ_cur.get("ok") and not occ_cur.get("hit_is_login_or_captcha"):
        if occ_cur.get("in_header"):
            comp = cdpmod.compensate_header_occlusion(cdp, nonce=btn_nonce)
            if not comp.get("adjusted"):
                cdp.call_js_fn(
                    "(function(a) { const el = document.querySelector('[' + a.tag_attr + '=\"' + a.nonce + '\"]'); if (el) el.scrollIntoView({block: 'end', inline: 'nearest'}); return Boolean(el); })",
                    args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(btn_nonce or "")},
                )
                time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()
        elif not scrolled:
            cdp.call_js_fn(
                "(function(a) { const el = document.querySelector('[' + a.tag_attr + '=\"' + a.nonce + '\"]'); if (el) el.scrollIntoView({block: 'center', inline: 'nearest'}); return Boolean(el); })",
                args={"tag_attr": cdpmod.TARGET_TAG_ATTR, "nonce": str(btn_nonce or "")},
            )
            time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()

    if m.get("missing"):
        return {"found": False, "reason": "comment_like_button_disappeared_after_scroll"}

    r_after = m["rect"]
    return {
        "found": True,
        "source": "comment-item-like-p",
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    }


def verify_comment_like_persistence(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    aweme_id: str,
    target_cid: str,
    query: str,
    page_type: str = "video",
    budget: Optional[dc.ActionBudget] = None,
    settle_sec: float = 1.2,
) -> Dict[str, Any]:
    """
    Post-reload server persistence check for comment-like:
    Waits briefly, reloads the work page, re-opens comments, captures fresh /aweme/v1/web/comment/list/
    XHR and/or post-reload DOM state for target_cid, and classifies via classify_comment_like_persistence().
    """
    if budget is not None:
        budget.beat("comment_like_verify_persist", f"cid={target_cid or query}")
        if budget.expired():
            return classify_comment_like_persistence(None, None, found_comment=False, reload_error="budget_expired_before_persist_check")

    if settle_sec > 0:
        time.sleep(settle_sec)

    reload_item_nonce: Optional[str] = None
    reload_btn_nonce: Optional[str] = None
    try:
        net.reset_for_reload()
        cdp.events.clear()
        cdp.call("Page.reload", {"ignoreCache": True}, timeout=20.0)

        hydrate_wait = 12.0
        if budget is not None:
            rem = budget.remaining()
            hydrate_wait = min(hydrate_wait, max(1.0, rem - 1.0))
        hydrate_dl = time.time() + hydrate_wait
        while time.time() < hydrate_dl and (budget is None or not budget.expired()):
            if budget is not None:
                budget.beat("comment_like_verify_hydrate", f"aweme={aweme_id}")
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
                        const hasVisList = [...document.querySelectorAll('[data-e2e="comment-list"]')].some(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 50 && r.height > 30;
                        });
                        return hasCtrl || hasVisList;
                    }
                    const vi = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
                    return Boolean((vi && vi.getBoundingClientRect().height > 0) || hasList);
                })()""")
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break

        time.sleep(0.4)
        net.collect(cdp)

        reload_safety: Dict[str, Any] = {}
        for _att in range(3):
            try:
                reload_safety = dc.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _att < 2:
                    time.sleep(0.4)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise
        if reload_safety.get("captcha_detected") or reload_safety.get("login_expired") or reload_safety.get("unavailable"):
            err_tag = (
                "reload_captcha" if reload_safety.get("captcha_detected")
                else ("reload_login_expired" if reload_safety.get("login_expired") else "reload_unavailable")
            )
            return classify_comment_like_persistence(None, None, found_comment=False, reload_error=err_tag)

        dc.read_and_stop_playback(cdp)
        reload_page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id)) or page_type
        dc.expand_comment_section(cdp, net, reload_page_type, budget=budget)
        net.collect(cdp)

        xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id) if target_cid else None
        if isinstance(xhr_comment, dict) and xhr_comment.get("user_digged") in (0, 1, True, False, "0", "1"):
            return classify_comment_like_persistence(xhr_comment, None, found_comment=True)

        find_res = dc.scroll_and_find_comment_item(
            cdp,
            net,
            aweme_id=aweme_id,
            query=target_cid or query,
            budget=budget,
            page_type=reload_page_type,
        )
        if not find_res.get("found") and not find_res.get("timed_out") and target_cid and not budget.expired():
            try:
                import douyin_browse as _dbrowse
                jres = _dbrowse.jump_to_comment_via_notification(
                    cdp, net, aweme_id=aweme_id, target_cid=target_cid, budget=budget
                )
            except Exception:
                jres = {"jumped": False}
            if jres.get("jumped"):
                reload_page_type = dc.detect_page_type(cdp) or "modal"
                find_res = dc.scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=target_cid, budget=budget, page_type=reload_page_type
                )
        net.collect(cdp)
        if not target_cid and isinstance(find_res.get("target_comment"), dict):
            target_cid = str(find_res["target_comment"].get("cid") or "").strip()
        xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id) if target_cid else None
        if not find_res.get("found"):
            return classify_comment_like_persistence(
                xhr_comment,
                None,
                found_comment=bool(xhr_comment),
                reload_error=str(find_res.get("reason") or "comment_not_found_after_reload"),
            )

        reload_item_nonce = find_res.get("item_nonce")
        reload_btn_nonce = tag_comment_like_button(cdp, reload_item_nonce or "")
        dom_state: Optional[Dict[str, Any]] = None
        if reload_btn_nonce:
            dom_state, _ = read_comment_like_state(
                cdp, net, reload_btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
            )
            if xhr_comment is None and target_cid:
                xhr_comment = net.get_comment_by_cid(target_cid, aweme_id=aweme_id)
        return classify_comment_like_persistence(xhr_comment, dom_state, found_comment=True)
    except Exception as exc:
        return classify_comment_like_persistence(
            None,
            None,
            found_comment=False,
            reload_error=f"persist_reload_exception:{repr(exc)[:140]}",
        )
    finally:
        for _n in (reload_btn_nonce, reload_item_nonce):
            if _n:
                cdpmod.clear_element_tag(cdp, _n)


__all__ = [
    "evaluate_comment_like_state",
    "tag_comment_like_button",
    "inspect_tagged_comment_like_button",
    "read_comment_like_state",
    "prepare_comment_like_button",
    "verify_comment_like_persistence",
]
