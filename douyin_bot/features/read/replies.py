#!/usr/bin/env python3
"""douyin_bot.features.read.replies — Comment sorting, container scroll, reply expansion & run_comments."""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .comments import (
    detect_comments_restricted,
    extract_hot_comments,
    merge_comments_and_replies,
    parse_comment_item,
    supplement_comments_with_dom_fiber,
)
from .common import (
    DEFAULT_COMMENTS_TIMEOUT,
    DEFAULT_OUT_DIR,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _budget_from_args,
    _call_js_asset_retry,
    _call_js_fn_retry,
    _eval_js_retry,
    _maybe_capture_read_diag,
    _safe_int,
    cdpmod,
    check_safety,
    classify_work_type,
    extract_aweme_id,
    get_work_tab,
    infer_url_kind,
    is_chat_url,
    log_safety_event,
    park_work_and_refocus_chat,
    parse_cn_count_text,
    prepare_out_dir,
    read_and_stop_playback,
    resolve_target,
)


def _try_switch_comment_sort(cdp: CDPClient, sort_mode: str) -> Dict[str, Any]:
    """Optionally click Douyin's comment sort control ('hot' | 'time') strictly inside the comment panel."""
    if sort_mode not in ("hot", "time"):
        return {"requested": sort_mode, "applied": False, "reason": "unsupported_sort"}
    if sort_mode == "hot":
        return {"requested": "hot", "applied": True, "reason": "default_hot"}

    # Strictly scope to visible comment container (NEVER document, to avoid clicking unrelated page UI!)
    res = _call_js_asset_retry(
        cdp,
        "locator.js",
        args={"action": "comment_sort_switch"},
        prefer_eval_for_stub=True,
    ) or {"applied": False, "reason": "sort_not_supported_on_web"}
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
    raw_before = _call_js_asset_retry(
        cdp,
        "locator.js",
        args={"action": "comment_list_scroll_probe"},
        prefer_eval_for_stub=True,
    )
    before = raw_before if isinstance(raw_before, dict) else {"found": False, "px": 640.0, "py": 360.0, "top": 0, "max_top": 0}
    px = float(before.get("px") or 640.0)
    py = float(before.get("py") or 360.0)

    sres = cdpmod.human_scroll(cdp, int(delta_y), x=px, y=py)
    raw_after = _call_js_asset_retry(
        cdp,
        "locator.js",
        args={"action": "comment_list_scroll_probe"},
        prefer_eval_for_stub=True,
    )
    after = raw_after if isinstance(raw_after, dict) else before
    top_before = int(before.get("top") or 0)
    top_after = int(after.get("top") or 0)
    max_top = int(after.get("max_top") or 0)
    moved = (top_after != top_before) or bool(sres.get("moved"))

    if not moved and before.get("found") and max_top > top_before + 4:
        step_res = _call_js_asset_retry(
            cdp,
            "locator.js",
            args={"action": "scrolltop_fallback", "delta_y": int(delta_y)},
        ) or {}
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
        res = _call_js_asset_retry(
            cdp,
            "locator.js",
            args={"action": "comment_list_reset_scroll"},
            prefer_eval_for_stub=True,
        )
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
    Matches by React Fiber commentInfo.cid first (via fiber_reader.js), then author+text fallback
    (via locator.js). Returns inner <span> center point (NOT the 748px full-width button midpoint!).
    """
    matched_idx = -1
    if want_cid:
        try:
            f_hit = _call_js_asset_retry(
                cdp,
                "fiber_reader.js",
                args={"action": "find_comment_index_by_cid", "want_cid": str(want_cid)},
            )
            if isinstance(f_hit, dict) and f_hit.get("found") and isinstance(f_hit.get("index"), int):
                matched_idx = int(f_hit["index"])
        except Exception:
            matched_idx = -1
    return _call_js_asset_retry(
        cdp,
        "locator.js",
        args={
            "action": "locate_expand_reply_btn",
            "matched_idx": matched_idx,
            "want_cid": str(want_cid or ""),
            "want_author": str(want_author or ""),
            "want_text": str(want_text or ""),
            "allow_more_only": bool(allow_more_only),
        },
    ) or {"found": False, "reason": "eval_none"}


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
            raw_dom = _call_js_asset_retry(
                cdp,
                "locator.js",
                args={"action": "work_summary_dom"},
                prefer_eval_for_stub=True,
            )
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


from .note import _open_note_comments_tab


def _detect_work_on_page(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    from .aweme import _detect_work_on_page as _fn
    return _fn(*args, **kwargs)


def _summarize_detect_info(info: Dict[str, Any]) -> Dict[str, Any]:
    from .aweme import _summarize_detect_info as _fn
    return _fn(info)


def _pin_comment_via_insert_ids(
    cdp: CDPClient,
    net: NetworkCapture,
    aweme_id: str,
    target_cid: str,
) -> Dict[str, Any]:
    """
    O(1) in-page read-only comment lookup via `GET /aweme/v1/web/comment/list/?...&insert_ids=<cid>`
    executed inside `page_probe.js` (auto-signed by bdms, zero global mutation).
    """
    aid_s = str(aweme_id or "").strip()
    cid_s = str(target_cid or "").strip()
    if not aid_s.isdigit() or not cid_s.isdigit():
        return {"attempted": False, "ok": False, "matched": False, "pinned_comment": None, "reason": "invalid_id"}
    tpl_query = ""
    for meta in reversed(getattr(net, "comment_list_meta", []) or []):
        raw_url = str((meta or {}).get("url") or "")
        if "?" in raw_url:
            tpl_query = raw_url.split("?", 1)[1]
            break
    try:
        raw = _call_js_asset_retry(
            cdp,
            "page_probe.js",
            args={
                "action": "verify_comment_by_insert_ids",
                "aweme_id": aid_s,
                "cid": cid_s,
                "template_query": tpl_query,
                "count": 5,
                "timeout_ms": 6000,
            },
            timeout=9.0,
        )
    except Exception as exc:
        return {"attempted": True, "ok": False, "matched": False, "pinned_comment": None, "error": repr(exc)[:160]}
    if not isinstance(raw, dict) or ("matched" not in raw and "status_code" not in raw):
        return {"attempted": False, "ok": False, "matched": False, "pinned_comment": None, "reason": "non_dict_probe"}
    return {
        "attempted": True,
        "ok": bool(raw.get("ok")),
        "http_status": int(raw.get("http_status") or 0),
        "status_code": raw.get("status_code"),
        "total": raw.get("total"),
        "matched": bool(raw.get("matched")),
        "matched_index": int(raw.get("matched_index", -1)),
        "pinned_comment": raw.get("pinned_comment") if isinstance(raw.get("pinned_comment"), dict) else None,
        **({"error": str(raw["error"])[:160]} if raw.get("error") else {}),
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
    raw_insert_ids = str(getattr(args, "insert_ids", "") or getattr(args, "pin_cid_opt", "") or "").strip()
    insert_cids = [tok.strip() for tok in raw_insert_ids.split(",") if tok.strip()]
    explicit_insert_cid = insert_cids[0] if insert_cids else ""
    legacy_cid = str(getattr(args, "cid", "") or "").strip()
    pin_cid = explicit_insert_cid or legacy_cid or replies_of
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
            c_ready = _call_js_asset_retry(
                cdp,
                "media_probe.js",
                args={"action": "comment_list_ready", "min_w": 100, "min_h": 100, "include_restricted": True},
            )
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
    if explicit_insert_cid or (has_pin_target and est_xhr_total > 60):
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

    # Direct O(1) cid pinning via in-page insert_ids=<cid> (primary for --insert-ids/--pin-cid, and fast first-try for --cid)
    insert_ids_info: Optional[Dict[str, Any]] = None
    target_insert_cid = explicit_insert_cid or (legacy_cid if (legacy_cid and all(str(c.get("cid") or "") != legacy_cid for c in comments)) else "")
    if target_insert_cid and not restricted and not budget.expired():
        probe_info = _pin_comment_via_insert_ids(cdp, net, actual_id, target_insert_cid)
        insert_ids_info = {k: v for k, v in probe_info.items() if k != "pinned_comment"}
        raw_pinned = probe_info.get("pinned_comment")
        if probe_info.get("matched") and isinstance(raw_pinned, dict):
            author_obj = (detail_obj or {}).get("author") or {}
            pinned_item = parse_comment_item(
                raw_pinned,
                work_author_sec_uid=str(author_obj.get("sec_uid") or ""),
                work_author_uid=str(author_obj.get("uid") or ""),
            )
            comments = [pinned_item] + [c for c in comments if str(c.get("cid") or "") != target_insert_cid]
            comments = comments[:limit]
            insert_ids_info["pinned"] = True
            if cmeta.get("xhr_total") is None and isinstance(probe_info.get("total"), int):
                cmeta["xhr_total"] = probe_info["total"]
            if cmeta.get("source") in ("none", "empty"):
                cmeta["source"] = "insert_ids"
        elif explicit_insert_cid and any(str(c.get("cid") or "") == explicit_insert_cid for c in comments):
            hit_existing = next(c for c in comments if str(c.get("cid") or "") == explicit_insert_cid)
            comments = [hit_existing] + [c for c in comments if str(c.get("cid") or "") != explicit_insert_cid]
            comments = comments[:limit]
            insert_ids_info["pinned_from_loaded"] = True

    # Direct cid pinning fallback via native notification jump when --cid / --replies-of wasn't found in hot list
    notification_jump_info: Optional[Dict[str, Any]] = None
    if (
        not explicit_insert_cid
        and pin_cid
        and all(str(c.get("cid") or "") != pin_cid for c in comments)
        and not restricted
        and not budget.expired()
    ):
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
            "insert_ids": insert_ids_info,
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
    if explicit_insert_cid or (insert_ids_info and insert_ids_info.get("matched")):
        result["insert_ids_verified"] = bool(insert_ids_info and insert_ids_info.get("matched"))
        result["pinned_cid"] = (explicit_insert_cid or target_insert_cid) if result["insert_ids_verified"] else None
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


__all__ = [
    "_try_switch_comment_sort",
    "_scroll_visible_comment_list",
    "_reset_visible_comment_list_scroll_top",
    "_locate_expand_reply_button",
    "_find_and_click_expand_reply_buttons",
    "_extract_work_summary",
    "_read_comments_on_page",
    "run_comments",
]
