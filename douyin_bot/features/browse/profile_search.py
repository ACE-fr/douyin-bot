#!/usr/bin/env python3
"""douyin_bot.features.browse.profile_search — Creator profile multi-Tab & search discovery."""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .parsers_common import (
    COLLECTION_LIST_URL_RE,
    FAVORITE_LIST_URL_RE,
    POST_LIST_URL_RE,
    PRIVATE_TAB_MSG_RE,
    SEARCH_URL_RE,
    USER_PROFILE_OTHER_URL_RE,
    USER_PROFILE_SELF_URL_RE,
    USER_PROFILE_URL_RE,
    USER_SEARCH_URL_RE,
    MultiNetworkCapture,
    _payloads_have_more,
    backfill_profile_works_author_unique_id,
    cdpmod,
    detect_private_tab,
    extract_raw_profile_user,
    extract_sec_uid_from_url,
    extract_users_from_search_payloads,
    extract_works_from_post_payloads,
    extract_works_from_search_payloads,
    normalize_profile_url,
    parse_aweme_item_dict,
    parse_profile_detail,
    parse_user_item_dict,
)
from .parsers_notice_follow import parse_follow_button_state_text


def _read_profile_dom_info(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    raw = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        // Strictly scope to profile header ([data-e2e="user-info"]) and exclude global header/sidebar
        const info = document.querySelector('[data-e2e="user-info"]');
        const pickHeading = () => {
            if (info) {
                const h = info.querySelector('h1');
                if (h) return h;
            }
            const h1s = [...document.querySelectorAll('h1')].filter(
                el => !el.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')
            );
            return h1s[0] || null;
        };
        const nameEl = pickHeading();
        const infoText = safe((info ? info.innerText : '') || '', 1200);
        const uidMatch = infoText.match(/抖音号[：:]\\s*([A-Za-z0-9._-]+)/);
        const extractIpFromText = (txt) => {
            const m = String(txt || '').match(/IP属地[：:]\\s*([^\\n|·•]{1,32})/);
            if (!m) return '';
            return m[1].split(/\\s{2,}|\\s+(?:抖音号|关注|粉丝|获赞)/)[0].trim();
        };
        let ipLocation = extractIpFromText(infoText);
        if (!ipLocation) {
            const mainRoot = document.querySelector('main, [data-e2e="user-detail"], [class*="user-detail"], [class*="UserDetail"]') || document.body;
            if (mainRoot) {
                const ipNodes = [...mainRoot.querySelectorAll('span, div, p')].filter(el => {
                    if (el.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')) return false;
                    if (el.children.length > 1) return false;
                    const t = (el.innerText || '').trim();
                    return t.length > 0 && t.length <= 48 && /IP属地[：:]/.test(t);
                });
                for (const n of ipNodes) {
                    const got = extractIpFromText(n.innerText || '');
                    if (got) { ipLocation = got; break; }
                }
            }
        }
        const sigEl = info
            ? info.querySelector('[data-e2e="user-signature"], [class*="signature"]')
            : null;
        const followBtn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        const followText = followBtn ? safe((followBtn.innerText || '').trim(), 20) : '';
        const secM = (location.pathname || '').match(/\\/user\\/([^/?#]+)/);
        const secUid = (secM && secM[1] !== 'self') ? decodeURIComponent(secM[1]) : '';
        const titleClean = safe((document.title || '').replace(/的抖音.*$/, '').trim(), 60);
        // Extract exact public works count from top profile tab ("作品 2") on /user/self
        let publicAwemeCount = null;
        const tabEls = [...document.querySelectorAll('[role="tab"].semi-tabs-tab-line, [role="tab"].semi-tabs-tab, [role="tab"]')];
        for (const t of tabEls) {
            if (t.closest('#douyin-header, header')) continue;
            const r = t.getBoundingClientRect();
            if (r.width < 16 || r.height < 16) continue;
            const txt = (t.innerText || '').trim().replace(/\\s+/g, '');
            const wm = txt.match(/^作品(\\d+)$/);
            if (wm) { publicAwemeCount = parseInt(wm[1], 10); break; }
        }
        return {
            nickname: nameEl ? safe((nameEl.innerText || '').trim(), 60) : titleClean,
            sec_uid: secUid,
            unique_id: uidMatch ? uidMatch[1] : '',
            ip_location: ipLocation,
            signature: sigEl ? safe((sigEl.innerText || '').trim(), 200) : '',
            follow_btn_text: followText,
            public_aweme_count: publicAwemeCount,
            url: location.href,
        };
    })()""")
    return raw if isinstance(raw, dict) else {"nickname": "", "url": ""}


def _click_profile_tab(cdp: cdpmod.CDPClient, tab: str) -> Dict[str, Any]:
    """
    Locate and click a clickable profile tab header ([role="tab"].semi-tabs-tab) matching 作品/喜欢/收藏.
    NOTE: [data-e2e="user-work-tab|user-like-tab|user-favorite-tab"] are role="tabpanel" panes (0x0 when inactive) — NEVER click them!
    Also inspects [data-e2e="user-tab-icon"] (lock SVG) on the tab header to detect private likes immediately.
    """
    label = {"posts": "作品", "likes": "喜欢", "favorites": "收藏"}.get(tab, tab)
    pt = cdp.call_js_fn(
        """(function(args) {
        const label = String((args && args.label) || '');
        const matchTab = (el) => {
            if (el.getAttribute('role') === 'tabpanel') return false;
            if (el.closest('#douyin-header, header')) return false;
            const r = el.getBoundingClientRect();
            if (r.width < 20 || r.height < 16 || r.width > 260 || r.height > 80) return false;
            const hdr = document.querySelector('#douyin-header, header');
            const minTop = hdr ? Math.max(0, (hdr.getBoundingClientRect().bottom || 56) - 8) : 40;
            if (r.top < minTop || r.top > window.innerHeight) return false;
            const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
            return txt === label || new RegExp('^' + label + '[0-9.万wWkK]*$').test(txt);
        };
        let cands = [...document.querySelectorAll('[role="tab"].semi-tabs-tab, [role="tab"]')].filter(matchTab);
        if (!cands.length) {
            const tabRoot = document.querySelector('[role="tablist"], [class*="semi-tabs-bar"]') || document;
            cands = [...tabRoot.querySelectorAll('div, span, a, button')].filter(matchTab);
            cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
        }
        const target = cands[0] || null;
        if (!target) return {found: false, has_lock_icon: false};
        target.scrollIntoView({block: 'center', inline: 'nearest'});
        const r = target.getBoundingClientRect();
        const hasLockIcon = Boolean(target.querySelector('[data-e2e="user-tab-icon"]'));
        return {
            found: true,
            has_lock_icon: hasLockIcon,
            text: (target.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        };
    })""",
        args={"label": label},
    ) or {"found": False, "has_lock_icon": False}

    if not pt.get("found"):
        return pt
    cdp.human_click(pt["x"], pt["y"])
    time.sleep(0.45)
    return pt


def _read_profile_tab_dom_works(cdp: cdpmod.CDPClient, tab: str, limit: int) -> Dict[str, Any]:
    list_sel = {
        "posts": '[data-e2e="user-post-list"], [data-e2e="user-work-tab"]',
        "likes": '[data-e2e="user-like-list"], [data-e2e="user-like-tab"]',
        "favorites": '[data-e2e="user-collect-list"], [data-e2e="user-favorite-tab"]',
    }.get(tab, '[data-e2e="user-post-list"], [data-e2e="user-work-tab"]')
    return cdp.call_js_fn(
        """(function(args) {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const listSel = String((args && args.list_sel) || '');
        const maxItems = Number((args && args.limit) || 20);
        const container = (listSel ? document.querySelector(listSel) : null)
            || document.querySelector('[data-e2e="user-post-list"]')
            || document.querySelector('[data-e2e="user-like-tab"]')
            || document.querySelector('[data-e2e="user-favorite-tab"]')
            || document;
        const containerText = safe((container && container !== document ? container.innerText : '') || '', 400);
        const links = [...container.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]')];
        const out = [];
        const seen = new Set();
        for (const a of links) {
            const href = a.getAttribute('href') || '';
            const m = href.match(/\\/(video|note|article)\\/(\\d{15,22})/);
            if (!m) continue;
            const aid = m[2];
            if (seen.has(aid)) continue;
            seen.add(aid);
            const card = a.closest('li') || a;
            const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
            const isTop = /置顶/.test(txt);
            out.push({
                aweme_id: aid,
                type: m[1],
                url: 'https://www.douyin.com/' + m[1] + '/' + aid,
                title: txt,
                is_top: isTop,
            });
            if (out.length >= maxItems) break;
        }
        return {
            items: out,
            notice_text: out.length === 0 ? containerText : '',
            url: location.href,
        };
    })""",
        args={"list_sel": list_sel, "limit": int(limit)},
    ) or {"items": [], "notice_text": "", "url": ""}


def run_profile(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    raw_target = getattr(args, "target", "self") or "self"
    try:
        profile_url = normalize_profile_url(raw_target)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    tab = str(getattr(args, "tab", "posts") or "posts").strip().lower()
    if tab not in ("posts", "likes", "favorites"):
        return {"ok": False, "error": f"invalid_profile_tab:{tab}"}, cdpmod.EXIT_INVALID_ARG

    limit = max(1, min(30, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))
    is_self = raw_target.strip().lower() == "self" or profile_url.rstrip("/").endswith("/user/self")
    expected_sec_uid = "" if is_self else (extract_sec_uid_from_url(profile_url) or "")
    target_profile_key = "profile_self" if is_self else "profile_other"

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({
        "profile_self": USER_PROFILE_SELF_URL_RE,
        "profile_other": USER_PROFILE_OTHER_URL_RE,
        "posts": POST_LIST_URL_RE,
        "likes": FAVORITE_LIST_URL_RE,
        "favorites": COLLECTION_LIST_URL_RE,
    })
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": profile_url}, timeout=20.0)

        # Wait for profile hydration (strictly require target_profile_key; for tab=="posts",
        # do NOT break on user-info/profile XHR alone while posts XHR & post-list DOM are still loading!)
        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            has_profile_xhr = bool(net.get(target_profile_key))
            has_posts_xhr = bool(net.get("posts"))
            if has_posts_xhr and has_profile_xhr:
                time.sleep(0.35)
                net.collect(cdp)
                break
            try:
                raw_dom = cdp.eval_js("""(() => {
                    const info = document.querySelector('[data-e2e="user-info"]');
                    const list = document.querySelector('[data-e2e="user-post-list"], [data-e2e="user-work-tab"]');
                    const listText = list ? String(list.innerText || '').slice(0, 300) : '';
                    return {
                        has_info_dom: Boolean(info && (info.innerText || '').trim().length > 10),
                        has_posts_dom: Boolean(list && list.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]').length > 0),
                        has_empty_or_private_dom: /暂无作品|还没有发布作品|私密账号|该账号已设为私密|不可见/.test(listText),
                    };
                })()""")
                dom_flags = raw_dom if isinstance(raw_dom, dict) else {}
                has_info_dom = bool(dom_flags.get("has_info_dom"))
                has_posts_dom = bool(dom_flags.get("has_posts_dom"))
                has_empty_dom = bool(dom_flags.get("has_empty_or_private_dom"))

                if tab != "posts":
                    # Switching to likes/favorites only needs profile header + profile XHR ready
                    if (has_profile_xhr and has_info_dom) or (has_info_dom and time.time() > dl - 6.0):
                        time.sleep(0.35)
                        net.collect(cdp)
                        break
                else:
                    if has_posts_xhr and has_info_dom:
                        time.sleep(0.35)
                        net.collect(cdp)
                        break
                    if has_posts_dom:
                        # Post cards rendered in DOM; give /aweme/v1/web/aweme/post/ a brief window to finish
                        for _ in range(2):
                            cdp.pump_events(0.25)
                            net.collect(cdp)
                            if net.get("posts"):
                                break
                        break
                    if has_profile_xhr:
                        cur_u = extract_raw_profile_user(net.get(target_profile_key), expected_sec_uid=expected_sec_uid)
                        known_empty = bool(
                            isinstance(cur_u, dict)
                            and (cur_u.get("aweme_count") == 0 or cur_u.get("secret") == 1)
                        )
                        if known_empty or has_empty_dom:
                            time.sleep(0.35)
                            net.collect(cdp)
                            break
                    if has_info_dom and time.time() > dl - 2.0:
                        net.collect(cdp)
                        break
            except Exception:
                pass

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            # Retry once after brief settle in case navigation was mid-hydration
            cdp.pump_events(0.80)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"profile_{reason}", f"url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        dom_profile = _read_profile_dom_info(cdp)
        # Only infer is_self when caller passed their own sec_uid explicitly AND it literally matches self_user.sec_uid
        if not is_self and expected_sec_uid and not net.get("profile_other"):
            self_user = extract_raw_profile_user(net.get("profile_self"))
            if isinstance(self_user, dict) and str(self_user.get("sec_uid") or "").strip() == expected_sec_uid:
                is_self = True
                target_profile_key = "profile_self"

        target_profile_payloads = net.get(target_profile_key)
        raw_user = extract_raw_profile_user(target_profile_payloads, expected_sec_uid=expected_sec_uid)
        profile = parse_profile_detail(
            target_profile_payloads,
            dom_profile=dom_profile,
            is_self=is_self,
            expected_sec_uid=expected_sec_uid,
        )

        # Switch tab if likes or favorites requested
        tab_private = False
        tab_message = ""
        tab_has_lock = False
        if tab in ("likes", "favorites"):
            # Fast check from profile XHR (only for OTHER users; /user/self owner can always view own likes)
            early_priv, early_msg = (
                (False, "")
                if is_self
                else detect_private_tab(tab=tab, tab_payloads=[], profile_xhr_user=raw_user, is_self=False)
            )
            if early_priv:
                tab_private = True
                tab_message = early_msg
            else:
                net.reset_key(tab)
                click_info = _click_profile_tab(cdp, tab)
                tab_has_lock = bool(click_info.get("has_lock_icon"))
                if not click_info.get("found"):
                    tab_private = True
                    tab_message = f"未找到“{'喜欢' if tab == 'likes' else '收藏'}”标签页（可能未公开或仅自己可见）"
                elif tab == "likes" and tab_has_lock and not is_self:
                    tab_private = True
                    tab_message = "该用户喜欢列表已设为私密（标签带锁）"
                else:
                    tab_dl = time.time() + 8.0
                    while time.time() < tab_dl:
                        cdp.pump_events(0.30)
                        net.collect(cdp)
                        if net.get(tab):
                            time.sleep(0.35)
                            net.collect(cdp)
                            break
                        try:
                            snap = _read_profile_tab_dom_works(cdp, tab, limit=limit)
                            if snap.get("items") or (not is_self and PRIVATE_TAB_MSG_RE.search(snap.get("notice_text") or "")):
                                time.sleep(0.35)
                                net.collect(cdp)
                                break
                        except Exception:
                            pass

        # Detect private / hidden likes or favorites gracefully
        dom_snap = _read_profile_tab_dom_works(cdp, tab, limit=limit)
        if not tab_private:
            tab_private, tab_message = detect_private_tab(
                tab=tab,
                tab_payloads=net.get(tab),
                profile_xhr_user=raw_user,
                dom_notice=dom_snap.get("notice_text") or "",
                has_lock_icon=tab_has_lock,
                is_self=is_self,
            )

        if tab_private:
            return {
                "ok": True,
                "profile_name": profile.get("nickname") or dom_profile.get("nickname") or "",
                "profile": profile,
                "tab": tab,
                "tab_private": True,
                "tab_message": tab_message,
                "url": dom_snap.get("url") or dom_profile.get("url") or profile_url,
                "source": "xhr" if net.get(tab) else "dom",
                "count": 0,
                "aweme_count": profile.get("aweme_count"),
                "public_aweme_count": profile.get("public_aweme_count"),
                "private_aweme_count": profile.get("private_aweme_count"),
                "works": [],
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_OK

        # Collect works; perform inertial scrolling if needed to reach --limit
        xhr_works = extract_works_from_post_payloads(net.get(tab), limit=limit)
        dom_works = dom_snap.get("items") or []
        cur_count = len(xhr_works) if xhr_works else len(dom_works)

        scroll_rounds = 0
        no_growth = 0
        while cur_count < limit and scroll_rounds < 4:
            hm = _payloads_have_more(net.get(tab))
            if hm is False:
                break
            scroll_rounds += 1
            sc_res = cdpmod.human_scroll(cdp, delta_y=680)
            cdp.pump_events(0.55)
            net.collect(cdp)
            time.sleep(0.35)
            net.collect(cdp)

            new_xhr = extract_works_from_post_payloads(net.get(tab), limit=limit)
            new_dom = _read_profile_tab_dom_works(cdp, tab, limit=limit).get("items") or []
            new_count = len(new_xhr) if new_xhr else len(new_dom)
            xhr_works = new_xhr
            dom_works = new_dom

            if new_count > cur_count:
                cur_count = new_count
                no_growth = 0
            else:
                no_growth += 1
                if sc_res.get("reached_edge") or no_growth >= 2:
                    break

        works = xhr_works if xhr_works else dom_works
        source_used = "xhr" if xhr_works else "dom"
        works = backfill_profile_works_author_unique_id(works, profile, tab=tab)
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        has_more_val = _payloads_have_more(net.get(tab))
        aweme_count_total = profile.get("aweme_count")
        return {
            "ok": True,
            "profile_name": profile.get("nickname") or dom_profile.get("nickname") or "",
            "profile": profile,
            "tab": tab,
            "tab_private": False,
            "tab_message": "",
            "url": dom_snap.get("url") or dom_profile.get("url") or profile_url,
            "source": source_used,
            "count": len(works),
            "aweme_count": aweme_count_total,
            "public_aweme_count": profile.get("public_aweme_count"),
            "private_aweme_count": profile.get("private_aweme_count"),
            "has_more": bool(has_more_val) if has_more_val is not None else False,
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


def _read_search_dom_users(cdp: cdpmod.CDPClient, keyword: str, limit: int) -> List[Dict[str, Any]]:
    raw_cards = cdp.call_js_fn(
        """(function(args) {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const maxItems = Number((args && args.limit) || 20);
        const cards = [...document.querySelectorAll('.search-result-card')];
        const links = cards.length
            ? cards.map(c => ({card: c, a: c.querySelector('a[href*="/user/"]')})).filter(x => x.a)
            : [...document.querySelectorAll('a[href*="/user/"]')]
                .filter(a => !a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]') && !/\\/user\\/self(?:[/?#]|$)/.test(a.getAttribute('href') || ''))
                .map(a => ({card: a.closest('.search-result-card, li, [class*="user-card"]') || a.parentElement || a, a}));
        const out = [];
        const seen = new Set();
        for (const {card, a} of links) {
            const href = a.getAttribute('href') || '';
            const m = href.match(/\\/user\\/([^/?#]+)/);
            if (!m || m[1] === 'self') continue;
            const secUid = decodeURIComponent(m[1]);
            if (seen.has(secUid)) continue;
            const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 260);
            if (!txt) continue;
            seen.add(secUid);
            const uidM = txt.match(/抖音号[：:]\\s*([A-Za-z0-9._-]+)/);
            const nameEl = card.querySelector('p, span, div');
            const nick = safe(((a.innerText || (nameEl ? nameEl.innerText : '') || '').split('\\n')[0] || '').trim(), 60);
            const btn = card.querySelector('button');
            const btnTxt = btn ? safe((btn.innerText || '').trim(), 16) : '';
            const favM = txt.match(/获赞\\s*(\\d+)(?!\\s*[万wW])/);
            out.push({
                nickname: nick,
                sec_uid: secUid,
                unique_id: uidM ? uidM[1] : '',
                short_id: '',
                uid: '',
                total_favorited: favM ? parseInt(favM[1], 10) : null,
                is_private: /私密账号/.test(txt),
                signature: txt,
                follow_btn_text: btnTxt,
            });
            if (out.length >= maxItems) break;
        }
        return out;
    })""",
        args={"limit": int(limit)},
    ) or []

    users: List[Dict[str, Any]] = []
    for c in raw_cards:
        btn_st = parse_follow_button_state_text(c.get("follow_btn_text") or "")
        fs = {"not_following": 0, "following": 1, "mutual": 2}.get(btn_st)
        item = parse_user_item_dict(
            {
                "nickname": c.get("nickname") or "",
                "sec_uid": c.get("sec_uid") or "",
                "unique_id": c.get("unique_id") or "",
                "short_id": c.get("short_id") or "",
                "uid": c.get("uid") or "",
                "follower_count": None,
                "total_favorited": c.get("total_favorited"),
                "is_private": bool(c.get("is_private")),
                "signature": c.get("signature") or "",
                "verified": "",
                "follow_status": fs,
            },
            query=keyword,
        )
        if item:
            users.append(item)
    return users


def run_search(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    keyword = (args.keyword or "").strip()
    if not keyword:
        return {"ok": False, "error": "empty_keyword"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(20, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))
    search_type = getattr(args, "search_type", "general") or "general"
    q_enc = urllib.parse.quote(keyword)
    search_url = f"https://www.douyin.com/search/{q_enc}?type={search_type}"

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({
        "search": SEARCH_URL_RE,
        "user_search": USER_SEARCH_URL_RE,
    })
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": search_url}, timeout=20.0)

        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            if search_type == "user":
                if net.get("user_search"):
                    time.sleep(0.40)
                    net.collect(cdp)
                    break
                try:
                    has_user_cards = cdp.eval_js("""(() => {
                        if (document.querySelector('.search-result-card a[href*="/user/"]')) return true;
                        return [...document.querySelectorAll('a[href*="/user/"]')]
                            .filter(a => {
                                if (a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')) return false;
                                const href = a.getAttribute('href') || '';
                                return !/\\/user\\/self(?:[/?#]|$)/.test(href);
                            }).length >= 1;
                    })()""")
                    if has_user_cards:
                        # Give /aweme/v1/web/discover/search/ a brief window to complete loadingFinished
                        for _ in range(3):
                            cdp.pump_events(0.28)
                            net.collect(cdp)
                            if net.get("user_search"):
                                break
                        break
                except Exception:
                    pass
            else:
                if net.get("search") and extract_works_from_search_payloads(net.get("search"), limit=1):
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
                        for _ in range(3):
                            cdp.pump_events(0.30)
                            net.collect(cdp)
                            if net.get("search") and extract_works_from_search_payloads(net.get("search"), limit=1):
                                break
                        break
                except Exception:
                    pass

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            # Wait briefly & re-verify once so transient unhydrated search loads never poison fsm_state
            cdp.pump_events(0.90)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"search_{reason}", f"keyword={keyword} url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cur_url = str(cdp.eval_js("location.href") or search_url)

        if search_type == "user":
            xhr_users = extract_users_from_search_payloads(
                net.get("user_search") + net.get("search"),
                query=keyword,
                limit=limit,
            )
            users = xhr_users if xhr_users else _read_search_dom_users(cdp, keyword, limit=limit)
            for idx, u in enumerate(users, 1):
                u["index"] = idx
            return {
                "ok": True,
                "keyword": keyword,
                "search_type": "user",
                "url": cur_url,
                "source": "xhr" if xhr_users else "dom",
                "count": len(users),
                "exact_match_count": sum(1 for u in users if u.get("exact_match")),
                "users": users,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_OK

        xhr_works = extract_works_from_search_payloads(net.get("search"), limit=limit)
        _get_fn = getattr(net, "get", None)
        _search_pls = _get_fn("search") if callable(_get_fn) else list((getattr(net, "payloads", None) or {}).get("search") or [])
        _user_search_pls = _get_fn("user_search") if callable(_get_fn) else list((getattr(net, "payloads", None) or {}).get("user_search") or [])
        matched_users = extract_users_from_search_payloads(
            list(_search_pls) + list(_user_search_pls),
            query=keyword,
            limit=limit,
        )
        for idx, u in enumerate(matched_users, 1):
            u["index"] = idx

        dom_works = cdp.call_js_fn(
            """(function(args) {
            const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
            const maxItems = Number((args && args.limit) || 20);
            const out = [];
            const seen = new Set();
            const wfCards = [...document.querySelectorAll('[id^="waterfall_item_"]')];
            for (const el of wfCards) {
                const m = (el.id || '').match(/^waterfall_item_(\\d{15,22})$/);
                if (!m) continue;
                const aid = m[1];
                if (seen.has(aid)) continue;
                seen.add(aid);
                const txt = safe((el.innerText || '').trim().replace(/\\s+/g, ' '), 180);
                const authorM = txt.match(/@([^\\s·]+)/);
                const userLink = el.querySelector('a[href*="/user/"]');
                const secM = userLink ? (userLink.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
                const isNote = /图文/.test(txt);
                const kind = isNote ? 'note' : 'video';
                out.push({
                    aweme_id: aid,
                    type: kind,
                    url: 'https://www.douyin.com/' + kind + '/' + aid,
                    author: authorM ? authorM[1] : '',
                    author_sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                    author_unique_id: '',
                    title: txt,
                });
                if (out.length >= maxItems) break;
            }
            if (!out.length) {
                const links = [...document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]')];
                for (const a of links) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/(video|note)\\/(\\d{15,22})/);
                    if (!m) continue;
                    const aid = m[2];
                    if (seen.has(aid)) continue;
                    seen.add(aid);
                    const card = a.closest('li') || a.parentElement || a;
                    const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
                    out.push({
                        aweme_id: aid,
                        type: m[1],
                        url: 'https://www.douyin.com/' + m[1] + '/' + aid,
                        author_sec_uid: '',
                        author_unique_id: '',
                        title: txt,
                    });
                    if (out.length >= maxItems) break;
                }
            }
            return out;
        })""",
            args={"limit": int(limit)},
        ) or []

        works = xhr_works if xhr_works else dom_works
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        return {
            "ok": True,
            "keyword": keyword,
            "search_type": search_type,
            "url": cur_url,
            "source": "xhr" if xhr_works else "dom",
            "count": len(works),
            "works": works,
            "matched_users": matched_users,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


__all__ = [
    "_read_profile_dom_info",
    "_click_profile_tab",
    "_read_profile_tab_dom_works",
    "run_profile",
    "_read_search_dom_users",
    "run_search",
]
