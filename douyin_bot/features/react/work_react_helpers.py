#!/usr/bin/env python3
"""douyin_bot.features.react.work_react_helpers — Tiered state arbitration & scoped target locating."""
from __future__ import annotations

import argparse
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import evidence as dy_evidence
from .common import (
    BUTTON_MIN_SIZE,
    ReactNetworkCapture,
    cdpmod,
    classify_svg_color,
    dc,
    get_action_spec,
    parse_count_text,
)


def select_state_anchor(
    candidates: List[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """
    Pick the authoritative [data-e2e="video-player-digg|collect"] node.
    Returns (selected_anchor, rejected_list, error_reason).
    If multiple anchors at the winning semantic tier disagree on data-e2e-state,
    returns (None, rejected, "contradictory_state_anchors") to avoid blind clicks.
    """
    accepted: List[Tuple[int, int, Dict[str, Any]]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates or []:
        feed_vid = str(c.get("feed_active_vid") or "").strip()
        if expected_aweme_id and feed_vid and feed_vid != str(expected_aweme_id):
            rejected.append({"idx": c.get("idx"), "reason": f"vid_mismatch:{feed_vid}!={expected_aweme_id}"})
            continue

        if c.get("in_feed_active"):
            tier = 1
            tier_label = "feed-active-video"
        elif c.get("in_note_detail"):
            tier = 2
            tier_label = "note-detail"
        else:
            tier = 3
            tier_label = "page-level"

        rect = c.get("rect") or {}
        vis = bool(
            float(rect.get("width") or 0) >= BUTTON_MIN_SIZE
            and float(rect.get("height") or 0) >= BUTTON_MIN_SIZE
            and (c.get("display") or "").lower() != "none"
            and (c.get("visibility") or "").lower() not in ("hidden", "collapse")
            and float(c.get("opacity", 1.0) or 0.0) > 0.0
        )
        enriched = dict(c)
        enriched["tier"] = tier
        enriched["tier_label"] = tier_label
        enriched["visible"] = vis
        accepted.append((tier, 0 if vis else 1, enriched))

    if not accepted:
        return None, rejected, "state_anchor_not_found"

    accepted.sort(key=lambda item: (item[0], item[1]))
    best_tier = accepted[0][0]
    same_tier = [item[2] for item in accepted if item[0] == best_tier]
    distinct_states = {str(x.get("e2e_state") or "").strip() for x in same_tier if (x.get("e2e_state") or "").strip()}
    if len(distinct_states) > 1:
        return None, rejected, f"contradictory_state_anchors:{sorted(distinct_states)}"

    return same_tier[0], rejected, None


def evaluate_action_state(
    action_type: str,
    anchor: Optional[Dict[str, Any]],
    detail_xhr: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
    anchor_error: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Tiered evidence arbitration (Tier A XHR > Tier B data-e2e-state > Tier C Fiber > Tier D visual).
    RGB color / SVG path differences NEVER veto authoritative tiers (logged in `degraded_warnings`).
    """
    spec = get_action_spec(action_type)
    if anchor_error:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": anchor_error,
            "dom_state": "missing",
            "e2e_state": None,
            "color_state": "no_color",
            "xhr_state": None,
            "degraded_warnings": [],
            "count": parse_count_text("", spec["zero_label"]),
        }

    if not anchor:
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "state_anchor_missing",
            "dom_state": "missing",
            "e2e_state": None,
            "color_state": "no_color",
            "xhr_state": None,
            "degraded_warnings": [],
            "count": parse_count_text("", spec["zero_label"]),
        }

    raw_e2e_state = str(anchor.get("e2e_state") or "").strip()
    fills = list(anchor.get("svg_fills") or [])
    xhr_raw_val = None
    xhr_count: Optional[int] = None
    if check_xhr and isinstance(detail_xhr, dict):
        field = spec["detail_xhr_field"]
        if field in detail_xhr and detail_xhr[field] is not None:
            xhr_raw_val = detail_xhr[field]
        cfield = spec["detail_count_field"]
        if cfield in detail_xhr and isinstance(detail_xhr[cfield], int):
            xhr_count = detail_xhr[cfield]

    count_parsed = parse_count_text(str(anchor.get("text") or ""), spec["zero_label"])
    if not count_parsed["exact"] and xhr_count is not None:
        count_parsed["xhr_count"] = xhr_count

    arb = dy_evidence.arbitrate_work_react_state(
        action_type,
        anchor=anchor,
        detail_xhr=detail_xhr if check_xhr else None,
        fiber_aweme=anchor.get("fiber_aweme") if isinstance(anchor.get("fiber_aweme"), dict) else None,
        check_xhr=check_xhr,
    )
    # Safety guard: if Tier B data-e2e-state is present with an unrecognized string (e.g. frontend rename)
    # and neither Tier A (XHR) nor Tier C (Fiber) is decisive, NEVER guess from Tier D SVG color alone!
    if (
        raw_e2e_state
        and arb.get("dom_state") == "unknown"
        and arb.get("winning_tier") not in ("A", "C")
    ):
        return {
            "state": "unclear",
            "reliable": False,
            "winning_tier": None,
            "reason": f"unknown_e2e_state:{raw_e2e_state!r}",
            "degraded_warnings": list(arb.get("degraded_warnings") or []),
            "dom_state": "unknown",
            "e2e_state": raw_e2e_state,
            "fiber_state": arb.get("fiber_state"),
            "color_state": arb.get("color_state"),
            "svg_fills": fills[:4],
            "xhr_state": arb.get("xhr_state"),
            "xhr_raw": xhr_raw_val,
            "count": count_parsed,
        }

    reason = str(arb.get("reason") or "")
    if reason.startswith("tier_a_b_conflict"):
        reason = f"xhr_dom_conflict:dom={arb.get('dom_state')},xhr={arb.get('xhr_state')}"
    elif not arb.get("reliable") and arb.get("dom_state") == "unknown":
        reason = f"unknown_e2e_state:{raw_e2e_state!r}"

    return {
        "state": arb["state"],
        "reliable": bool(arb["reliable"]),
        "winning_tier": arb.get("winning_tier"),
        "reason": reason,
        "degraded_warnings": list(arb.get("degraded_warnings") or []),
        "dom_state": arb.get("dom_state"),
        "e2e_state": raw_e2e_state or None,
        "fiber_state": arb.get("fiber_state"),
        "color_state": arb.get("color_state"),
        "svg_fills": fills[:4],
        "xhr_state": arb.get("xhr_state"),
        "xhr_raw": xhr_raw_val,
        "count": count_parsed,
    }


def _rect_is_visible(rect: Optional[Dict[str, Any]], display: str = "block", visibility: str = "visible", opacity: Any = 1.0) -> bool:
    if not rect:
        return False
    w = float(rect.get("width") or 0.0)
    h = float(rect.get("height") or 0.0)
    try:
        op = float(opacity)
    except Exception:
        op = 1.0
    return (
        w >= BUTTON_MIN_SIZE
        and h >= BUTTON_MIN_SIZE
        and (display or "").lower() != "none"
        and (visibility or "").lower() not in ("hidden", "collapse")
        and op > 0.0
    )


def _rect_center(rect: Dict[str, Any]) -> Dict[str, float]:
    x = float(rect.get("x", rect.get("left", 0.0)))
    y = float(rect.get("y", rect.get("top", 0.0)))
    w = float(rect.get("width", 0.0))
    h = float(rect.get("height", 0.0))
    return {"x": round(x + w / 2.0, 1), "y": round(y + h / 2.0, 1)}


def select_click_target(
    action_type: str,
    state_candidates: List[Dict[str, Any]],
    detail_bar: Optional[Dict[str, Any]],
    expected_aweme_id: Optional[str] = None,
    viewport: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Pure semantic-first button locator (zero hardcoded pixel coordinates):
      Priority 1: Visible [data-e2e="video-player-digg|collect"] (/note/, fullscreen, modal/feed)
      Priority 2A: [data-e2e="detail-video-info"] action bar anchored on [data-e2e="video-share-icon-container"]
                   (child index offset -3 for like, -1 for favorite) + Lottie SVG viewBox check
      Priority 2B: Fallback unique Lottie SVG viewBox inside [data-e2e="detail-video-info"]
    """
    spec = get_action_spec(action_type)
    vp = viewport or {"width": 1280.0, "height": 720.0}
    rejected: List[Dict[str, Any]] = []

    # Priority 1: visible video-player-digg / video-player-collect
    anchor, anchor_rejected, _ = select_state_anchor(state_candidates, expected_aweme_id=expected_aweme_id)
    rejected.extend(anchor_rejected)
    if anchor and anchor.get("visible"):
        svg_rect = anchor.get("svg_rect")
        target_rect = svg_rect if _rect_is_visible(svg_rect) else anchor["rect"]
        pt = _rect_center(target_rect)
        return {
            "found": True,
            "source": "video-player-e2e",
            "e2e_attr": spec["e2e_attr"],
            "tier_label": anchor.get("tier_label"),
            "candidate_idx": int(anchor.get("idx", 0)),
            "detail_item_idx": None,
            "rect": anchor["rect"],
            "svg_rect": svg_rect,
            "click_point": pt,
            "viewbox_matched": True,
            "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
            "rejected": rejected,
        }

    # Priority 2: [data-e2e="detail-video-info"] on non-fullscreen /video/ page
    if not detail_bar or not detail_bar.get("exists"):
        return {
            "found": False,
            "reason": "no_visible_e2e_and_no_detail_video_info",
            "rejected": rejected,
        }

    bar_aweme_id = str(detail_bar.get("aweme_id_attr") or "").strip()
    if expected_aweme_id and bar_aweme_id and bar_aweme_id != str(expected_aweme_id):
        return {
            "found": False,
            "reason": f"detail_video_info_aweme_mismatch:{bar_aweme_id}!={expected_aweme_id}",
            "rejected": rejected,
        }

    items = detail_bar.get("items") or []
    expected_vb = "0 0 90 94" if action_type == "like" else ("0 0 100 100" if action_type == "favorite" else "")
    zero_label = spec["zero_label"]
    offset = -3 if action_type == "like" else (-1 if action_type == "favorite" else 0)

    # 2A: Prefer pre-matched scoped target from media_probe.js if present
    share_idx = detail_bar.get("share_idx") if detail_bar.get("has_share_anchor") is not False else None
    if share_idx is None and detail_bar.get("has_share_anchor") is not False:
        for _i, _it in enumerate(items):
            if _it.get("is_share") or _it.get("e2e") == "video-share-icon-container":
                share_idx = _i
                break

    # 2B: Scoped zero-label match inside detail-video-info (semantic, survives icon changes)
    label_matches = [
        it for it in items
        if str(it.get("text") or "").strip() == zero_label
        and it.get("e2e") != "video-share-icon-container"
        and _rect_is_visible(
            it.get("rect"),
            display=it.get("display", "flex"),
            visibility=it.get("visibility", "visible"),
            opacity=it.get("opacity", 1.0),
        )
    ]
    if len(label_matches) == 1:
        item = label_matches[0]
        svg_rect = item.get("svg_rect")
        target_rect = svg_rect if _rect_is_visible(svg_rect) else item["rect"]
        return {
            "found": True,
            "source": "detail-video-info-zero-label",
            "e2e_attr": "detail-video-info",
            "tier_label": f"detail-bar[label={zero_label}]",
            "candidate_idx": None,
            "detail_item_idx": int(item.get("idx", 0)),
            "rect": item["rect"],
            "svg_rect": svg_rect,
            "svg_viewbox": str(item.get("svg_viewbox") or ""),
            "viewbox_matched": (str(item.get("svg_viewbox") or "") == expected_vb) if expected_vb else True,
            "item_text": item.get("text", ""),
            "click_point": _rect_center(target_rect),
            "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
            "rejected": rejected,
        }

    # 2C: Structural sibling relative to [data-e2e="video-share-icon-container"] inside detail-video-info
    if isinstance(share_idx, int) and share_idx >= 3 and offset != 0:
        target_idx = share_idx + offset
        if 0 <= target_idx < len(items):
            item = items[target_idx]
            if item.get("e2e") == "video-share-icon-container":
                rejected.append({"detail_item_idx": target_idx, "reason": "unexpected_share_container"})
            elif _rect_is_visible(
                item.get("rect"),
                display=item.get("display", "flex"),
                visibility=item.get("visibility", "visible"),
                opacity=item.get("opacity", 1.0),
            ):
                svg_rect = item.get("svg_rect")
                vb = str(item.get("svg_viewbox") or "").strip()
                vb_ok = (vb == expected_vb) if expected_vb else True
                if vb and expected_vb and not vb_ok:
                    rejected.append({"detail_item_idx": target_idx, "reason": f"detail_bar_viewbox_mismatch:{vb}!={expected_vb}"})
                else:
                    target_rect = svg_rect if _rect_is_visible(svg_rect) else item["rect"]
                    return {
                        "found": True,
                        "source": "detail-video-info-share-anchor",
                        "e2e_attr": "detail-video-info",
                        "tier_label": f"detail-bar[share{offset:+d}]",
                        "candidate_idx": None,
                        "detail_item_idx": int(item.get("idx", target_idx)),
                        "rect": item["rect"],
                        "svg_rect": svg_rect,
                        "svg_viewbox": vb,
                        "viewbox_matched": vb_ok,
                        "item_text": item.get("text", ""),
                        "click_point": _rect_center(target_rect),
                        "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
                        "rejected": rejected,
                    }
            else:
                rejected.append({"detail_item_idx": target_idx, "reason": "detail_bar_item_not_visible"})

    # 2D: Fallback unique Lottie SVG viewBox inside detail-video-info (live Deviation 5)
    vb_matches = [
        it for it in items
        if expected_vb
        and str(it.get("svg_viewbox") or "").strip() == expected_vb
        and it.get("e2e") != "video-share-icon-container"
        and _rect_is_visible(
            it.get("rect"),
            display=it.get("display", "flex"),
            visibility=it.get("visibility", "visible"),
            opacity=it.get("opacity", 1.0),
        )
    ]
    if len(vb_matches) == 1:
        item = vb_matches[0]
        svg_rect = item.get("svg_rect")
        target_rect = svg_rect if _rect_is_visible(svg_rect) else item["rect"]
        return {
            "found": True,
            "source": "detail-video-info-viewbox-fallback",
            "e2e_attr": "detail-video-info",
            "tier_label": f"detail-bar[viewBox={expected_vb}]",
            "candidate_idx": None,
            "detail_item_idx": int(item.get("idx", 0)),
            "rect": item["rect"],
            "svg_rect": svg_rect,
            "svg_viewbox": expected_vb,
            "viewbox_matched": True,
            "item_text": item.get("text", ""),
            "click_point": _rect_center(target_rect),
            "needs_scroll": dc.needs_scroll_into_view(target_rect, vp),
            "rejected": rejected,
        }

    return {
        "found": False,
        "reason": f"detail_bar_target_not_found:items={len(items)},share_idx={share_idx},vb_matches={len(vb_matches)}",
        "rejected": rejected,
    }


def collect_react_dom_snapshot(cdp: dc.CDPClient, action_type: str) -> Dict[str, Any]:
    """Collect state anchors (including 0x0 hidden nodes) & detail-video-info bar via media_probe.js."""
    res = cdp.call_js_file("media_probe.js", args={"action": "detail_bar", "action_type": action_type})
    if not isinstance(res, dict) or not res.get("ok"):
        return {
            "viewport": {"width": 1280.0, "height": 720.0},
            "state_candidates": [],
            "detail_bar": {"exists": False, "items": []},
        }
    vp = cdp.call_js_fn(
        "(function() { return {width: window.innerWidth || 1280, height: window.innerHeight || 720}; })"
    )
    return {
        "viewport": vp if isinstance(vp, dict) else {"width": 1280.0, "height": 720.0},
        "state_candidates": res.get("state_candidates") or [],
        "detail_bar": res.get("detail_bar") or {"exists": False, "items": []},
    }


def read_react_state(
    cdp: dc.CDPClient,
    net: ReactNetworkCapture,
    action_type: str,
    aweme_id: str,
    check_xhr: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    def _read_once() -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
        net.collect(cdp)
        snap = collect_react_dom_snapshot(cdp, action_type)
        anc, anc_rej, anc_err = select_state_anchor(
            snap.get("state_candidates") or [], expected_aweme_id=aweme_id
        )
        dxhr = net.get_detail_for_aweme(aweme_id) if check_xhr else None
        ev = evaluate_action_state(
            action_type=action_type,
            anchor=anc,
            detail_xhr=dxhr,
            check_xhr=check_xhr,
            anchor_error=anc_err,
        )
        ev["anchor_tier"] = anc.get("tier_label") if anc else None
        ev["anchor_visible"] = bool(anc.get("visible")) if anc else False
        ev["anchor_rejected"] = anc_rej
        return ev, snap, anc

    state_eval, dom_snap, anchor = _read_once()
    # Single settle retry on initial read when state anchor hasn't finished hydrating yet (e.g. /article/ like)
    if check_xhr and state_eval.get("state") == "unclear" and anchor is None:
        try:
            cdp.pump_events(0.35)
        except Exception:
            pass
        time.sleep(0.15)
        state_eval, dom_snap, _ = _read_once()
    return state_eval, dom_snap


def locate_and_prepare_button(
    cdp: dc.CDPClient,
    action_type: str,
    aweme_id: str,
    dom_snap: Dict[str, Any],
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    spec = get_action_spec(action_type)
    e2e_attr = spec["e2e_attr"]
    vp = dom_snap.get("viewport") or {"width": 1280.0, "height": 720.0}
    loc = select_click_target(
        action_type=action_type,
        state_candidates=dom_snap.get("state_candidates") or [],
        detail_bar=dom_snap.get("detail_bar"),
        expected_aweme_id=aweme_id,
        viewport=vp,
    )
    if not loc.get("found"):
        return loc

    source = loc["source"]
    cand_idx = loc.get("candidate_idx")
    detail_idx = loc.get("detail_item_idx")
    rect_before = loc["rect"]
    scrolled = False

    expected_vb = "0 0 90 94" if action_type == "like" else ("0 0 100 100" if action_type == "favorite" else "")
    zero_label = spec["zero_label"]
    resolve_args: Dict[str, Any] = {
        "source": source,
        "e2e_attr": e2e_attr or "",
        "cand_idx": int(cand_idx) if cand_idx is not None else 0,
        "detail_idx": int(detail_idx) if detail_idx is not None else -1,
        "has_share_anchor": bool((dom_snap.get("detail_bar") or {}).get("has_share_anchor")),
        "expected_vb": expected_vb,
        "zero_label": zero_label,
        "tag_attr": cdpmod.TARGET_TAG_ATTR,
        "btn_min": float(BUTTON_MIN_SIZE),
    }

    _resolve_fn = """(function(a) {
        if (a.nonce) {
            const tagged = document.querySelector('[' + a.tag_attr + '="' + a.nonce + '"]');
            if (tagged) return tagged;
        }
        if (a.source === 'video-player-e2e') {
            const nodes = [...document.querySelectorAll('[data-e2e="' + a.e2e_attr + '"]')];
            return nodes[a.cand_idx] || null;
        }
        const di = document.querySelector('[data-e2e="detail-video-info"]');
        if (!di) return null;
        const sh = di.querySelector('[data-e2e="video-share-icon-container"]');
        const bar = sh ? sh.parentElement : null;
        if (bar && a.detail_idx >= 0 && bar.children[a.detail_idx]) {
            return bar.children[a.detail_idx];
        }
        if (a.expected_vb) {
            const svg = di.querySelector('svg[viewBox="' + a.expected_vb + '"]');
            if (svg) return svg.closest('div') || svg.parentElement || svg;
        }
        if (bar && a.zero_label) {
            for (const ch of Array.from(bar.children)) {
                if ((ch.innerText || '').trim() === a.zero_label) return ch;
            }
        }
        return null;
    })"""

    def _resolve_js_element_expr() -> str:
        if source == "video-player-e2e":
            return f"""(() => {{
                const nodes = [...document.querySelectorAll('[data-e2e="{e2e_attr}"]')];
                return nodes[{int(cand_idx)}] || null;
            }})()"""
        if detail_idx is not None and (
            source in ("detail-video-info-share-anchor", "detail-video-info-zero-label", "detail-video-info-viewbox-fallback")
            or bool((dom_snap.get("detail_bar") or {}).get("has_share_anchor"))
        ):
            return f"""(() => {{
                const di = document.querySelector('[data-e2e="detail-video-info"]');
                const sh = di ? di.querySelector('[data-e2e="video-share-icon-container"]') : null;
                const bar = sh ? sh.parentElement : null;
                return (bar && bar.children[{int(detail_idx)}]) || null;
            }})()"""
        return f"""(() => {{
            const di = document.querySelector('[data-e2e="detail-video-info"]');
            if (!di) return null;
            const svg = di.querySelector('svg[viewBox="{expected_vb}"]');
            if (!svg) return null;
            return svg.closest('div') || svg.parentElement || svg;
        }})()"""

    target_nonce = cdpmod.tag_element_by_js(cdp, _resolve_js_element_expr())
    resolve_args["nonce"] = target_nonce or ""

    if allow_scroll and loc.get("needs_scroll"):
        cdp.call_js_fn(
            "(function(a) { const el = (" + _resolve_fn + ")(a); if (!el) return false; el.scrollIntoView({block: 'center', inline: 'nearest'}); return true; })",
            args=resolve_args,
        )
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occlusion() -> Dict[str, Any]:
        measured = cdp.call_js_fn(
            """(function(a) {
            const el = (""" + _resolve_fn + """)(a);
            if (!el) return null;
            const r = el.getBoundingClientRect();
            const svg = el.querySelector('svg');
            const sr = svg ? svg.getBoundingClientRect() : null;
            const useR = (sr && sr.width >= a.btn_min && sr.height >= a.btn_min) ? sr : r;
            const cx = +(useR.x + useR.width / 2).toFixed(1);
            const cy = +(useR.y + useR.height / 2).toFixed(1);
            const hit = document.elementFromPoint(cx, cy);
            if (!hit) {
                return {
                    rect: {x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right},
                    click_point: {x: cx, y: cy},
                    occlusion: {ok: false, reason: 'no_element_at_point'},
                };
            }
            const inside = (hit === el) || el.contains(hit);
            const inHeader = Boolean(hit.closest('#douyin-header, header'));
            const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
            const hitText = Array.from(String((hit.innerText || '').trim())).slice(0, 80).join('');
            const ancText = modalAnc ? Array.from(String((modalAnc.innerText || '').trim())).slice(0, 120).join('') : '';
            const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
            return {
                rect: {x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right},
                svg_rect: sr ? {x: sr.x, y: sr.y, width: sr.width, height: sr.height} : null,
                click_point: {x: cx, y: cy},
                occlusion: {
                    ok: inside && !inHeader && !hitIsLoginOrCaptcha,
                    inside,
                    in_header: inHeader,
                    hit_is_login_or_captcha: hitIsLoginOrCaptcha,
                    hit_tag: hit.tagName,
                    hit_id: hit.id || '',
                    hit_cls: (typeof hit.className === 'string' ? hit.className : '').slice(0, 80),
                    hit_text: hitText,
                },
            };
        })""",
            args=resolve_args,
        )
        return measured or {"missing": True}

    m = _measure_and_occlusion()
    if m.get("missing"):
        cdpmod.clear_element_tag(cdp, target_nonce)
        return {"found": False, "reason": "button_disappeared_after_scroll", "source": source}

    if allow_scroll and not (m.get("occlusion") or {}).get("ok") and (m.get("occlusion") or {}).get("in_header"):
        comp = cdpmod.compensate_header_occlusion(cdp, nonce=target_nonce)
        if not comp.get("adjusted"):
            cdp.call_js_fn(
                "(function(a) { const el = (" + _resolve_fn + ")(a); if (el) el.scrollIntoView({block: 'end', inline: 'nearest'}); return Boolean(el); })",
                args=resolve_args,
            )
            time.sleep(0.30)
        scrolled = True
        m = _measure_and_occlusion()
    cdpmod.clear_element_tag(cdp, target_nonce)

    r_after = m["rect"]
    out = dict(loc)
    out.update({
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    })
    return out


def _resolve_target_arg(args: argparse.Namespace) -> str:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    target = opt_target if opt_target is not None else (pos_target or "")
    if not target:
        raise ValueError("missing_target")
    return target


__all__ = [
    "select_state_anchor",
    "evaluate_action_state",
    "_rect_is_visible",
    "_rect_center",
    "select_click_target",
    "collect_react_dom_snapshot",
    "read_react_state",
    "locate_and_prepare_button",
    "_resolve_target_arg",
]
