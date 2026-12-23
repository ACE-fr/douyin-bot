#!/usr/bin/env python3
"""douyin_bot.features.browse.discovery — Notifications panel & jump_to_comment_via_notification."""
from __future__ import annotations

import argparse
import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .parsers_common import (
    NOTIFICATIONS_URL_RE,
    ListNetworkCapture,
    MultiNetworkCapture,
    _has_notice_list_payload,
    cdpmod,
)
from .parsers_notice_follow import (
    enrich_notifications_with_online_status,
    extract_notifications_from_payloads,
    parse_notice_item,
)

NOTICE_CATEGORY_FILTER_LABELS: Dict[str, str] = {
    "all": "全部消息",
    "like": "赞",
    "comment": "评论",
    "at": "@我的",
    "follow": "粉丝",
}


def _trigger_notifications_panel(
    cdp: cdpmod.CDPClient,
    net: Optional[MultiNetworkCapture] = None,
) -> Dict[str, Any]:
    """
    Hover #douyin-header [data-e2e="something-button"] ("通知") to open the notifications popover
    containing [data-e2e="cur-filter"]. Polls up to ~2.5s after hover before falling back to click.
    """
    def _probe_notice_btn() -> Dict[str, Any]:
        raw_pt = cdp.eval_js("""(() => {
            const hdr = document.querySelector('#douyin-header, header') || document;
            const maxHdrBottom = (hdr !== document ? Math.max(80, (hdr.getBoundingClientRect().bottom || 56) + 40) : Math.max(80, (window.innerHeight || 720) * 0.16));
            const matchNotice = (el) => {
                const r = el.getBoundingClientRect();
                if (r.width < 16 || r.height < 16 || r.width > 140 || r.height > 80 || r.bottom > maxHdrBottom) return false;
                const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                return txt === '通知' || /^通知\\d*\\+?$/.test(txt);
            };
            let target = [...hdr.querySelectorAll('[data-e2e="something-button"]')].find(matchNotice) || null;
            if (!target) {
                for (const sel of ['[data-e2e="douyin-header-notice"]', '[data-e2e="header-notice"]', '[aria-label*="通知"]']) {
                    const cands = [...hdr.querySelectorAll(sel)].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width >= 16 && r.height >= 16 && r.top >= 0 && r.bottom <= maxHdrBottom;
                    });
                    if (cands.length) { target = cands[0]; break; }
                }
            }
            if (!target) {
                const cands = [...hdr.querySelectorAll('div, span, button, a')].filter(matchNotice);
                cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
                target = cands[0] || null;
            }
            if (!target) return {found: false};
            const r = target.getBoundingClientRect();
            return {
                found: true,
                e2e: target.getAttribute('data-e2e') || '',
                x: +(r.x + r.width / 2).toFixed(1),
                y: +(r.y + r.height / 2).toFixed(1),
                text: (target.innerText || '').trim().slice(0, 30),
            };
        })()""")
        return raw_pt if isinstance(raw_pt, dict) else {"found": False}

    pt = _probe_notice_btn()
    if not pt.get("found"):
        return {"found": False, "panel_opened": False}

    def _is_panel_open() -> bool:
        try:
            return bool(cdp.eval_js("""(() => {
                const cf = document.querySelector('[data-e2e="cur-filter"]');
                if (!cf) return false;
                const r = cf.getBoundingClientRect();
                return r.width > 4 && r.height > 4;
            })()"""))
        except Exception:
            return False

    opened = False
    attempts = 0
    for attempt in range(3):
        attempts = attempt + 1
        if attempt > 0:
            # Cold wake-up retry: park cursor in body, wait for React header re-hydration, re-measure coords
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 120.0, "y": 320.0})
            time.sleep(0.55)
            re_pt = _probe_notice_btn()
            if re_pt.get("found"):
                pt = re_pt

        # Move from below header -> hover target center so pointerenter/mouseenter triggers cleanly
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, pt["x"] - 20.0), "y": pt["y"] + 90.0})
        time.sleep(0.08)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})

        hover_dl = time.time() + 2.5
        while time.time() < hover_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

        cdp.human_click(pt["x"], pt["y"])
        click_dl = time.time() + 1.6
        while time.time() < click_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

    pt["panel_opened"] = opened
    pt["attempts"] = attempts
    return pt


def _select_notifications_filter(cdp: cdpmod.CDPClient, category: str) -> Dict[str, Any]:
    """
    Switch the open notifications panel filter ([data-e2e="cur-filter"]) to match category
    (赞 / 评论 / @我的 / 粉丝) so Douyin fires /aweme/v1/web/notice/?notice_group=<G>.
    """
    label = NOTICE_CATEGORY_FILTER_LABELS.get(category)
    if not label or category == "all":
        return {"switched": False, "reason": "all_default"}

    raw_cur = cdp.eval_js("""(() => {
        const el = document.querySelector('[data-e2e="cur-filter"]');
        if (!el) return {found: false};
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return {found: false};
        return {
            found: true,
            text: (el.innerText || '').trim(),
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        };
    })()""")
    cur_pt = raw_cur if isinstance(raw_cur, dict) else {"found": False}
    if not cur_pt.get("found"):
        return {"switched": False, "reason": "cur_filter_not_found"}
    if cur_pt.get("text") == label:
        return {"switched": True, "reason": "already_selected", "label": label}

    cdp.human_click(cur_pt["x"], cur_pt["y"])
    time.sleep(0.35)

    raw_opt = cdp.call_js_fn(
        """(function(args) {
        const label = String((args && args.label) || '');
        const isVis = (el) => {
            const r = el.getBoundingClientRect();
            return r.width > 10 && r.height > 10 && r.top >= 0 && r.bottom <= window.innerHeight;
        };
        const matchOpt = (el) => isVis(el) && (el.innerText || '').trim().replace(/\\s+/g, '') === label;
        // Zero obfuscated hashes: use ARIA/semantic dropdown options first, then scoped text match near cur-filter
        let opt = [...document.querySelectorAll('[role="option"], [role="menuitem"], li')].find(matchOpt) || null;
        if (!opt) {
            const cf = document.querySelector('[data-e2e="cur-filter"]');
            const root = (cf && (cf.closest('[class*="popover"], [role="dialog"]') || cf.parentElement)) || document;
            const cands = [...root.querySelectorAll('div, span, li')].filter(el => el !== cf && matchOpt(el));
            cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
            opt = cands[0] || null;
        }
        if (!opt) return {found: false};
        const r = opt.getBoundingClientRect();
        return {
            found: true,
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        };
    })""",
        args={"label": label},
    )
    opt_pt = raw_opt if isinstance(raw_opt, dict) else {"found": False}
    if not opt_pt.get("found"):
        return {"switched": False, "reason": f"filter_option_not_found:{label}"}

    cdp.human_click(opt_pt["x"], opt_pt["y"])
    time.sleep(0.35)
    return {"switched": True, "label": label}


def _read_notifications_dom_fallback(
    cdp: cdpmod.CDPClient,
    category: str = "all",
    limit: int = 20,
    unread_only: bool = False,
) -> Dict[str, Any]:
    raw_items = cdp.call_js_fn(
        """(function(args) {
        const maxOut = Number((args && args.max_out) || 40);
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const nameCards = [...document.querySelectorAll('[data-e2e="user-name-card"]')];
        const out = [];
        const seenCards = new Set();
        if (nameCards.length) {
            for (let i = 0; i < nameCards.length && out.length < maxOut; i++) {
                const nc = nameCards[i];
                const card = nc.closest('li') || (nc.parentElement && nc.parentElement.parentElement) || nc.parentElement || nc;
                if (seenCards.has(card)) continue;
                seenCards.add(card);
                const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 240);
                if (!txt) continue;
                const userA = card.querySelector('a[href*="/user/"]');
                const workA = card.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
                const secM = userA ? (userA.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
                const workM = workA ? (workA.getAttribute('href') || '').match(/\\/(video|note|article)\\/(\\d{15,22})/) : null;
                const unreadDot = Boolean(card.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
                const hasFollowBtn = Boolean(card.querySelector('[data-e2e="notice-follow-button"]'));
                out.push({
                    notice_id: card.getAttribute('data-notice-id') || ('dom_' + (i + 1)),
                    type: hasFollowBtn && /关注/.test(txt) ? 'follow' : undefined,
                    from_user: {
                        nickname: safe((nc.innerText || '').trim(), 60),
                        sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                        unique_id: '',
                    },
                    content: txt,
                    aweme_id: workM ? workM[2] : '',
                    work_url: workM ? ('https://www.douyin.com/' + workM[1] + '/' + workM[2]) : '',
                    cid: '',
                    time: '',
                    is_unread: unreadDot,
                });
            }
            return out;
        }
        const pop = document.querySelector('[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"], [class*="notification"]')
            || document.querySelector('[role="dialog"], [class*="popover"]');
        if (!pop) return [];
        const rows = [...pop.querySelectorAll('li, [class*="notice-item"], [class*="NoticeItem"]')];
        for (let i = 0; i < rows.length && out.length < maxOut; i++) {
            const row = rows[i];
            const txt = safe((row.innerText || '').trim().replace(/\\s+/g, ' '), 240);
            if (!txt) continue;
            const userA = row.querySelector('a[href*="/user/"]');
            const workA = row.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
            const secM = userA ? (userA.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
            const workM = workA ? (workA.getAttribute('href') || '').match(/\\/(video|note|article)\\/(\\d{15,22})/) : null;
            const unreadDot = Boolean(row.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
            out.push({
                notice_id: row.getAttribute('data-notice-id') || ('dom_' + (i + 1)),
                from_user: {
                    nickname: userA ? safe((userA.innerText || '').trim(), 60) : '',
                    sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                    unique_id: '',
                },
                content: txt,
                aweme_id: workM ? workM[2] : '',
                work_url: workM ? ('https://www.douyin.com/' + workM[1] + '/' + workM[2]) : '',
                cid: '',
                time: '',
                is_unread: unreadDot,
            });
        }
        return out;
    })""",
        args={"max_out": int(limit * 2)},
    ) or []

    parsed: List[Dict[str, Any]] = []
    for raw in raw_items:
        item = parse_notice_item(raw)
        if item:
            parsed.append(item)

    unread_count = sum(1 for it in parsed if it.get("is_unread"))
    filtered = parsed
    if category and category != "all":
        filtered = [it for it in filtered if it.get("type") == category]
    if unread_only:
        filtered = [it for it in filtered if it.get("is_unread")]
    return {
        "unread_count": unread_count,
        "items": filtered[:limit],
    }


def _read_notifications_dom_online_map(cdp: cdpmod.CDPClient) -> Dict[str, str]:
    """
    Best-effort, non-throwing scan of leaf nodes inside the visible notifications panel for
    async DOM-only online tags (e.g. '1小时前在线', '5分钟前活跃', '刚刚在线').
    Walks up from each matched badge to its enclosing notification card and extracts the clean sibling nickname.
    """
    try:
        res = cdp.eval_js("""(() => {
            const out = {};
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const findPanelRoot = () => {
                const anchor =
                    [...document.querySelectorAll('[data-e2e="cur-filter"]')].find(isVis)
                    || [...document.querySelectorAll('[data-e2e="user-name-card"]')].find(isVis)
                    || [...document.querySelectorAll('[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"]')].find(isVis);
                if (!anchor) return null;
                let best = anchor.closest('[data-e2e="notice-list"], [class*="popover"], [role="dialog"]');
                if (best && isVis(best)) {
                    const br = best.getBoundingClientRect();
                    if (br.width <= 820) return best;
                }
                let cur = anchor.parentElement;
                let chosen = anchor.parentElement || anchor;
                for (let i = 0; i < 8 && cur && cur !== document.body && cur !== document.documentElement; i++) {
                    const r = cur.getBoundingClientRect();
                    if (r.width >= 220 && r.width <= 760 && r.height >= 120 && r.height <= window.innerHeight) {
                        chosen = cur;
                    }
                    if (r.width > 820) break;
                    cur = cur.parentElement;
                }
                return chosen;
            };

            const panelRoot = findPanelRoot();
            if (!panelRoot) return out;

            const ONLINE_EXACT_RE = /^(?:刚刚在线|刚刚活跃|\\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线)$/;
            const ONLINE_STRIP_RE = /(?:刚刚在线|刚刚活跃|\\d+\\s*(?:分钟|小时|天)前(?:在线|活跃)|当前在线)/g;
            const BADGE_ONLY_RE = /^(?:朋友|互相关注|相互关注|粉丝|作者|刚刚在线|刚刚活跃|\\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线|回关|已关注|关注)$/;

            const cleanNick = (raw) => {
                if (!raw) return '';
                const lines = String(raw).split(/[\\r\\n]+/).map(s => s.trim()).filter(Boolean);
                for (const ln of lines) {
                    let s = ln
                        .replace(ONLINE_STRIP_RE, '')
                        .replace(/(?:\\s+(?:朋友|互相关注|相互关注|粉丝|作者))+$/g, '')
                        .trim();
                    if (s && !BADGE_ONLY_RE.test(s)) return s.slice(0, 60);
                }
                return '';
            };

            const extractCleanText = (rootEl, skipEl) => {
                const parts = [];
                const walk = (node) => {
                    if (!node || node === skipEl) return;
                    if (node.nodeType === 3) {
                        const t = (node.nodeValue || '').trim();
                        if (t) parts.push(t);
                        return;
                    }
                    if (node.nodeType === 1) {
                        const nt = (node.innerText || '').trim().replace(/^[\\s·•・]+|[\\s·•・]+$/g, '').replace(/\\s+/g, '');
                        if (nt && nt.length <= 24 && ONLINE_EXACT_RE.test(nt)) return;
                        for (const ch of node.childNodes) walk(ch);
                    }
                };
                walk(rootEl);
                return cleanNick(parts.join('\\n'));
            };

            const seenEls = new Set();
            // Zero obfuscated hashes: scan leaf nodes semantically matching ONLINE_EXACT_RE inside panelRoot
            const cands = [...panelRoot.querySelectorAll('div, span, p, em, i')].filter(el => {
                if (seenEls.has(el)) return false;
                seenEls.add(el);
                if (!isVis(el)) return false;
                const hasTextChild = [...el.children].some(ch => (ch.innerText || '').trim().length > 0);
                if (hasTextChild) return false;
                const rawT = (el.innerText || '').trim().replace(/^[\\s·•・]+|[\\s·•・]+$/g, '').replace(/\\s+/g, '');
                if (!rawT || rawT.length > 24) return false;
                return ONLINE_EXACT_RE.test(rawT);
            });

            for (const badge of cands) {
                const rawT = (badge.innerText || '').trim().replace(/^[\\s·•・]+|[\\s·•・]+$/g, '').replace(/\\s+/g, '');
                const m = rawT.match(ONLINE_EXACT_RE);
                if (!m) continue;
                const status = m[0];

                let child = badge;
                let cur = badge.parentElement;
                let nick = '';
                for (let depth = 0; depth < 7 && cur && cur !== panelRoot && cur !== document.body; depth++) {
                    const cr = cur.getBoundingClientRect();
                    if (cr.height > 220) break;

                    const ncs = [...cur.querySelectorAll('[data-e2e="user-name-card"]')];
                    if (ncs.length === 1) {
                        nick = extractCleanText(ncs[0], badge);
                        if (nick) break;
                    } else if (ncs.length > 1) {
                        break;
                    }

                    const userLinks = [...cur.querySelectorAll('a[href*="/user/"]')].filter(a => !a.contains(badge));
                    if (userLinks.length >= 1) {
                        for (const a of userLinks) {
                            const cand = extractCleanText(a, badge);
                            if (cand) { nick = cand; break; }
                        }
                        if (nick) break;
                    }

                    let prev = child.previousElementSibling;
                    while (prev && !nick) {
                        const cand = extractCleanText(prev, badge);
                        if (cand) { nick = cand; break; }
                        prev = prev.previousElementSibling;
                    }
                    if (nick) break;

                    child = cur;
                    cur = cur.parentElement;
                }
                if (nick && !out[nick]) out[nick] = status;
            }
            return out;
        })()""", timeout=3.0)
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


def run_notifications(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    category = str(getattr(args, "category", "all") or "all").strip().lower()
    if category not in ("all", "like", "comment", "at", "follow"):
        return {"ok": False, "error": f"invalid_notifications_category:{category}"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(50, int(getattr(args, "limit", 20) or 20)))
    unread_only = bool(getattr(args, "unread_only", False))
    no_park = bool(getattr(args, "no_park", False))

    work_tab = cdpmod.get_work_tab()
    if cdpmod.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        # Use lightweight /user/self page on work Tab (zero autoplay video, has header notification trigger)
        cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=20.0)

        # Wait for stable React header hydration (per live Pi probe: [data-e2e="user-info"] can flicker
        # at ~3s during re-hydration and [data-e2e="something-button"] "通知" stabilizes by ~4.5s).
        hdr_dl = time.time() + 12.0
        stable_ticks = 0
        while time.time() < hdr_dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            try:
                ready = cdp.eval_js("""(() => {
                    if (document.readyState !== 'complete') return false;
                    const hdr = document.querySelector('#douyin-header, header');
                    if (!hdr) return false;
                    const matchNotice = (el) => {
                        const r = el.getBoundingClientRect();
                        if (r.width < 16 || r.height < 16 || r.width > 140 || r.bottom > 110) return false;
                        const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                        return txt === '通知' || /^通知\\d*\\+?$/.test(txt);
                    };
                    const hasE2eBell = [...hdr.querySelectorAll('[data-e2e="something-button"]')].some(matchNotice);
                    const hasProfile = Boolean(document.querySelector('[data-e2e="user-info"]'));
                    return hasE2eBell && hasProfile;
                })()""")
                if ready:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        time.sleep(0.60)
                        break
                else:
                    stable_ticks = 0
            except Exception:
                stable_ticks = 0

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            cdp.pump_events(0.80)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"notifications_{reason}", f"url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        # Clear any pre-hover background notice requests before hovering "通知"
        net.reset_key("notice")
        cdp.events.clear()

        trigger = _trigger_notifications_panel(cdp, net=net)

        # Wait for initial notice_list_v2 XHR (全部消息)
        dl = time.time() + 6.0
        while time.time() < dl:
            if _has_notice_list_payload(net.get("notice")):
                time.sleep(0.35)
                net.collect(cdp)
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        # If a specific category was requested, switch [data-e2e="cur-filter"] so Douyin fetches that notice_group!
        filter_info = {"switched": False, "reason": "all_default"}
        if category != "all" and trigger.get("found"):
            before_n = sum(
                1 for p in net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            filter_info = _select_notifications_filter(cdp, category)
            if not filter_info.get("switched") and filter_info.get("reason") == "cur_filter_not_found":
                # Re-trigger panel once in case hover popover closed or hydrated late
                trigger = _trigger_notifications_panel(cdp, net=net)
                filter_info = _select_notifications_filter(cdp, category)
            if filter_info.get("switched"):
                f_dl = time.time() + 5.0
                while time.time() < f_dl:
                    cdp.pump_events(0.30)
                    net.collect(cdp)
                    cur_n = sum(
                        1 for p in net.get("notice")
                        if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                    )
                    if cur_n > before_n:
                        time.sleep(0.35)
                        net.collect(cdp)
                        break

        notice_payloads = [
            p for p in net.get("notice")
            if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
        ]
        if notice_payloads:
            extracted = extract_notifications_from_payloads(
                notice_payloads,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "xhr"
            if (trigger.get("panel_opened") or trigger.get("found")) and extracted.get("items"):
                # Wait briefly for async DOM online-status tags ('1小时前在线' etc.) to finish hydrating
                cdp.pump_events(0.60)
                online_map = _read_notifications_dom_online_map(cdp)
                enrich_notifications_with_online_status(extracted["items"], online_map)
        else:
            if not trigger.get("panel_opened"):
                return {
                    "ok": False,
                    "error": "notifications_panel_not_opened",
                    "unread_count": 0,
                    "category": category,
                    "unread_only": unread_only,
                    "source": "none",
                    "trigger": trigger,
                    "filter": filter_info,
                    "count": 0,
                    "items": [],
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_FAILED_DEFINITE
            extracted = _read_notifications_dom_fallback(
                cdp,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "dom"

        items = extracted.get("items") or []
        return {
            "ok": True,
            "unread_count": int(extracted.get("unread_count") or 0),
            "category": category,
            "unread_only": unread_only,
            "source": source_used,
            "trigger": trigger,
            "filter": filter_info,
            "count": len(items),
            "items": items,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


def _match_notice_card_for_comment(
    cards: List[Dict[str, Any]],
    *,
    aweme_id: str = "",
    target_cid: str = "",
    author_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Pure selector matching a notification popover card (extracted via React Fiber)
    against a target comment cid (exact priority) or (aweme_id, author_hint) fallback.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip().lower()

    if want_cid:
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if want_cid not in card_cids:
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if want_aid and card_aid and card_aid != want_aid:
                continue
            return card
        return None

    if want_author and want_aid:
        # Handle "author:snippet" format by taking the author prefix
        author_part = want_author.split(":", 1)[0].strip() if ":" in want_author else want_author
        if not author_part:
            return None
        matches: List[Dict[str, Any]] = []
        seen_nids = set()
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if card_aid != want_aid:
                continue
            # Only consider comment/at/like-comment notices that actually carry a cid
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if not card_cids:
                continue
            card_author = str(card.get("author") or "").strip().lower()
            if not card_author:
                continue
            if card_author == author_part or author_part in card_author:
                nid = str(card.get("nid") or "")
                if nid and nid in seen_nids:
                    continue
                if nid:
                    seen_nids.add(nid)
                matches.append(card)
        if matches:
            return matches[0]
    return None


def _scan_notification_popover_cards(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Read visible notification cards and their React Fiber notice metadata inside the open popover."""
    res = cdp.eval_js("""(() => {
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return {found_panel: false, reached_end: false, cards: []};
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }
        const br = box.getBoundingClientRect();
        const reachedEnd = /暂时没有更多了|没有更多/.test(box.innerText || '');

        const extractNoticeMeta = (cand) => {
            if (!cand || typeof cand !== 'object') return null;
            if (!cand.nid && !cand.nid_str && !cand.at && !cand.comment && !cand.digg && !cand.general_notice) {
                return null;
            }
            const sub = cand.comment || cand.at || cand.digg || cand.interactive_notice || {};
            const gn = (cand.general_notice && typeof cand.general_notice === 'object') ? cand.general_notice : {};
            const cids = [];
            const addCid = (v) => {
                const s = String(v || '').trim();
                if (s && s !== '0' && /^\\d{10,25}$/.test(s) && !cids.includes(s)) cids.push(s);
            };
            const parseSchema = (u) => {
                const s = String(u || '').trim();
                if (!s) return {cid: '', aid: ''};
                let cid = '', aid = '';
                const cm = s.match(/[?&](?:cid|comment_id|real_cid)=(\\d{10,25})/);
                if (cm) cid = cm[1];
                const am = s.match(/aweme\\/detail\\/(\\d{15,22})/) || s.match(/[?&](?:aweme_id|item_id|gid)=(\\d{15,22})/);
                if (am) aid = am[1];
                return {cid, aid};
            };
            if (sub.comment && typeof sub.comment === 'object') addCid(sub.comment.cid);
            addCid(sub.real_cid);
            addCid(sub.cid);
            addCid(sub.comment_id);
            addCid(cand.cid);
            if (cand.at && typeof cand.at === 'object') {
                if (cand.at.reply_comment && typeof cand.at.reply_comment === 'object') addCid(cand.at.reply_comment.cid);
                if (cand.at.level1_comment && typeof cand.at.level1_comment === 'object') addCid(cand.at.level1_comment.cid);
            }
            let aid = String(
                (sub.aweme && sub.aweme.aweme_id)
                || sub.aweme_id
                || (sub.comment && sub.comment.aweme_id)
                || cand.aweme_id
                || ''
            ).trim();
            for (const su of [sub.schema_url, gn.schema_url, cand.schema_url]) {
                const ps = parseSchema(su);
                if (ps.cid) addCid(ps.cid);
                if (!aid && ps.aid) aid = ps.aid;
            }
            let uObj = sub.from_user || sub.user_info || sub.user || (sub.comment && sub.comment.user) || cand.from_user || cand.user_info || cand.user;
            if (Array.isArray(uObj)) uObj = uObj[0];
            const author = (uObj && typeof uObj === 'object') ? String(uObj.nickname || '').trim().slice(0, 60) : '';
            return {
                nid: String(cand.nid_str || cand.nid || ''),
                aweme_id: aid,
                cids,
                author,
            };
        };

        const cards = [];
        const seenKey = new Set();
        const divs = [...box.querySelectorAll('div, li')];
        for (let idx = 0; idx < divs.length; idx++) {
            const el = divs[idx];
            const r = el.getBoundingClientRect();
            if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
            const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
            if (!fk) continue;
            let cur = el[fk];
            let meta = null;
            for (let d = 0; d < 12 && cur; d++) {
                const p = cur.memoizedProps || cur.pendingProps || {};
                const cand = p.notice || p.noticeInfo || p.data || p.item;
                meta = extractNoticeMeta(cand);
                if (meta) break;
                cur = cur.return;
            }
            if (!meta) continue;
            const key = meta.nid || (meta.aweme_id + ':' + (meta.cids[0] || '') + ':' + Math.round(r.top));
            if (seenKey.has(key)) continue;
            seenKey.add(key);
            cards.push({
                ...meta,
                dom_idx: idx,
                txt: String(el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
                x: Math.round((r.left + r.width / 2) * 10) / 10,
                y: Math.round((r.top + r.height / 2) * 10) / 10,
                in_view: (r.top >= br.top + 30 && r.bottom <= br.bottom + 4),
            });
        }
        return {found_panel: true, reached_end: reachedEnd, cards};
    })()""")
    return res if isinstance(res, dict) else {"found_panel": False, "reached_end": False, "cards": []}


def _prepare_notification_card_click(cdp: cdpmod.CDPClient, nid: str = "", target_cid: str = "") -> Optional[Dict[str, float]]:
    """Scroll the matched notification card into the visible popover viewport and return fresh click coordinates."""
    res = cdp.call_js_fn(
        """(function(args) {
        const wantNid = String((args && args.nid) || '');
        const wantCid = String((args && args.target_cid) || '');
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return null;
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }
        for (const el of box.querySelectorAll('div, li')) {
            const r = el.getBoundingClientRect();
            if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
            const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
            if (!fk) continue;
            let cur = el[fk];
            let matched = false;
            for (let d = 0; d < 12 && cur; d++) {
                const p = cur.memoizedProps || cur.pendingProps || {};
                const cand = p.notice || p.noticeInfo || p.data || p.item;
                if (cand && typeof cand === 'object') {
                    const cnid = String(cand.nid_str || cand.nid || '');
                    if (wantNid && cnid === wantNid) { matched = true; break; }
                    if (wantCid) {
                        const sub = cand.comment || cand.at || cand.digg || {};
                        const gn = cand.general_notice || {};
                        const blob = JSON.stringify([
                            sub.cid, sub.real_cid, sub.comment_id, sub.schema_url,
                            sub.comment && sub.comment.cid, gn.schema_url, cand.cid, cand.schema_url,
                        ]);
                        if (blob.includes(wantCid)) { matched = true; break; }
                    }
                }
                cur = cur.return;
            }
            if (!matched) continue;
            el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
            const r2 = el.getBoundingClientRect();
            const br = box.getBoundingClientRect();
            const cy = Math.max(br.top + 40, Math.min(br.bottom - 12, r2.top + r2.height / 2));
            const cx = Math.max(br.left + 20, Math.min(br.right - 20, r2.left + r2.width / 2));
            return {x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10};
        }
        return null;
    })""",
        args={"nid": str(nid or ""), "target_cid": str(target_cid or "")},
    )
    return res if isinstance(res, dict) and "x" in res and "y" in res else None


def _scroll_notifications_popover(cdp: cdpmod.CDPClient, delta_y: int = 360) -> Dict[str, Any]:
    """Scroll the inner scrollable list inside the open notifications popover."""
    res = cdp.call_js_fn(
        """(function(args) {
        const deltaY = Number((args && args.delta_y) || 360);
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return {moved: false, reached_end: true};
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }
        const sc = [...box.querySelectorAll('div')].find(el => {
            const cs = getComputedStyle(el);
            return /(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 8;
        }) || box;
        const before = sc.scrollTop || 0;
        const maxT = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
        if (maxT <= before + 2) return {moved: false, reached_end: true, top: Math.round(before), max_top: Math.round(maxT)};
        sc.scrollTop = Math.min(maxT, before + deltaY);
        sc.dispatchEvent(new Event('scroll', {bubbles: true}));
        const after = sc.scrollTop || 0;
        return {
            moved: after !== before,
            reached_end: after >= maxT - 4 || /暂时没有更多了/.test(box.innerText || ''),
            top: Math.round(after),
            max_top: Math.round(maxT),
        };
    })""",
        args={"delta_y": int(delta_y)},
    )
    return res if isinstance(res, dict) else {"moved": False, "reached_end": True}


def jump_to_comment_via_notification(
    cdp: cdpmod.CDPClient,
    net: Any,
    *,
    aweme_id: str,
    target_cid: str = "",
    author_hint: str = "",
    budget: Any = None,
) -> Dict[str, Any]:
    """
    Pin a buried comment (e.g. a fresh @mention or reply on a 700+ comment hot post) to comment #1
    by using Douyin Web's native notification popover click flow.
    Clicking the matching notification card opens `?modal_id=<aweme_id>` and lets Douyin's own
    frontend request `/aweme/v1/web/comment/list/?...&insert_ids=<target_cid>`, pinning the exact
    target comment at index 0 with zero scrolling and zero forged requests.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip()
    if not want_aid or (not want_cid and not want_author):
        return {"jumped": False, "reason": "missing_target_hint"}

    def _expired() -> bool:
        return bool(budget is not None and hasattr(budget, "expired") and budget.expired())

    def _cap(sec: float) -> float:
        if budget is not None and hasattr(budget, "cap_timeout"):
            return float(budget.cap_timeout(sec, floor_s=0.5))
        return float(sec)

    if _expired():
        return {"jumped": False, "reason": "budget_expired_before_jump"}

    notice_net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    cdp.bring_to_front()
    cdp.pause_media()
    cdp.events.clear()
    cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=_cap(15.0))

    # Wait for stable header hydration on /user/self
    hdr_dl = time.time() + _cap(10.0)
    stable_ticks = 0
    while time.time() < hdr_dl and not _expired():
        cdp.pump_events(0.25)
        notice_net.collect(cdp)
        try:
            ready = cdp.eval_js("""(() => {
                if (document.readyState !== 'complete') return false;
                const hdr = document.querySelector('#douyin-header, header');
                if (!hdr) return false;
                const okBell = [...hdr.querySelectorAll('[data-e2e="something-button"]')].some(el => {
                    const r = el.getBoundingClientRect();
                    const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                    const maxHdrBottom = Math.max(80, (hdr.getBoundingClientRect().bottom || 56) + 40);
                    return r.width >= 16 && r.height >= 16 && r.bottom <= maxHdrBottom && (txt === '通知' || /^通知\\d*\\+?$/.test(txt));
                });
                return okBell && Boolean(document.querySelector('[data-e2e="user-info"]'));
            })()""")
            if ready:
                stable_ticks += 1
                if stable_ticks >= 2:
                    time.sleep(0.45)
                    break
            else:
                stable_ticks = 0
        except Exception:
            stable_ticks = 0

    safety = cdpmod.check_safety(cdp)
    if safety.get("captcha_detected") or safety.get("login_expired"):
        return {
            "jumped": False,
            "reason": "captcha_detected" if safety.get("captcha_detected") else "login_expired",
            "safety": safety,
        }

    notice_net.reset_key("notice")
    cdp.events.clear()
    trigger = _trigger_notifications_panel(cdp, net=notice_net)
    if not trigger.get("found"):
        return {"jumped": False, "reason": "notifications_trigger_not_found"}

    # Wait briefly for initial notice list render
    init_dl = time.time() + _cap(4.5)
    while time.time() < init_dl and not _expired():
        if _has_notice_list_payload(notice_net.get("notice")):
            time.sleep(0.30)
            notice_net.collect(cdp)
            break
        cdp.pump_events(0.25)
        notice_net.collect(cdp)

    # Scan 'all' first (already open -> 0 clicks), then 'at' and 'comment'
    checked_cats: List[str] = []
    matched_card: Optional[Dict[str, Any]] = None
    matched_cat = ""
    for cat in ("all", "at", "comment"):
        if _expired():
            break
        if cat != "all":
            before_n = sum(
                1 for p in notice_net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            fres = _select_notifications_filter(cdp, cat)
            if not fres.get("switched"):
                continue
            f_dl = time.time() + _cap(3.5)
            while time.time() < f_dl and not _expired():
                cdp.pump_events(0.25)
                notice_net.collect(cdp)
                cur_n = sum(
                    1 for p in notice_net.get("notice")
                    if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                )
                if cur_n > before_n:
                    time.sleep(0.30)
                    break
        checked_cats.append(cat)

        max_popover_scrolls = 1 if cat == "all" else 3
        for s_idx in range(max_popover_scrolls + 1):
            if _expired():
                break
            snap = _scan_notification_popover_cards(cdp)
            if not snap.get("found_panel"):
                break
            hit = _match_notice_card_for_comment(
                snap.get("cards") or [],
                aweme_id=want_aid,
                target_cid=want_cid,
                author_hint=want_author,
            )
            if hit:
                matched_card = hit
                matched_cat = cat
                break
            if snap.get("reached_end") or s_idx >= max_popover_scrolls:
                break
            sc = _scroll_notifications_popover(cdp, delta_y=360)
            if not sc.get("moved"):
                break
            time.sleep(0.35)
            cdp.pump_events(0.25)
            notice_net.collect(cdp)
        if matched_card:
            break

    if not matched_card:
        return {
            "jumped": False,
            "reason": "notice_card_not_found",
            "checked_categories": checked_cats,
        }

    pt = _prepare_notification_card_click(
        cdp,
        nid=str(matched_card.get("nid") or ""),
        target_cid=want_cid or (matched_card.get("cids") or [""])[0],
    )
    if not pt:
        pt = {"x": float(matched_card["x"]), "y": float(matched_card["y"])}

    # Reset stale comment list payloads before clicking so the pinned insert_ids payload is clean
    if hasattr(net, "comment_lists") and isinstance(net.comment_lists, list):
        net.comment_lists.clear()
    if hasattr(net, "comment_list_meta") and isinstance(net.comment_list_meta, list):
        net.comment_list_meta.clear()

    cdp.events.clear()
    cdp.click_point(float(pt["x"]), float(pt["y"]))

    # Wait for modal/work page to open with visible comment list & matching aweme_id
    open_dl = time.time() + _cap(7.0)
    cur_url = ""
    comment_list_ready = False
    while time.time() < open_dl and not _expired():
        cdp.pump_events(0.30)
        if hasattr(net, "collect"):
            try:
                net.collect(cdp)
            except Exception:
                pass
        try:
            st = cdp.eval_js("""(() => {
                const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
                });
                const items = list ? list.querySelectorAll('[data-e2e="comment-item"]').length : 0;
                return {href: location.href, has_list: Boolean(list), items};
            })()""") or {}
        except Exception:
            st = {}
        cur_url = str(st.get("href") or "")
        if cdpmod.extract_aweme_id(cur_url) == want_aid and st.get("has_list") and int(st.get("items") or 0) > 0:
            comment_list_ready = True
            time.sleep(0.35)
            cdp.pump_events(0.25)
            if hasattr(net, "collect"):
                try:
                    net.collect(cdp)
                except Exception:
                    pass
            break

    cdp.pause_media()
    actual_aid = cdpmod.extract_aweme_id(cur_url)
    if actual_aid != want_aid or not comment_list_ready:
        return {
            "jumped": False,
            "reason": "modal_comment_list_not_ready" if actual_aid == want_aid else "notification_jump_aweme_mismatch",
            "url": cur_url,
            "actual_aweme_id": actual_aid,
            "checked_categories": checked_cats,
            "matched_category": matched_cat,
            "matched_notice_id": matched_card.get("nid") or "",
        }

    return {
        "jumped": True,
        "url": cur_url,
        "page_type": "modal" if "modal_id=" in cur_url else "work",
        "category": matched_cat,
        "checked_categories": checked_cats,
        "matched_notice_id": matched_card.get("nid") or "",
        "matched_cids": matched_card.get("cids") or [],
        "matched_author": matched_card.get("author") or "",
    }


__all__ = [
    "_trigger_notifications_panel",
    "_select_notifications_filter",
    "_read_notifications_dom_fallback",
    "_read_notifications_dom_online_map",
    "run_notifications",
    "_match_notice_card_for_comment",
    "_scan_notification_popover_cards",
    "_prepare_notification_card_click",
    "_scroll_notifications_popover",
    "jump_to_comment_via_notification",
    "NOTICE_CATEGORY_FILTER_LABELS",
]
