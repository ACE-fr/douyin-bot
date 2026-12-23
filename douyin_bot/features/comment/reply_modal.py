#!/usr/bin/env python3
"""
douyin_bot.features.comment.reply_modal — Comment section DOM interactions,
universal Slate/Lexical/ARIA/Draft composer probing, strict occlusion checks,
visible comment-list scrolling, and sub-reply modal/inline workflows.

Invariants:
  - ZERO `eval_js(f"...")` string interpolation (all parameterized JS uses static
    anonymous functions via `call_js_fn(cdp, fn, args={...})` or `call_js_file`).
  - ZERO Draft.js hard-locks (universally detects Slate / ByteDance editor-kit /
    Lexical / ARIA textbox / contenteditable / textarea / legacy Draft.js).
  - ZERO hardcoded 1280x720 coordinate thresholds (uses relative viewport ratios).
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.runtime import config, interact, safety
from douyin_bot.runtime.cdp import CDPClient
from .helpers import (
    INPUT_MAX_HEIGHT,
    INPUT_MIN_HEIGHT,
    INPUT_MIN_WIDTH,
    ActionBudget,
    CommentNetworkCapture,
    _comment_text_matches,
    _merge_xhr_and_dom_comments,
    call_js_fn,
    check_three_signals,
    compute_safe_click_point,
    evaluate_comment_restriction,
    needs_scroll_into_view,
    normalize_comment_text,
    select_comment_input_candidate,
    select_reply_target_comment,
)

# ---------------------------------------------------------------------------
# Static Pure Anonymous JS Functions (Zero Interpolation, Zero Draft Hard-Lock)
# ---------------------------------------------------------------------------

_CHECK_RESTRICTION_DOM_FN = """(function() {
    "use strict";
    const restrictRe = /作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|仅互关朋友可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|作者限制评论|作者已限制评论|作者设置了评论权限|由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论/;
    const vis = (el) => {
        if (!el) return false;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
        const r = el.getBoundingClientRect();
        return r.width > 10 && r.height > 10;
    };
    let matchedText = '';
    let inputDisabled = false;
    let disabledText = '';
    let panelNotice = '';

    const inputBoxes = [...document.querySelectorAll('#comment-input-container, .comment-input-container, .comment-input-inner-container')].filter(vis);
    for (const box of inputBoxes) {
        const txt = String(box.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160);
        const m = txt.match(restrictRe);
        if (m) {
            matchedText = m[0];
            disabledText = txt;
        }
        const cls = String(box.className || '');
        const cs = getComputedStyle(box);
        const hasDisabledAttr = box.hasAttribute('disabled') || box.getAttribute('aria-disabled') === 'true' || /disabled/i.test(cls);
        if (hasDisabledAttr || (cs.pointerEvents === 'none' && m)) {
            inputDisabled = true;
            if (!disabledText) disabledText = txt;
        }
    }

    if (!matchedText) {
        const panels = [...document.querySelectorAll('#merge-all-comment-container, [data-e2e="comment-list"]')].filter(vis);
        for (const p of panels) {
            const clone = p.cloneNode(true);
            clone.querySelectorAll('[data-e2e="comment-item"]').forEach(n => n.remove());
            const txt = String(clone.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 600);
            const m = txt.match(restrictRe);
            if (m) {
                matchedText = m[0];
                panelNotice = txt.slice(0, 160);
                break;
            }
        }
    }

    return {
        matched_text: matchedText,
        input_disabled: inputDisabled,
        disabled_text: disabledText,
        panel_notice: panelNotice,
    };
})"""

_DETECT_PAGE_TYPE_FN = """(function() {
    "use strict";
    const p = location.pathname || '';
    const q = location.search || '';
    if (p.startsWith('/article/')) return 'article';
    if (p.startsWith('/note/') || p.startsWith('/slides/') || document.querySelector('[data-e2e="note-detail"]')) return 'note';
    if (p.startsWith('/video/')) return 'video';
    if (q.includes('modal_id=')) return 'modal';
    return 'video';
})"""

_NOTE_CHECK_OPEN_FN = """(function(args) {
    "use strict";
    const findVisList = () => {
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
        }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
        lists.sort((a, b) => b.area - a.area);
        return lists.length ? lists[0].el : null;
    };
    const list = findVisList();
    const inputs = [...document.querySelectorAll('.comment-input-inner-container')].filter(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return cs.display !== 'none' && cs.visibility !== 'hidden'
            && r.width >= args.min_w && r.height >= args.min_h && r.height <= args.max_h;
    });
    if (args.count_items) {
        if (!list || !inputs.length) return -1;
        const items = list.querySelectorAll('[data-e2e="comment-item"]').length;
        const empty = /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
        return items > 0 ? items : (empty ? 0 : -1);
    }
    return {has_list: Boolean(list), has_input: inputs.length > 0};
})"""

_NOTE_CLICK_COMMENT_TAB_FN = """(function() {
    "use strict";
    const vw = Math.max(1, window.innerWidth || 1280);
    const tabRe = /^评论(?:\\s*[\\(（]\\s*\\d+(?:\\.\\d+)?[万wW]?\\s*[\\)）]|\\s+\\d+(?:\\.\\d+)?[万wW]?)?$/;
    const findIn = (root) => {
        const raw = [...root.querySelectorAll('div,span,button')].filter(el => {
            if (el.closest('#douyin-header, header, nav, [data-e2e="comment-item"]')) return false;
            if (el.children.length > 2) return false;
            const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
            if (!tabRe.test(t)) return false;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 10 && r.height > 10;
        });
        return raw.filter(el => !raw.some(other => other !== el && el.contains(other)));
    };
    const noteRoot = document.querySelector('[data-e2e="note-detail"]');
    let cands = noteRoot ? findIn(noteRoot) : [];
    if (!cands.length) cands = findIn(document);
    if (!cands.length) return {clicked: false, reason: 'comment_tab_not_found'};
    const score = (el) => {
        let s = 0;
        const r = el.getBoundingClientRect();
        if (r.left > vw * 0.55) s += 4;
        else if (r.left > vw * 0.40) s += 2;
        const p = el.parentElement;
        const gp = p ? p.parentElement : null;
        if ((p && (p.innerText || '').includes('相关推荐')) || (gp && (gp.innerText || '').includes('相关推荐'))) s += 8;
        if (el.children.length === 0) s += 1;
        return s;
    };
    cands.sort((a, b) => score(b) - score(a));
    const pick = cands[0];
    const r = pick.getBoundingClientRect();
    pick.click();
    return {
        clicked: true,
        label: (pick.textContent || '').replace(/\\s+/g, ' ').trim(),
        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    };
})"""

_MODAL_OPEN_DRAWER_FN = """(function(args) {
    "use strict";
    const active = document.querySelector('[data-e2e="feed-active-video"]') || document;
    const inputs = [...active.querySelectorAll('#merge-all-comment-container .comment-input-inner-container')].filter(el => {
        const r = el.getBoundingClientRect();
        return r.width >= args.min_w && r.height >= args.min_h && r.height <= args.max_h;
    });
    if (inputs.length) return {already: true};
    const icon = active.querySelector('[data-e2e="feed-comment-icon"]');
    if (!icon) return {already: false, clicked: false};
    icon.click();
    return {already: false, clicked: true};
})"""

_CHECK_LIST_HYDRATED_FN = """(function() {
    "use strict";
    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
    }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
    lists.sort((a, b) => b.area - a.area);
    const list = lists.length ? lists[0].el : null;
    if (!list) return false;
    const items = list.querySelectorAll('[data-e2e="comment-item"]').length;
    const empty = /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || '');
    return items > 0 || empty;
})"""

_READ_COMMENTS_DOM_FN = """(function(args) {
    "use strict";
    const limit = Number(args.limit) || 30;
    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
    }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
    lists.sort((a, b) => b.area - a.area);
    const list = lists.length ? lists[0].el : null;
    let headerCount = null;
    for (const el of document.querySelectorAll('div,span')) {
        if (el.children.length > 0) continue;
        const t = (el.textContent || '').trim();
        const m = t.match(/^(?:全部)?评论\\s*[\\(（]?(\\d+)[\\)）]?$/);
        if (m) {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) {
                headerCount = parseInt(m[1], 10);
                break;
            }
        }
    }
    if (!list) {
        return {found_visible_list: false, total_dom_items: 0, empty_hint: false, header_count: headerCount, items: []};
    }
    const txtAll = list.innerText || '';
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
    const items = [];
    for (const it of topItems.slice(0, limit)) {
        let fiberAuthor = '';
        let fiberCid = '';
        let fiberText = '';
        try {
            const ownPs = [...it.querySelectorAll('p')].filter(p => p.closest('[data-e2e="comment-item"]') === it && p.querySelector('svg[viewBox="0 0 20 20"]'));
            const probe = ownPs[0] || it;
            const fk = Object.keys(probe).find(k => k.startsWith('__reactFiber'));
            let f = fk ? probe[fk] : null;
            for (let d = 0; d < 16 && f; d++, f = f.return) {
                const pr = f.memoizedProps || {};
                const ci = pr.commentInfo || pr.comment || pr.data;
                if (ci && typeof ci === 'object' && (ci.cid || ci.comment_id)) {
                    fiberCid = String(ci.cid || ci.comment_id || '');
                    fiberAuthor = String((ci.user && ci.user.nickname) || ci.nickname || '').trim().slice(0, 60);
                    fiberText = String(ci.text || '').trim().slice(0, 300);
                    break;
                }
            }
        } catch (_) {}
        let anchorAuthor = '';
        if (!fiberAuthor) {
            const aNodes = [...it.querySelectorAll('a[href*="/user/"]')].filter(a => a.closest('[data-e2e="comment-item"]') === it);
            for (const a of aNodes) {
                const at = String(a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim();
                if (at && !at.startsWith('@')) {
                    anchorAuthor = at.slice(0, 60);
                    break;
                }
            }
        }
        const clone = it.cloneNode(true);
        clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
        const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
        if (!cleaned.length && !fiberAuthor) continue;
        const author = fiberAuthor || anchorAuthor || (cleaned[0] || '').slice(0, 60);
        const rest = fiberText || (cleaned.slice(1).join(' ') || cleaned[0] || '').slice(0, 300);
        const rawText = cleaned.join(' ').slice(0, 360);
        items.push({author, text: rest, raw_text: rawText, cid: fiberCid, source: fiberCid ? 'dom_fiber' : 'dom'});
    }
    return {
        found_visible_list: true,
        total_dom_items: topItems.length,
        empty_hint: emptyHint,
        header_count: headerCount,
        items,
    };
})"""

_COLLECT_INPUT_CANDIDATES_FN = """(function() {
    "use strict";
    const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
    const nodes = [...document.querySelectorAll('.comment-input-inner-container')];
    const out = nodes.map((el, idx) => {
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        const feedActive = el.closest('[data-e2e="feed-active-video"]');
        const mergeAll = el.closest('#merge-all-comment-container');
        const inputId = el.closest('#comment-input-container');
        const inputCls = el.closest('.comment-input-container');
        const rightCt = el.querySelector('.commentInput-right-ct');
        const rr = rightCt ? rightCt.getBoundingClientRect() : null;
        return {
            idx,
            in_feed_active_merge: Boolean(feedActive && mergeAll && feedActive.contains(mergeAll)),
            feed_active_vid: feedActive ? feedActive.getAttribute('data-e2e-vid') : null,
            in_merge_all: Boolean(mergeAll),
            in_comment_input_id: Boolean(inputId),
            in_comment_input_cls: Boolean(inputCls),
            display: cs.display,
            visibility: cs.visibility,
            opacity: cs.opacity,
            pointer_events: cs.pointerEvents,
            rect: {
                x: r.x, y: r.y, width: r.width, height: r.height,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
            },
            right_ct_rect: rr ? {
                x: rr.x, y: rr.y, width: rr.width, height: rr.height,
                left: rr.left, right: rr.right,
            } : null,
            placeholder_text: (el.innerText || '').trim().slice(0, 60),
        };
    });
    return {viewport: {width: vw, height: vh}, candidates: out};
})"""

_TAG_INPUT_BY_IDX_FN = """(function(args) {
    "use strict";
    let el = null;
    if (args.item_nonce && args.attr) {
        const it = document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]');
        if (it) el = it.querySelector('.comment-input-inner-container');
    }
    if (!el) {
        el = [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    }
    if (!el || !el.setAttribute) return false;
    el.setAttribute(args.attr, args.nonce);
    return true;
})"""

_SCROLL_INPUT_BOX_FN = """(function(args) {
    "use strict";
    const el = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    if (!el) return false;
    el.scrollIntoView({block: args.block || 'center', inline: 'nearest'});
    return true;
})"""

_MEASURE_INPUT_BOX_FN = """(function(args) {
    "use strict";
    const el = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const rightCt = el.querySelector('.commentInput-right-ct');
    const rr = rightCt ? rightCt.getBoundingClientRect() : null;
    return {
        rect: {
            x: r.x, y: r.y, width: r.width, height: r.height,
            top: r.top, bottom: r.bottom, left: r.left, right: r.right,
        },
        right_ct_rect: rr ? {
            x: rr.x, y: rr.y, width: rr.width, height: rr.height,
            left: rr.left, right: rr.right,
        } : null,
    };
})"""

_OCCLUSION_INPUT_BOX_FN = """(function(args) {
    "use strict";
    const el = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    if (!el) return {ok: false, reason: 'element_disappeared'};
    const hit = document.elementFromPoint(args.x, args.y);
    if (!hit) return {ok: false, reason: 'no_element_at_point'};
    const allowParent = el.closest('.comment-input-container');
    const inside = (hit === el) || el.contains(hit) || Boolean(allowParent && hit === allowParent);
    const inHeader = Boolean(hit.closest('#douyin-header, header'));
    const modalAnc = hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]');
    const hitText = Array.from(String((hit.innerText || '').trim())).slice(0, 80).join('');
    const ancText = modalAnc ? Array.from(String((modalAnc.innerText || '').trim())).slice(0, 120).join('') : '';
    const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + ' ' + ancText);
    const hitId = hit.id || '';
    const hitCls = (typeof hit.className === 'string' ? hit.className : '').slice(0, 80);
    return {
        ok: inside && !inHeader && !hitIsLoginOrCaptcha,
        inside,
        in_header: inHeader,
        hit_is_login_or_captcha: hitIsLoginOrCaptcha,
        hit_tag: hit.tagName,
        hit_id: hitId,
        hit_cls: hitCls,
        hit_text: hitText,
    };
})"""

# Universal rich-text composer signals probe (Live Deviation 1: Slate / editor-kit / Lexical / ARIA / contenteditable / textarea)
_READ_COMPOSER_SIGNALS_FN = """(function(args) {
    "use strict";
    const el = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    if (!el) {
        return {exists: false, focus_class: false, draft_mounted: false, editor_mounted: false, editor_engine: 'none', active_focused: false, draft_text: ''};
    }
    const container = el.closest('.comment-input-container') || el;
    const focusClass = Boolean(
        container.classList.contains('comment-input-container-focus')
        || el.classList.contains('comment-input-container-focus')
        || el.closest('.comment-input-container-focus')
    );
    const editorSels = [
        '[data-slate-editor="true"][contenteditable="true"]',
        '[data-lexical-editor="true"][contenteditable="true"]',
        '[role="textbox"][contenteditable="true"]',
        '.editor-kit-container[contenteditable="true"]',
        '[contenteditable="true"]',
        'textarea'
    ];
    let editor = null;
    for (const sel of editorSels) {
        editor = container.querySelector(sel) || el.querySelector(sel);
        if (editor) break;
    }
    const detectEngine = (ed) => {
        if (!ed) return 'none';
        const tag = String(ed.tagName || '').toUpperCase();
        if (tag === 'TEXTAREA' || tag === 'INPUT') return 'textarea';
        const cls = String(typeof ed.className === 'string' ? ed.className : '');
        if (ed.getAttribute && ed.getAttribute('data-slate-editor') === 'true') return 'slate';
        if (cls.includes('editor-kit-container') || (ed.querySelector && ed.querySelector('.ace-line'))) return 'slate_editor_kit';
        if (ed.getAttribute && ed.getAttribute('data-lexical-editor') === 'true') return 'lexical';
        if (cls.includes('DraftEditor') || (ed.closest && ed.closest('.DraftEditor-root'))) return 'draftjs';
        if (ed.getAttribute && ed.getAttribute('role') === 'textbox') return 'aria_textbox';
        return 'contenteditable';
    };
    const editorEngine = detectEngine(editor);
    const mounted = Boolean(editor);
    const ae = document.activeElement;
    const activeFocused = Boolean(editor && ae && (ae === editor || editor.contains(ae)));
    const draftText = editor
        ? (String(editor.tagName || '').toUpperCase() === 'TEXTAREA' ? String(editor.value || '') : String(editor.innerText || ''))
        : '';
    const ctText = String(container.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
    const replyBannerMatch = ctText.match(/回复\\s*@[^\\n]{1,40}/);
    const replyBanner = replyBannerMatch ? replyBannerMatch[0].trim() : '';
    const inModal = Boolean(location.search && location.search.includes('modal_id='));
    const editorRect = editor ? (() => {
        const r = editor.getBoundingClientRect();
        return {x: r.x, y: r.y, width: r.width, height: r.height};
    })() : null;
    return {
        exists: true,
        focus_class: focusClass,
        draft_mounted: mounted,
        editor_mounted: mounted,
        editor_engine: editorEngine,
        active_focused: activeFocused,
        reply_banner: replyBanner,
        in_modal: inModal,
        draft_text: draftText,
        active_tag: ae ? ae.tagName : '',
        editor_rect: editorRect,
    };
})"""

_SELECT_ALL_COMPOSER_FN = """(function(args) {
    "use strict";
    const el = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || [...document.querySelectorAll('.comment-input-inner-container')][args.idx] || null;
    const container = el ? (el.closest('.comment-input-container') || el) : null;
    if (!container) return false;
    const editorSels = [
        '[data-slate-editor="true"][contenteditable="true"]',
        '[data-lexical-editor="true"][contenteditable="true"]',
        '[role="textbox"][contenteditable="true"]',
        '.editor-kit-container[contenteditable="true"]',
        '[contenteditable="true"]',
        'textarea'
    ];
    let ed = null;
    for (const sel of editorSels) {
        ed = container.querySelector(sel);
        if (ed) break;
    }
    if (!ed) return false;
    ed.focus();
    if (String(ed.tagName || '').toUpperCase() === 'TEXTAREA') {
        ed.select();
        return true;
    }
    const range = document.createRange();
    range.selectNodeContents(ed);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    return true;
})"""

_BLUR_ACTIVE_FN = """(function() {
    "use strict";
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
    return true;
})"""

_COLLECT_DOM_COMMENT_ITEMS_FN = """(function(args) {
    "use strict";
    const includeNested = Boolean(args.include_nested);
    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
    }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
    lists.sort((a, b) => b.area - a.area);
    const list = lists.length ? lists[0].el : null;
    if (!list) return {found_list: false, reached_end: false, items: []};
    const listText = list.innerText || '';
    const reachedEnd = /暂时没有更多评论|没有更多评论|暂无评论/.test(listText);
    const allNodes = [...list.querySelectorAll('[data-e2e="comment-item"]')];
    const items = [];

    const readFiberInfo = (itemEl) => {
        const probes = [];
        const ownPs = [...itemEl.querySelectorAll('p')].filter(p => p.closest('[data-e2e="comment-item"]') === itemEl && p.querySelector('svg[viewBox="0 0 20 20"]'));
        if (ownPs.length) probes.push(ownPs[0]);
        probes.push(itemEl);
        for (const target of probes) {
            try {
                const fk = Object.keys(target).find(k => k.startsWith('__reactFiber'));
                let f = fk ? target[fk] : null;
                for (let d = 0; d < 16 && f; d++, f = f.return) {
                    const p = f.memoizedProps || {};
                    const ci = p.commentInfo || p.comment || p.data;
                    if (ci && typeof ci === 'object' && (ci.cid || ci.comment_id)) {
                        const u = ci.user || {};
                        const ud = ci.userDigged !== undefined ? ci.userDigged : ci.user_digged;
                        const dc = ci.diggCount !== undefined ? ci.diggCount : ci.digg_count;
                        return {
                            cid: String(ci.cid || ci.comment_id || ''),
                            author: String(u.nickname || ci.nickname || '').trim(),
                            text: String(ci.text || '').trim().slice(0, 300),
                            reply_id: String(ci.reply_id || ci.replyId || ''),
                            root_comment_id: String(ci.root_comment_id || ''),
                            is_digged: typeof p.isDigged === 'boolean' ? p.isDigged : (ud === 1 || ud === true ? true : (ud === 0 || ud === false ? false : null)),
                            digg_count: typeof dc === 'number' ? dc : (typeof p.otherDiggCount === 'number' ? p.otherDiggCount : null),
                        };
                    }
                }
            } catch (_) {}
        }
        return null;
    };

    for (let i = 0; i < allNodes.length; i++) {
        const it = allNodes[i];
        if (it.closest('.comment-input-container, .comment-input-inner-container')) continue;
        const isNested = Boolean(it.parentElement && it.parentElement.closest('[data-e2e="comment-item"]'));
        if (!includeNested && isNested) continue;
        const r = it.getBoundingClientRect();
        const cs = getComputedStyle(it);
        if (cs.display === 'none' || cs.visibility === 'hidden' || r.width <= 0 || r.height <= 0) continue;

        const clone = it.cloneNode(true);
        clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
        const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
        const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : '';
        const domText = cleaned.length > 1 ? cleaned.slice(1).join(' ').slice(0, 300) : (cleaned[0] || '').slice(0, 300);
        const rawText = cleaned.join(' ').slice(0, 360);
        const fi = readFiberInfo(it);

        items.push({
            dom_idx: i,
            is_nested: isNested,
            cid: (fi && fi.cid) || '',
            author: (fi && fi.author) || domAuthor,
            text: (fi && fi.text) || domText,
            raw_text: rawText,
            reply_id: (fi && fi.reply_id && fi.reply_id !== '0') ? fi.reply_id : '',
            is_digged: fi ? fi.is_digged : null,
            digg_count: fi ? fi.digg_count : null,
            source: (fi && fi.cid) ? 'dom_fiber' : 'dom',
        });
    }
    return {found_list: true, reached_end: reachedEnd, total_nodes: allNodes.length, items};
})"""

_TAG_VISIBLE_COMMENT_LIST_FN = """(function(args) {
    "use strict";
    const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
    }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
    lists.sort((a, b) => b.area - a.area);
    const list = lists.length ? lists[0].el : null;
    if (!list) return false;
    if (args.dom_idx !== undefined && args.dom_idx !== null) {
        const item = [...list.querySelectorAll('[data-e2e="comment-item"]')][args.dom_idx] || null;
        if (!item || !item.setAttribute) return false;
        item.setAttribute(args.attr, args.nonce);
        return true;
    }
    list.setAttribute(args.attr, args.nonce);
    return true;
})"""

_SCROLLTOP_FALLBACK_FN = """(function(args) {
    "use strict";
    const findVisList = () => {
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
        }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
        lists.sort((a, b) => b.area - a.area);
        return lists.length ? lists[0].el : null;
    };
    const visList = (args.nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.nonce + '"]') : null)
        || findVisList();
    let sc = null;
    if (visList) {
        let cur = visList;
        while (cur && cur !== document.body && cur !== document.documentElement) {
            const cs = getComputedStyle(cur);
            if (/(auto|scroll)/.test(cs.overflowY) && cur.scrollHeight > cur.clientHeight + 4) {
                sc = cur;
                break;
            }
            cur = cur.parentElement;
        }
    }
    if (!sc) sc = document.querySelector('.parent-route-container.route-scroll-container');
    if (!sc) return {moved: false, top: 0, max_top: 0, found: false};
    const before = sc.scrollTop;
    const maxT = Math.max(0, sc.scrollHeight - sc.clientHeight);
    if (maxT <= before + 2) {
        return {moved: false, top: Math.round(before), max_top: Math.round(maxT), reached_edge: true, found: true};
    }
    sc.scrollTop = Math.min(maxT, before + Number(args.delta_y || 620));
    sc.dispatchEvent(new Event('scroll', {bubbles: true}));
    const after = sc.scrollTop;
    return {
        moved: after !== before,
        top_before: Math.round(before),
        top: Math.round(after),
        max_top: Math.round(maxT),
        reached_edge: after >= maxT - 4,
        found: true,
    };
})"""

_READ_THREAD_REPLIES_FN = """(function(args) {
    "use strict";
    const item = document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]');
    if (!item) return {exists: false, collapsed_expand_btn: false, items: []};
    const expandBtn = item.querySelector('button.comment-reply-expand-btn');
    const expandTxt = expandBtn ? String(expandBtn.innerText || '').trim() : '';
    const collapsed = Boolean(expandBtn && /展开\\d+条回复|展开更多/.test(expandTxt));
    const nested = [...item.querySelectorAll('[data-e2e="comment-item"]')].filter(n => n !== item && !n.closest('.comment-input-container, .comment-input-inner-container'));
    const items = [];
    for (const n of nested) {
        const clone = n.cloneNode(true);
        clone.querySelectorAll('.comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
        const lines = (clone.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
        const cleaned = lines.filter(l => !/^(分享|回复|\\.\\.\\.|展开\\d+条回复|展开更多|收起)$/.test(l));
        if (!cleaned.length) continue;
        items.push({
            cid: '',
            author: cleaned[0].slice(0, 60),
            text: (cleaned.slice(1).join(' ') || cleaned[0]).slice(0, 300),
            raw_text: cleaned.join(' ').slice(0, 360),
            source: 'dom',
        });
    }
    return {exists: true, collapsed_expand_btn: collapsed, items};
})"""

_TAG_REPLY_BTN_FN = """(function(args) {
    "use strict";
    const item = document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]');
    if (!item) return false;
    const spans = [...item.querySelectorAll('span, div, button')].filter(el => {
        if (el.closest('[data-e2e="comment-item"]') !== item) return false;
        if (el.closest('.comment-input-container, .comment-input-inner-container')) return false;
        if (el.children.length > 0) return false;
        const t = (el.textContent || '').trim();
        if (t !== '回复') return false;
        const r = el.getBoundingClientRect();
        return r.width > 8 && r.height > 8;
    });
    if (!spans.length) return false;
    const sp = spans[0];
    const wrap = sp.parentElement;
    const target = (wrap && wrap.closest('[data-e2e="comment-item"]') === item && wrap.querySelector('svg[viewBox="0 0 36 36"]')) ? wrap : sp;
    target.setAttribute(args.attr, args.btn_nonce);
    return true;
})"""

_MEASURE_TAGGED_RECT_FN = """(function(args) {
    "use strict";
    const el = document.querySelector('[' + args.attr + '="' + args.nonce + '"]');
    if (!el) return null;
    const b = el.getBoundingClientRect();
    const rect = {x: b.x, y: b.y, width: b.width, height: b.height, top: b.top, bottom: b.bottom, left: b.left, right: b.right};
    if (args.include_viewport) {
        return {viewport: {width: window.innerWidth || 1280, height: window.innerHeight || 720}, rect};
    }
    return rect;
})"""

_SCROLL_TAGGED_EL_FN = """(function(args) {
    "use strict";
    const el = document.querySelector('[' + args.attr + '="' + args.nonce + '"]');
    if (!el) return false;
    el.scrollIntoView({block: args.block || 'center', inline: 'nearest'});
    return true;
})"""

_PROBE_REPLY_COMPOSER_FN = """(function(args) {
    "use strict";
    const allowNoteMain = Boolean(args.allow_note_main);
    const item = document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]');
    const allInputs = [...document.querySelectorAll('.comment-input-inner-container')];
    const isVisBox = (el) => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width >= args.min_w && r.height >= args.min_h && r.height <= args.max_h
            && cs.display !== 'none' && cs.visibility !== 'hidden';
    };
    const editorSels = [
        '[data-slate-editor="true"][contenteditable="true"]',
        '[data-lexical-editor="true"][contenteditable="true"]',
        '[role="textbox"][contenteditable="true"]',
        '.editor-kit-container[contenteditable="true"]',
        '[contenteditable="true"]',
        'textarea'
    ];
    const findEditor = (container, el) => {
        for (const sel of editorSels) {
            const ed = container.querySelector(sel) || el.querySelector(sel);
            if (ed) return ed;
        }
        return null;
    };
    const detectEngine = (ed) => {
        if (!ed) return 'none';
        const tag = String(ed.tagName || '').toUpperCase();
        if (tag === 'TEXTAREA' || tag === 'INPUT') return 'textarea';
        const cls = String(typeof ed.className === 'string' ? ed.className : '');
        if (ed.getAttribute && ed.getAttribute('data-slate-editor') === 'true') return 'slate';
        if (cls.includes('editor-kit-container') || (ed.querySelector && ed.querySelector('.ace-line'))) return 'slate_editor_kit';
        if (ed.getAttribute && ed.getAttribute('data-lexical-editor') === 'true') return 'lexical';
        if (cls.includes('DraftEditor') || (ed.closest && ed.closest('.DraftEditor-root'))) return 'draftjs';
        if (ed.getAttribute && ed.getAttribute('role') === 'textbox') return 'aria_textbox';
        return 'contenteditable';
    };
    const inspectBox = (el) => {
        const container = el.closest('.comment-input-container') || el;
        const focusClass = Boolean(
            container.classList.contains('comment-input-container-focus')
            || el.classList.contains('comment-input-container-focus')
            || el.closest('.comment-input-container-focus')
        );
        const editor = findEditor(container, el);
        const editorEngine = detectEngine(editor);
        const draftMounted = Boolean(editor);
        const ae = document.activeElement;
        const activeFocused = Boolean(editor && ae && (ae === editor || editor.contains(ae)));
        const phEl = container.querySelector('[class*="Placeholder"], [data-placeholder], [placeholder]')
            || el.querySelector('[class*="Placeholder"], [data-placeholder], [placeholder]');
        const placeholder = String(
            (phEl ? (phEl.getAttribute('placeholder') || phEl.getAttribute('data-placeholder') || phEl.innerText) : '') || ''
        ).replace(/\\s+/g, ' ').trim().slice(0, 80);
        const ctText = String(container.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
        const replyBannerMatch = ctText.match(/回复\\s*@[^\\n]{1,40}/);
        const replyBanner = replyBannerMatch ? replyBannerMatch[0].trim() : '';
        const inModal = Boolean(location.search && location.search.includes('modal_id='));
        const universalReady = Boolean(draftMounted && activeFocused && ['slate', 'slate_editor_kit', 'lexical', 'aria_textbox', 'textarea'].includes(editorEngine));
        return {focusClass, draftMounted, editorEngine, activeFocused, placeholder, replyBanner, inModal, universalReady};
    };

    let box = null;
    let mode = '';
    if (item) {
        const inlines = [...item.querySelectorAll('.comment-input-inner-container')].filter(isVisBox);
        if (inlines.length) {
            box = inlines[0];
            mode = 'inline';
        }
    }
    if (!box) {
        for (const cand of allInputs) {
            if (!isVisBox(cand)) continue;
            const ct = cand.closest('.comment-input-container') || cand;
            const ctTxt = String(ct.innerText || '').trim();
            const candTxt = String(cand.innerText || '').trim();
            if (/回复/.test(candTxt) || /回复\\s*@/.test(ctTxt)) {
                box = cand;
                mode = 'shared';
                break;
            }
        }
    }
    if (!box && allowNoteMain) {
        const visCands = allInputs.filter(isVisBox);
        for (const cand of visCands) {
            const st = inspectBox(cand);
            if ((st.focusClass || st.replyBanner || st.inModal || st.universalReady) && st.draftMounted && st.activeFocused) {
                box = cand;
                mode = 'note_main';
                break;
            }
        }
    }
    if (!box) {
        return {mounted: false, ready: false, focus_class: false, draft_mounted: false, active_focused: false, mode: '', placeholder: ''};
    }
    const idx = allInputs.indexOf(box);
    const st = inspectBox(box);
    const effectivePlaceholder = /回复/.test(st.placeholder) ? st.placeholder : (st.replyBanner || st.placeholder);
    const focusOk = Boolean(st.focusClass || st.replyBanner || st.inModal || st.universalReady);
    const replyModeOk = (mode === 'inline') || /回复/.test(effectivePlaceholder) || (mode === 'note_main' && focusOk && st.draftMounted && st.activeFocused);
    const r = box.getBoundingClientRect();
    const rightCt = box.querySelector('.commentInput-right-ct');
    const rr = rightCt ? rightCt.getBoundingClientRect() : null;
    return {
        mounted: true,
        idx,
        mode,
        placeholder: effectivePlaceholder,
        reply_banner: st.replyBanner,
        in_modal: st.inModal,
        editor_engine: st.editorEngine,
        reply_mode_ok: replyModeOk,
        focus_class: st.focusClass,
        draft_mounted: st.draftMounted,
        active_focused: st.activeFocused,
        ready: Boolean(replyModeOk && focusOk && st.draftMounted && st.activeFocused),
        rect: {x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right},
        right_ct_rect: rr ? {x: rr.x, y: rr.y, width: rr.width, height: rr.height, left: rr.left, right: rr.right} : null,
    };
})"""

_CHECK_INLINE_OPEN_FN = """(function(args) {
    "use strict";
    const it = document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]');
    if (!it) return false;
    const box = it.querySelector('.comment-input-inner-container');
    if (!box) return false;
    const r = box.getBoundingClientRect();
    return r.width >= args.min_w && (args.min_h ? r.height >= args.min_h : true);
})"""

_COUNT_ALL_DOM_COMMENTS_FN = """(function(args) {
    "use strict";
    const findVisList = () => {
        const lists = [...document.querySelectorAll('[data-e2e="comment-list"]')].map(el => {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return {el, r, cs, area: Math.max(0, r.width) * Math.max(0, r.height)};
        }).filter(x => x.cs.display !== 'none' && x.cs.visibility !== 'hidden' && x.r.width > 50 && x.r.height > 30);
        lists.sort((a, b) => b.area - a.area);
        return lists.length ? lists[0].el : null;
    };
    const root = (args.item_nonce && args.attr ? document.querySelector('[' + args.attr + '="' + args.item_nonce + '"]') : null)
        || findVisList();
    if (!root) return [];
    const nodes = [...root.querySelectorAll('[data-e2e="comment-item"]')].filter(n => !n.closest('.comment-input-container, .comment-input-inner-container'));
    const out = [];
    for (const n of nodes) {
        const clone = n.cloneNode(true);
        clone.querySelectorAll('[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
        const txt = String(clone.innerText || '').replace(/\\s+/g, ' ').trim();
        if (txt) out.push(txt.slice(0, 360));
    }
    return out;
})"""


def _tag_via_fn(cdp: Any, fn_decl: str, extra_args: Dict[str, Any]) -> Optional[str]:
    nonce = interact.make_target_nonce()
    ok = call_js_fn(cdp, fn_decl, args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce, **extra_args})
    return nonce if ok else None


# ---------------------------------------------------------------------------
# Page Interaction Helpers (Safety, Playback, Comments, Input Box, Composer)
# ---------------------------------------------------------------------------

def check_comment_restriction(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
) -> Dict[str, Any]:
    """Pre-submit comment restriction check combining aweme/detail XHR and visible panel DOM."""
    net.collect(cdp)
    detail_info = net.get_detail_for_aweme(aweme_id)
    try:
        raw_dom = call_js_fn(cdp, _CHECK_RESTRICTION_DOM_FN, timeout=5.0)
    except Exception:
        raw_dom = None
    dom_res = raw_dom if isinstance(raw_dom, dict) else {}
    return evaluate_comment_restriction(detail_info, dom_res)


def check_safety(cdp: CDPClient) -> Dict[str, Any]:
    return safety.check_safety(cdp)


def read_and_stop_playback(cdp: CDPClient) -> Dict[str, Any]:
    """Delegate to unified runtime 3-in-1 playback/autoplay stopper (Live Deviation 6 safe)."""
    return safety.stop_playback(cdp)


def detect_page_type(cdp: CDPClient, detail_info: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(detail_info, dict) and detail_info.get("aweme_type") == 163:
        return "article"
    res = call_js_fn(cdp, _DETECT_PAGE_TYPE_FN)
    return str(res or "video")


def expand_comment_section(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    page_type: str,
    budget: Optional[ActionBudget] = None,
) -> Dict[str, Any]:
    """
    Expand comment section safely:
      - /note/: semantic click on right-panel '评论(N)' / '评论(1.2万)' tab + trusted CDP fallback
      - /video/ & /article/: scroll to hydrate comment section if lazy
      - modal/feed: click [data-e2e="feed-comment-icon"] inside active video if drawer closed
    """
    dim_args = {"min_w": INPUT_MIN_WIDTH, "min_h": INPUT_MIN_HEIGHT, "max_h": INPUT_MAX_HEIGHT}
    if page_type == "note":
        already = call_js_fn(cdp, _NOTE_CHECK_OPEN_FN, args={**dim_args, "count_items": False}) or {}
        if already.get("has_list") and already.get("has_input"):
            return {"action": "note_already_open"}

        click_res: Dict[str, Any] = {"clicked": False, "reason": "comment_tab_not_found"}
        tab_wait = 6.0
        if budget is not None:
            rem = budget.remaining()
            if rem is not None:
                tab_wait = min(tab_wait, max(0.5, rem - 1.0))
        tab_dl = time.time() + tab_wait
        while True:
            if budget is not None:
                budget.beat("note_comment_tab", "waiting_for_tab")
            cur_open = call_js_fn(cdp, _NOTE_CHECK_OPEN_FN, args={**dim_args, "count_items": False}) or {}
            if cur_open.get("has_list") and cur_open.get("has_input"):
                return {"action": "note_already_open"}
            click_res = call_js_fn(cdp, _NOTE_CLICK_COMMENT_TAB_FN) or {}
            if click_res.get("clicked") or time.time() >= tab_dl or (budget is not None and budget.expired()):
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        if click_res.get("clicked"):
            click_ts = time.time()
            dl = click_ts + 4.5
            did_cdp_fallback = False
            while time.time() < dl:
                if budget is not None:
                    budget.beat("note_comment_tab", "waiting_for_list")
                cdp.pump_events(0.25)
                net.collect(cdp)
                vis = call_js_fn(cdp, _NOTE_CHECK_OPEN_FN, args={**dim_args, "count_items": True})
                if isinstance(vis, int) and vis >= 0:
                    click_res["visible_items"] = vis
                    break
                if not did_cdp_fallback and (time.time() - click_ts >= 0.45):
                    rect = click_res.get("rect")
                    if isinstance(rect, list) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
                        cx = round(float(rect[0]) + float(rect[2]) / 2.0, 1)
                        cy = round(float(rect[1]) + float(rect[3]) / 2.0, 1)
                        try:
                            cdp.bring_to_front()
                        except Exception:
                            pass
                        cdp.human_click(cx, cy)
                        did_cdp_fallback = True
                        click_res["cdp_click_fallback"] = True
                        click_res["cdp_click_point"] = [cx, cy]
                if budget is not None and budget.expired():
                    break
        return {"action": "note_click_comment_tab", **click_res}

    if page_type == "modal":
        opened = call_js_fn(cdp, _MODAL_OPEN_DRAWER_FN, args=dim_args) or {}
        if opened.get("clicked"):
            cdp.pump_events(1.5)
            net.collect(cdp)
        return {"action": "modal_comment_drawer", **opened}

    cdp.pump_events(0.8)
    net.collect(cdp)
    hydrated = call_js_fn(cdp, _CHECK_LIST_HYDRATED_FN)
    scrolled_for_load = False
    if not hydrated:
        sc_res = interact.scroll_to_comment_section(cdp)
        scrolled_for_load = bool(sc_res.get("scrolled"))
        dl = time.time() + 3.5
        while time.time() < dl:
            cdp.pump_events(0.25)
            net.collect(cdp)
            if call_js_fn(cdp, _CHECK_LIST_HYDRATED_FN):
                break
    return {"action": f"{page_type}_comment_section", "scrolled_for_load": scrolled_for_load}


def read_comments_snapshot(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    aweme_id: str,
    limit: int = 30,
) -> Dict[str, Any]:
    """Read comments from both passive /comment/list/ XHR and visible [data-e2e='comment-list'] DOM."""
    net.collect(cdp)
    dom_res = call_js_fn(cdp, _READ_COMMENTS_DOM_FN, args={"limit": int(limit)}) or {}

    xhr_comments: List[Dict[str, Any]] = []
    seen_cids = set()
    xhr_total: Optional[int] = None
    matched_xhr = False
    for pl in reversed(net.comment_lists):
        if pl.get("status_code") != 0:
            continue
        cs = pl.get("comments") or []
        if not cs:
            if pl.get("total") == 0:
                matched_xhr = True
                if xhr_total is None:
                    xhr_total = 0
            continue
        if aweme_id and not any(str(c.get("aweme_id", "")) == str(aweme_id) for c in cs):
            continue
        matched_xhr = True
        if xhr_total is None and isinstance(pl.get("total"), int):
            xhr_total = pl["total"]
        for c in cs:
            if aweme_id and str(c.get("aweme_id", "")) not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "")
            if cid and cid in seen_cids:
                continue
            if cid:
                seen_cids.add(cid)
            user = c.get("user") or {}
            xhr_comments.append({
                "cid": cid,
                "author": (user.get("nickname") or "").strip(),
                "text": (c.get("text") or "").strip()[:300],
                "source": "xhr",
            })
            if len(xhr_comments) >= limit:
                break

    dom_items = dom_res.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_comments, dom_items)

    audit_reliable = bool(
        matched_xhr
        or (dom_res.get("found_visible_list") and (dom_res.get("total_dom_items", 0) > 0 or dom_res.get("empty_hint")))
    )
    return {
        "xhr_total": xhr_total,
        "dom_item_count": int(dom_res.get("total_dom_items") or 0),
        "dom_visible_list": bool(dom_res.get("found_visible_list")),
        "header_count": dom_res.get("header_count"),
        "empty_hint": bool(dom_res.get("empty_hint")),
        "audit_reliable": audit_reliable,
        "xhr_count": len(xhr_comments),
        "comments": merged,
        "dom_items": dom_items,
    }


def collect_comment_input_candidates(cdp: CDPClient) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
    data = call_js_fn(cdp, _COLLECT_INPUT_CANDIDATES_FN) or {}
    return data.get("candidates") or [], data.get("viewport") or {"width": 1280.0, "height": 720.0}


def locate_and_prepare_input_box(
    cdp: CDPClient,
    expected_aweme_id: Optional[str],
) -> Dict[str, Any]:
    candidates, viewport = collect_comment_input_candidates(cdp)
    selected, rejected = select_comment_input_candidate(
        candidates, expected_aweme_id=expected_aweme_id, viewport=viewport
    )
    if not selected:
        return {
            "found": False,
            "total_candidates": len(candidates),
            "rejected": rejected,
            "viewport": viewport,
        }

    idx = int(selected["idx"])
    rect_before = selected["rect"]
    target_nonce = _tag_via_fn(cdp, _TAG_INPUT_BY_IDX_FN, {"idx": idx})
    scrolled = False
    if needs_scroll_into_view(rect_before, viewport):
        call_js_fn(
            cdp,
            _SCROLL_INPUT_BOX_FN,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx, "block": "center"},
        )
        scrolled = True
        time.sleep(0.30)

    def _measure_and_check_occlusion() -> Dict[str, Any]:
        info = call_js_fn(
            cdp,
            _MEASURE_INPUT_BOX_FN,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx},
        )
        if not info:
            return {"missing": True}
        pt = compute_safe_click_point(info["rect"], info.get("right_ct_rect"))
        occ = call_js_fn(
            cdp,
            _OCCLUSION_INPUT_BOX_FN,
            args={
                "attr": config.TARGET_TAG_ATTR,
                "nonce": target_nonce,
                "idx": idx,
                "x": pt["x"],
                "y": pt["y"],
            },
        ) or {"ok": False, "reason": "occlusion_eval_failed"}
        return {"rect": info["rect"], "right_ct_rect": info.get("right_ct_rect"), "click_point": pt, "occlusion": occ}

    measured = _measure_and_check_occlusion()
    if measured.get("missing"):
        interact.clear_element_tag(cdp, target_nonce)
        return {"found": False, "reason": "element_disappeared_after_scroll", "total_candidates": len(candidates)}

    if not (measured.get("occlusion") or {}).get("ok") and (measured.get("occlusion") or {}).get("in_header"):
        comp = interact.compensate_header_occlusion(cdp, nonce=target_nonce)
        if not comp.get("adjusted"):
            call_js_fn(
                cdp,
                _SCROLL_INPUT_BOX_FN,
                args={"attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": idx, "block": "end"},
            )
            time.sleep(0.30)
        scrolled = True
        measured = _measure_and_check_occlusion()

    r_after = measured["rect"]
    return {
        "found": True,
        "idx": idx,
        "target_nonce": target_nonce,
        "tier": selected["tier"],
        "tier_label": selected["tier_label"],
        "total_candidates": len(candidates),
        "rejected": rejected,
        "viewport": viewport,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "right_ct_rect": measured.get("right_ct_rect"),
        "click_point": measured["click_point"],
        "occlusion": measured["occlusion"],
    }


def read_draft_signals(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> Dict[str, Any]:
    """Read universal composer mount/focus/text signals (Slate/editor-kit/Lexical/ARIA/contenteditable/Draft)."""
    raw = call_js_fn(
        cdp,
        _READ_COMPOSER_SIGNALS_FN,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": int(idx)},
    )
    if isinstance(raw, dict):
        return raw
    return {
        "exists": False,
        "focus_class": False,
        "draft_mounted": False,
        "editor_mounted": False,
        "editor_engine": "none",
        "active_focused": False,
        "draft_text": "",
    }


def click_and_wait_three_signals(
    cdp: CDPClient,
    idx: int,
    click_point: Dict[str, float],
    timeout_sec: float = 1.8,
    target_nonce: Optional[str] = None,
) -> Dict[str, Any]:
    """Click left zone of input box and poll universal lazy-mount composer signals (at most 1 retry)."""
    t0 = time.time()
    cdp.bring_to_front()
    time.sleep(0.08)

    last_state: Dict[str, Any] = {}
    for attempt in (1, 2):
        if attempt == 1:
            cdp.human_click(click_point["x"], click_point["y"])
        else:
            er = last_state.get("editor_rect")
            rx = (er["x"] + min(40.0, er["width"] * 0.25)) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["x"]
            ry = (er["y"] + er["height"] / 2.0) if (er and er.get("width", 0) > 20 and er.get("height", 0) > 10) else click_point["y"]
            if target_nonce:
                re_occ = interact.check_strict_occlusion_at_point(
                    cdp, rx, ry, nonce=target_nonce, allow_parent_selector=".comment-input-container"
                )
                if not re_occ.get("ok"):
                    return {
                        "ready": False,
                        "attempts": 1,
                        "ready_ms": round((time.time() - t0) * 1000, 1),
                        "focus_class": bool(last_state.get("focus_class")),
                        "draft_mounted": bool(last_state.get("draft_mounted")),
                        "editor_engine": last_state.get("editor_engine", "none"),
                        "active_focused": bool(last_state.get("active_focused")),
                        "retry_blocked_occlusion": re_occ,
                    }
            cdp.human_click(rx, ry)

        dl = time.time() + (timeout_sec if attempt == 1 else 1.5)
        while time.time() < dl:
            time.sleep(0.10)
            last_state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
            if check_three_signals(last_state):
                return {
                    "ready": True,
                    "attempts": attempt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "focus_class": bool(last_state.get("focus_class")),
                    "draft_mounted": True,
                    "editor_engine": last_state.get("editor_engine", "unknown"),
                    "active_focused": True,
                }

    return {
        "ready": False,
        "attempts": 2,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "focus_class": bool(last_state.get("focus_class")),
        "draft_mounted": bool(last_state.get("draft_mounted")),
        "editor_engine": last_state.get("editor_engine", "none"),
        "active_focused": bool(last_state.get("active_focused")),
        "active_tag": last_state.get("active_tag", ""),
    }


def clear_draft_editor(cdp: CDPClient, idx: int, target_nonce: Optional[str] = None) -> bool:
    """Clear rich-text composer content cleanly via Ctrl+A + Backspace (with universal Selection fallback) & blur."""
    state = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    if not state.get("draft_mounted"):
        return True
    if normalize_comment_text(state.get("draft_text") or ""):
        cdp.dispatch_key("a", "KeyA", 65, modifiers=2)
        time.sleep(0.05)
        cdp.dispatch_key("Backspace", "Backspace", 8)
        time.sleep(0.15)
        state2 = read_draft_signals(cdp, idx, target_nonce=target_nonce)
        if normalize_comment_text(state2.get("draft_text") or ""):
            call_js_fn(
                cdp,
                _SELECT_ALL_COMPOSER_FN,
                args={"attr": config.TARGET_TAG_ATTR, "nonce": target_nonce, "idx": int(idx)},
            )
            time.sleep(0.05)
            cdp.dispatch_key("Backspace", "Backspace", 8)
            time.sleep(0.15)
    after = read_draft_signals(cdp, idx, target_nonce=target_nonce)
    cleared = normalize_comment_text(after.get("draft_text") or "") == ""
    try:
        call_js_fn(cdp, _BLUR_ACTIVE_FN)
    except Exception:
        pass
    return cleared


# ---------------------------------------------------------------------------
# Comment Item Discovery, Tagging & Sub-Reply Helpers
# ---------------------------------------------------------------------------

def collect_dom_comment_items_with_meta(
    cdp: CDPClient,
    include_nested: bool = True,
) -> Dict[str, Any]:
    raw = call_js_fn(cdp, _COLLECT_DOM_COMMENT_ITEMS_FN, args={"include_nested": bool(include_nested)})
    return raw if isinstance(raw, dict) else {"found_list": False, "reached_end": False, "items": []}


def _collect_xhr_comments_from_net(net: Any, aweme_id: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    lists = list(getattr(net, "comment_lists", []) or []) + list(getattr(net, "reply_lists", []) or [])
    for pl in lists:
        if not isinstance(pl, dict) or pl.get("status_code") != 0:
            continue
        for c in pl.get("comments") or []:
            if aweme_id and str(c.get("aweme_id") or "") not in ("", str(aweme_id)):
                continue
            cid = str(c.get("cid") or "").strip()
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            user = c.get("user") or {}
            out.append({
                "cid": cid,
                "author": (user.get("nickname") or "").strip(),
                "text": (c.get("text") or "").strip()[:300],
                "user_digged": c.get("user_digged"),
                "digg_count": c.get("digg_count"),
                "reply_id": str(c.get("reply_id") or "").strip(),
                "reply_to_reply_id": str(c.get("reply_to_reply_id") or "").strip(),
                "source": "xhr",
            })
    return out


def _enrich_dom_items_with_xhr(
    dom_items: List[Dict[str, Any]],
    xhr_comments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    by_cid = {c["cid"]: c for c in xhr_comments if c.get("cid")}
    enriched: List[Dict[str, Any]] = []
    for d in dom_items:
        item = dict(d)
        matched_x = by_cid.get(item.get("cid", "")) if item.get("cid") else None
        if not matched_x:
            da_norm = normalize_comment_text(item.get("author") or "").lower()
            dt_norm = normalize_comment_text(item.get("text") or "")
            for x in xhr_comments:
                xa_norm = normalize_comment_text(x.get("author") or "").lower()
                xt_norm = normalize_comment_text(x.get("text") or "")
                author_ok = bool(da_norm and xa_norm and (da_norm == xa_norm or da_norm in xa_norm or xa_norm in da_norm))
                if author_ok and _comment_text_matches(xt_norm, dt_norm):
                    matched_x = x
                    break
        if matched_x:
            if not item.get("cid") and matched_x.get("cid"):
                item["cid"] = matched_x["cid"]
            if matched_x.get("user_digged") is not None:
                item["user_digged"] = matched_x["user_digged"]
            if matched_x.get("digg_count") is not None:
                item["digg_count"] = matched_x["digg_count"]
            item["xhr_match"] = matched_x
        enriched.append(item)
    return enriched


def scroll_visible_comment_list(
    cdp: CDPClient,
    delta_y: int = 620,
) -> Dict[str, Any]:
    """Scroll exact visible [data-e2e='comment-list'] container with wheel + scrollTop+Event('scroll') fallback."""
    list_nonce = _tag_via_fn(cdp, _TAG_VISIBLE_COMMENT_LIST_FN, {})
    try:
        sel = f'[{config.TARGET_TAG_ATTR}="{list_nonce}"]' if list_nonce else '[data-e2e="comment-list"]'
        sres = interact.human_scroll(cdp, delta_y=delta_y, target_selector=sel)
        if not isinstance(sres, dict):
            sres = {"moved": False, "reached_edge": False}
        if not sres.get("moved"):
            try:
                fb = call_js_fn(
                    cdp,
                    _SCROLLTOP_FALLBACK_FN,
                    args={"attr": config.TARGET_TAG_ATTR, "nonce": list_nonce, "delta_y": int(delta_y)},
                )
            except Exception:
                fb = None
            if isinstance(fb, dict):
                sres = dict(sres)
                if fb.get("moved"):
                    sres["moved"] = True
                    sres["reached_edge"] = bool(fb.get("reached_edge"))
                    sres["scroll_top_before"] = fb.get("top_before")
                    sres["scroll_top_after"] = fb.get("top")
                    sres["fallback"] = "scrollTop"
                elif fb.get("reached_edge"):
                    sres["reached_edge"] = True
        return sres
    finally:
        if list_nonce:
            interact.clear_element_tag(cdp, list_nonce)


def scroll_and_find_comment_item(
    cdp: CDPClient,
    net: Any,
    aweme_id: str,
    query: str,
    max_scrolls: int = 18,
    budget: Optional[ActionBudget] = None,
    page_type: str = "",
) -> Dict[str, Any]:
    """Locate & tag target [data-e2e='comment-item'], scrolling visible list with self-heal & edge-tick tolerance."""
    checked_count = 0
    timed_out = False
    stalled_edge_ticks = 0
    steps_taken = 0
    retried_open_panel = False
    for step in range(max_scrolls + 1):
        steps_taken = step
        if budget is not None:
            budget.beat("comment_search", f"step={step}/{max_scrolls} checked={checked_count}")
            if step > 0 and budget.expired():
                timed_out = True
                break
        net.collect(cdp)
        dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
        if not dom_snap.get("found_list") and checked_count == 0:
            if not retried_open_panel and (page_type in ("", "note", "modal")):
                retried_open_panel = True
                expand_comment_section(cdp, net, page_type or "note", budget=budget)
                cdp.pump_events(0.35)
                net.collect(cdp)
                dom_snap = collect_dom_comment_items_with_meta(cdp, include_nested=True)
            if not dom_snap.get("found_list"):
                return {
                    "found": False,
                    "timed_out": False,
                    "target_comment": None,
                    "xhr_comment": None,
                    "item_nonce": None,
                    "scroll_steps": step,
                    "checked_count": 0,
                    "reason": "comment_list_not_visible",
                }
        xhr_comments = _collect_xhr_comments_from_net(net, aweme_id)
        enriched = _enrich_dom_items_with_xhr(dom_snap.get("items") or [], xhr_comments)
        prev_checked = checked_count
        checked_count = max(checked_count, len(enriched))
        if len(enriched) > prev_checked:
            stalled_edge_ticks = 0

        matched = select_reply_target_comment(enriched, query)
        if not matched and xhr_comments:
            xhr_hit = select_reply_target_comment(xhr_comments, query)
            if xhr_hit:
                xa = normalize_comment_text(xhr_hit.get("author") or "").lower()
                xt = normalize_comment_text(xhr_hit.get("text") or "")
                for d in enriched:
                    da_n = normalize_comment_text(d.get("author") or "").lower()
                    dt_n = normalize_comment_text(d.get("text") or "")
                    if da_n and xa and (da_n == xa or da_n in xa or xa in da_n) and _comment_text_matches(dt_n, xt):
                        matched = dict(d)
                        if not matched.get("cid") and xhr_hit.get("cid"):
                            matched["cid"] = xhr_hit["cid"]
                        if matched.get("user_digged") is None and xhr_hit.get("user_digged") is not None:
                            matched["user_digged"] = xhr_hit["user_digged"]
                        matched["xhr_match"] = xhr_hit
                        break

        if matched is not None:
            dom_idx = int(matched["dom_idx"])
            item_nonce = _tag_via_fn(cdp, _TAG_VISIBLE_COMMENT_LIST_FN, {"dom_idx": dom_idx})
            if item_nonce:
                return {
                    "found": True,
                    "target_comment": {
                        "cid": str(matched.get("cid") or ""),
                        "author": str(matched.get("author") or ""),
                        "text": str(matched.get("text") or "")[:200],
                        "is_nested": bool(matched.get("is_nested")),
                        "user_digged": matched.get("user_digged"),
                        "is_digged": matched.get("is_digged"),
                        "digg_count": matched.get("digg_count"),
                        "dom_idx": dom_idx,
                        "source": str(matched.get("source") or "dom"),
                    },
                    "xhr_comment": matched.get("xhr_match"),
                    "item_nonce": item_nonce,
                    "scroll_steps": step,
                    "checked_count": checked_count,
                }

        if dom_snap.get("reached_end") or step >= max_scrolls:
            break

        sc = scroll_visible_comment_list(cdp, delta_y=620)
        cdp.pump_events(0.55 if (not sc.get("moved") and sc.get("reached_edge")) else 0.45)
        net.collect(cdp)
        if sc.get("moved"):
            stalled_edge_ticks = 0
        elif sc.get("reached_edge"):
            stalled_edge_ticks += 1
            if stalled_edge_ticks >= 2:
                break

    return {
        "found": False,
        "timed_out": timed_out,
        "target_comment": None,
        "xhr_comment": None,
        "item_nonce": None,
        "scroll_steps": steps_taken,
        "checked_count": checked_count,
        "reason": "timeout_exceeded" if timed_out else "comment_item_not_found",
    }


def read_thread_replies_for_item(
    cdp: CDPClient,
    net: CommentNetworkCapture,
    item_nonce: str,
    target_cid: str,
) -> Dict[str, Any]:
    """Read existing sub-replies belonging specifically to the target comment thread (for scoped dedupe)."""
    net.collect(cdp)
    xhr_replies = net.get_replies_for_cid(target_cid) if target_cid else []
    raw = call_js_fn(
        cdp,
        _READ_THREAD_REPLIES_FN,
        args={"attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce},
    )
    dom_info = raw if isinstance(raw, dict) else {"exists": False, "collapsed_expand_btn": False, "items": []}
    dom_items = dom_info.get("items") or []
    merged = _merge_xhr_and_dom_comments(xhr_replies, dom_items)
    audit_reliable = bool(dom_info.get("exists") and (not dom_info.get("collapsed_expand_btn") or len(xhr_replies) > 0))
    return {
        "replies": merged,
        "dom_items": dom_items,
        "xhr_count": len(xhr_replies),
        "collapsed_expand_btn": bool(dom_info.get("collapsed_expand_btn")),
        "audit_reliable": audit_reliable,
    }


def locate_and_prepare_reply_button(
    cdp: CDPClient,
    item_nonce: str,
) -> Dict[str, Any]:
    """Locate & tag the comment item's own '回复' button, scroll into view, check occlusion + header comp."""
    btn_nonce = interact.make_target_nonce()
    ok = call_js_fn(
        cdp,
        _TAG_REPLY_BTN_FN,
        args={"attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "btn_nonce": btn_nonce},
    )
    if not ok:
        return {"found": False, "reason": "reply_button_not_found_in_comment_item"}

    rect_info = call_js_fn(
        cdp,
        _MEASURE_TAGGED_RECT_FN,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "include_viewport": True},
    )
    if not isinstance(rect_info, dict) or not rect_info.get("rect"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_rect_missing"}

    vp = rect_info["viewport"]
    rect_before = rect_info["rect"]
    scrolled = False
    if needs_scroll_into_view(rect_before, vp):
        call_js_fn(cdp, _SCROLL_TAGGED_EL_FN, args={"attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "center"})
        scrolled = True
        time.sleep(0.30)

    def _measure_and_occ() -> Dict[str, Any]:
        r = call_js_fn(
            cdp,
            _MEASURE_TAGGED_RECT_FN,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "include_viewport": False},
        )
        if not isinstance(r, dict) or r.get("width", 0) <= 0 or r.get("height", 0) <= 0:
            return {"missing": True}
        pt = {"x": round(float(r["x"]) + float(r["width"]) / 2.0, 1), "y": round(float(r["y"]) + float(r["height"]) / 2.0, 1)}
        occ = interact.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=btn_nonce)
        return {"rect": r, "click_point": pt, "occlusion": occ}

    m = _measure_and_occ()
    if m.get("missing"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    occ_cur = m.get("occlusion") or {}
    if not occ_cur.get("ok") and not occ_cur.get("hit_is_login_or_captcha"):
        if occ_cur.get("in_header"):
            comp = interact.compensate_header_occlusion(cdp, nonce=btn_nonce)
            if not comp.get("adjusted"):
                call_js_fn(cdp, _SCROLL_TAGGED_EL_FN, args={"attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "end"})
                time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()
        elif not scrolled:
            call_js_fn(cdp, _SCROLL_TAGGED_EL_FN, args={"attr": config.TARGET_TAG_ATTR, "nonce": btn_nonce, "block": "center"})
            time.sleep(0.30)
            scrolled = True
            m = _measure_and_occ()

    if m.get("missing"):
        interact.clear_element_tag(cdp, btn_nonce)
        return {"found": False, "reason": "reply_button_disappeared_after_scroll"}

    r_after = m["rect"]
    return {
        "found": True,
        "btn_nonce": btn_nonce,
        "scrolled": scrolled,
        "rect_before": [round(rect_before["x"], 1), round(rect_before["y"], 1), round(rect_before["width"], 1), round(rect_before["height"], 1)],
        "rect_after": [round(r_after["x"], 1), round(r_after["y"], 1), round(r_after["width"], 1), round(r_after["height"], 1)],
        "click_point": m["click_point"],
        "occlusion": m["occlusion"],
    }


def click_reply_and_wait_composer(
    cdp: CDPClient,
    item_nonce: str,
    reply_btn_loc: Dict[str, Any],
    target_author: str = "",
    timeout_sec: float = 2.5,
    page_type: str = "video",
) -> Dict[str, Any]:
    """
    Click the comment's '回复' button and wait for the reply composer (3-priority: inline / shared / note_main)
    with universal Slate/editor-kit/Lexical/ARIA/Draft support.
    """
    t0 = time.time()
    cdp.bring_to_front()
    try:
        call_js_fn(cdp, _BLUR_ACTIVE_FN)
    except Exception:
        pass
    time.sleep(0.08)
    pt = reply_btn_loc["click_point"]
    cdp.human_click(pt["x"], pt["y"])

    allow_note_main = page_type in ("note", "modal")
    dl = time.time() + timeout_sec
    last_probe: Dict[str, Any] = {}
    while time.time() < dl:
        time.sleep(0.12)
        raw = call_js_fn(
            cdp,
            _PROBE_REPLY_COMPOSER_FN,
            args={
                "attr": config.TARGET_TAG_ATTR,
                "item_nonce": item_nonce,
                "allow_note_main": allow_note_main,
                "min_w": INPUT_MIN_WIDTH,
                "min_h": INPUT_MIN_HEIGHT,
                "max_h": INPUT_MAX_HEIGHT,
            },
        )
        if isinstance(raw, dict):
            last_probe = raw
            if raw.get("mounted") and not raw.get("active_focused") and raw.get("rect") and (time.time() - t0) > 0.6:
                pt_in = compute_safe_click_point(raw["rect"], raw.get("right_ct_rect"))
                cdp.human_click(pt_in["x"], pt_in["y"])
            if raw.get("ready"):
                idx = int(raw["idx"])
                tag_args = {"idx": idx}
                if raw.get("mode") == "inline":
                    tag_args["item_nonce"] = item_nonce
                in_nonce = _tag_via_fn(cdp, _TAG_INPUT_BY_IDX_FN, tag_args)
                return {
                    **raw,
                    "target_nonce": in_nonce,
                    "click_point": compute_safe_click_point(raw["rect"], raw.get("right_ct_rect")) if raw.get("rect") else pt,
                    "ready_ms": round((time.time() - t0) * 1000, 1),
                    "target_author": target_author,
                }

    return {
        **last_probe,
        "ready": False,
        "ready_ms": round((time.time() - t0) * 1000, 1),
        "target_author": target_author,
    }


def close_reply_composer_cleanly(
    cdp: CDPClient,
    input_idx: int,
    input_nonce: Optional[str] = None,
    item_nonce: Optional[str] = None,
    reply_btn_nonce: Optional[str] = None,
    reply_mode: str = "",
) -> Dict[str, Any]:
    """Dry-run cleanup for reply composer (skips Escape on modal non-inline; never re-clicks '回复' on note_main)."""
    cleared = clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
    in_modal = False
    try:
        in_modal = bool(cdp.eval_js("Boolean(location.search && location.search.includes('modal_id='))"))
    except Exception:
        in_modal = False
    if not (in_modal and reply_mode != "inline"):
        try:
            cdp.dispatch_key("Escape", "Escape", 27)
            time.sleep(0.10)
        except Exception:
            pass
    closed = True
    if item_nonce and reply_mode != "note_main":
        still_open = bool(
            call_js_fn(
                cdp,
                _CHECK_INLINE_OPEN_FN,
                args={"attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "min_w": INPUT_MIN_WIDTH, "min_h": INPUT_MIN_HEIGHT},
            )
        )
        if still_open and reply_btn_nonce:
            btn_rect = call_js_fn(
                cdp,
                _MEASURE_TAGGED_RECT_FN,
                args={"attr": config.TARGET_TAG_ATTR, "nonce": reply_btn_nonce, "include_viewport": False},
            )
            if isinstance(btn_rect, dict) and btn_rect.get("width", 0) > 8 and btn_rect.get("height", 0) > 8:
                bx = float(btn_rect["x"]) + float(btn_rect["width"]) / 2.0
                by = float(btn_rect["y"]) + float(btn_rect["height"]) / 2.0
                occ = interact.check_strict_occlusion_at_point(cdp, bx, by, nonce=reply_btn_nonce)
                if occ.get("ok"):
                    cdp.human_click(bx, by)
                    time.sleep(0.15)
            still_open = bool(
                call_js_fn(
                    cdp,
                    _CHECK_INLINE_OPEN_FN,
                    args={"attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce, "min_w": INPUT_MIN_WIDTH, "min_h": 0},
                )
            )
        closed = not still_open
    return {"cleared": cleared, "closed": closed}


def count_matching_all_dom_comments(
    cdp: CDPClient,
    target_text: str,
    item_nonce: Optional[str] = None,
) -> int:
    raw = call_js_fn(
        cdp,
        _COUNT_ALL_DOM_COMMENTS_FN,
        args={"attr": config.TARGET_TAG_ATTR, "item_nonce": item_nonce or ""},
    )
    if not isinstance(raw, list):
        return 0
    return sum(1 for t in raw if _comment_text_matches(str(t), target_text))


__all__ = [
    "check_comment_restriction",
    "check_safety",
    "read_and_stop_playback",
    "detect_page_type",
    "expand_comment_section",
    "read_comments_snapshot",
    "collect_comment_input_candidates",
    "locate_and_prepare_input_box",
    "read_draft_signals",
    "click_and_wait_three_signals",
    "clear_draft_editor",
    "collect_dom_comment_items_with_meta",
    "_collect_xhr_comments_from_net",
    "_enrich_dom_items_with_xhr",
    "scroll_visible_comment_list",
    "scroll_and_find_comment_item",
    "read_thread_replies_for_item",
    "locate_and_prepare_reply_button",
    "click_reply_and_wait_composer",
    "close_reply_composer_cleanly",
    "count_matching_all_dom_comments",
]
