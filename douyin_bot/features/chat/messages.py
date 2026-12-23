#!/usr/bin/env python3
"""
douyin_bot.features.chat.messages — Structured /chat message reading, upward history scroll,
and classless context-menu actions (chat-react & chat-recall).

Key v2.1 invariants:
  - Powered by `chat_probe.js` anchored on native `[data-e2e="msg-item-content"]` & `[data-e2e="msg-item-reference"]`.
  - Bug 8 invariant: strictly reads `m.isFromMe` (never the legacy self-flag trap) and builds group member_map
    across ALL visible boxes so group messages NEVER fall back to group chat name.
  - ZERO CSS Modules primary paths (anchored on native data-e2e and geometry).
  - ZERO dynamic JS string interpolation and ZERO hardcoded 1280x720 pixel bounds.
  - 100% preserves context-menu Escape + neutral click fallback in `finally`, emoji picker expand,
    and strict `is_from_me` ownership guard before right-click on `chat-recall`.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from douyin_bot.runtime import config, diag, interact
from douyin_bot.runtime.network import CDPNetworkTap
from .helpers import (
    MAX_SCROLL_UP_STEPS,
    call_js_file,
    call_js_fn,
    clamp_scroll_up_steps,
    click_point,
    drain_network_tap,
    evaluate_scroll_up_progress,
    resolve_chat_messages,
    select_emoji_reaction_candidate,
    select_quote_message_candidate,
)
from .inbox import _dispatch_inertial_wheel

_PROBE_MSG_LIST_CENTER_JS = """(function() {
  "use strict";
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  if (!anchors.length) return null;
  let listEl = null;
  let cur = anchors[0].parentElement;
  for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
    const cs = getComputedStyle(cur);
    if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
      if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === anchors.length) {
        listEl = cur;
        break;
      }
    }
  }
  if (!listEl) listEl = anchors[0].parentElement;
  if (!listEl) return null;
  const r = listEl.getBoundingClientRect();
  return {
    px: +(r.left + r.width / 2).toFixed(1),
    py: +(r.top + Math.max(40, Math.min(r.height - 40, r.height * 0.45))).toFixed(1)
  };
})"""

_TAG_MSG_BOX_JS = """(function(args) {
  "use strict";
  const boxIdx = Number(args && args.box_idx);
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  if (!nonce || Number.isNaN(boxIdx) || boxIdx < 0) return false;
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  if (!anchors.length) return false;
  let listEl = null;
  let cur = anchors[0].parentElement;
  for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
    const cs = getComputedStyle(cur);
    if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
      if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === anchors.length) {
        listEl = cur;
        break;
      }
    }
  }
  if (!listEl) listEl = anchors[0].parentElement && anchors[0].parentElement.parentElement;
  const seen = new Set();
  const boxes = [];
  for (const anchor of anchors) {
    let box = anchor;
    while (box && box.parentElement && box.parentElement !== listEl) {
      box = box.parentElement;
    }
    if (box && !seen.has(box)) {
      seen.add(box);
      boxes.push(box);
    }
  }
  const target = boxes[boxIdx];
  if (!target) return false;
  target.setAttribute(attr, nonce);
  return true;
})"""

_SCROLL_TAGGED_MSG_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!box) return false;
  const area = box.querySelector('[data-e2e="msg-item-content"]') || box;
  area.scrollIntoView({ block: "center", inline: "nearest" });
  return true;
})"""

_MEASURE_TAGGED_MSG_JS = """(function(args) {
  "use strict";
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  if (!box) return null;
  const area = box.querySelector('[data-e2e="msg-item-content"]') || box;
  const r = area.getBoundingClientRect();
  if (r.width <= 4 || r.height <= 4) return null;
  const minY = Math.max(60, vh * 0.12);
  const maxY = Math.min(vh - 80, vh * 0.86);
  const cx = Math.max(r.left + 12, Math.min(r.right - 12, r.x + r.width / 2));
  const cy = Math.max(minY, Math.min(maxY, r.y + r.height / 2));
  return {
    x: +cx.toFixed(1),
    y: +cy.toFixed(1),
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
  };
})"""

# Semantic + structural context menu locator (ZERO CSS Modules hard-locks!)
_FIND_CONTEXT_MENU_HELPER = """
  const isVis = (el, mw, mh) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= (mw || 10) && r.height >= (mh || 10);
  };
  const ACTION_LABEL_RE = /^(回复|撤回|复制|删除|转发|引用|多选|举报|收藏)$/;
  const findMenuPopover = () => {
    const cands = Array.from(document.querySelectorAll(
      '[role="menu"], .semi-popover, .semi-portal > div, [class*="OperatePop"], [class*="operatePop"], [class*="contextMenu"], [class*="ContextMenu"]'
    ));
    const scored = [];
    const seen = new Set();
    for (const el of cands) {
      if (seen.has(el) || !isVis(el, 40, 24)) continue;
      seen.add(el);
      const r = el.getBoundingClientRect();
      if (r.width > window.innerWidth * 0.7 || r.height > window.innerHeight * 0.85) continue;
      const leaves = Array.from(el.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'))
        .filter(n => n.children.length === 0 && isVis(n, 8, 8));
      const actionHits = leaves.filter(n => ACTION_LABEL_RE.test(String(n.innerText || "").trim())).length;
      const emojiHits = Array.from(el.querySelectorAll('img[title^="["], img[alt^="["]'))
        .filter(img => isVis(img, 10, 10)).length;
      if (actionHits > 0 || emojiHits > 0) {
        scored.push({ el, score: actionHits * 10 + emojiHits * 5, area: r.width * r.height });
      }
    }
    if (!scored.length) {
      // Fallback: inspect fixed/absolute floating containers with action labels or emoji imgs
      for (const el of Array.from(document.querySelectorAll("div"))) {
        if (seen.has(el) || !isVis(el, 40, 24)) continue;
        const cs = getComputedStyle(el);
        if (cs.position !== "fixed" && cs.position !== "absolute") continue;
        const zi = parseInt(cs.zIndex || "0", 10);
        if (!Number.isFinite(zi) || zi < 10) continue;
        const r = el.getBoundingClientRect();
        if (r.width > window.innerWidth * 0.65 || r.height > window.innerHeight * 0.8) continue;
        const leaves = Array.from(el.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'))
          .filter(n => n.children.length === 0 && isVis(n, 8, 8));
        const actionHits = leaves.filter(n => ACTION_LABEL_RE.test(String(n.innerText || "").trim())).length;
        const emojiHits = Array.from(el.querySelectorAll('img[title^="["], img[alt^="["]'))
          .filter(img => isVis(img, 10, 10)).length;
        if (actionHits >= 1 || emojiHits >= 2) {
          scored.push({ el, score: actionHits * 10 + emojiHits * 5, area: r.width * r.height });
        }
      }
    }
    if (!scored.length) return null;
    scored.sort((a, b) => (b.score - a.score) || (a.area - b.area));
    return scored[0].el;
  };
"""

_PROBE_CONTEXT_MENU_STATE_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const pop = findMenuPopover();
  if (!pop) return { open: false, neutral_pt: null };
  const pr = pop.getBoundingClientRect();
  const vw = Math.max(1, Number(window.innerWidth) || 1280);
  const vh = Math.max(1, Number(window.innerHeight) || 720);
  const outsideMenu = (x, y) => {
    if (x < 6 || x > vw - 6 || y < 6 || y > vh - 6) return false;
    if (x >= pr.left - 8 && x <= pr.right + 8 && y >= pr.top - 8 && y <= pr.bottom + 8) return false;
    if (typeof document.elementFromPoint !== "function") return true;
    const hit = document.elementFromPoint(x, y);
    if (!hit) return true;
    if (pop.contains(hit)) return false;
    if (hit.closest && hit.closest('button, a, input, textarea, [contenteditable="true"], [role="button"], [role="menuitem"], [data-e2e="msg-item-content"]')) {
      return false;
    }
    return true;
  };
  const cands = [];
  const firstMsg = document.querySelector('[data-e2e="msg-item-content"]');
  if (firstMsg && firstMsg.parentElement && firstMsg.parentElement.parentElement) {
    const lr = firstMsg.parentElement.parentElement.getBoundingClientRect();
    if (lr.width > 100 && lr.height > 100) {
      cands.push([lr.left + 12, lr.top + 12]);
      cands.push([lr.right - 12, lr.top + 12]);
      cands.push([lr.left + 12, lr.bottom - 12]);
    }
  }
  cands.push([Math.round(vw * 0.5), 16]);
  cands.push([vw - 16, 16]);
  cands.push([16, vh - 16]);
  for (const [cx, cy] of cands) {
    if (outsideMenu(cx, cy)) {
      return { open: true, neutral_pt: { x: +cx.toFixed(1), y: +cy.toFixed(1) } };
    }
  }
  const fx = pr.left > 40 ? 20.0 : Math.min(vw - 12, pr.right + 24);
  const fy = pr.top > 40 ? 20.0 : Math.min(vh - 12, pr.bottom + 24);
  return { open: true, neutral_pt: { x: +fx.toFixed(1), y: +fy.toFixed(1) } };
})"""
)

_READ_CONTEXT_MENU_JS = (
    "(function() {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const pop = findMenuPopover();
  if (!pop) return null;
  const pr = pop.getBoundingClientRect();
  if (pr.width <= 10 || pr.height <= 10) return null;

  const buttons = [];
  const seenBtn = new Set();
  const btnNodes = Array.from(pop.querySelectorAll('button, [role="menuitem"], [role="button"], li, div, span'));
  btnNodes.forEach((el) => {
    if (!isVis(el, 8, 8)) return;
    if (el.children.length > 0 && el.tagName !== "BUTTON" && el.getAttribute("role") !== "menuitem") return;
    const label = String(el.innerText || "").trim();
    if (!label || label.length > 16) return;
    if (!ACTION_LABEL_RE.test(label) && el.tagName !== "BUTTON" && el.getAttribute("role") !== "menuitem") return;
    const clickTarget = (el.closest && el.closest('button, [role="menuitem"], [role="button"], li')) || el;
    const r = clickTarget.getBoundingClientRect();
    if (r.width <= 4 || r.height <= 4) return;
    const key = label + "@" + Math.round(r.x) + "," + Math.round(r.y);
    if (seenBtn.has(key)) return;
    seenBtn.add(key);
    buttons.push({
      idx: buttons.length,
      label,
      x: +(r.x + r.width / 2).toFixed(1),
      y: +(r.y + r.height / 2).toFixed(1),
      visible: true
    });
  });

  const emojiNodes = Array.from(pop.querySelectorAll('img[title^="["], img[alt^="["], [class*="emojiCell"], [class*="EmojiCell"], [class*="emoji"] img, [class*="Emoji"] img'));
  const emojis = [];
  const seenXY = new Set();
  let lastEmojiRowY = null;
  let lastEmojiRight = 0;
  emojiNodes.forEach((el, idx) => {
    if (!isVis(el, 10, 10)) return;
    const r = el.getBoundingClientRect();
    const key = Math.round(r.x) + "," + Math.round(r.y);
    if (seenXY.has(key)) return;
    seenXY.add(key);
    const img = el.tagName === "IMG" ? el : el.querySelector("img");
    const title = (img && img.getAttribute("title")) || el.getAttribute("title") || "";
    const alt = (img && img.getAttribute("alt")) || "";
    const label = String(title || el.getAttribute("aria-label") || alt || (el.innerText || "").trim()).trim();
    if (!label) return;
    const cy = +(r.y + r.height / 2).toFixed(1);
    if (lastEmojiRowY === null) lastEmojiRowY = cy;
    if (Math.abs(cy - lastEmojiRowY) < 18 && r.right > lastEmojiRight) lastEmojiRight = r.right;
    emojis.push({
      idx,
      label,
      alt,
      title,
      x: +(r.x + r.width / 2).toFixed(1),
      y: cy
    });
  });

  let toggleButton = null;
  const tog = pop.querySelector('[class*="toggleButton"], [class*="ToggleButton"], [aria-label*="更多表情"], [aria-label*="展开"]');
  if (tog && isVis(tog, 6, 6)) {
    const tr = tog.getBoundingClientRect();
    toggleButton = { x: +(tr.x + tr.width / 2).toFixed(1), y: +(tr.y + tr.height / 2).toFixed(1) };
  } else if (lastEmojiRowY !== null) {
    // Structural fallback: small icon button sitting on the same horizontal row right of collapsed emojis
    const rowBtns = Array.from(pop.querySelectorAll('button, [role="button"], span, div')).filter(el => {
      if (!isVis(el, 10, 10)) return false;
      if (el.querySelector("img")) return false;
      if (!el.querySelector("svg") && el.tagName !== "SVG") return false;
      const r = el.getBoundingClientRect();
      const cy = r.y + r.height / 2;
      return r.width <= 44 && r.height <= 44 && Math.abs(cy - lastEmojiRowY) <= 16 && r.left >= lastEmojiRight - 4;
    });
    if (rowBtns.length) {
      rowBtns.sort((a, b) => a.getBoundingClientRect().width - b.getBoundingClientRect().width);
      const tr = rowBtns[0].getBoundingClientRect();
      toggleButton = { x: +(tr.x + tr.width / 2).toFixed(1), y: +(tr.y + tr.height / 2).toFixed(1) };
    }
  }
  return { buttons, emojis, toggle_button: toggleButton };
})"""
)

_CHECK_POST_REACT_JS = (
    "(function(args) {\n  \"use strict\";\n"
    + _FIND_CONTEXT_MENU_HELPER
    + """
  const attr = String((args && args.attr) || "data-douyin-bot-target");
  const nonce = String((args && args.nonce) || "");
  const pop = findMenuPopover();
  const menuOpen = Boolean(pop);
  const box = document.querySelector('[' + attr + '="' + nonce.replace(/"/g, "") + '"]');
  const hasBadge = Boolean(
    box && box.querySelector('[class*="property"], [class*="Property"], [class*="reaction"], [class*="Reaction"], [class*="emojiLike"], [class*="EmojiReply"]')
  );
  return { menu_open: menuOpen, has_reaction_badge: hasBadge };
})"""
)

_FIND_RECALL_CONFIRM_JS = """(function() {
  "use strict";
  const modals = Array.from(document.querySelectorAll('[role="dialog"], .semi-modal, [class*="modal"], [class*="Modal"]'));
  for (const m of modals) {
    const mr = m.getBoundingClientRect();
    if (mr.width < 100 || mr.height < 60) continue;
    if (!/撤回/.test(m.innerText || "")) continue;
    const btns = Array.from(m.querySelectorAll('button, [role="button"]'));
    const okBtn = btns.find(b => /^(确定|确认|撤回)$/.test(String(b.innerText || "").trim()));
    if (okBtn) {
      const r = okBtn.getBoundingClientRect();
      if (r.width > 10 && r.height > 10) {
        return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
      }
    }
  }
  return null;
})"""

_CHECK_RECALL_NOTICE_JS = """(function() {
  "use strict";
  const anchors = Array.from(document.querySelectorAll('[data-e2e="msg-item-content"]'));
  let root = document.body;
  if (anchors.length) {
    let cur = anchors[0].parentElement;
    for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
      const cs = getComputedStyle(cur);
      if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
        root = cur;
        break;
      }
    }
  }
  return Boolean(root && /撤回了一条消息/.test(root.innerText || ""));
})"""


def _probe_message_list_metrics(cdp: Any) -> Optional[Dict[str, Any]]:
    """Probe current message list metrics & scroll center via chat_probe.js (zero CSS Modules lock)."""
    res = call_js_file(cdp, "chat_probe.js", args={"action": "messages", "limit": 200})
    if not isinstance(res, dict) or not res.get("ok"):
        return None
    # Support mocked shapes that already supply boxes/px/py
    boxes = int(res.get("total_dom_boxes") if res.get("total_dom_boxes") is not None else (res.get("boxes") or 0))
    tail_msg = res.get("tail_msg") if isinstance(res.get("tail_msg"), dict) else {}
    latest_id = str(
        res.get("latest_msg_id")
        or tail_msg.get("server_id")
        or tail_msg.get("msg_id")
        or tail_msg.get("client_id")
        or ""
    )
    px = res.get("px")
    py = res.get("py")
    if px is None or py is None:
        items = res.get("items") or []
        if items and isinstance(items[0], dict) and isinstance(items[0].get("center"), dict):
            px = items[0]["center"].get("x")
            py = items[0]["center"].get("y")
        if px is None or py is None:
            center_probe = call_js_fn(cdp, _PROBE_MSG_LIST_CENTER_JS) or {}
            px = center_probe.get("px", 640.0)
            py = center_probe.get("py", 320.0)
    return {
        "ok": True,
        "boxes": boxes,
        "latest_msg_id": latest_id,
        "scroll_top": int(res.get("scroll_top") or 0),
        "scroll_height": int(res.get("scroll_height") or 0),
        "client_height": int(res.get("client_height") or 0),
        "is_column_reverse": bool(res.get("is_column_reverse", True)),
        "px": float(px),
        "py": float(py),
        "title": str(res.get("title") or "").strip(),
        "tail_msg_key": str(res.get("tail_msg_key") or ""),
        "self_count": int(res.get("self_count") or 0),
        "error_icon_count": int(res.get("error_icon_count") or 0),
        "tail_msg": tail_msg,
    }


def collect_chat_messages(cdp: Any, chat_name: str, limit: int = 15) -> Dict[str, Any]:
    """
    Read structured messages from the currently open conversation (chronological: oldest -> newest)
    using `chat_probe.js` (native `[data-e2e="msg-item-content"]` + `m.isFromMe`).
    """
    fetch_limit = max(int(limit), 50)
    raw = call_js_file(cdp, "chat_probe.js", args={"action": "messages", "limit": fetch_limit})
    if not isinstance(raw, dict) or not raw.get("ok"):
        return raw if isinstance(raw, dict) else {"ok": False, "error": "collect_messages_failed"}

    raw_items = list(raw.get("items") or [])
    # resolve_chat_messages expects newest-first order (matching column-reverse boxes[0] == newest).
    if raw.get("is_column_reverse") is False:
        raw_items.reverse()

    resolved = resolve_chat_messages(
        raw_items=raw_items,
        chat_name=chat_name,
        is_group=bool(raw.get("is_group")),
        limit=limit,
        member_map=raw.get("member_map") if isinstance(raw.get("member_map"), dict) else None,
    )

    return {
        "ok": True,
        "chat": chat_name,
        "title": raw.get("title") or chat_name,
        "is_group": bool(resolved["is_group"]),
        "degraded": bool(raw.get("degraded", False)),
        "degraded_via": raw.get("degraded_via"),
        "total_dom_boxes": int(raw.get("total_dom_boxes") or len(resolved["messages"])),
        "count": len(resolved["messages"]),
        "shared_works": resolved["shared_works"],
        "messages": resolved["messages"],
    }


def scroll_chat_history_up(
    cdp: Any,
    steps: int = 1,
    chat_name: str = "",
    limit: Optional[int] = None,
    wait_per_step: float = 1.6,
) -> Dict[str, Any]:
    """
    Scroll the open conversation's message list upward using inertial wheel events to load older history,
    respecting flex-direction: column-reverse scrollTop behavior and waiting for total_dom_boxes to grow.
    """
    req_steps = clamp_scroll_up_steps(steps, max_steps=MAX_SCROLL_UP_STEPS)
    initial = _probe_message_list_metrics(cdp)
    if not initial or not initial.get("ok"):
        d = diag.capture_failure_diag(cdp, "chat_message_list_not_found", hint={"chat": chat_name})
        return {"ok": False, "error": "message_list_not_found", "scroll_up_steps": 0, "loaded_more": False, **d}

    boxes_before = int(initial.get("boxes") or 0)
    cur_metrics = initial
    actual_steps = 0
    reached_top = False
    consecutive_no_growth = 0

    for _ in range(req_steps):
        prev_boxes = int(cur_metrics.get("boxes") or 0)
        prev_top = float(cur_metrics.get("scroll_top") or 0)
        step_px = max(360, int((cur_metrics.get("client_height") or 480) * 0.85))

        # Negative mouseWheel deltaY always scrolls visually UP toward older messages
        _dispatch_inertial_wheel(cdp, cur_metrics["px"], cur_metrics["py"], delta_y=-step_px)
        actual_steps += 1

        dl = time.time() + max(0.4, float(wait_per_step))
        after = cur_metrics
        while time.time() < dl:
            time.sleep(0.18)
            probe = _probe_message_list_metrics(cdp)
            if not probe:
                break
            after = probe
            if int(after.get("boxes") or 0) > prev_boxes:
                time.sleep(0.22)
                after = _probe_message_list_metrics(cdp) or after
                break

        prog = evaluate_scroll_up_progress(
            boxes_before=prev_boxes,
            boxes_after=int(after.get("boxes") or 0),
            top_before=prev_top,
            top_after=float(after.get("scroll_top") or 0),
            scroll_height_after=float(after.get("scroll_height") or 0),
            client_height_after=float(after.get("client_height") or 0),
            is_column_reverse=bool(after.get("is_column_reverse", True)),
        )
        cur_metrics = after

        if prog["loaded_more"]:
            consecutive_no_growth = 0
        else:
            consecutive_no_growth += 1
            if prog["at_top_edge"] and consecutive_no_growth >= 2:
                reached_top = True
                break
            if not prog["moved"] and consecutive_no_growth >= 2:
                reached_top = True
                break

    boxes_after = int(cur_metrics.get("boxes") or boxes_before)
    effective_chat = chat_name or str(cur_metrics.get("title") or "")
    effective_limit = int(limit) if limit is not None else max(15, boxes_after)
    collected = collect_chat_messages(cdp, effective_chat, limit=effective_limit)
    if not collected.get("ok"):
        return {
            "ok": False,
            "error": collected.get("error") or "collect_messages_failed",
            "scroll_up_steps": actual_steps,
            "requested_steps": req_steps,
            "boxes_before": boxes_before,
            "boxes_after": boxes_after,
            "loaded_more": boxes_after > boxes_before,
            "reached_top": reached_top,
        }

    collected["scroll_up_steps"] = actual_steps
    collected["requested_steps"] = req_steps
    collected["boxes_before"] = boxes_before
    collected["boxes_after"] = boxes_after
    collected["loaded_more"] = boxes_after > boxes_before
    collected["reached_top"] = reached_top
    return collected


# ---------------------------------------------------------------------------
# Message Context Menu Actions (chat-react & chat-recall)
# ---------------------------------------------------------------------------

def _probe_context_menu_state(cdp: Any) -> Dict[str, Any]:
    """Check if the message context menu popover is visible and compute a safe neutral outside point."""
    try:
        res = call_js_fn(cdp, _PROBE_CONTEXT_MENU_STATE_JS)
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"open": False, "neutral_pt": None}


def _is_context_menu_open(cdp: Any) -> bool:
    return bool(_probe_context_menu_state(cdp).get("open"))


def dismiss_context_menu(cdp: Any) -> bool:
    """
    Dismiss any open message context menu reliably:
      1. Send Escape and verify closure.
      2. If still visible (e.g. expanded emoji picker or unfocused window), left-click a safe
         neutral point outside the menu and re-verify closure.
    """
    try:
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.03)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.12)
        st = _probe_context_menu_state(cdp)
        if not st.get("open"):
            return True

        pt = st.get("neutral_pt")
        if isinstance(pt, dict) and pt.get("x") is not None and pt.get("y") is not None:
            nx, ny = float(pt["x"]), float(pt["y"])
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": nx, "y": ny})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.14)
        return not _is_context_menu_open(cdp)
    except Exception:
        return False


def _read_open_context_menu(cdp: Any) -> Optional[Dict[str, Any]]:
    """Read action buttons, quick-reply emoji cells, and expand toggle inside the open context menu."""
    res = call_js_fn(cdp, _READ_CONTEXT_MENU_JS)
    return res if isinstance(res, dict) else None


def _tag_message_box(cdp: Any, box_idx: int) -> Optional[str]:
    nonce = interact.make_target_nonce()
    ok = call_js_fn(
        cdp,
        _TAG_MSG_BOX_JS,
        args={"box_idx": int(box_idx), "attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    return nonce if ok else None


def open_message_context_menu(cdp: Any, box_idx: int) -> Dict[str, Any]:
    """
    Tag the target message box (anchored on [data-e2e="msg-item-content"]), scroll its bubble into safe center,
    right-click it, and read menu action buttons & emoji reactions.
    Caller MUST call interact.clear_element_tag(cdp, res.get('nonce')) in a finally block.
    """
    if _is_context_menu_open(cdp):
        dismiss_context_menu(cdp)

    nonce = _tag_message_box(cdp, int(box_idx))
    if not nonce:
        d = diag.capture_failure_diag(cdp, "target_message_box_disappeared", hint={"box_idx": int(box_idx)})
        return {"ok": False, "error": "target_message_box_disappeared", "nonce": None, **d}

    scrolled = call_js_fn(
        cdp,
        _SCROLL_TAGGED_MSG_JS,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    if not scrolled:
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_scroll_failed", "nonce": None}
    time.sleep(0.28)

    area_pt = call_js_fn(
        cdp,
        _MEASURE_TAGGED_MSG_JS,
        args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce},
    )
    if not isinstance(area_pt, dict) or area_pt.get("x") is None:
        d = diag.capture_failure_diag(cdp, "target_message_area_not_visible", hint={"box_idx": int(box_idx)})
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_area_not_visible", "nonce": None, **d}

    cdp.bring_to_front()
    time.sleep(0.06)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": area_pt["x"], "y": area_pt["y"]})
    time.sleep(0.05)
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})
    time.sleep(0.04)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})

    menu = None
    dl = time.time() + 1.8
    while time.time() < dl:
        time.sleep(0.10)
        menu = _read_open_context_menu(cdp)
        if menu and (menu.get("buttons") or menu.get("emojis")):
            break

    if not menu:
        d = diag.capture_failure_diag(cdp, "message_context_menu_not_found", hint={"box_idx": int(box_idx)})
        dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "message_context_menu_not_found", "nonce": None, **d}

    return {
        "ok": True,
        "nonce": nonce,
        "buttons": menu.get("buttons") or [],
        "emojis": menu.get("emojis") or [],
        "toggle_button": menu.get("toggle_button"),
    }


def react_to_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str,
    emoji_query: str,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    React with an emoji to a specific message via right-click context menu (expanding full picker if needed).
    Default dry_run=True verifies target & emoji availability and dismisses cleanly with Escape.
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], target_query)
    if not target:
        return {
            "ok": False,
            "error": f"react_target_not_found:{target_query}",
            "checked_messages": len(collected["messages"]),
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {"ok": False, "error": menu.get("error") or "context_menu_failed", "target": target}
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        emojis = menu.get("emojis") or []
        button_labels = [b["label"] for b in (menu.get("buttons") or [])]
        toggle_btn = menu.get("toggle_button")
        expanded_picker = False

        if not emojis and not toggle_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": False,
                "error": "chat_emoji_reaction_not_supported_in_menu",
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_sender": target.get("sender") or "",
            }

        picked = select_emoji_reaction_candidate(emojis, emoji_query)
        if not picked and toggle_btn:
            click_point(cdp, toggle_btn["x"], toggle_btn["y"], human=True)
            time.sleep(0.30)
            expanded_menu = _read_open_context_menu(cdp) or {}
            if expanded_menu.get("emojis"):
                emojis = expanded_menu["emojis"]
                expanded_picker = True
                picked = select_emoji_reaction_candidate(emojis, emoji_query)

        if not picked:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": True,
                "expanded_picker": expanded_picker,
                "error": f"emoji_reaction_not_found:{emoji_query}",
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:40]],
                "target_msg_id": target.get("msg_id") or "",
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "supported": True,
                "dry_run": True,
                "reacted": False,
                "expanded_picker": expanded_picker,
                "target_msg_id": target.get("msg_id") or "",
                "target_sender": target.get("sender") or "",
                "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:20]],
            }

        tap = CDPNetworkTap(
            routes={"im_react": r"(?:property|reaction|emoji|/im/|im_api)"},
            submit_routes=("im_react",),
            immediate_fetch=False,
        )
        try:
            tap.enable(cdp)
            if hasattr(cdp, "events") and isinstance(cdp.events, list):
                cdp.events.clear()
        except Exception:
            pass

        click_point(cdp, picked["x"], picked["y"], human=True)
        cdp.pump_events(1.5)
        drain_network_tap(tap, cdp)

        react_xhrs: List[Dict[str, Any]] = []
        for meta in tap.pending.values():
            u = str(meta.get("url") or "")
            if u:
                react_xhrs.append({"status": meta.get("status"), "url": u.split("?")[0][-70:]})

        post = call_js_fn(
            cdp,
            _CHECK_POST_REACT_JS,
            args={"attr": config.TARGET_TAG_ATTR, "nonce": nonce or ""},
        ) or {}

        http_ok = any(x.get("status") == 200 for x in react_xhrs) if react_xhrs else None
        verified = bool((not post.get("menu_open")) and (post.get("has_reaction_badge") or http_ok is True or http_ok is None))
        return {
            "ok": verified,
            "supported": True,
            "dry_run": False,
            "reacted": True,
            "verified": verified,
            "expanded_picker": expanded_picker,
            "target_msg_id": target.get("msg_id") or "",
            "target_sender": target.get("sender") or "",
            "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
            "has_reaction_badge": bool(post.get("has_reaction_badge")),
            "react_xhrs": react_xhrs[:6],
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)


def recall_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str = "last_me",
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Recall one of OUR OWN messages (is_from_me == True) via right-click -> "撤回".
    Hard-refuses recalling any message not sent by self BEFORE right-clicking.
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], target_query)
    if not target:
        return {
            "ok": False,
            "error": f"recall_target_not_found:{target_query}",
            "checked_messages": len(collected["messages"]),
        }

    # STRICT OWNERSHIP GUARD: never recall another user's message
    if not target.get("is_from_me"):
        return {
            "ok": False,
            "error": "cannot_recall_other_users_message",
            "target_msg_id": target.get("msg_id") or "",
            "target_sender": target.get("sender") or "",
            "is_from_me": False,
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {"ok": False, "error": menu.get("error") or "context_menu_failed", "target_msg_id": target.get("msg_id") or ""}
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        buttons = menu.get("buttons") or []
        button_labels = [b["label"] for b in buttons]
        recall_btn = next((b for b in buttons if b["label"] == "撤回"), None)
        if not recall_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "error": "recall_option_not_available_maybe_expired",
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_text": str(target.get("text") or "")[:80],
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "dry_run": True,
                "recalled": False,
                "recall_available": True,
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_text": str(target.get("text") or "")[:80],
            }

        tap = CDPNetworkTap(
            routes={"im_recall": r"(?:recall|message/recall|/im/|im_api)"},
            submit_routes=("im_recall",),
            immediate_fetch=False,
        )
        try:
            tap.enable(cdp)
            if hasattr(cdp, "events") and isinstance(cdp.events, list):
                cdp.events.clear()
        except Exception:
            pass

        click_point(cdp, recall_btn["x"], recall_btn["y"], human=True)

        # Handle optional confirmation dialog if Douyin asks to confirm recall
        time.sleep(0.35)
        confirm_pt = call_js_fn(cdp, _FIND_RECALL_CONFIRM_JS)
        confirm_clicked = False
        if isinstance(confirm_pt, dict) and confirm_pt.get("x") is not None:
            click_point(cdp, confirm_pt["x"], confirm_pt["y"], human=True)
            confirm_clicked = True

        target_mid = str(target.get("msg_id") or "")
        target_text = str(target.get("text") or "").strip()
        removed = False
        recall_notice_seen = False
        dl = time.time() + 3.0
        while time.time() < dl:
            cdp.pump_events(0.35)
            drain_network_tap(tap, cdp)
            after_col = collect_chat_messages(cdp, chat_name, limit=30)
            after_msgs = after_col.get("messages") or [] if after_col.get("ok") else []
            if target_mid:
                still_there = any(
                    str(m.get("msg_id") or "") == target_mid
                    and "撤回了一条消息" not in str(m.get("text") or "")
                    and (not target_text or str(m.get("text") or "").strip() == target_text)
                    for m in after_msgs
                )
            else:
                still_there = any(
                    m.get("is_from_me") and target_text and str(m.get("text") or "").strip() == target_text
                    for m in after_msgs
                )
            recall_notice_seen = bool(call_js_fn(cdp, _CHECK_RECALL_NOTICE_JS))
            if not still_there or recall_notice_seen:
                removed = True
                break

        recall_xhrs: List[Dict[str, Any]] = []
        for meta in tap.pending.values():
            u = str(meta.get("url") or "")
            if u:
                recall_xhrs.append({"status": meta.get("status"), "url": u.split("?")[0][-70:]})

        return {
            "ok": removed,
            "dry_run": False,
            "recalled": True,
            "verified": removed,
            "recall_notice_seen": recall_notice_seen,
            "confirm_clicked": confirm_clicked,
            "target_msg_id": target_mid,
            "target_text": target_text[:80],
            "recall_xhrs": recall_xhrs[:6],
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        interact.clear_element_tag(cdp, nonce)


__all__ = [
    "_probe_message_list_metrics",
    "collect_chat_messages",
    "scroll_chat_history_up",
    "_probe_context_menu_state",
    "_is_context_menu_open",
    "dismiss_context_menu",
    "_read_open_context_menu",
    "open_message_context_menu",
    "react_to_message_in_open_chat",
    "recall_message_in_open_chat",
]
