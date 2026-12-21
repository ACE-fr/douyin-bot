#!/opt/seestars/venv/bin/python
"""
douyin_chat.py — 抖音网页版 /chat 私聊与群聊增强模块

提供：
  1. read-chat "<会话名>" [--limit 15]：只读提取指定私聊/群聊的最近消息、发送者、引用原文、
     精确 msg_id（React Fiber serverId）以及分享卡片里的作品 URL / aweme_id。
  2. 单条消息引用回复（--quote <msg_id|文本片段|last|last_other>）：私聊与群聊通用，
     精准定位气泡 → 右键弹操作菜单 → 点“回复” → 校验 .MsgInputReferenceref_box 引用栏挂载。
  3. 群聊艾特人（--mention "昵称"，可重复多次）：向 .messageEditorinputArea 输入 @ →
     等待 .MsgInputMentionmentionContainer 弹出 → 语义匹配并点击 .MentionMentionItemcontainer →
     校验真实 mention chip 插入（不会变成纯文本假艾特或重复艾特）。
  4. dry-run 后自动清理引用栏（点删除引用回复图标）与输入框草稿，绝不留脏状态。
"""
from __future__ import annotations

import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402


# ---------------------------------------------------------------------------
# Pure Helpers (Testable Offline)
# ---------------------------------------------------------------------------

def build_share_work_info(parsed_content: Any) -> Optional[Dict[str, Any]]:
    """Parse Douyin IM share-aweme message JSON (type 77) into structured work info."""
    if isinstance(parsed_content, str):
        try:
            parsed_content = json.loads(parsed_content)
        except Exception:
            return None
    if not isinstance(parsed_content, dict):
        return None
    item_id = str(
        parsed_content.get("itemId")
        or parsed_content.get("aweme_id")
        or parsed_content.get("awemeId")
        or ""
    ).strip()
    if not re.fullmatch(r"\d{15,22}", item_id):
        return None
    aweme_type = parsed_content.get("awemeType")
    if aweme_type is None:
        aweme_type = parsed_content.get("aweme_type")
    is_note = (aweme_type == 68) or bool(parsed_content.get("image_count") and int(parsed_content.get("image_count") or 0) > 0)
    work_type = "note" if is_note else "video"
    return {
        "aweme_id": item_id,
        "type": work_type,
        "url": f"https://www.douyin.com/{work_type}/{item_id}",
        "author": str(parsed_content.get("content_name") or "").strip(),
        "title": str(parsed_content.get("content_title") or "").strip()[:160],
        "image_count": int(parsed_content.get("image_count") or 0) or None,
    }


def extract_urls_from_text(text: str) -> List[Dict[str, Any]]:
    """Extract Douyin work URLs / aweme_ids mentioned in plain chat text."""
    if not text:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for m in re.finditer(r"https?://(?:www\.|m\.)?douyin\.com/(video|note|slides)/(\d{15,22})", text):
        kind = "note" if m.group(1) in ("note", "slides") else "video"
        aid = m.group(2)
        if aid not in seen:
            seen.add(aid)
            out.append({"aweme_id": aid, "type": kind, "url": f"https://www.douyin.com/{kind}/{aid}"})
    for m in re.finditer(r"https?://v\.douyin\.com/[A-Za-z0-9_-]+/?", text):
        u = m.group(0)
        if u not in seen:
            seen.add(u)
            out.append({"aweme_id": None, "type": "short_url", "url": u})
    return out


def select_mention_candidate(
    items: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Match a group @mention candidate cleanly:
      1. Exact trimmed match (case-insensitive)
      2. Prefix match (case-insensitive)
      3. Substring match (case-insensitive)
    """
    q = (query or "").strip().lstrip("@").strip()
    if not q or not items:
        return None
    ql = q.lower()

    for it in items:
        name = str(it.get("name") or "").strip()
        if name.lower() == ql:
            return it
    for it in items:
        name = str(it.get("name") or "").strip()
        if name.lower().startswith(ql):
            return it
    for it in items:
        name = str(it.get("name") or "").strip()
        if ql in name.lower():
            return it
    return None


def select_quote_message_candidate(
    messages: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Select a target message for quote-reply from chronological messages (oldest -> newest).
    Supports:
      - 'last': latest message in chat
      - 'last_other': latest message NOT sent by self
      - 15..22 digit msg_id (exact serverId match)
      - 'sender:text' or plain text substring (picks newest matching message)
    """
    q = (query or "").strip()
    if not q or not messages:
        return None
    if q.lower() == "last":
        return messages[-1]
    if q.lower() in ("last_other", "latest_other"):
        for m in reversed(messages):
            if not m.get("is_from_me"):
                return m
        return None
    if re.fullmatch(r"\d{15,22}", q):
        for m in reversed(messages):
            if str(m.get("msg_id") or "") == q:
                return m
        return None

    ql = q.lower()
    # Support "sender:snippet" syntax
    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        s_part, t_part = q.split(sep, 1)
        sp = s_part.strip().lower()
        tp = t_part.strip().lower()
        if sp and tp:
            for m in reversed(messages):
                sender = str(m.get("sender") or "").lower()
                hay = (str(m.get("text") or "") + " " + str((m.get("share") or {}).get("title") or "") + " " + str((m.get("share") or {}).get("author") or "")).lower()
                if sp in sender and tp in hay:
                    return m

    for m in reversed(messages):
        hay = " ".join([
            str(m.get("sender") or ""),
            str(m.get("text") or ""),
            str((m.get("share") or {}).get("title") or ""),
            str((m.get("share") or {}).get("author") or ""),
            str((m.get("share") or {}).get("aweme_id") or ""),
        ]).lower()
        if ql in hay:
            return m
    return None


# ---------------------------------------------------------------------------
# Live /chat DOM Operations
# ---------------------------------------------------------------------------

def ensure_conversation_open(cdp: Any, chat_name: str) -> Dict[str, Any]:
    """Ensure the specified conversation is open on the /chat tab."""
    cur_title = str(cdp.eval_js("document.title || ''") or "").strip()
    has_list = bool(cdp.eval_js("Boolean(document.querySelector('.messageMessageListlist'))"))
    if cur_title == chat_name and has_list:
        return {"ok": True, "already_open": True, "title": cur_title}

    chat_json = json.dumps(chat_name)
    pt = cdp.eval_js(f"""(() => {{
        const vw = window.innerWidth, vh = window.innerHeight;
        const els = [...document.querySelectorAll("div,span,p,li")].filter(e => {{
            const cs = getComputedStyle(e);
            if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
            const t = (e.innerText || "").trim();
            const r = e.getBoundingClientRect();
            return t === {chat_json} && r.width > 10 && r.height > 10 && r.left < 360 && r.top >= 0 && r.bottom <= vh;
        }});
        if (!els.length) return null;
        // Prefer deepest leaf element inside left conversation list
        els.sort((a, b) => a.children.length - b.children.length);
        const r = els[0].getBoundingClientRect();
        return {{x: r.x + r.width / 2, y: r.y + r.height / 2}};
    }})()""")
    if not pt:
        return {"ok": False, "error": f"chat_not_visible:{chat_name}"}

    if hasattr(cdp, "human_click"):
        cdp.human_click(pt["x"], pt["y"])
    else:
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})

    dl = time.time() + 4.0
    while time.time() < dl:
        time.sleep(0.20)
        st = cdp.eval_js("""(() => ({
            title: (document.title || '').trim(),
            has_list: Boolean(document.querySelector('.messageMessageListlist')),
            msg_count: document.querySelectorAll('.messageMessageBoxmessageBox').length,
        }))()""") or {}
        if st.get("has_list") and (st.get("title") == chat_name or st.get("msg_count", 0) > 0):
            time.sleep(0.25)
            return {"ok": True, "already_open": False, "title": st.get("title")}
    return {"ok": False, "error": f"chat_open_timeout:{chat_name}"}


def collect_chat_messages(cdp: Any, chat_name: str, limit: int = 15) -> Dict[str, Any]:
    """Read structured messages from the currently open conversation (chronological: oldest -> newest)."""
    raw = cdp.eval_js(f"""(() => {{
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const list = document.querySelector('.messageMessageListlist');
        if (!list) return {{ok: false, error: 'message_list_not_found'}};
        const isGroup = Boolean(document.querySelector('#semiTabannouncement, #semiTabPanelannouncement, .MessageBoxMessageTitleroleTag, [class*="groupTabPane"]'));
        const boxes = [...list.querySelectorAll('.messageMessageBoxmessageBox')];
        // Note: .messageMessageListlist uses flex-direction: column-reverse, so boxes[0] is newest!
        const items = [];
        for (let i = 0; i < boxes.length; i++) {{
            const box = boxes[i];
            const r = box.getBoundingClientRect();
            const shareEl = box.querySelector('.MessageItemShareAwemecontainer');
            const emojiEl = box.querySelector('.MessageItemEmojiemojiBox');
            const activeArea = box.querySelector('.MessageBoxContentactiveClickArea');
            const bubbleEl = box.querySelector('.MessageItemTextbubbleContent');
            const refEl = box.querySelector('.MessageBoxRefContainerrefContainer');
            const timeEl = box.querySelector('.MessageBoxTimetimeLayout');
            const nameEl = box.querySelector('.MessageBoxMessageTitleavatarName');

            let fiberMsg = null;
            const probeTarget = shareEl || activeArea || box;
            try {{
                const fk = Object.keys(probeTarget).find(k => k.startsWith('__reactFiber'));
                let f = fk ? probeTarget[fk] : null;
                for (let d = 0; d < 18 && f; d++, f = f.return) {{
                    const p = f.memoizedProps || {{}};
                    const m = p.message || p.msg;
                    if (m && typeof m === 'object' && (m.serverId || m.server_id || m.type !== undefined || m.content !== undefined)) {{
                        let parsed = m.parsedContent || null;
                        if (!parsed && typeof m.content === 'string') {{
                            try {{ parsed = JSON.parse(m.content); }} catch(_) {{}}
                        }}
                        fiberMsg = {{
                            serverId: String(m.serverId || m.server_id || m.msgId || ''),
                            type: m.type !== undefined ? m.type : null,
                            senderId: String(m.sender || ''),
                            isFromMe: typeof m.isFromMe === 'boolean' ? m.isFromMe : (typeof m.isMyMessage === 'boolean' ? m.isMyMessage : null),
                            parsedContent: parsed && typeof parsed === 'object' ? {{
                                text: parsed.text ? safe(parsed.text, 500) : null,
                                itemId: parsed.itemId || parsed.aweme_id || null,
                                awemeType: parsed.awemeType !== undefined ? parsed.awemeType : null,
                                content_name: parsed.content_name ? safe(parsed.content_name, 80) : null,
                                content_title: parsed.content_title ? safe(parsed.content_title, 200) : null,
                                image_count: parsed.image_count || null,
                            }} : null,
                        }};
                        break;
                    }}
                }}
            }} catch (_) {{}}

            const isFromMeClass = Boolean(
                box.querySelector('[class*="isFromMe"]')
                || (box.className && String(box.className).includes('isFromMe'))
            );
            const isFromMe = (fiberMsg && fiberMsg.isFromMe !== null) ? fiberMsg.isFromMe : isFromMeClass;
            const senderDom = nameEl ? safe((nameEl.innerText || '').trim(), 60) : '';
            const textDom = bubbleEl ? safe((bubbleEl.innerText || '').trim(), 500) : '';
            const textFiber = (fiberMsg && fiberMsg.parsedContent && fiberMsg.parsedContent.text) ? fiberMsg.parsedContent.text : '';
            const quotedDom = refEl ? (() => {{
                const clone = refEl.cloneNode(true);
                clone.querySelectorAll('.MessageItemTextcontainer, .MessageItemTextbubbleContent').forEach(n => n.remove());
                return safe((clone.innerText || '').trim(), 200);
            }})() : '';
            const timeDom = timeEl ? safe((timeEl.innerText || '').trim(), 40) : '';
            let kind = 'text';
            if (shareEl || (fiberMsg && fiberMsg.type === 77)) kind = 'share_aweme';
            else if (emojiEl) kind = 'emoji';
            else if (!textDom && !textFiber) kind = 'other';

            items.push({{
                box_idx: i,
                y: Math.round(r.y),
                msg_id: (fiberMsg && fiberMsg.serverId) || '',
                msg_type: fiberMsg ? fiberMsg.type : null,
                sender: senderDom || (isFromMe ? '我' : ''),
                sender_id: (fiberMsg && fiberMsg.senderId) || '',
                is_from_me: isFromMe,
                time: timeDom,
                kind,
                text: textDom || textFiber || (kind === 'other' ? safe((activeArea ? activeArea.innerText : '').trim(), 160) : ''),
                quoted: quotedDom || NonePlaceholder,
                parsed_content: fiberMsg ? fiberMsg.parsedContent : null,
            }});
        }}
        return {{
            ok: true,
            title: safe((document.title || '').trim(), 80),
            is_group: isGroup,
            total_dom_boxes: boxes.length,
            items,
        }};
    }})()""".replace("NonePlaceholder", "null"))

    if not raw or not raw.get("ok"):
        return raw or {"ok": False, "error": "collect_messages_failed"}

    # boxes[0] is newest; slice latest `limit` then reverse to chronological oldest -> newest
    raw_items = list(raw.get("items") or [])[: max(1, int(limit))]
    raw_items.reverse()

    messages: List[Dict[str, Any]] = []
    shared_works: List[Dict[str, Any]] = []
    seen_aweme = set()

    for it in raw_items:
        sender = it.get("sender") or (chat_name if not it.get("is_from_me") else "我")
        share = build_share_work_info(it.get("parsed_content"))
        text_urls = extract_urls_from_text(it.get("text") or "")

        entry: Dict[str, Any] = {
            "box_idx": it["box_idx"],
            "msg_id": it.get("msg_id") or "",
            "sender": sender,
            "is_from_me": bool(it.get("is_from_me")),
            "time": it.get("time") or "",
            "kind": it.get("kind") or "text",
            "text": it.get("text") or "",
        }
        if it.get("quoted"):
            entry["quoted"] = it["quoted"]
        if share:
            entry["share"] = share
            if share["aweme_id"] not in seen_aweme:
                seen_aweme.add(share["aweme_id"])
                shared_works.append(share)
        if text_urls:
            entry["links"] = text_urls
            for u in text_urls:
                key = u.get("aweme_id") or u.get("url")
                if key and key not in seen_aweme:
                    seen_aweme.add(key)
                    shared_works.append(u)
        messages.append(entry)

    return {
        "ok": True,
        "chat": chat_name,
        "title": raw.get("title") or chat_name,
        "is_group": bool(raw.get("is_group")),
        "total_dom_boxes": int(raw.get("total_dom_boxes") or len(messages)),
        "count": len(messages),
        "shared_works": shared_works,
        "messages": messages,
    }


def read_quote_bar(cdp: Any) -> Dict[str, Any]:
    return cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const box = document.querySelector('.MsgInputReferenceref_box');
        if (!box) return {active: false, text: ''};
        const r = box.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return {active: false, text: ''};
        const content = box.querySelector('.MsgInputReferencecontent');
        return {
            active: true,
            text: safe((content ? content.innerText : box.innerText || '').trim(), 160),
        };
    })()""") or {"active": False, "text": ""}


def clear_quote_bar(cdp: Any) -> bool:
    """Close .MsgInputReferenceref_box cleanly via its close icon."""
    pt = cdp.eval_js("""(() => {
        const btn = document.querySelector('.MsgInputReferenceref_box .MsgInputReferenceclose, .MsgInputReferenceref_box svg[data-apm-action="删除引用回复"]');
        if (!btn) return null;
        const r = btn.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return null;
        return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    })()""")
    if not pt:
        return not read_quote_bar(cdp).get("active")
    if hasattr(cdp, "human_click"):
        cdp.human_click(pt["x"], pt["y"])
    else:
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
    time.sleep(0.25)
    return not read_quote_bar(cdp).get("active")


def clear_chat_composer(cdp: Any) -> bool:
    """Clear .messageEditorinputArea completely (including @mention chips)."""
    try:
        cdp.eval_js("""(() => {
            const ed = document.querySelector('.messageEditorinputArea[contenteditable="true"]');
            if (ed) ed.focus();
            return Boolean(ed);
        })()""")
        time.sleep(0.05)
        for _ in range(2):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            time.sleep(0.04)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            time.sleep(0.12)
            rem = cdp.eval_js("""(document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\\u200b/g, '').trim()""")
            if not rem:
                return True
        return False
    except Exception:
        return False


def quote_message_in_open_chat(cdp: Any, chat_name: str, quote_query: str) -> Dict[str, Any]:
    """
    Locate target message in the currently open DM or group chat, right-click its bubble,
    click "回复" in .MessageOperatePopWindowwrapper, and verify .MsgInputReferenceref_box mounted.
    """
    # Clear any stale quote preview bar first
    if read_quote_bar(cdp).get("active"):
        clear_quote_bar(cdp)

    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], quote_query)
    if not target:
        return {
            "ok": False,
            "error": f"quote_target_not_found:{quote_query}",
            "checked_messages": len(collected["messages"]),
        }

    box_idx = int(target["box_idx"])
    # Tag the target .messageMessageBoxmessageBox to prevent DOM index drift
    nonce = cdpmod.tag_element_by_js(
        cdp, f"[...document.querySelectorAll('.messageMessageListlist .messageMessageBoxmessageBox')][{box_idx}]"
    )
    if not nonce:
        return {"ok": False, "error": "quote_box_disappeared"}

    try:
        # Scroll bubble into safe middle of message list and measure .MessageBoxContentactiveClickArea
        pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={nonce}]');
            if (!box) return null;
            const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
            area.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        if not pt:
            return {"ok": False, "error": "quote_scroll_failed"}
        time.sleep(0.30)

        area_pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={nonce}]');
            if (!box) return null;
            const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
            const r = area.getBoundingClientRect();
            if (r.width <= 4 || r.height <= 4) return null;
            const cx = Math.max(r.left + 12, Math.min(r.right - 12, r.x + r.width / 2));
            const cy = Math.max(120, Math.min(600, r.y + r.height / 2));
            return {{x: +(cx.toFixed(1)), y: +(cy.toFixed(1)), rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]}};
        }})()""")
        if not area_pt:
            return {"ok": False, "error": "quote_area_not_visible"}

        # Right-click the message bubble to open .MessageOperatePopWindowwrapper
        cdp.bring_to_front()
        time.sleep(0.06)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": area_pt["x"], "y": area_pt["y"]})
        time.sleep(0.05)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})

        # Wait for .MessageOperatePopWindowwrapper -> "回复" button
        reply_btn = None
        dl = time.time() + 1.8
        while time.time() < dl:
            time.sleep(0.10)
            reply_btn = cdp.eval_js("""(() => {
                const items = [...document.querySelectorAll('.MessageOperatePopWindowwrapper .MessageOperatePopBodybuttonItem')];
                const btn = items.find(el => (el.innerText || '').trim() === '回复');
                if (!btn) return null;
                const r = btn.getBoundingClientRect();
                if (r.width <= 4 || r.height <= 4) return null;
                return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
            })()""")
            if reply_btn:
                break

        if not reply_btn:
            # Dismiss menu if any
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            return {"ok": False, "error": "quote_reply_menu_not_found"}

        # Click "回复"
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": reply_btn["x"], "y": reply_btn["y"]})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": reply_btn["x"], "y": reply_btn["y"], "button": "left", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": reply_btn["x"], "y": reply_btn["y"], "button": "left", "clickCount": 1})

        # Verify .MsgInputReferenceref_box mounted
        bar = {"active": False, "text": ""}
        dl2 = time.time() + 1.6
        while time.time() < dl2:
            time.sleep(0.10)
            bar = read_quote_bar(cdp)
            if bar.get("active"):
                break

        if not bar.get("active"):
            return {"ok": False, "error": "quote_preview_bar_not_mounted"}

        return {
            "ok": True,
            "quoted_msg_id": target.get("msg_id") or "",
            "quoted_sender": target.get("sender") or "",
            "quoted_preview": bar.get("text") or "",
        }
    finally:
        cdpmod.clear_element_tag(cdp, nonce)


def insert_group_mentions(cdp: Any, mentions: List[str]) -> Dict[str, Any]:
    """
    Insert one or more REAL @mention chips in a group chat via Douyin's .MsgInputMentionmentionContainer popup.
    Prevents fake plain-text '@xxx' or duplicate mentions.
    """
    if not mentions:
        return {"ok": True, "inserted": []}

    inserted: List[Dict[str, Any]] = []
    for raw_name in mentions:
        query = (raw_name or "").strip().lstrip("@").strip()
        if not query:
            continue

        # Dedupe: Douyin group quote-reply automatically inserts @<quoted_sender> in composer!
        existing_comp = str(cdp.eval_js("""(document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\u200b/g, '').trim()""") or "")
        if f"@{query}".lower() in existing_comp.lower():
            inserted.append({"query": query, "matched_name": query, "already_present": True})
            continue

        # Ensure composer focused with caret at end
        focused = cdp.eval_js("""(() => {
            const ed = document.querySelector('.messageEditorinputArea[contenteditable="true"]');
            if (!ed) return false;
            ed.focus();
            try {
                const range = document.createRange();
                range.selectNodeContents(ed);
                range.collapse(false);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
            } catch (_) {}
            return true;
        })()""")
        if not focused:
            return {"ok": False, "error": "composer_not_found_for_mention", "inserted": inserted}

        time.sleep(0.08)
        cdp.call("Input.insertText", {"text": "@"})

        # Wait for .MsgInputMentionmentionContainer to pop up
        candidates: List[Dict[str, Any]] = []
        dl = time.time() + 1.8
        while time.time() < dl:
            time.sleep(0.10)
            candidates = cdp.eval_js("""(() => {
                const box = document.querySelector('.MsgInputMentionmentionContainer');
                if (!box) return [];
                const br = box.getBoundingClientRect();
                if (br.width <= 10 || br.height <= 10) return [];
                const items = [...box.querySelectorAll('.MentionMentionItemcontainer')];
                return items.map((el, idx) => {
                    const nameEl = el.querySelector('.MentionMentionItemuserName');
                    const roleEl = el.querySelector('.MentionMentionItemroleTag');
                    const name = (nameEl ? nameEl.innerText : el.innerText || '').trim();
                    const role = roleEl ? (roleEl.innerText || '').trim() : '';
                    const r = el.getBoundingClientRect();
                    return {
                        idx,
                        name,
                        role,
                        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                    };
                }).filter(x => x.name);
            })()""") or []
            if candidates:
                break

        if not candidates:
            # Clean up stray '@'
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": "mention_popup_not_available_maybe_not_group_chat",
                "query": query,
                "inserted": inserted,
            }

        picked = select_mention_candidate(candidates, query)
        if not picked:
            # Dismiss mention popup and remove '@'
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.05)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": f"mention_member_not_found:{query}",
                "available_members": [c["name"] for c in candidates[:20]],
                "inserted": inserted,
            }

        p_idx = int(picked["idx"])
        # Scroll matched member item into view inside mention popup and get click point
        pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('.MsgInputMentionmentionContainer');
            if (!box) return null;
            const items = [...box.querySelectorAll('.MentionMentionItemcontainer')];
            const el = items[{p_idx}];
            if (!el) return null;
            el.scrollIntoView({{block: 'nearest', inline: 'nearest'}});
            const r = el.getBoundingClientRect();
            if (r.width <= 4 || r.height <= 4) return null;
            return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
        }})()""")
        if not pt:
            return {"ok": False, "error": f"mention_item_not_clickable:{picked['name']}", "inserted": inserted}

        time.sleep(0.08)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})

        # Verify mention popup closed and composer holds the @name mention
        closed = False
        comp_txt = ""
        dl2 = time.time() + 1.2
        while time.time() < dl2:
            time.sleep(0.08)
            st = cdp.eval_js("""(() => {
                const box = document.querySelector('.MsgInputMentionmentionContainer');
                const open = Boolean(box && box.getBoundingClientRect().width > 10 && box.getBoundingClientRect().height > 10);
                const txt = (document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\\u200b/g, '').trim();
                return {open, txt};
            })()""") or {}
            comp_txt = st.get("txt") or ""
            if not st.get("open"):
                closed = True
                break

        if not closed or picked["name"] not in comp_txt:
            return {
                "ok": False,
                "error": f"mention_insert_unverified:{picked['name']}",
                "popup_closed": closed,
                "composer_text": comp_txt[:100],
                "inserted": inserted,
            }

        inserted.append({"query": query, "matched_name": picked["name"], "role": picked.get("role", "")})
        time.sleep(random.uniform(0.15, 0.30))

    return {"ok": True, "inserted": inserted}
