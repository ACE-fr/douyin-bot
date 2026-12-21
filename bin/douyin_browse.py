#!/opt/seestars/venv/bin/python
"""
douyin_browse.py — 抖音网页版浏览发现与同页组合互动模块
（挂载到 douyin-ctl.py: feed / profile / search / engage）

设计原则：
  1. 模拟真人自然刷抖音逻辑：不设僵硬配额墙，靠单页复用、自然节奏停顿、拟人滚动和精准锚点一次成功。
  2. 强制走 work Tab，绝不动 chat Tab；遇验证码/登录失效立即熔断（退出码 3），绝不硬闯。
  3. 全部输出紧凑结构化 JSON，省 Token、免截图试错。
"""
from __future__ import annotations

import argparse
import base64
import json
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402
import douyin_react as dr  # noqa: E402

POST_LIST_URL_RE = re.compile(r"/aweme/v1/web/aweme/post/")
SEARCH_URL_RE = re.compile(r"/aweme/v1/web/(?:general/search/(?:single|stream)|search/item)/")


# ---------------------------------------------------------------------------
# Pure Parsers (Offline Testable)
# ---------------------------------------------------------------------------

def normalize_profile_url(raw_target: str) -> str:
    s = (raw_target or "").strip()
    if not s or s.lower() == "self":
        return "https://www.douyin.com/user/self"
    if s.startswith(("http://", "https://")):
        if cdpmod.is_chat_url(s):
            raise ValueError("refuse_chat_url_for_profile")
        return s
    if s.startswith("/user/"):
        return f"https://www.douyin.com{s}"
    return f"https://www.douyin.com/user/{s}"


def parse_aweme_item_dict(ad: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ad, dict):
        return None
    aid = str(ad.get("aweme_id") or "").strip()
    if not re.fullmatch(r"\d{15,22}", aid):
        return None
    aweme_type = ad.get("aweme_type")
    is_note = (aweme_type == 68) or bool(ad.get("images"))
    kind = "note" if is_note else "video"
    st = ad.get("statistics") or {}
    author_obj = ad.get("author") or {}
    return {
        "aweme_id": aid,
        "type": kind,
        "url": f"https://www.douyin.com/{kind}/{aid}",
        "title": str(ad.get("desc") or "").strip()[:160],
        "author": str(author_obj.get("nickname") or "").strip()[:60],
        "is_top": bool(ad.get("is_top")),
        "digg_count": st.get("digg_count"),
        "comment_count": st.get("comment_count"),
        "collect_count": st.get("collect_count"),
        "is_liked": (ad.get("user_digged") == 1) if ad.get("user_digged") is not None else None,
        "is_collected": (ad.get("collect_stat") == 1) if ad.get("collect_stat") is not None else None,
    }


def extract_works_from_post_payloads(payloads: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        for ad in (pl.get("aweme_list") or []):
            item = parse_aweme_item_dict(ad)
            if item and item["aweme_id"] not in seen:
                seen.add(item["aweme_id"])
                out.append(item)
                if len(out) >= limit:
                    return out
    return out


def extract_works_from_search_payloads(payloads: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        for row in (pl.get("data") or []):
            if not isinstance(row, dict):
                continue
            ad = row.get("aweme_info") or row.get("aweme") or (row if row.get("aweme_id") else None)
            if isinstance(ad, dict):
                item = parse_aweme_item_dict(ad)
                if item and item["aweme_id"] not in seen:
                    seen.add(item["aweme_id"])
                    out.append(item)
                    if len(out) >= limit:
                        return out
            # Nested mix/sub_card items
            for sub in (row.get("aweme_mix_info", {}).get("aweme_list") or []):
                item = parse_aweme_item_dict(sub)
                if item and item["aweme_id"] not in seen:
                    seen.add(item["aweme_id"])
                    out.append(item)
                    if len(out) >= limit:
                        return out
    return out


def is_feed_item_live(raw: Dict[str, Any]) -> bool:
    if raw.get("has_live_el"):
        return True
    txt = str(raw.get("live_hint_text") or "")
    if re.search(r"进入直播间|点击进入直播间|正在直播|直播中", txt):
        return True
    return False


# ---------------------------------------------------------------------------
# Passive XHR Collector for Profile & Search
# ---------------------------------------------------------------------------

class ListNetworkCapture:
    def __init__(self, url_re: re.Pattern) -> None:
        self.url_re = url_re
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.payloads: List[Dict[str, Any]] = []

    def drain(self, cdp: cdpmod.CDPClient) -> None:
        while cdp.events:
            ev = cdp.events.pop(0)
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                if rid and status == 200 and self.url_re.search(url):
                    self.pending[rid] = {"url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending:
                    self.finished.add(rid)

    def collect(self, cdp: cdpmod.CDPClient) -> None:
        self.drain(cdp)
        for rid in list(self.finished):
            if rid in self.fetched:
                continue
            self.fetched.add(rid)
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                pl = json.loads(raw) if raw else None
                if isinstance(pl, dict):
                    self.payloads.append(pl)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 1. Feed Browsing (`douyin-ctl.py feed`)
# ---------------------------------------------------------------------------

def read_active_feed_item(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    raw = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const active = document.querySelector('[data-e2e="feed-active-video"]')
            || document.querySelector('[data-e2e="feed-live"]')
            || document.querySelector('.swiper-slide-active');
        if (!active) return {found: false, url: location.href};
        const vid = (active.getAttribute('data-e2e-vid') || '').trim();
        const isLiveEl = Boolean(
            active.getAttribute('data-e2e') === 'feed-live'
            || active.querySelector('[data-e2e="feed-live"], [data-e2e="live-room-entry"], [class*="live-card"], [class*="living"]')
        );
        const authorEl = active.querySelector('[data-e2e="feed-video-nickname"], [data-e2e="video-author-name"], a[href*="/user/"]');
        const descEl = active.querySelector('[data-e2e="video-desc"]');
        const diggEl = active.querySelector('[data-e2e="video-player-digg"]');
        const collectEl = active.querySelector('[data-e2e="video-player-collect"]');
        const commentEl = active.querySelector('[data-e2e="feed-comment-icon"]');
        const hasCarousel = Boolean(active.querySelector('.dySwiperSlide, [data-e2e="note-detail"]'));
        const bodyTxt = safe((active.innerText || '').trim(), 240);
        return {
            found: true,
            url: location.href,
            aweme_id: vid,
            has_live_el: isLiveEl,
            live_hint_text: bodyTxt,
            author: authorEl ? safe((authorEl.innerText || '').trim().replace(/^@/, ''), 60) : '',
            title: descEl ? safe((descEl.innerText || '').trim(), 200) : '',
            is_note: hasCarousel,
            digg_state: diggEl ? (diggEl.getAttribute('data-e2e-state') || '') : '',
            digg_count: diggEl ? safe((diggEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            collect_state: collectEl ? (collectEl.getAttribute('data-e2e-state') || '') : '',
            collect_count: collectEl ? safe((collectEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            comment_count: commentEl ? safe((commentEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
        };
    })()""") or {"found": False}

    if not raw.get("found"):
        return raw

    is_live = is_feed_item_live(raw)
    aid = raw.get("aweme_id") or cdpmod.extract_aweme_id(raw.get("url") or "") or ""
    kind = "live" if is_live else ("note" if raw.get("is_note") else "video")
    work_url = (
        f"https://www.douyin.com/{'note' if kind == 'note' else 'video'}/{aid}"
        if aid and not is_live
        else raw.get("url") or ""
    )
    return {
        "found": True,
        "aweme_id": aid,
        "type": kind,
        "is_live": is_live,
        "url": work_url,
        "author": raw.get("author") or "",
        "title": raw.get("title") or "",
        "is_liked": (raw.get("digg_state") == "video-player-is-digged") if raw.get("digg_state") else None,
        "digg_count": raw.get("digg_count") or "",
        "is_collected": (raw.get("collect_state") == "video-player-is-collected") if raw.get("collect_state") else None,
        "collect_count": raw.get("collect_count") or "",
        "comment_count": raw.get("comment_count") or "",
    }


def _feed_item_signature(item: Dict[str, Any]) -> str:
    return f"{item.get('aweme_id') or ''}|{item.get('author') or ''}|{(item.get('title') or '')[:30]}"


def _advance_one_feed_item(cdp: cdpmod.CDPClient, direction: str = "next") -> Tuple[bool, str, Dict[str, Any]]:
    before = read_active_feed_item(cdp)
    sig_before = _feed_item_signature(before)

    # Blur any input so ArrowDown/ArrowUp targets the feed player cleanly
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
                return True, cur
        return False, cur

    ok, cur = _poll_changed(2.0)
    if ok:
        return True, f"key_{key}", cur

    # Fallback 1: click Douyin native [data-e2e="video-switch-next-arrow" / "prev-arrow"]
    arrow_e2e = "video-switch-next-arrow" if direction == "next" else "video-switch-prev-arrow"
    arrow_pt = cdp.eval_js(f"""(() => {{
        const el = document.querySelector('[data-e2e="{arrow_e2e}"]');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return null;
        return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
    }})()""")
    if arrow_pt:
        cdp.human_click(arrow_pt["x"], arrow_pt["y"])
        ok_a, cur_a = _poll_changed(2.0)
        if ok_a:
            return True, f"arrow_click_{direction}", cur_a

    # Fallback 2: human inertial wheel scroll on player center
    delta = 460 if direction == "next" else -460
    cdpmod.human_scroll(cdp, delta_y=delta, x=640, y=360)
    ok2, cur2 = _poll_changed(2.0)
    if ok2:
        return True, f"wheel_{direction}", cur2

    return False, f"stuck_{direction}", cur2


def run_feed(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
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
            seg in cur_url for seg in ("/video/", "/note/", "/user/", "/search/", "/chat", "/follow", "/friend")
        ):
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))

        if not already_on_feed:
            cdp.pause_media()
            cdp.call("Page.navigate", {"url": feed_url}, timeout=20.0)
            clicked_nav = False
            dl = time.time() + 15.0
            while time.time() < dl:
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
            time.sleep(0.6)

        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"feed_{reason}", f"url={safety['url']}")
            return {"ok": False, "error": reason, "safety": safety, "ms": round((time.time() - t0) * 1000, 1)}, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cdp.pause_media()
        history: List[Dict[str, Any]] = []
        skipped_lives = 0
        current = read_active_feed_item(cdp)

        total_moves = steps_next if steps_next > 0 else steps_prev
        direction = "next" if steps_next > 0 else "prev"

        for _ in range(total_moves):
            cdpmod.human_pause(0.45, 1.05)
            moved, method, current = _advance_one_feed_item(cdp, direction=direction)
            cdp.pause_media()
            history.append({"moved": moved, "method": method, "aweme_id": current.get("aweme_id"), "is_live": current.get("is_live")})
            if not moved:
                break

        # Auto-skip live rooms if requested (up to 3 consecutive skips to prevent infinite loop)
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


# ---------------------------------------------------------------------------
# 2. Profile Works Listing (`douyin-ctl.py profile`)
# ---------------------------------------------------------------------------

def run_profile(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    try:
        profile_url = normalize_profile_url(args.target)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    limit = max(1, min(30, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ListNetworkCapture(POST_LIST_URL_RE)
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    try:
        cdp.call("Network.enable")
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": profile_url}, timeout=20.0)

        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            if net.payloads:
                time.sleep(0.35)
                net.collect(cdp)
                break
            try:
                has_dom = cdp.eval_js("""(() => {
                    const list = document.querySelector('[data-e2e="user-post-list"]');
                    if (!list) return false;
                    return list.querySelectorAll('a[href*="/video/"], a[href*="/note/"]').length > 0;
                })()""")
                if has_dom:
                    time.sleep(0.45)
                    net.collect(cdp)
                    break
            except Exception:
                pass

        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"profile_{reason}", f"url={safety['url']}")
            return {"ok": False, "error": reason, "safety": safety, "ms": round((time.time() - t0) * 1000, 1)}, cdpmod.EXIT_CAPTCHA_OR_AUTH

        xhr_works = extract_works_from_post_payloads(net.payloads, limit=limit)

        dom_meta = cdp.eval_js(f"""(() => {{
            const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
            const nameEl = document.querySelector('[data-e2e="user-info"] h1, h1');
            const list = document.querySelector('[data-e2e="user-post-list"]') || document;
            const links = [...list.querySelectorAll('a[href*="/video/"], a[href*="/note/"]')];
            const out = [];
            const seen = new Set();
            for (const a of links) {{
                const href = a.getAttribute('href') || '';
                const m = href.match(/\\/(video|note)\\/(\\d{{15,22}})/);
                if (!m) continue;
                const aid = m[2];
                if (seen.has(aid)) continue;
                seen.add(aid);
                const card = a.closest('li') || a;
                const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
                const isTop = /置顶/.test(txt);
                out.push({{
                    aweme_id: aid,
                    type: m[1],
                    url: `https://www.douyin.com/${{m[1]}}/${{aid}}`,
                    title: txt,
                    is_top: isTop,
                }});
                if (out.length >= {limit}) break;
            }}
            return {{
                profile_name: nameEl ? safe((nameEl.innerText || '').trim(), 60) : safe(document.title || '', 60),
                url: location.href,
                items: out,
            }};
        }})()""") or {"profile_name": "", "url": profile_url, "items": []}

        works = xhr_works if xhr_works else (dom_meta.get("items") or [])
        source_used = "xhr" if xhr_works else "dom"
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        return {
            "ok": True,
            "profile_name": dom_meta.get("profile_name") or "",
            "url": dom_meta.get("url") or profile_url,
            "source": source_used,
            "count": len(works),
            "works": works,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


# ---------------------------------------------------------------------------
# 3. Search Works (`douyin-ctl.py search`)
# ---------------------------------------------------------------------------

def run_search(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    keyword = (args.keyword or "").strip()
    if not keyword:
        return {"ok": False, "error": "empty_keyword"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(20, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))
    search_type = getattr(args, "search_type", "general")
    q_enc = urllib.parse.quote(keyword)
    search_url = f"https://www.douyin.com/search/{q_enc}?type={search_type}"

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ListNetworkCapture(SEARCH_URL_RE)
    try:
        cdp.call("Network.enable")
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": search_url}, timeout=20.0)

        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            if net.payloads:
                time.sleep(0.40)
                net.collect(cdp)
                break
            try:
                has_cards = cdp.eval_js("""(() => {
                    const wf = document.querySelectorAll('[id^="waterfall_item_"]');
                    if (wf.length >= 2) return true;
                    return document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]').length >= 2;
                })()""")
                if has_cards:
                    time.sleep(0.45)
                    net.collect(cdp)
                    break
            except Exception:
                pass

        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"search_{reason}", f"keyword={keyword} url={safety['url']}")
            return {"ok": False, "error": reason, "safety": safety, "ms": round((time.time() - t0) * 1000, 1)}, cdpmod.EXIT_CAPTCHA_OR_AUTH

        xhr_works = extract_works_from_search_payloads(net.payloads, limit=limit)
        dom_works = cdp.eval_js(f"""(() => {{
            const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
            const out = [];
            const seen = new Set();
            const wfCards = [...document.querySelectorAll('[id^="waterfall_item_"]')];
            for (const el of wfCards) {{
                const m = (el.id || '').match(/^waterfall_item_(\\d{{15,22}})$/);
                if (!m) continue;
                const aid = m[1];
                if (seen.has(aid)) continue;
                seen.add(aid);
                const txt = safe((el.innerText || '').trim().replace(/\\s+/g, ' '), 180);
                const authorM = txt.match(/@([^\\s·]+)/);
                const isNote = /图文/.test(txt);
                const kind = isNote ? 'note' : 'video';
                out.push({{
                    aweme_id: aid,
                    type: kind,
                    url: `https://www.douyin.com/${{kind}}/${{aid}}`,
                    author: authorM ? authorM[1] : '',
                    title: txt,
                }});
                if (out.length >= {limit}) break;
            }}
            if (!out.length) {{
                const links = [...document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]')];
                for (const a of links) {{
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/(video|note)\\/(\\d{{15,22}})/);
                    if (!m) continue;
                    const aid = m[2];
                    if (seen.has(aid)) continue;
                    seen.add(aid);
                    const card = a.closest('li') || a.parentElement || a;
                    const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
                    out.push({{
                        aweme_id: aid,
                        type: m[1],
                        url: `https://www.douyin.com/${{m[1]}}/${{aid}}`,
                        title: txt,
                    }});
                    if (out.length >= {limit}) break;
                }}
            }}
            return out;
        }})()""") or []

        works = xhr_works if xhr_works else dom_works
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        return {
            "ok": True,
            "keyword": keyword,
            "url": str(cdp.eval_js("location.href") or search_url),
            "source": "xhr" if xhr_works else "dom",
            "count": len(works),
            "works": works,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


# ---------------------------------------------------------------------------
# 4. Single-Load Natural Engagement Combo (`douyin-ctl.py engage`)
# ---------------------------------------------------------------------------

def run_engage(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    """
    Execute like / favorite / comment on the SAME work in a single page load with natural pauses.
    Avoids 3-4x cold reloads of the same URL (faster + much more natural human flow).
    """
    t0 = time.time()
    do_like = bool(getattr(args, "like", False))
    do_fav = bool(getattr(args, "favorite", False))
    comment_text = (getattr(args, "comment", None) or "").strip()
    do_comment = bool(comment_text)

    if not (do_like or do_fav or do_comment):
        return {"ok": False, "error": "must_specify_at_least_one_of_--like_--favorite_--comment"}, cdpmod.EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", "") or "").strip()
    if want_send and not task_id:
        return {"ok": False, "error": "missing_--task-id_required_for_--send"}, cdpmod.EXIT_INVALID_ARG

    try:
        dc.parse_target(args.target, getattr(args, "type", "auto"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    if do_comment:
        ok_txt, err_txt = dc.validate_comment_text(comment_text)
        if not ok_txt:
            return {"ok": False, "error": err_txt}, cdpmod.EXIT_INVALID_ARG

    steps_plan: List[str] = []
    if do_like:
        steps_plan.append("like")
    if do_fav:
        steps_plan.append("favorite")
    if do_comment:
        steps_plan.append("comment")

    results: Dict[str, Any] = {}
    aborted_reason: Optional[str] = None
    worst_code = cdpmod.EXIT_OK
    no_park = bool(getattr(args, "no_park", False))

    for i, step in enumerate(steps_plan):
        if i > 0:
            # Natural human dwell between actions on the same video
            cdpmod.human_pause(0.85, 2.10)

        reuse = True if (i > 0 or getattr(args, "reuse_if_loaded", False)) else False
        step_no_park = True if (i < len(steps_plan) - 1 or no_park) else False

        if step in ("like", "favorite"):
            sub_args = argparse.Namespace(
                target_pos=args.target,
                target_opt=None,
                task_id=task_id,
                type=getattr(args, "type", "auto"),
                send=want_send,
                dry_run=not want_send,
                audit_retry=bool(getattr(args, "audit_retry", False)),
                max_attempts=int(getattr(args, "max_attempts", 2)),
                screenshot="none",
                no_park=step_no_park,
                reuse_if_loaded=reuse,
                no_lock=True,
                lock_wait=60.0,
                lock_timeout=180.0,
            )
            res, code = dr.run_react(step, sub_args)
        else:
            sub_args = argparse.Namespace(
                target_pos=args.target,
                target_opt=None,
                text_pos=comment_text,
                text_opt=None,
                task_id=task_id,
                type=getattr(args, "type", "auto"),
                send=want_send,
                dry_run=not want_send,
                dedupe=getattr(args, "dedupe", "any"),
                author=getattr(args, "author", cdpmod.get_default_self_author()),
                audit_retry=bool(getattr(args, "audit_retry", False)),
                max_attempts=int(getattr(args, "max_attempts", 2)),
                screenshot=getattr(args, "screenshot", "none"),
                keep_draft=False,
                no_park=step_no_park,
                reuse_if_loaded=reuse,
                no_lock=True,
                lock_wait=60.0,
                lock_timeout=180.0,
            )
            res, code = dc.run_comment(sub_args)

        results[step] = {"exit_code": code, **res}
        if code != cdpmod.EXIT_OK:
            worst_code = code if worst_code == cdpmod.EXIT_OK else worst_code
            if code == cdpmod.EXIT_CAPTCHA_OR_AUTH:
                aborted_reason = f"{step}_captcha_or_auth"
                worst_code = cdpmod.EXIT_CAPTCHA_OR_AUTH
                # Park immediately on safety halt unless caller insisted --no-park
                if not no_park:
                    try:
                        wt = cdpmod.get_work_tab(create_if_missing=False)
                        c = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))
                        try:
                            cdpmod.park_work_and_refocus_chat(c, c.target_id)
                        finally:
                            c.close()
                    except Exception:
                        pass
                break
            if res.get("rate_limited"):
                aborted_reason = f"{step}_rate_limited"
                if not no_park:
                    try:
                        wt = cdpmod.get_work_tab(create_if_missing=False)
                        c = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))
                        try:
                            cdpmod.park_work_and_refocus_chat(c, c.target_id)
                        finally:
                            c.close()
                    except Exception:
                        pass
                break

    all_ok = (aborted_reason is None) and all(v.get("ok") for v in results.values())
    return {
        "ok": all_ok,
        "dry_run": not want_send,
        "target": args.target,
        "task_id": task_id,
        "steps_executed": list(results.keys()),
        "aborted_reason": aborted_reason,
        "results": results,
        "ms": round((time.time() - t0) * 1000, 1),
    }, (cdpmod.EXIT_OK if all_ok else worst_code)


# ---------------------------------------------------------------------------
# Subparser Registration for douyin-ctl.py
# ---------------------------------------------------------------------------

def _wrap_handler(owner: str, fn):
    def _h(args: argparse.Namespace) -> None:
        if not getattr(args, "no_lock", False):
            cdpmod.ensure_locked(owner=owner, lock_wait=60.0, lock_timeout=240.0)
        res, code = fn(args)
        cdpmod.out_json(res, code)
    return _h


def register_browse_subparsers(subparsers: Any) -> None:
    p_feed = subparsers.add_parser(
        "feed",
        help="刷推荐流/关注流（work Tab，读当前条摘要 + 校验切条 + 自动跳过直播）",
    )
    p_feed.add_argument("--source", choices=["recommend", "follow", "friend"], default="recommend", help="信息流来源（recommend / follow / friend，默认 recommend）")
    p_feed.add_argument("--next", type=int, default=0, help="向下刷 N 条（校验 vid 切换）")
    p_feed.add_argument("--prev", type=int, default=0, help="向上回刷 N 条")
    p_feed.add_argument("--skip-live", action="store_true", default=True, help="遇直播间自动跳过（默认开启）")
    p_feed.add_argument("--no-skip-live", dest="skip_live", action="store_false", help="不跳过直播间")
    p_feed.add_argument("--park", action="store_true", default=False, help="刷完后立即停泊回 about:blank")
    p_feed.add_argument("--no-lock", action="store_true", default=False)
    p_feed.set_defaults(fn=_wrap_handler("feed", run_feed))

    p_prof = subparsers.add_parser(
        "profile",
        help="只读获取自己或指定博主主页最新作品列表（结构化 JSON，含 aweme_id 与置顶标记）",
    )
    p_prof.add_argument("target", nargs="?", default="self", help="self / sec_uid / 博主主页 URL（默认 self）")
    p_prof.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 30）")
    p_prof.add_argument("--no-park", action="store_true", default=False)
    p_prof.add_argument("--no-lock", action="store_true", default=False)
    p_prof.set_defaults(fn=_wrap_handler("profile", run_profile))

    p_srch = subparsers.add_parser(
        "search",
        help="只读搜索抖音关键词并返回结构化作品列表（work Tab）",
    )
    p_srch.add_argument("keyword", help="搜索关键词")
    p_srch.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 20）")
    p_srch.add_argument("--search-type", choices=["general", "video"], default="general", help="搜索标签页（默认 general）")
    p_srch.add_argument("--no-park", action="store_true", default=False)
    p_srch.add_argument("--no-lock", action="store_true", default=False)
    p_srch.set_defaults(fn=_wrap_handler("search", run_search))

    p_eng = subparsers.add_parser(
        "engage",
        help="同作品一次加载串行完成赞/藏/评（自然停顿、幂等账本、零重复刷新，默认 dry-run）",
    )
    p_eng.add_argument("target", help="目标作品 aweme_id 或 URL")
    p_eng.add_argument("--like", action="store_true", default=False, help="执行点赞")
    p_eng.add_argument("--favorite", action="store_true", default=False, help="执行收藏")
    p_eng.add_argument("--comment", default="", help="发表评论文本")
    p_eng.add_argument("--task-id", default="", help="幂等账本 task_id（--send 必填）")
    p_eng.add_argument("--type", choices=["auto", "note", "video"], default="auto")
    p_eng.add_argument("--dedupe", choices=["any", "same-text", "off"], default="any")
    p_eng.add_argument("--author", default=cdpmod.get_default_self_author(), help="查重匹配的己方昵称子串（默认读取 DOUYIN_SELF_NICKNAME）")
    p_eng.add_argument("--audit-retry", action="store_true", default=False)
    p_eng.add_argument("--max-attempts", type=int, default=2)
    p_eng.add_argument("--screenshot", default="none")
    p_eng.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若紧接在 read --keep-page 之后，复用已打开作品页")
    p_eng.add_argument("--no-park", action="store_true", default=False)
    p_eng.add_argument("--no-lock", action="store_true", default=False)
    mode = p_eng.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", default=False, help="显式真执行")
    mode.add_argument("--dry-run", action="store_true", default=False, help="演练模式（默认）")
    p_eng.set_defaults(fn=_wrap_handler("engage", run_engage))
