#!/usr/bin/env python3
"""douyin_bot.features.browse.feed — Sequential feed browsing (skip live) & /hot hotboard."""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .parsers_common import (
    BROWSE_MAX_ITEMS,
    DEFAULT_BROWSE_DWELL,
    DEFAULT_BROWSE_HEARTBEAT,
    DEFAULT_BROWSE_TIMEOUT,
    DEFAULT_HOTBOARD_HEARTBEAT,
    DEFAULT_HOTBOARD_LIMIT,
    DEFAULT_HOTBOARD_TIMEOUT,
    HOTBOARD_MAX_LIMIT,
    HOTBOARD_URL,
    HOT_SEARCH_LIST_URL_RE,
    HotboardNetworkCapture,
    cdpmod,
    is_feed_item_live,
    normalize_follow_status_int,
    parse_dwell_range,
    parse_hotboard_dom_links,
    parse_hotboard_payloads,
)


def _coerce_bool_flag(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    try:
        return int(val) == 1
    except (TypeError, ValueError):
        return None


def _normalize_duration_sec(
    dom_duration: Any = None,
    fiber: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Normalize feed video duration into seconds (float rounded to 2 decimals) or None."""
    if dom_duration is not None and not isinstance(dom_duration, bool):
        try:
            d = float(dom_duration)
            if math.isfinite(d) and d > 0.0:
                return round(d, 2)
        except (TypeError, ValueError):
            pass
    f = fiber if isinstance(fiber, dict) else {}
    raw_f_dur = f.get("duration")
    if raw_f_dur is not None and not isinstance(raw_f_dur, bool):
        try:
            d = float(raw_f_dur)
            if math.isfinite(d) and d > 0.0:
                if isinstance(raw_f_dur, int) and d > 3600.0:
                    return round(d / 1000.0, 2)
                return round(d, 2)
        except (TypeError, ValueError):
            pass
    raw_f_ms = f.get("duration_ms")
    if raw_f_ms is not None and not isinstance(raw_f_ms, bool):
        try:
            dms = float(raw_f_ms)
            if math.isfinite(dms) and dms > 0.0:
                return round(dms / 1000.0, 2)
        except (TypeError, ValueError):
            pass
    return None


def parse_feed_item_snapshot(raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    Combine React Fiber memoizedProps.item (PRIMARY — instant from tick 1, exact integer stats)
    with DOM selectors (fallback) into a normalized feed item dict.
    """
    if not isinstance(raw, dict) or not raw.get("found"):
        return {"found": False, "url": (raw or {}).get("url") or "" if isinstance(raw, dict) else ""}

    fiber = raw.get("fiber") if isinstance(raw.get("fiber"), dict) else {}
    is_live = is_feed_item_live(raw) or bool(fiber.get("is_live"))

    aid = str(
        fiber.get("aweme_id")
        or raw.get("aweme_id")
        or cdpmod.extract_aweme_id(raw.get("url") or "")
        or ""
    ).strip()

    aweme_type = fiber.get("aweme_type")
    if is_live:
        kind = "live"
    elif aweme_type == 163:
        kind = "article"
    elif aweme_type == 68 or raw.get("is_note"):
        kind = "note"
    else:
        kind = "video"

    work_url = (
        f"https://www.douyin.com/{kind}/{aid}"
        if aid and not is_live
        else (raw.get("url") or "")
    )

    author = str(fiber.get("author") or raw.get("author") or "").strip()[:60]
    author_sec_uid = str(fiber.get("author_sec_uid") or raw.get("author_sec_uid") or "").strip()
    title = str(fiber.get("title") or raw.get("title") or "").strip()[:200]
    duration = _normalize_duration_sec(raw.get("duration"), fiber=fiber)

    digg_count = (
        fiber["digg_count"]
        if fiber.get("digg_count") is not None
        else (raw.get("digg_count") or "")
    )
    comment_count = (
        fiber["comment_count"]
        if fiber.get("comment_count") is not None
        else (raw.get("comment_count") or "")
    )
    collect_count = (
        fiber["collect_count"]
        if fiber.get("collect_count") is not None
        else (raw.get("collect_count") or "")
    )
    share_count = (
        fiber["share_count"]
        if fiber.get("share_count") is not None
        else (raw.get("share_count") or "")
    )

    is_liked = (
        _coerce_bool_flag(fiber.get("user_digged"))
        if fiber.get("user_digged") is not None
        else ((raw.get("digg_state") == "video-player-is-digged") if raw.get("digg_state") else None)
    )
    is_collected = (
        _coerce_bool_flag(fiber.get("user_collected"))
        if fiber.get("user_collected") is not None
        else ((raw.get("collect_state") == "video-player-is-collected") if raw.get("collect_state") else None)
    )

    follow_status = normalize_follow_status_int(
        fiber.get("follow_status"),
        fiber.get("follower_status"),
    )
    has_fiber = bool(fiber.get("aweme_id") or fiber.get("digg_count") is not None or fiber.get("author"))

    return {
        "found": True,
        "source": "fiber" if has_fiber else "dom",
        "aweme_id": aid,
        "type": kind,
        "is_live": is_live,
        "url": work_url,
        "author": author,
        "author_sec_uid": author_sec_uid,
        "title": title,
        "duration": duration,
        "is_liked": is_liked,
        "digg_count": digg_count,
        "is_collected": is_collected,
        "collect_count": collect_count,
        "comment_count": comment_count,
        "share_count": share_count,
        "follow_status": follow_status,
    }


def _feed_item_needs_hydration(item: Dict[str, Any]) -> bool:
    if not item.get("found") or item.get("is_live"):
        return False
    missing_author = not str(item.get("author") or "").strip()
    missing_counts = (
        item.get("digg_count") in ("", None)
        and item.get("comment_count") in ("", None)
    )
    return missing_author or missing_counts


def read_active_feed_item(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    raw = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        const pickVisible = (sel) => {
            const nodes = [...document.querySelectorAll(sel)];
            if (!nodes.length) return null;
            let best = null, bestArea = -1;
            for (const el of nodes) {
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 100 || r.height < 100) continue;
                const ow = Math.max(0, Math.min(vw, r.right) - Math.max(0, r.left));
                const oh = Math.max(0, Math.min(vh, r.bottom) - Math.max(0, r.top));
                const area = ow * oh;
                if (area > bestArea) { bestArea = area; best = el; }
            }
            return bestArea > 0 ? best : null;
        };
        const active = pickVisible('[data-e2e="feed-active-video"]')
            || pickVisible('[data-e2e="feed-live"]')
            || pickVisible('.swiper-slide-active')
            || document.querySelector('[data-e2e="feed-active-video"]')
            || document.querySelector('[data-e2e="feed-live"]')
            || document.querySelector('.swiper-slide-active');
        if (!active) return {found: false, url: location.href};

        // Primary source: React Fiber memoizedProps.item (populated from tick 1 with exact integer stats!)
        const extractFiberItem = (startEl) => {
            if (!startEl) return null;
            const fk = Object.keys(startEl).find(k => k.startsWith('__reactFiber$'));
            if (!fk) return null;
            let cur = startEl[fk];
            for (let d = 0; cur && d < 20; d++, cur = cur.return) {
                const p = cur.memoizedProps;
                if (!p || typeof p !== 'object') continue;
                const it = p.item || p.awemeInfo || p.aweme || null;
                if (it && typeof it === 'object' && (it.awemeId || it.aweme_id || it.stats || it.authorInfo)) {
                    const stats = it.stats || it.statistics || {};
                    const auth = it.authorInfo || it.author || {};
                    const vidObj = it.video || {};
                    const rawDur = it.duration !== undefined
                        ? it.duration
                        : (vidObj.duration !== undefined ? vidObj.duration : null);
                    return {
                        aweme_id: String(it.awemeId || it.aweme_id || '').trim(),
                        aweme_type: it.awemeType !== undefined ? it.awemeType : it.aweme_type,
                        is_live: Boolean(it.isLive || it.cellRoom || it.roomId),
                        title: safe(String(it.desc || '').trim(), 200),
                        author: safe(String(auth.nickname || '').trim(), 60),
                        author_sec_uid: String(auth.secUid || auth.sec_uid || '').trim(),
                        duration_ms: rawDur,
                        follow_status: auth.followStatus !== undefined ? auth.followStatus : auth.follow_status,
                        follower_status: auth.followerStatus !== undefined ? auth.followerStatus : auth.follower_status,
                        digg_count: stats.diggCount !== undefined ? stats.diggCount : stats.digg_count,
                        comment_count: stats.commentCount !== undefined ? stats.commentCount : stats.comment_count,
                        collect_count: stats.collectCount !== undefined ? stats.collectCount : stats.collect_count,
                        share_count: stats.shareCount !== undefined ? stats.shareCount : stats.share_count,
                        user_digged: it.userDigged !== undefined ? it.userDigged : it.user_digged,
                        user_collected: it.userCollected !== undefined ? it.userCollected : it.collect_stat,
                    };
                }
            }
            return null;
        };
        const fiber = extractFiberItem(active) || extractFiberItem(active.firstElementChild);

        const vid = (active.getAttribute('data-e2e-vid') || '').trim();
        const isLiveEl = Boolean(
            active.getAttribute('data-e2e') === 'feed-live'
            || active.querySelector('[data-e2e="feed-live"], [data-e2e="live-room-entry"], [class*="live-card"], [class*="living"]')
        );
        const authorEl = active.querySelector('[data-e2e="feed-video-nickname"], [data-e2e="video-author-name"], a[href*="/user/"]');
        const authorHref = authorEl ? (authorEl.getAttribute('href') || (authorEl.closest('a[href*="/user/"]') ? authorEl.closest('a[href*="/user/"]').getAttribute('href') : '') || '') : '';
        const secM = authorHref.match(/\\/user\\/([^/?#]+)/);
        const descEl = active.querySelector('[data-e2e="video-desc"]');
        const diggEl = active.querySelector('[data-e2e="video-player-digg"]');
        const collectEl = active.querySelector('[data-e2e="video-player-collect"]');
        const commentEl = active.querySelector('[data-e2e="feed-comment-icon"]');
        const shareEl = active.querySelector('[data-e2e="video-player-share"]');
        const vidEl = active.querySelector('video');
        const domDur = (vidEl && Number.isFinite(vidEl.duration) && vidEl.duration > 0)
            ? +vidEl.duration.toFixed(2)
            : null;
        const hasCarousel = Boolean(active.querySelector('.dySwiperSlide, [data-e2e="note-detail"]'));
        const bodyTxt = safe((active.innerText || '').trim(), 240);
        return {
            found: true,
            url: location.href,
            fiber,
            aweme_id: vid,
            duration: domDur,
            has_live_el: isLiveEl,
            live_hint_text: bodyTxt,
            author: authorEl ? safe((authorEl.innerText || '').trim().replace(/^@/, ''), 60) : '',
            author_sec_uid: (secM && secM[1] !== 'self') ? decodeURIComponent(secM[1]) : '',
            title: descEl ? safe((descEl.innerText || '').trim(), 200) : '',
            is_note: hasCarousel,
            digg_state: diggEl ? (diggEl.getAttribute('data-e2e-state') || '') : '',
            digg_count: diggEl ? safe((diggEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            collect_state: collectEl ? (collectEl.getAttribute('data-e2e-state') || '') : '',
            collect_count: collectEl ? safe((collectEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            comment_count: commentEl ? safe((commentEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            share_count: shareEl ? safe((shareEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
        };
    })()""") or {"found": False}

    return parse_feed_item_snapshot(raw)


def _feed_item_signature(item: Dict[str, Any]) -> str:
    return f"{item.get('aweme_id') or ''}|{item.get('author') or ''}|{(item.get('title') or '')[:30]}"


def _settle_feed_item_hydration(cdp: cdpmod.CDPClient, cur: Dict[str, Any], max_wait_s: float = 1.2) -> Dict[str, Any]:
    """Wait briefly when an active feed slide has flipped aweme_id but author/counts are still hydrating."""
    if not _feed_item_needs_hydration(cur):
        return cur
    dl = time.time() + max_wait_s
    best = cur
    while time.time() < dl:
        time.sleep(0.18)
        nxt = read_active_feed_item(cdp)
        if nxt.get("found"):
            best = nxt
            if not _feed_item_needs_hydration(best):
                return best
    return best


def _advance_one_feed_item(cdp: cdpmod.CDPClient, direction: str = "next") -> Tuple[bool, str, Dict[str, Any]]:
    before = read_active_feed_item(cdp)
    sig_before = _feed_item_signature(before)

    try:
        cdp.eval_js("if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); true;")
    except Exception:
        pass

    key = "ArrowDown" if direction == "next" else "ArrowUp"
    cdp.dispatch_key(key)

    def _poll_changed(timeout_s: float = 2.0) -> Tuple[bool, Dict[str, Any]]:
        dl = time.time() + timeout_s
        cur = before
        while time.time() < dl:
            time.sleep(0.18)
            cur = read_active_feed_item(cdp)
            if cur.get("found") and _feed_item_signature(cur) != sig_before:
                cur = _settle_feed_item_hydration(cdp, cur, max_wait_s=1.2)
                return True, cur
        return False, cur

    ok, cur = _poll_changed(2.0)
    if ok:
        return True, f"key_{key}", cur

    arrow_e2e = "video-switch-next-arrow" if direction == "next" else "video-switch-prev-arrow"
    arrow_pt = cdp.call_js_fn(
        """(function(args) {
        const el = document.querySelector('[data-e2e="' + args.arrow_e2e + '"]');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return null;
        return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
    })""",
        args={"arrow_e2e": arrow_e2e},
    )
    if arrow_pt:
        cdp.human_click(arrow_pt["x"], arrow_pt["y"])
        ok_a, cur_a = _poll_changed(2.0)
        if ok_a:
            return True, f"arrow_click_{direction}", cur_a

    delta = 460 if direction == "next" else -460
    cdpmod.human_scroll(cdp, delta_y=delta, x=640, y=360)
    ok2, cur2 = _poll_changed(2.0)
    if ok2:
        return True, f"wheel_{direction}", cur2

    return False, f"stuck_{direction}", cur2


def _format_browse_feed_item(item: Dict[str, Any], dwell_sec: float) -> Dict[str, Any]:
    """Project a hydrated feed item snapshot into the compact browse item schema."""
    return {
        "aweme_id": str(item.get("aweme_id") or "").strip(),
        "type": str(item.get("type") or ("live" if item.get("is_live") else "video")),
        "url": str(item.get("url") or ""),
        "title": str(item.get("title") or ""),
        "author": str(item.get("author") or ""),
        "author_sec_uid": str(item.get("author_sec_uid") or ""),
        "duration": item.get("duration"),
        "digg_count": item.get("digg_count"),
        "comment_count": item.get("comment_count"),
        "collect_count": item.get("collect_count"),
        "is_live": bool(item.get("is_live", False)),
        "dwell_sec": round(max(0.0, float(dwell_sec)), 2),
    }


def _dwell_with_budget(
    target_sec: float,
    budget: cdpmod.TaskBudget,
    stage: str = "feed_browse",
    detail: str = "",
) -> float:
    """Sleep naturally up to target_sec while honoring TaskBudget timeout and stderr heartbeats."""
    if target_sec <= 0.0 or budget.expired():
        return 0.0
    eff = budget.cap_timeout(target_sec)
    if eff <= 0.0:
        return 0.0
    slept = 0.0
    hb = budget.heartbeat_s
    if hb > 0.0 and eff > hb:
        rem = eff
        while rem > 0.0:
            if budget.expired():
                break
            chunk = min(rem, hb, budget.cap_timeout(rem))
            if chunk <= 0.0:
                break
            time.sleep(chunk)
            slept += chunk
            rem -= chunk
            if rem > 0.0:
                budget.beat(stage, detail)
    else:
        time.sleep(eff)
        slept = eff
    return round(slept, 2)


def run_feed(
    args: argparse.Namespace,
    budget: Optional[cdpmod.TaskBudget] = None,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    source = getattr(args, "source", "recommend")
    url_map = {
        "recommend": "https://www.douyin.com/?recommend=1&from_nav=1",
        "follow": "https://www.douyin.com/follow?from_nav=1",
        "friend": "https://www.douyin.com/friend?from_nav=1",
    }
    feed_url = url_map.get(source, url_map["recommend"])
    steps_next = int(getattr(args, "next", 0) or 0)
    steps_prev = int(getattr(args, "prev", 0) or 0)
    skip_live = bool(getattr(args, "skip_live", True))
    do_park = bool(getattr(args, "park", False))

    raw_browse = int(getattr(args, "browse", 0) or 0)
    if raw_browse < 0:
        return {"ok": False, "error": f"invalid_browse_count:{raw_browse}"}, cdpmod.EXIT_INVALID_ARG
    browse_mode = raw_browse >= 1
    requested_n = max(1, min(BROWSE_MAX_ITEMS, raw_browse)) if browse_mode else 0

    min_dwell, max_dwell = (1.8, 4.0)
    eff_budget: Optional[cdpmod.TaskBudget] = budget
    if browse_mode:
        try:
            min_dwell, max_dwell = parse_dwell_range(
                getattr(args, "dwell", DEFAULT_BROWSE_DWELL)
            )
        except ValueError as e:
            return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG
        if eff_budget is None:
            raw_timeout = getattr(args, "timeout", None)
            timeout_s = DEFAULT_BROWSE_TIMEOUT if raw_timeout is None else max(0.0, float(raw_timeout))
            raw_hb = getattr(args, "heartbeat", None)
            heartbeat_s = DEFAULT_BROWSE_HEARTBEAT if raw_hb is None else max(0.0, float(raw_hb))
            eff_budget = cdpmod.TaskBudget(timeout_s=timeout_s, heartbeat_s=heartbeat_s)

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    try:
        cdp.bring_to_front()
        cur_url = str(cdp.eval_js("location.href", timeout=5.0) or "")
        already_on_feed = False
        if source == "follow" and "/follow" in cur_url:
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))
        elif source == "friend" and "/friend" in cur_url:
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))
        elif source == "recommend" and "douyin.com" in cur_url and "/jingxuan" not in cur_url and not any(
            seg in cur_url for seg in ("/video/", "/note/", "/user/", "/search/", "/chat", "/follow", "/friend", "/hot")
        ):
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))

        if not already_on_feed:
            cdp.pause_media()
            cdp.call("Page.navigate", {"url": feed_url}, timeout=20.0)
            clicked_nav = False
            nav_wait = eff_budget.cap_timeout(15.0) if (browse_mode and eff_budget is not None) else 15.0
            dl = time.time() + nav_wait
            while time.time() < dl:
                if browse_mode and eff_budget is not None:
                    if eff_budget.expired():
                        break
                    eff_budget.beat("feed_browse", "navigating")
                time.sleep(0.30)
                try:
                    if read_active_feed_item(cdp).get("found"):
                        break
                    if source == "recommend" and not clicked_nav:
                        u_now = str(cdp.eval_js("location.href") or "")
                        if "/jingxuan" in u_now:
                            nav_pt = cdp.eval_js("""(() => {
                                const a = [...document.querySelectorAll('a[href]')].find(e => (e.innerText || '').trim() === '推荐' && e.getBoundingClientRect().left < 200);
                                if (!a) return null;
                                const r = a.getBoundingClientRect();
                                return {x: r.x + r.width/2, y: r.y + r.height/2};
                            })()""")
                            if nav_pt:
                                cdp.human_click(nav_pt["x"], nav_pt["y"])
                                clicked_nav = True
                except Exception:
                    pass
            if not (browse_mode and eff_budget is not None and eff_budget.expired()):
                time.sleep(0.6)

        if browse_mode:
            assert eff_budget is not None

            def _maybe_park() -> Optional[Dict[str, Any]]:
                if not do_park:
                    return None
                try:
                    return cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
                except Exception as pe:
                    return {"parked": False, "error": repr(pe)[:160]}

            def _safety_abort_if_needed(collected: List[Dict[str, Any]], skipped: int) -> Optional[Tuple[Dict[str, Any], int]]:
                s = cdpmod.check_safety(cdp)
                if not (s.get("captcha_detected") or s.get("login_expired")):
                    return None
                reason = "captcha_detected" if s.get("captcha_detected") else "login_expired"
                cdpmod.log_safety_pause(f"feed_{reason}", f"url={s.get('url', '')}")
                cdp.pause_media()
                park_info = _maybe_park()
                return {
                    "ok": False,
                    "mode": "browse",
                    "source": source,
                    "reused_feed_page": already_on_feed,
                    "error": reason,
                    "safety": s,
                    "requested": requested_n,
                    "returned": len(collected),
                    "items": collected,
                    "item": collected[-1] if collected else None,
                    "skipped_lives": skipped,
                    "timed_out": eff_budget.timed_out,
                    "park": park_info,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_CAPTCHA_OR_AUTH

            items: List[Dict[str, Any]] = []
            seen_ids: set = set()
            seen_sigs: set = set()
            skipped_lives = 0

            aborted = _safety_abort_if_needed(items, skipped_lives)
            if aborted is not None:
                return aborted

            cdp.pause_media()

            def _is_duplicate(cand: Dict[str, Any]) -> bool:
                aid = str(cand.get("aweme_id") or "").strip()
                if aid:
                    return aid in seen_ids
                sig = _feed_item_signature(cand)
                return bool(sig and sig in seen_sigs)

            def _mark_seen(cand: Dict[str, Any]) -> None:
                aid = str(cand.get("aweme_id") or "").strip()
                if aid:
                    seen_ids.add(aid)
                sig = _feed_item_signature(cand)
                if sig:
                    seen_sigs.add(sig)

            def _skip_live_rooms(cur: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Tuple[Dict[str, Any], int]]]:
                nonlocal skipped_lives
                live_skips = 0
                while skip_live and cur.get("found") and cur.get("is_live") and live_skips < 4:
                    if eff_budget.expired():
                        break
                    live_skips += 1
                    skipped_lives += 1
                    _dwell_with_budget(
                        random.uniform(0.35, 0.75),
                        eff_budget,
                        "feed_browse",
                        f"skip_live={skipped_lives}",
                    )
                    if eff_budget.expired():
                        break
                    moved_l, _, cur = _advance_one_feed_item(cdp, direction="next")
                    cdp.pause_media()
                    abort_l = _safety_abort_if_needed(items, skipped_lives)
                    if abort_l is not None:
                        return cur, abort_l
                    if cur.get("found"):
                        cur = _settle_feed_item_hydration(cdp, cur, max_wait_s=1.2)
                    if not moved_l:
                        break
                return cur, None

            # Item 1 (genuinely displayed on active feed UI)
            current = _settle_feed_item_hydration(cdp, read_active_feed_item(cdp), max_wait_s=1.2)
            current, abort_res = _skip_live_rooms(current)
            if abort_res is not None:
                return abort_res

            if current.get("found") and not (skip_live and current.get("is_live")):
                dwell_s = _dwell_with_budget(
                    random.uniform(min_dwell, max_dwell),
                    eff_budget,
                    "feed_browse",
                    f"item=1/{requested_n}",
                )
                entry = _format_browse_feed_item(current, dwell_sec=dwell_s)
                items.append(entry)
                _mark_seen(current)
                eff_budget.beat(
                    "feed_browse",
                    f"item={len(items)}/{requested_n} aweme_id={entry['aweme_id'] or 'unknown'}",
                    force=True,
                )

            # Items 2..N: genuinely advance one item at a time in the live UI
            consecutive_dups = 0
            while len(items) < requested_n:
                if eff_budget.expired():
                    break
                moved, _, current = _advance_one_feed_item(cdp, direction="next")
                cdp.pause_media()

                abort_step = _safety_abort_if_needed(items, skipped_lives)
                if abort_step is not None:
                    return abort_step

                if not moved or not current.get("found"):
                    break

                current = _settle_feed_item_hydration(cdp, current, max_wait_s=1.2)
                current, abort_live = _skip_live_rooms(current)
                if abort_live is not None:
                    return abort_live

                if not current.get("found") or (skip_live and current.get("is_live")):
                    break

                if _is_duplicate(current):
                    consecutive_dups += 1
                    if consecutive_dups >= 3 or eff_budget.expired():
                        break
                    _dwell_with_budget(
                        random.uniform(0.35, 0.70),
                        eff_budget,
                        "feed_browse",
                        "dedupe_advance",
                    )
                    continue

                consecutive_dups = 0
                dwell_s = _dwell_with_budget(
                    random.uniform(min_dwell, max_dwell),
                    eff_budget,
                    "feed_browse",
                    f"item={len(items) + 1}/{requested_n}",
                )
                entry = _format_browse_feed_item(current, dwell_sec=dwell_s)
                items.append(entry)
                _mark_seen(current)
                eff_budget.beat(
                    "feed_browse",
                    f"item={len(items)}/{requested_n} aweme_id={entry['aweme_id'] or 'unknown'}",
                    force=True,
                )

            cdp.pause_media()
            diag: Dict[str, Any] = {}
            if not items:
                diag = cdpmod.capture_failure_diag(
                    cdp,
                    "feed_browse_empty",
                    hint={"source": source, "requested": requested_n, "timed_out": eff_budget.timed_out},
                )
            park_info = _maybe_park()
            return {
                "ok": bool(items),
                "mode": "browse",
                "source": source,
                "reused_feed_page": already_on_feed,
                "requested": requested_n,
                "returned": len(items),
                "items": items,
                "item": items[-1] if items else None,
                "skipped_lives": skipped_lives,
                "timed_out": eff_budget.timed_out,
                "park": park_info,
                "ms": round((time.time() - t0) * 1000, 1),
                **diag,
            }, (cdpmod.EXIT_OK if items else cdpmod.EXIT_FAILED_DEFINITE)

        # Legacy single-item / --next / --prev mode (100% backward compatible)
        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"feed_{reason}", f"url={safety['url']}")
            return {"ok": False, "error": reason, "safety": safety, "ms": round((time.time() - t0) * 1000, 1)}, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cdp.pause_media()
        history: List[Dict[str, Any]] = []
        skipped_lives = 0
        current = _settle_feed_item_hydration(cdp, read_active_feed_item(cdp), max_wait_s=1.2)

        total_moves = steps_next if steps_next > 0 else steps_prev
        direction = "next" if steps_next > 0 else "prev"

        for _ in range(total_moves):
            cdpmod.human_pause(0.45, 1.05)
            moved, method, current = _advance_one_feed_item(cdp, direction=direction)
            cdp.pause_media()
            history.append({"moved": moved, "method": method, "aweme_id": current.get("aweme_id"), "is_live": current.get("is_live")})
            if not moved:
                break

        if skip_live and current.get("is_live"):
            for _ in range(3):
                skipped_lives += 1
                cdpmod.human_pause(0.35, 0.75)
                moved, method, current = _advance_one_feed_item(cdp, direction="next")
                cdp.pause_media()
                history.append({"moved": moved, "method": f"skip_live:{method}", "aweme_id": current.get("aweme_id"), "is_live": current.get("is_live")})
                if not moved or not current.get("is_live"):
                    break

        cdp.pause_media()
        park_info = None
        if do_park:
            park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)

        return {
            "ok": bool(current.get("found")),
            "source": source,
            "reused_feed_page": already_on_feed,
            "item": current,
            "skipped_lives": skipped_lives,
            "moves": history,
            "park": park_info,
            "ms": round((time.time() - t0) * 1000, 1),
        }, (cdpmod.EXIT_OK if current.get("found") else cdpmod.EXIT_FAILED_DEFINITE)
    finally:
        cdp.close()


def _read_hotboard_dom_fallback(
    cdp: cdpmod.CDPClient,
    limit: int = DEFAULT_HOTBOARD_LIMIT,
) -> List[Dict[str, Any]]:
    raw_links = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const container = document.querySelector('[data-e2e="feed-right-list-container"]');
        const links = container
            ? [...container.querySelectorAll('li a[href*="/hot/"]')]
            : [...document.querySelectorAll('a[href*="/hot/"]')].filter(
                a => !a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')
              );
        const out = [];
        for (let i = 0; i < links.length; i++) {
            const a = links[i];
            const href = a.getAttribute('href') || '';
            const li = a.closest('li') || a;
            const text = safe((a.innerText || '').trim().replace(/\\s+/g, ' '), 160);
            const rowText = safe((li.innerText || '').trim().replace(/\\s+/g, ' '), 220);
            out.push({
                dom_index: i,
                href,
                text,
                row_text: rowText,
            });
        }
        return out;
    })()""")
    if not isinstance(raw_links, list):
        return []
    return parse_hotboard_dom_links(raw_links, limit=limit)


def run_hotboard(
    args: argparse.Namespace,
    budget: Optional[cdpmod.TaskBudget] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Read-only Douyin hotboard (/hot) fetcher on work Tab.
    Immediately calls Network.getResponseBody upon Network.loadingFinished inside the poll loop
    so /hot's auto-playing feed video stream cannot evict XHR bodies from the 8MB CDP buffer.
    Falls back to `[data-e2e="feed-right-list-container"] li a[href*="/hot/"]` DOM links if XHR unavailable.
    """
    t0 = time.time()
    limit = max(1, min(HOTBOARD_MAX_LIMIT, int(getattr(args, "limit", DEFAULT_HOTBOARD_LIMIT) or DEFAULT_HOTBOARD_LIMIT)))
    include_trending = bool(getattr(args, "include_trending", False))
    no_park = bool(getattr(args, "no_park", False))

    eff_budget = budget
    if eff_budget is None:
        raw_timeout = getattr(args, "timeout", None)
        timeout_s = DEFAULT_HOTBOARD_TIMEOUT if raw_timeout is None else max(0.0, float(raw_timeout))
        raw_hb = getattr(args, "heartbeat", None)
        heartbeat_s = DEFAULT_HOTBOARD_HEARTBEAT if raw_hb is None else max(0.0, float(raw_hb))
        eff_budget = cdpmod.TaskBudget(timeout_s=timeout_s, heartbeat_s=heartbeat_s)

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    hot_net = HotboardNetworkCapture(HOT_SEARCH_LIST_URL_RE)
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    result_payload: Dict[str, Any] = {}

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()

        eff_budget.beat("hotboard", "navigating")
        nav_timeout = eff_budget.cap_timeout(20.0, floor_s=5.0) if eff_budget.deadline is not None else 20.0
        cdp.call("Page.navigate", {"url": HOTBOARD_URL}, timeout=max(5.0, nav_timeout))

        min_full_items = 10
        wait_cap = eff_budget.cap_timeout(14.0) if eff_budget.deadline is not None else 14.0
        poll_start = eff_budget.elapsed()
        first_partial_el: Optional[float] = None
        first_dom_el: Optional[float] = None
        tick_idx = 0

        while (eff_budget.elapsed() - poll_start) < wait_cap and not eff_budget.expired():
            tick_idx += 1
            cdp.pump_events(0.15)
            hot_net.drain_and_fetch(cdp)
            cdp.pause_media()
            eff_budget.beat("hotboard", f"waiting_xhr payloads={len(hot_net.payloads)}")

            if hot_net.has_full_payload(min_items=min_full_items):
                cdp.pump_events(0.15)
                hot_net.drain_and_fetch(cdp)
                cdp.pause_media()
                break

            now_el = eff_budget.elapsed()
            if hot_net.has_any_payload():
                if first_partial_el is None:
                    first_partial_el = now_el
                elif (now_el - first_partial_el) >= 2.5:
                    break
            elif tick_idx % 4 == 0:
                try:
                    dom_count = int(cdp.eval_js(
                        'document.querySelectorAll(\'[data-e2e="feed-right-list-container"] li a[href*="/hot/"]\').length',
                        timeout=3.0,
                    ) or 0)
                    if dom_count > 0:
                        if first_dom_el is None:
                            first_dom_el = now_el
                        elif (now_el - first_dom_el) >= 1.5:
                            break
                except Exception:
                    pass

        cdp.pause_media()
        hot_net.drain_and_fetch(cdp)

        safety = cdpmod.check_safety(cdp)
        if safety.get("login_expired") and not safety.get("captcha_detected"):
            cdp.pump_events(0.60)
            hot_net.drain_and_fetch(cdp)
            cdp.pause_media()
            safety = cdpmod.check_safety(cdp)

        if safety.get("captcha_detected") or safety.get("login_expired"):
            reason = "captcha_detected" if safety.get("captcha_detected") else "login_expired"
            cdpmod.log_safety_pause(f"hotboard_{reason}", f"url={safety.get('url', '')}")
            result_payload = {
                "ok": False,
                "error": reason,
                "safety": safety,
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cur_url = str(cdp.eval_js("location.href", timeout=5.0) or HOTBOARD_URL)
        xhr_source = hot_net.hot_records if hot_net.hot_records else hot_net.list_payloads
        parsed = parse_hotboard_payloads(
            xhr_source,
            limit=limit,
            include_trending=include_trending,
        )

        if parsed["items"]:
            result_payload = {
                "ok": True,
                "url": cur_url,
                "source": "xhr",
                "active_time": parsed["active_time"],
                "count": len(parsed["items"]),
                "total_available": parsed["total_available"],
                "items": parsed["items"],
                "trending": parsed["trending"],
                "trending_desc": parsed["trending_desc"],
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_OK

        dom_items = _read_hotboard_dom_fallback(cdp, limit=limit)
        if dom_items:
            result_payload = {
                "ok": True,
                "url": cur_url,
                "source": "dom",
                "active_time": parsed["active_time"],
                "count": len(dom_items),
                "total_available": len(dom_items),
                "items": dom_items,
                "trending": parsed["trending"],
                "trending_desc": parsed["trending_desc"],
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_OK

        diag = cdpmod.capture_failure_diag(
            cdp,
            "hotboard_empty",
            hint={
                "url": cur_url,
                "xhr_payloads": len(hot_net.payloads),
                "timed_out": eff_budget.timed_out,
            },
        )
        result_payload = {
            "ok": False,
            "error": "hotboard_items_empty",
            "url": cur_url,
            "source": "none",
            "active_time": "",
            "count": 0,
            "total_available": 0,
            "items": [],
            "trending": [],
            "trending_desc": "",
            "timed_out": eff_budget.timed_out,
            "ms": round((time.time() - t0) * 1000, 1),
            **diag,
        }
        return result_payload, cdpmod.EXIT_FAILED_DEFINITE
    finally:
        if not no_park:
            try:
                park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


__all__ = [
    "_coerce_bool_flag",
    "_normalize_duration_sec",
    "parse_feed_item_snapshot",
    "_feed_item_needs_hydration",
    "read_active_feed_item",
    "_feed_item_signature",
    "_settle_feed_item_hydration",
    "_advance_one_feed_item",
    "_format_browse_feed_item",
    "_dwell_with_budget",
    "run_feed",
    "_read_hotboard_dom_fallback",
    "run_hotboard",
]
