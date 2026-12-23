#!/usr/bin/env python3
"""douyin_bot.features.read.comments — Comment & reply parsers, restriction detection, DOM/Fiber supplement."""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .common import (
    RESTRICTED_COMMENT_CODES,
    RESTRICTED_COMMENT_TEXT_RE,
    CDPClient,
    NetworkCapture,
    ReadBudget,
    _call_js_fn_retry,
    _eval_js_retry,
    _safe_int,
    check_safety,
    log_safety_event,
    parse_cn_count_text,
    read_and_stop_playback,
    cdpmod,
)


def _is_comment_by_author(
    raw: Dict[str, Any],
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> bool:
    if raw.get("label_type") == 1:
        return True
    label_text = str(raw.get("label_text") or "").strip()
    if label_text == "作者":
        return True
    for lbl in (raw.get("label_list") or []):
        if isinstance(lbl, dict) and (lbl.get("type") == 1 or str(lbl.get("text") or "").strip() == "作者"):
            return True
    user = raw.get("user") or {}
    sec_uid = str(user.get("sec_uid") or "")
    uid = str(user.get("uid") or "")
    if work_author_sec_uid and sec_uid and sec_uid == work_author_sec_uid:
        return True
    if work_author_uid and uid and uid == work_author_uid:
        return True
    return False


def _extract_comment_text(raw: Dict[str, Any], max_len: int = 500) -> str:
    text = str(raw.get("text") or "").strip()
    if not text and raw.get("sticker"):
        text = "[表情包]"
    elif not text and raw.get("image_list"):
        text = "[图片评论]"
    return cdpmod.sanitize_surrogates(text)[:max_len]


def parse_reply_item(
    raw: Dict[str, Any],
    parent_cid: str = "",
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    """Normalize a raw Douyin sub-reply JSON object into a structured dict."""
    user = raw.get("user") or {}
    cid = str(raw.get("cid") or "")
    root_cid = str(raw.get("root_comment_id") or "")
    reply_id = str(raw.get("reply_id") or "")
    if root_cid and root_cid != "0":
        resolved_parent = root_cid
    elif reply_id and reply_id != "0":
        resolved_parent = reply_id
    else:
        resolved_parent = str(parent_cid or "")
    return {
        "cid": cid,
        "reply_id": resolved_parent,
        "reply_to_reply_id": str(raw.get("reply_to_reply_id") or "0"),
        "reply_to_username": cdpmod.sanitize_surrogates(str(raw.get("reply_to_username") or "").strip()),
        "author": cdpmod.sanitize_surrogates(str(user.get("nickname") or "").strip()),
        "sec_uid": str(user.get("sec_uid") or ""),
        "text": _extract_comment_text(raw, max_len=400),
        "digg_count": _safe_int(raw.get("digg_count"), 0),
        "create_time": _safe_int(raw.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(raw.get("ip_label") or "").strip()),
        "is_author": _is_comment_by_author(raw, work_author_sec_uid, work_author_uid),
    }


def parse_comment_item(
    raw: Dict[str, Any],
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    """Normalize a raw Douyin top-level comment JSON object into a structured dict."""
    user = raw.get("user") or {}
    cid = str(raw.get("cid") or "")
    inline_replies: List[Dict[str, Any]] = []
    seen_rcids = set()
    for rr in (raw.get("reply_comment") or []):
        if not isinstance(rr, dict):
            continue
        parsed_r = parse_reply_item(rr, parent_cid=cid, work_author_sec_uid=work_author_sec_uid, work_author_uid=work_author_uid)
        rcid = parsed_r["cid"]
        if rcid and rcid in seen_rcids:
            continue
        if rcid:
            seen_rcids.add(rcid)
        inline_replies.append(parsed_r)

    return {
        "cid": cid,
        "author": cdpmod.sanitize_surrogates(str(user.get("nickname") or "").strip()),
        "sec_uid": str(user.get("sec_uid") or ""),
        "text": _extract_comment_text(raw, max_len=500),
        "digg_count": _safe_int(raw.get("digg_count"), 0),
        "reply_count": _safe_int(raw.get("reply_comment_total"), len(inline_replies)),
        "create_time": _safe_int(raw.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(raw.get("ip_label") or "").strip()),
        "is_author": _is_comment_by_author(raw, work_author_sec_uid, work_author_uid),
        "replies": inline_replies,
    }


def detect_comments_restricted(
    detail_obj: Optional[Dict[str, Any]] = None,
    comment_payloads: Optional[List[Dict[str, Any]]] = None,
    dom_hint: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Detect whether comments are disabled or restricted by author/platform."""
    if isinstance(detail_obj, dict):
        status = detail_obj.get("status") or {}
        if status.get("allow_comment") is False:
            return True, "status.allow_comment=false"

        aweme_control = detail_obj.get("aweme_control") or {}
        if aweme_control.get("can_comment") is False:
            return True, "aweme_control.can_comment=false"
        if aweme_control.get("can_show_comment") is False:
            return True, "aweme_control.can_show_comment=false"

        cpi = detail_obj.get("comment_permission_info") or status.get("comment_permission_info") or {}
        if isinstance(cpi, dict):
            if cpi.get("can_comment") is False:
                return True, "comment_permission_info.can_comment=false"
            perm_status = cpi.get("comment_permission_status")
            # Douyin comment_permission_status: 0=everyone, 1=friends/followers, 2/3=author only/closed
            if isinstance(perm_status, int) and perm_status != 0:
                label_map = {
                    1: "comment_permission_friends_only",
                    2: "comment_permission_self_only",
                    3: "comment_permission_closed",
                }
                return True, label_map.get(perm_status, f"comment_permission_status={perm_status}")

    for pl in (comment_payloads or []):
        if not isinstance(pl, dict):
            continue
        sc = pl.get("status_code")
        if sc in RESTRICTED_COMMENT_CODES:
            msg = str(pl.get("status_msg") or "").strip()
            tr_fn = getattr(cdpmod, "translate_douyin_error", None)
            if callable(tr_fn):
                tr = tr_fn(sc, status_msg=msg, action="comments")
                hmsg = str(tr.get("human_message") or msg).strip()
                return True, f"xhr_status_code={sc}" + (f":{hmsg}" if hmsg else "")
            return True, f"xhr_status_code={sc}" + (f":{msg}" if msg else "")
        smsg = str(pl.get("status_msg") or "").strip()
        if smsg and RESTRICTED_COMMENT_TEXT_RE.search(smsg):
            return True, f"xhr_status_msg:{smsg[:80]}"
        pl_cpi = pl.get("comment_permission_info") or {}
        if isinstance(pl_cpi, dict):
            if pl_cpi.get("can_comment") is False:
                return True, "xhr_comment_permission_denied"
            ps = pl_cpi.get("comment_permission_status")
            if isinstance(ps, int) and ps != 0:
                return True, f"xhr_comment_permission_status={ps}"

    if isinstance(dom_hint, dict):
        rtext = str(dom_hint.get("restricted_text") or "").strip()
        if rtext:
            return True, f"dom:{rtext[:80]}"
        full_txt = str(dom_hint.get("panel_text") or "")
        m = RESTRICTED_COMMENT_TEXT_RE.search(full_txt)
        if m:
            return True, f"dom:{m.group(0)}"

    return False, ""


def merge_comments_and_replies(
    comment_payloads: List[Dict[str, Any]],
    reply_payloads: Optional[List[Dict[str, Any]]] = None,
    aweme_id: str = "",
    limit: int = 20,
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
    dom_first_text: str = "",
    comment_list_meta: Optional[List[Dict[str, Any]]] = None,
    comment_reply_meta: Optional[List[Dict[str, Any]]] = None,
    replies_of: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Pure merger for paginated /comment/list/ payloads and /comment/list/reply/ sub-reply payloads.
    Preserves pagination order (cursor 0 -> 20 -> 40), picks best-aligned/latest response when
    duplicate page-0 responses exist, deduplicates by cid, and attaches sub-replies to parent comments.
    """
    meta_list = comment_list_meta or []
    matched: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, pl in enumerate(comment_payloads or []):
        if not isinstance(pl, dict):
            continue
        m = meta_list[idx] if idx < len(meta_list) else {}
        req_aid = str(m.get("aweme_id") or "")
        cs = pl.get("comments") or []
        if aweme_id:
            if req_aid and req_aid != str(aweme_id):
                continue
            if cs and not any(str(c.get("aweme_id", "")) in ("", str(aweme_id)) for c in cs):
                continue
        if not cs and not (pl.get("status_code") == 0 and pl.get("total") == 0):
            continue
        raw_req_cur = m.get("cursor", "")
        if str(raw_req_cur).isdigit():
            page_key = int(raw_req_cur)
        else:
            # Fallback to response cursor minus page len when request cursor is unavailable
            resp_cur = _safe_int(pl.get("cursor"), -1)
            page_key = max(0, resp_cur - len(cs)) if resp_cur >= 0 else idx
        matched.append((page_key, idx, pl))

    # Group by page_key so pagination stays ascending while duplicate page-0 responses pick best-aligned/latest
    by_page: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    for page_key, idx, pl in matched:
        by_page.setdefault(page_key, []).append((idx, pl))

    def _align_score(pl: Dict[str, Any]) -> int:
        if not dom_first_text:
            return 0
        cs = pl.get("comments") or []
        score = 0
        for c in cs[:3]:
            nick = str((c.get("user") or {}).get("nickname") or "").strip()
            txt = str(c.get("text") or "").strip()[:12]
            if nick and nick[:4] in dom_first_text:
                score += 2
            if txt and txt in dom_first_text:
                score += 3
        return score

    ordered_payloads: List[Dict[str, Any]] = []
    primary_page_payloads: List[Dict[str, Any]] = []
    for page_key in sorted(by_page.keys()):
        group = by_page[page_key]
        if len(group) > 1:
            # Highest DOM align score first, tie-break by latest arrival index
            group_sorted = sorted(group, key=lambda pair: (_align_score(pair[1]), pair[0]), reverse=True)
            primary_page_payloads.append(group_sorted[0][1])
            ordered_payloads.extend(pl for _, pl in group_sorted)
        else:
            primary_page_payloads.append(group[0][1])
            ordered_payloads.append(group[0][1])

    xhr_total: Optional[int] = None
    xhr_has_more: Optional[bool] = None
    for pl in primary_page_payloads:
        if "has_more" in pl:
            xhr_has_more = bool(pl.get("has_more"))

    all_comments: List[Dict[str, Any]] = []
    by_cid: Dict[str, Dict[str, Any]] = {}
    seen_cids = set()

    for pl in ordered_payloads:
        if isinstance(pl.get("total"), int):
            xhr_total = pl["total"] if xhr_total is None else max(xhr_total, pl["total"])
        for c in (pl.get("comments") or []):
            if not isinstance(c, dict):
                continue
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            item = parse_comment_item(c, work_author_sec_uid=work_author_sec_uid, work_author_uid=work_author_uid)
            cid = item["cid"]
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
                by_cid[cid] = item
            all_comments.append(item)

    # Index and merge sub-replies from /comment/list/reply/ payloads
    replies_by_parent: Dict[str, List[Dict[str, Any]]] = {}
    seen_reply_cids_by_parent: Dict[str, set] = {}
    rmeta_list = comment_reply_meta or []
    reply_payload_count = 0

    for ridx, rpl in enumerate(reply_payloads or []):
        if not isinstance(rpl, dict):
            continue
        rm = rmeta_list[ridx] if ridx < len(rmeta_list) else {}
        req_item_id = str(rm.get("item_id") or "")
        if aweme_id and req_item_id and req_item_id != str(aweme_id):
            continue
        req_parent_cid = str(rm.get("comment_id") or "")
        rcs = rpl.get("comments") or []
        if rcs:
            reply_payload_count += 1
        for rc in rcs:
            if not isinstance(rc, dict):
                continue
            if aweme_id and str(rc.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            parsed_r = parse_reply_item(
                rc,
                parent_cid=req_parent_cid,
                work_author_sec_uid=work_author_sec_uid,
                work_author_uid=work_author_uid,
            )
            pcid = parsed_r["reply_id"] or req_parent_cid
            if not pcid:
                continue
            seen_set = seen_reply_cids_by_parent.setdefault(pcid, set())
            rcid = parsed_r["cid"]
            if rcid and rcid in seen_set:
                continue
            if rcid:
                seen_set.add(rcid)
            replies_by_parent.setdefault(pcid, []).append(parsed_r)

    # Attach captured sub-replies to matching parent comments (deduping against inline preview replies)
    for pcid, rlist in replies_by_parent.items():
        parent = by_cid.get(pcid)
        if parent is not None:
            existing = parent.get("replies") or []
            seen_e = {r.get("cid") for r in existing if r.get("cid")}
            merged_r = list(existing)
            for r in rlist:
                if r.get("cid") and r["cid"] in seen_e:
                    continue
                if r.get("cid"):
                    seen_e.add(r["cid"])
                merged_r.append(r)
            parent["replies"] = merged_r
            if len(merged_r) > parent.get("reply_count", 0):
                parent["reply_count"] = len(merged_r)

    result_comments = all_comments[: max(0, int(limit))]

    # If replies_of was requested and that parent comment was beyond `limit`, ensure it is included
    target_replies: Optional[List[Dict[str, Any]]] = None
    if replies_of:
        rcid_str = str(replies_of)
        if rcid_str in by_cid:
            target_replies = list(by_cid[rcid_str].get("replies") or [])
            if all(c.get("cid") != rcid_str for c in result_comments):
                result_comments.append(by_cid[rcid_str])
        elif rcid_str in replies_by_parent:
            target_replies = list(replies_by_parent[rcid_str])
        else:
            target_replies = []

    returned_top_level = len(result_comments)
    attached_threads = sum(1 for c in result_comments if c.get("replies"))
    attached_replies = sum(len(c.get("replies") or []) for c in result_comments)
    more_buffered = len(all_comments) > returned_top_level
    if xhr_has_more is True or more_buffered:
        effective_has_more: Optional[bool] = True
    elif xhr_has_more is False:
        effective_has_more = False
    else:
        effective_has_more = None

    return result_comments, {
        "xhr_total": xhr_total,
        "xhr_captured_count": len(all_comments),
        "returned_top_level": returned_top_level,
        "xhr_has_more": xhr_has_more,
        "has_more": effective_has_more,
        "reply_payloads_matched": reply_payload_count,
        "reply_threads_attached": attached_threads,
        "replies_attached": attached_replies,
        "target_replies": target_replies,
    }


def _read_dom_comments_snapshot(cdp: CDPClient, limit: int = 20) -> Dict[str, Any]:
    return _call_js_fn_retry(cdp, """(function(args) {
        const limit = Number((args && args.limit) || 20);
        const allLists = [...document.querySelectorAll('[data-e2e="comment-list"]')];
        const visibleLists = allLists.filter(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
        });
        const lists = visibleLists.length ? visibleLists : allLists.filter(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
        });
        const panel = lists[0] || document.querySelector('#merge-all-comment-container, #comment-input-container');
        const panelText = panel ? String(panel.innerText || '').slice(0, 1500) : '';
        const restrictedMatch = panelText.match(/作者已关闭评论|作者仅允许[^\\n]{0,20}评论|作者设置[^\\n]{0,20}评论|作者限制评论|暂不支持评论|评论已关闭|当前作品暂不支持评论/);
        if (!lists.length) {
            return {
                found_visible_list: false,
                total_dom_items: 0,
                empty_hint: /暂时没有更多评论|暂无评论|抢首评/.test(panelText),
                restricted_text: restrictedMatch ? restrictedMatch[0] : '',
                panel_text: panelText.slice(0, 600),
                items: [],
            };
        }
        const readFiberComment = (el) => {
            try {
                const key = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
                if (!key) return null;
                let cur = el[key];
                for (let d = 0; d < 14 && cur; d++) {
                    const p = cur.memoizedProps || cur.pendingProps || cur;
                    const ci = p && (p.commentInfo || p.comment || p.data);
                    if (ci && typeof ci === 'object' && ci.cid) {
                        const u = (ci.user && typeof ci.user === 'object') ? ci.user : {};
                        return {
                            cid: String(ci.cid),
                            author: String(u.nickname || '').trim().slice(0, 60),
                            sec_uid: String(u.sec_uid || '').trim(),
                            uid: String(u.uid || '').trim(),
                            has_text: ci.text !== undefined && ci.text !== null,
                            text: (ci.text !== undefined && ci.text !== null) ? String(ci.text).slice(0, 500) : '',
                            digg_count: typeof ci.digg_count === 'number' ? ci.digg_count : (typeof ci.diggCount === 'number' ? ci.diggCount : null),
                            reply_count: typeof ci.reply_comment_total === 'number'
                                ? ci.reply_comment_total
                                : (typeof ci.replyTotal === 'number' ? ci.replyTotal : (typeof ci.reply_count === 'number' ? ci.reply_count : null)),
                            create_time: typeof ci.create_time === 'number' ? ci.create_time : 0,
                            ip_label: String(ci.ip_label || '').trim(),
                            reply_id: String(ci.reply_id || '').trim(),
                            reply_to_reply_id: String(ci.reply_to_reply_id || '0').trim(),
                            reply_to_username: String(ci.reply_to_username || '').trim(),
                            is_author: Boolean(ci.is_author || ci.label_type === 1),
                        };
                    }
                    cur = cur.return;
                }
            } catch (e) {}
            return null;
        };
        const list = lists[0];
        const txtAll = (list.innerText || '');
        const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(txtAll);
        const allItems = [...list.querySelectorAll('[data-e2e="comment-item"]')];
        const topItems = allItems.filter(it => {
            if (it.closest('.comment-input-container, .comment-input-inner-container')) return false;
            if (it.querySelector('[contenteditable="true"], textarea, input')) return false;
            let p = it.parentElement;
            while (p && p !== list) {
                if (p.getAttribute('data-e2e') === 'comment-item') return false;
                p = p.parentElement;
            }
            return true;
        });
        const parsed = [];
        for (const it of topItems.slice(0, limit)) {
            const fi = readFiberComment(it);
            const clone = it.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
            const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
            const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多回复|收起|留下你的精彩评论吧)$/.test(l));
            if (!cleaned.length && !fi) continue;
            const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : '';
            const domRest = cleaned.length ? cleaned.slice(1).join(' ').slice(0, 260) : '';
            const isAuthor = lines.includes('作者') || Boolean(fi && fi.is_author);
            const subNodes = [...it.querySelectorAll('[data-e2e="comment-item"]')];
            const subReplies = [];
            for (const sn of subNodes.slice(0, 20)) {
                const sfi = readFiberComment(sn);
                const slines = (sn.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
                const sclean = slines.filter(l => !/^(分享|回复|\\.\\.\\.|收起)$/.test(l));
                if (!sclean.length && !sfi) continue;
                subReplies.push({
                    cid: sfi ? sfi.cid : '',
                    reply_id: sfi ? (sfi.reply_id || (fi ? fi.cid : '')) : (fi ? fi.cid : ''),
                    reply_to_reply_id: sfi ? (sfi.reply_to_reply_id || '0') : '0',
                    reply_to_username: sfi ? sfi.reply_to_username : '',
                    author: (sfi && sfi.author) ? sfi.author : (sclean.length ? sclean[0].slice(0, 60) : ''),
                    sec_uid: sfi ? sfi.sec_uid : '',
                    text: (sfi && sfi.has_text) ? sfi.text : ((sclean.slice(1).join(' ') || (sclean[0] || '')).slice(0, 260)),
                    digg_count: sfi ? sfi.digg_count : null,
                    create_time: sfi ? sfi.create_time : 0,
                    ip_label: sfi ? sfi.ip_label : '',
                    is_author: slines.includes('作者') || Boolean(sfi && sfi.is_author),
                });
            }
            parsed.push({
                cid: fi ? fi.cid : '',
                author: (fi && fi.author) ? fi.author : domAuthor,
                sec_uid: fi ? fi.sec_uid : '',
                uid: fi ? fi.uid : '',
                text: (fi && fi.has_text) ? fi.text : (domRest || domAuthor.slice(0, 260)),
                digg_count: fi ? fi.digg_count : null,
                reply_count: (fi && fi.reply_count !== null) ? fi.reply_count : subReplies.length,
                create_time: fi ? fi.create_time : 0,
                ip_label: fi ? fi.ip_label : '',
                is_author: isAuthor,
                replies: subReplies,
                source: fi ? 'dom_fiber' : 'dom',
            });
        }
        return {
            found_visible_list: true,
            total_dom_items: topItems.length,
            empty_hint: emptyHint,
            restricted_text: restrictedMatch ? restrictedMatch[0] : '',
            panel_text: panelText.slice(0, 600),
            items: parsed,
        };
    })""", args={"limit": int(limit)}) or {}


def _normalize_dom_comment_item(
    it: Dict[str, Any],
    *,
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Dict[str, Any]:
    cid = str(it.get("cid") or "").strip()
    if cid == "0":
        cid = ""
    sec_uid = str(it.get("sec_uid") or "").strip()
    uid = str(it.get("uid") or "").strip()
    is_author = bool(it.get("is_author"))
    if not is_author and work_author_sec_uid and sec_uid and sec_uid == work_author_sec_uid:
        is_author = True
    if not is_author and work_author_uid and uid and uid == work_author_uid:
        is_author = True
    raw_replies = it.get("replies") or []
    replies: List[Dict[str, Any]] = []
    for r in raw_replies:
        if not isinstance(r, dict):
            continue
        r_sec = str(r.get("sec_uid") or "").strip()
        r_is_author = bool(r.get("is_author")) or bool(work_author_sec_uid and r_sec and r_sec == work_author_sec_uid)
        replies.append({
            "cid": "" if str(r.get("cid") or "").strip() == "0" else str(r.get("cid") or "").strip(),
            "reply_id": str(r.get("reply_id") or cid or "").strip(),
            "reply_to_reply_id": str(r.get("reply_to_reply_id") or "0").strip() or "0",
            "reply_to_username": cdpmod.sanitize_surrogates(str(r.get("reply_to_username") or "")),
            "author": cdpmod.sanitize_surrogates(str(r.get("author") or "")),
            "sec_uid": r_sec,
            "text": cdpmod.sanitize_surrogates(str(r.get("text") or "")),
            "digg_count": _safe_int(r.get("digg_count"), 0) if r.get("digg_count") is not None else None,
            "create_time": _safe_int(r.get("create_time"), 0),
            "ip_label": cdpmod.sanitize_surrogates(str(r.get("ip_label") or "")),
            "is_author": r_is_author,
        })
    raw_rc = it.get("reply_count")
    reply_count = max(len(replies), _safe_int(raw_rc, 0) if raw_rc is not None else 0)
    raw_digg = it.get("digg_count")
    return {
        "cid": cid,
        "author": cdpmod.sanitize_surrogates(str(it.get("author") or "")),
        "sec_uid": sec_uid,
        "text": cdpmod.sanitize_surrogates(str(it.get("text") or "")),
        "digg_count": _safe_int(raw_digg, 0) if raw_digg is not None else None,
        "reply_count": reply_count,
        "create_time": _safe_int(it.get("create_time"), 0),
        "ip_label": cdpmod.sanitize_surrogates(str(it.get("ip_label") or "")),
        "is_author": is_author,
        "replies": replies,
    }


def supplement_comments_with_dom_fiber(
    xhr_comments: List[Dict[str, Any]],
    dom_items: List[Dict[str, Any]],
    *,
    limit: int,
    replies_of: str = "",
    work_author_sec_uid: str = "",
    work_author_uid: str = "",
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Supplement XHR comments with any missing Fiber-backed DOM comments (identified by exact cid)
    and any expanded Fiber-backed sub-replies absent from XHR replies.
    Never overwrites XHR comments and never injects fuzzy text-only DOM items without a cid.
    """
    merged = list(xhr_comments)
    by_cid: Dict[str, Dict[str, Any]] = {}
    for c in merged:
        cid_k = str(c.get("cid") or "").strip()
        if cid_k:
            by_cid[cid_k] = c
    rcid_str = str(replies_of or "").strip()
    supplemented = 0
    for raw_it in dom_items or []:
        if not isinstance(raw_it, dict):
            continue
        cid = str(raw_it.get("cid") or "").strip()
        if not cid or cid == "0":
            continue
        if cid in by_cid:
            # Merge any expanded Fiber-backed sub-replies not yet attached from XHR
            norm_it = _normalize_dom_comment_item(
                raw_it,
                work_author_sec_uid=work_author_sec_uid,
                work_author_uid=work_author_uid,
            )
            dom_sub = [r for r in (norm_it.get("replies") or []) if r.get("cid")]
            if dom_sub:
                target_c = by_cid[cid]
                existing_r = list(target_c.get("replies") or [])
                seen_rcids = {str(r.get("cid") or "").strip() for r in existing_r if r.get("cid")}
                added_r = False
                for r in dom_sub:
                    if r["cid"] not in seen_rcids:
                        seen_rcids.add(r["cid"])
                        existing_r.append(r)
                        added_r = True
                if added_r:
                    target_c["replies"] = existing_r
                    if len(existing_r) > int(target_c.get("reply_count") or 0):
                        target_c["reply_count"] = len(existing_r)
            continue
        is_target_reply = bool(rcid_str and cid == rcid_str)
        if len(merged) >= max(0, int(limit)) and not is_target_reply:
            continue
        norm_new = _normalize_dom_comment_item(
            raw_it,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        by_cid[cid] = norm_new
        merged.append(norm_new)
        supplemented += 1
    return merged, supplemented


def extract_hot_comments(
    cdp: CDPClient,
    net: NetworkCapture,
    aweme_id: str,
    limit: int = 10,
    detail_obj: Optional[Dict[str, Any]] = None,
    replies_of: str = "",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    net.collect(cdp)
    dom_res = _read_dom_comments_snapshot(cdp, limit=max(limit, 20))

    dom_first_text = ""
    if dom_res.get("items"):
        dom_first_text = (dom_res["items"][0].get("author") or "") + " " + (dom_res["items"][0].get("text") or "")

    author_obj = (detail_obj or {}).get("author") or {}
    work_author_sec_uid = str(author_obj.get("sec_uid") or "")
    work_author_uid = str(author_obj.get("uid") or "")

    xhr_comments, merge_meta = merge_comments_and_replies(
        net.comment_lists,
        net.comment_replies,
        aweme_id=aweme_id,
        limit=limit,
        work_author_sec_uid=work_author_sec_uid,
        work_author_uid=work_author_uid,
        dom_first_text=dom_first_text,
        comment_list_meta=net.comment_list_meta,
        comment_reply_meta=net.comment_reply_meta,
        replies_of=replies_of,
    )

    restricted, restricted_reason = detect_comments_restricted(
        detail_obj=detail_obj,
        comment_payloads=net.comment_lists,
        dom_hint=dom_res,
    )

    if xhr_comments:
        merged_comments, dom_sup = supplement_comments_with_dom_fiber(
            xhr_comments,
            dom_res.get("items") or [],
            limit=limit,
            replies_of=replies_of,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        target_replies = merge_meta["target_replies"]
        if replies_of and not target_replies:
            rcid_str = str(replies_of)
            for c in merged_comments:
                if str(c.get("cid") or "") == rcid_str:
                    target_replies = list(c.get("replies") or [])
                    break
        attached_threads = sum(1 for c in merged_comments if c.get("replies"))
        attached_replies = sum(len(c.get("replies") or []) for c in merged_comments)
        return merged_comments, {
            "source": "xhr+dom_fiber" if dom_sup > 0 else "xhr",
            "xhr_total": merge_meta["xhr_total"],
            "xhr_captured_count": merge_meta["xhr_captured_count"],
            "dom_supplemented_count": dom_sup,
            "returned_top_level": len(merged_comments),
            "xhr_has_more": merge_meta["xhr_has_more"],
            "has_more": merge_meta["has_more"],
            "reply_threads_attached": attached_threads,
            "replies_attached": attached_replies,
            "target_replies": target_replies,
            "dom_visible_list": bool(dom_res.get("found_visible_list")),
            "dom_item_count": int(dom_res.get("total_dom_items") or 0),
            "comments_restricted": restricted,
            "comments_restricted_reason": restricted_reason,
        }

    dom_items = [
        _normalize_dom_comment_item(
            it,
            work_author_sec_uid=work_author_sec_uid,
            work_author_uid=work_author_uid,
        )
        for it in (dom_res.get("items") or [])[:limit]
    ]
    xhr_total = merge_meta["xhr_total"]
    dom_threads = sum(1 for it in dom_items if it.get("replies"))
    dom_replies = sum(len(it.get("replies") or []) for it in dom_items)
    has_fiber_cid = any(bool(it.get("cid")) for it in dom_items)
    dom_source = ("dom_fiber" if has_fiber_cid else "dom") if dom_items else (
        "empty" if dom_res.get("empty_hint") or xhr_total == 0 else "none"
    )
    return dom_items, {
        "source": dom_source,
        "xhr_total": xhr_total,
        "xhr_captured_count": 0,
        "dom_supplemented_count": 0,
        "returned_top_level": len(dom_items),
        "xhr_has_more": merge_meta["xhr_has_more"],
        "has_more": merge_meta["has_more"],
        "reply_threads_attached": dom_threads,
        "replies_attached": dom_replies,
        "target_replies": merge_meta["target_replies"],
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        "comments_restricted": restricted,
        "comments_restricted_reason": restricted_reason,
    }


__all__ = [
    "_is_comment_by_author",
    "_extract_comment_text",
    "parse_reply_item",
    "parse_comment_item",
    "detect_comments_restricted",
    "merge_comments_and_replies",
    "_read_dom_comments_snapshot",
    "_normalize_dom_comment_item",
    "supplement_comments_with_dom_fiber",
    "extract_hot_comments",
]
