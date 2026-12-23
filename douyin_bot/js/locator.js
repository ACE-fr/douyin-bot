(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "locate");
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    const s = String(v === null || v === undefined ? "" : v);
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const toRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    const x = Number(r.x !== undefined ? r.x : r.left) || 0;
    const y = Number(r.y !== undefined ? r.y : r.top) || 0;
    const w = Number(r.width) || 0;
    const h = Number(r.height) || 0;
    return {
      x: Math.round(x * 10) / 10,
      y: Math.round(y * 10) / 10,
      width: Math.round(w * 10) / 10,
      height: Math.round(h * 10) / 10,
      top: Math.round((Number(r.top !== undefined ? r.top : y) || 0) * 10) / 10,
      bottom: Math.round((Number(r.bottom !== undefined ? r.bottom : y + h) || 0) * 10) / 10,
      left: Math.round((Number(r.left !== undefined ? r.left : x) || 0) * 10) / 10,
      right: Math.round((Number(r.right !== undefined ? r.right : x + w) || 0) * 10) / 10
    };
  };

  const toRawRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    const x = Number(r.x !== undefined ? r.x : r.left) || 0;
    const y = Number(r.y !== undefined ? r.y : r.top) || 0;
    const w = Number(r.width) || 0;
    const h = Number(r.height) || 0;
    return {
      x: x, y: y, width: w, height: h,
      top: Number(r.top !== undefined ? r.top : y) || 0,
      bottom: Number(r.bottom !== undefined ? r.bottom : y + h) || 0,
      left: Number(r.left !== undefined ? r.left : x) || 0,
      right: Number(r.right !== undefined ? r.right : x + w) || 0
    };
  };

  const getStyle = (el) => {
    try {
      return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {});
    } catch (_) {
      return {};
    }
  };

  const isDisplayed = (el) => {
    if (!el) return false;
    const cs = getStyle(el);
    if (String(cs.display || "").toLowerCase() === "none") return false;
    if (String(cs.visibility || "").toLowerCase() === "hidden") return false;
    if (String(cs.visibility || "").toLowerCase() === "collapse") return false;
    const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
    if (!Number.isNaN(op) && op <= 0) return false;
    return true;
  };

  const querySafe = (root, sel) => {
    if (!root || !sel) return [];
    try {
      return Array.from(root.querySelectorAll(sel));
    } catch (_) {
      return [];
    }
  };

  const measureHeader = () => {
    const hasExplicitFallback = typeof opts.fallback_header_top === "number";
    const fallbackTop = hasExplicitFallback ? opts.fallback_header_top : 72.0;
    const chatTop = typeof opts.chat_header_top === "number" ? opts.chat_header_top : 60.0;
    const pad = typeof opts.header_pad === "number" ? opts.header_pad : 12.0;
    const headerSels = Array.isArray(opts.header_selectors) && opts.header_selectors.length
      ? opts.header_selectors
      : ["#douyin-header", "header"];
    let bestBottom = 0;
    let foundSelector = null;
    for (const sel of headerSels) {
      let el = null;
      try { el = document.querySelector(sel); } catch (_) { el = null; }
      if (!el || !isDisplayed(el)) continue;
      const r = toRectObj(el);
      if (r && r.height > 8 && r.bottom > 0 && r.top <= 40 && r.bottom <= vh * 0.35) {
        if (r.bottom > bestBottom) {
          bestBottom = r.bottom;
          foundSelector = sel;
        }
      }
    }
    const isChatPath = Boolean(window.location && String(window.location.pathname || "").startsWith("/chat"));
    const fallbackSafeTop = hasExplicitFallback
      ? Math.round(fallbackTop * 10) / 10
      : (isChatPath ? Math.round(chatTop * 10) / 10 : Math.round(fallbackTop * 10) / 10);
    const safeTop = bestBottom > 0
      ? Math.round((bestBottom + pad) * 10) / 10
      : fallbackSafeTop;
    return {
      exists: bestBottom > 0,
      selector: foundSelector,
      header_bottom: Math.round(bestBottom * 10) / 10,
      safe_top: safeTop,
      fallback_used: bestBottom <= 0,
      is_chat_path: isChatPath,
      viewport: { width: vw, height: vh }
    };
  };

  if (action === "measure_header") {
    return measureHeader();
  }

  const headerInfo = measureHeader();
  const safeTop = typeof opts.header_safe_top === "number" ? opts.header_safe_top : headerInfo.safe_top;
  const bottomMargin = typeof opts.bottom_margin === "number" ? opts.bottom_margin : 8.0;

  const findVisibleCommentList = (minW, minH, fallbackNonZero) => {
    const lists = querySafe(document, '[data-e2e="comment-list"]').map(el => {
      const r = el.getBoundingClientRect();
      const cs = getStyle(el);
      return { el: el, r: r, cs: cs, area: Math.max(0, r.width) * Math.max(0, r.height) };
    });
    let vis = lists.filter(x =>
      x.cs.display !== "none" && x.cs.visibility !== "hidden" && x.r.width > minW && x.r.height > minH
    );
    if (!vis.length && fallbackNonZero) {
      vis = lists.filter(x =>
        x.cs.display !== "none" && x.cs.visibility !== "hidden" && x.r.width > 0 && x.r.height > 0
      );
    }
    vis.sort((a, b) => b.area - a.area);
    return vis.length ? vis[0].el : null;
  };

  const resolveTaggedOrIdxInput = () => {
    const attr = opts.attr ? String(opts.attr) : "";
    const nonce = opts.nonce ? String(opts.nonce) : "";
    let el = null;
    if (nonce && attr) {
      try { el = document.querySelector("[" + attr + '="' + nonce + '"]'); } catch (_) { el = null; }
    }
    if (!el) {
      const idx = Number(opts.idx) || 0;
      el = querySafe(document, ".comment-input-inner-container")[idx] || null;
    }
    return el;
  };

  const findScrollableForCommentList = (visList) => {
    let sc = null;
    if (visList) {
      let cur = visList;
      while (cur && cur !== document.body && cur !== document.documentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll)/.test(cs.overflowY || "") && cur.scrollHeight > cur.clientHeight + 4) {
          sc = cur;
          break;
        }
        cur = cur.parentElement;
      }
    }
    if (!sc) sc = document.querySelector(".parent-route-container.route-scroll-container");
    return sc;
  };

  // --- Comment / Reply Modal Actions ---

  if (action === "comment_restriction_dom") {
    const restrictRe = /作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|仅互关朋友可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|作者限制评论|作者已限制评论|作者设置了评论权限|由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论/;
    const vis = (el) => {
      if (!el || !isDisplayed(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width > 10 && r.height > 10;
    };
    let matchedText = "";
    let inputDisabled = false;
    let disabledText = "";
    let panelNotice = "";
    const inputBoxes = querySafe(document, "#comment-input-container, .comment-input-container, .comment-input-inner-container").filter(vis);
    for (const box of inputBoxes) {
      const txt = String(box.innerText || "").replace(/\s+/g, " ").trim().slice(0, 160);
      const m = txt.match(restrictRe);
      if (m) {
        matchedText = m[0];
        disabledText = txt;
      }
      const cls = String(box.className || "");
      const cs = getStyle(box);
      const hasDisabledAttr = (box.hasAttribute && box.hasAttribute("disabled"))
        || (box.getAttribute && box.getAttribute("aria-disabled") === "true")
        || /disabled/i.test(cls);
      if (hasDisabledAttr || (cs.pointerEvents === "none" && m)) {
        inputDisabled = true;
        if (!disabledText) disabledText = txt;
      }
    }
    if (!matchedText) {
      const panels = querySafe(document, '#merge-all-comment-container, [data-e2e="comment-list"]').filter(vis);
      for (const p of panels) {
        const clone = p.cloneNode(true);
        querySafe(clone, '[data-e2e="comment-item"]').forEach(n => n.remove());
        const txt = String(clone.innerText || "").replace(/\s+/g, " ").trim().slice(0, 600);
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
      panel_notice: panelNotice
    };
  }

  if (action === "comment_page_type") {
    const p = (window.location && window.location.pathname) ? String(window.location.pathname) : "";
    const q = (window.location && window.location.search) ? String(window.location.search) : "";
    if (p.startsWith("/article/")) return "article";
    if (p.startsWith("/note/") || p.startsWith("/slides/") || document.querySelector('[data-e2e="note-detail"]')) return "note";
    if (p.startsWith("/video/")) return "video";
    if (q.includes("modal_id=")) return "modal";
    return "video";
  }

  if (action === "note_check_open") {
    const list = findVisibleCommentList(50, 30, false);
    const minW = Number(opts.min_w) || 120;
    const minH = Number(opts.min_h) || 24;
    const maxH = Number(opts.max_h) || 200;
    const inputs = querySafe(document, ".comment-input-inner-container").filter(el => {
      const r = el.getBoundingClientRect();
      const cs = getStyle(el);
      return cs.display !== "none" && cs.visibility !== "hidden"
        && r.width >= minW && r.height >= minH && r.height <= maxH;
    });
    if (opts.count_items) {
      if (!list || !inputs.length) return -1;
      const items = querySafe(list, '[data-e2e="comment-item"]').length;
      const empty = /暂时没有更多评论|暂无评论|抢首评/.test(list.innerText || "");
      return items > 0 ? items : (empty ? 0 : -1);
    }
    return { has_list: Boolean(list), has_input: inputs.length > 0 };
  }

  if (action === "note_click_comment_tab") {
    const tabMode = String(opts.mode || "comment"); // "comment" | "read"
    const tabRe = tabMode === "read"
      ? /^评论(?:[（(]?\d+(?:\.\d+)?[万wW]?[)）]?)?$/
      : /^评论(?:\s*[\(（]\s*\d+(?:\.\d+)?[万wW]?\s*[\)）]|\s+\d+(?:\.\d+)?[万wW]?)?$/;
    const noteRoot = document.querySelector('[data-e2e="note-detail"]');

    if (tabMode === "read") {
      const visLists = querySafe(document, '[data-e2e="comment-list"]').filter(el => {
        const r = el.getBoundingClientRect();
        const cs = getStyle(el);
        return r.width > 100 && r.height > 100 && cs.display !== "none" && cs.visibility !== "hidden";
      });
      const root = noteRoot ? noteRoot : document;
      const rawCands = querySafe(root, "div,span,button").filter(el => {
        const t = (el.innerText || el.textContent || "").trim().replace(/\s+/g, "");
        if (!t || !tabRe.test(t)) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0 || r.width > 240 || r.height > 80) return false;
        const hasMatchingChild = Array.from(el.children || []).some(ch => {
          const ct = (ch.innerText || ch.textContent || "").trim().replace(/\s+/g, "");
          return ct && tabRe.test(ct);
        });
        return !hasMatchingChild;
      });
      const hdrBottom = headerInfo.exists ? headerInfo.header_bottom : 56;
      const scoreCand = (el) => {
        const r = el.getBoundingClientRect();
        let s = 0;
        const p = el.parentElement;
        const gp = p ? p.parentElement : null;
        if (p && (p.innerText || "").includes("相关推荐")) s += 10;
        if (gp && (gp.innerText || "").includes("相关推荐")) s += 6;
        if (r.left > vw * 0.40) s += 5;
        if (r.top > hdrBottom && r.top < vh * 0.60) s += 3;
        if (/\d/.test(el.textContent || "")) s += 2;
        return s;
      };
      rawCands.sort((a, b) => scoreCand(b) - scoreCand(a));
      const pick = rawCands[0] || null;
      const label = pick ? (pick.innerText || pick.textContent || "").trim().replace(/\s+/g, "") : "";
      if (visLists.length) {
        const visItems = querySafe(visLists[0], '[data-e2e="comment-item"]').length;
        const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(visLists[0].innerText || "");
        if (visItems > 0 || emptyHint) {
          return { clicked: false, already_open: true, label: label, visible_comment_count: visItems };
        }
      }
      if (!pick) return { clicked: false, reason: "tab_not_found" };
      const pr = pick.getBoundingClientRect();
      pick.click();
      return {
        clicked: true,
        label: label,
        x: Math.round((pr.left + pr.width / 2) * 10) / 10,
        y: Math.round((pr.top + pr.height / 2) * 10) / 10
      };
    }

    const findIn = (root) => {
      const raw = querySafe(root, "div,span,button").filter(el => {
        if (el.closest && el.closest('#douyin-header, header, nav, [data-e2e="comment-item"]')) return false;
        if (el.children && el.children.length > 2) return false;
        const t = (el.textContent || "").replace(/\s+/g, " ").trim();
        if (!tabRe.test(t)) return false;
        if (!isDisplayed(el)) return false;
        const r = el.getBoundingClientRect();
        return r.width > 10 && r.height > 10;
      });
      return raw.filter(el => !raw.some(other => other !== el && el.contains && el.contains(other)));
    };
    let cands = noteRoot ? findIn(noteRoot) : [];
    if (!cands.length) cands = findIn(document);
    if (!cands.length) return { clicked: false, reason: "comment_tab_not_found" };
    const score = (el) => {
      let s = 0;
      const r = el.getBoundingClientRect();
      if (r.left > vw * 0.55) s += 4;
      else if (r.left > vw * 0.40) s += 2;
      const p = el.parentElement;
      const gp = p ? p.parentElement : null;
      if ((p && (p.innerText || "").includes("相关推荐")) || (gp && (gp.innerText || "").includes("相关推荐"))) s += 8;
      if (!el.children || el.children.length === 0) s += 1;
      return s;
    };
    cands.sort((a, b) => score(b) - score(a));
    const pick = cands[0];
    const r = pick.getBoundingClientRect();
    pick.click();
    return {
      clicked: true,
      label: (pick.textContent || "").replace(/\s+/g, " ").trim(),
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]
    };
  }

  if (action === "modal_open_drawer") {
    const activeNode = document.querySelector('[data-e2e="feed-active-video"]');
    const active = activeNode ? activeNode : document;
    const minW = Number(opts.min_w) || 120;
    const minH = Number(opts.min_h) || 24;
    const maxH = Number(opts.max_h) || 200;
    const inputs = querySafe(active, "#merge-all-comment-container .comment-input-inner-container").filter(el => {
      const r = el.getBoundingClientRect();
      return r.width >= minW && r.height >= minH && r.height <= maxH;
    });
    if (inputs.length) return { already: true };
    const icon = active.querySelector('[data-e2e="feed-comment-icon"]');
    if (!icon) return { already: false, clicked: false };
    icon.click();
    return { already: false, clicked: true };
  }

  if (action === "collect_input_candidates") {
    const nodes = querySafe(document, ".comment-input-inner-container");
    const out = nodes.map((el, idx) => {
      const cs = getStyle(el);
      const r = el.getBoundingClientRect();
      const feedActive = el.closest ? el.closest('[data-e2e="feed-active-video"]') : null;
      const mergeAll = el.closest ? el.closest("#merge-all-comment-container") : null;
      const inputId = el.closest ? el.closest("#comment-input-container") : null;
      const inputCls = el.closest ? el.closest(".comment-input-container") : null;
      const rightCt = el.querySelector ? el.querySelector(".commentInput-right-ct") : null;
      const rr = rightCt ? rightCt.getBoundingClientRect() : null;
      return {
        idx: idx,
        in_feed_active_merge: Boolean(feedActive && mergeAll && feedActive.contains(mergeAll)),
        feed_active_vid: feedActive ? feedActive.getAttribute("data-e2e-vid") : null,
        in_merge_all: Boolean(mergeAll),
        in_comment_input_id: Boolean(inputId),
        in_comment_input_cls: Boolean(inputCls),
        display: cs.display,
        visibility: cs.visibility,
        opacity: cs.opacity,
        pointer_events: cs.pointerEvents,
        rect: { x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right },
        right_ct_rect: rr ? { x: rr.x, y: rr.y, width: rr.width, height: rr.height, left: rr.left, right: rr.right } : null,
        placeholder_text: (el.innerText || "").trim().slice(0, 60)
      };
    });
    return { viewport: { width: vw, height: vh }, candidates: out };
  }

  if (action === "tag_input_by_idx") {
    let el = null;
    if (opts.item_nonce && opts.attr) {
      const it = document.querySelector("[" + opts.attr + '="' + opts.item_nonce + '"]');
      if (it) el = it.querySelector(".comment-input-inner-container");
    }
    if (!el) {
      el = querySafe(document, ".comment-input-inner-container")[Number(opts.idx) || 0] || null;
    }
    if (!el || !el.setAttribute) return false;
    el.setAttribute(String(opts.attr), String(opts.nonce));
    return true;
  }

  if (action === "scroll_input_box") {
    const el = resolveTaggedOrIdxInput();
    if (!el) return false;
    el.scrollIntoView({ block: opts.block || "center", inline: "nearest" });
    return true;
  }

  if (action === "measure_input_box") {
    const el = resolveTaggedOrIdxInput();
    if (!el) return null;
    const rightCt = el.querySelector ? el.querySelector(".commentInput-right-ct") : null;
    const rr = rightCt ? rightCt.getBoundingClientRect() : null;
    return {
      rect: toRawRectObj(el),
      right_ct_rect: rr ? { x: rr.x, y: rr.y, width: rr.width, height: rr.height, left: rr.left, right: rr.right } : null
    };
  }

  if (action === "occlusion_input_box") {
    const el = resolveTaggedOrIdxInput();
    if (!el) return { ok: false, reason: "element_disappeared" };
    const hit = document.elementFromPoint(opts.x, opts.y);
    if (!hit) return { ok: false, reason: "no_element_at_point" };
    const allowParent = el.closest ? el.closest(".comment-input-container") : null;
    const inside = (hit === el) || (el.contains && el.contains(hit)) || Boolean(allowParent && hit === allowParent);
    const inHeader = Boolean(hit.closest && hit.closest("#douyin-header, header"));
    const modalAnc = hit.closest ? hit.closest('[role="dialog"], [class*="login"], [class*="modal"], [class*="captcha"], [id*="captcha"], [id*="secsdk"]') : null;
    const hitText = Array.from(String((hit.innerText || "").trim())).slice(0, 80).join("");
    const ancText = modalAnc ? Array.from(String((modalAnc.innerText || "").trim())).slice(0, 120).join("") : "";
    const hitIsLoginOrCaptcha = !inside && /一键登录|扫码登录|验证码登录|手机号登录|安全验证|向右拖动滑块|请完成下列验证/.test(hitText + " " + ancText);
    return {
      ok: inside && !inHeader && !hitIsLoginOrCaptcha,
      inside: inside,
      in_header: inHeader,
      hit_is_login_or_captcha: hitIsLoginOrCaptcha,
      hit_tag: hit.tagName,
      hit_id: hit.id || "",
      hit_cls: (typeof hit.className === "string" ? hit.className : "").slice(0, 80),
      hit_text: hitText
    };
  }

  if (action === "tag_visible_comment_list") {
    const list = findVisibleCommentList(50, 30, false);
    if (!list) return false;
    if (opts.dom_idx !== undefined && opts.dom_idx !== null) {
      const item = querySafe(list, '[data-e2e="comment-item"]')[Number(opts.dom_idx)] || null;
      if (!item || !item.setAttribute) return false;
      item.setAttribute(String(opts.attr), String(opts.nonce));
      return true;
    }
    list.setAttribute(String(opts.attr), String(opts.nonce));
    return true;
  }

  if (action === "scrolltop_fallback") {
    const visList = (opts.nonce && opts.attr ? document.querySelector("[" + opts.attr + '="' + opts.nonce + '"]') : null)
      || findVisibleCommentList(50, 30, false);
    const sc = findScrollableForCommentList(visList);
    if (!sc) return { moved: false, top: 0, max_top: 0, found: false };
    const before = sc.scrollTop;
    const maxT = Math.max(0, sc.scrollHeight - sc.clientHeight);
    if (maxT <= before + 2) {
      return { moved: false, top: Math.round(before), max_top: Math.round(maxT), reached_edge: true, found: true };
    }
    sc.scrollTop = Math.min(maxT, before + Number(opts.delta_y || 620));
    sc.dispatchEvent(new Event('scroll', {bubbles: true}));
    const after = sc.scrollTop;
    return {
      moved: after !== before,
      top_before: Math.round(before),
      top: Math.round(after),
      max_top: Math.round(maxT),
      reached_edge: after >= maxT - 4,
      found: true
    };
  }

  if (action === "read_thread_replies") {
    const item = document.querySelector("[" + opts.attr + '="' + opts.item_nonce + '"]');
    if (!item) return { exists: false, collapsed_expand_btn: false, items: [] };
    const expandBtn = item.querySelector("button.comment-reply-expand-btn");
    const expandTxt = expandBtn ? String(expandBtn.innerText || "").trim() : "";
    const collapsed = Boolean(expandBtn && /展开\d+条回复|展开更多/.test(expandTxt));
    const nested = querySafe(item, '[data-e2e="comment-item"]').filter(n =>
      n !== item && !(n.closest && n.closest(".comment-input-container, .comment-input-inner-container"))
    );
    const items = [];
    for (const n of nested) {
      const clone = n.cloneNode(true);
      querySafe(clone, '.comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
      const lines = (clone.innerText || "").split(/\n+/).map(s => s.trim()).filter(Boolean);
      const cleaned = lines.filter(l => !/^(分享|回复|\.\.\.|展开\d+条回复|展开更多|收起)$/.test(l));
      if (!cleaned.length) continue;
      items.push({
        cid: "",
        author: cleaned[0].slice(0, 60),
        text: (cleaned.slice(1).join(" ") || cleaned[0]).slice(0, 300),
        raw_text: cleaned.join(" ").slice(0, 360),
        source: "dom"
      });
    }
    return { exists: true, collapsed_expand_btn: collapsed, items: items };
  }

  if (action === "tag_reply_btn") {
    const item = document.querySelector("[" + opts.attr + '="' + opts.item_nonce + '"]');
    if (!item) return false;
    const spans = querySafe(item, "span, div, button").filter(el => {
      if (el.closest && el.closest('[data-e2e="comment-item"]') !== item) return false;
      if (el.closest && el.closest(".comment-input-container, .comment-input-inner-container")) return false;
      if (el.children && el.children.length > 0) return false;
      const t = (el.textContent || "").trim();
      if (t !== "回复") return false;
      const r = el.getBoundingClientRect();
      return r.width > 8 && r.height > 8;
    });
    if (!spans.length) return false;
    const sp = spans[0];
    const wrap = sp.parentElement;
    const target = (wrap && wrap.closest && wrap.closest('[data-e2e="comment-item"]') === item && wrap.querySelector('svg[viewBox="0 0 36 36"]')) ? wrap : sp;
    target.setAttribute(String(opts.attr), String(opts.btn_nonce));
    return true;
  }

  if (action === "measure_tagged_rect") {
    const el = document.querySelector("[" + opts.attr + '="' + opts.nonce + '"]');
    if (!el) return null;
    const rect = toRawRectObj(el);
    if (opts.include_viewport) {
      return { viewport: { width: vw, height: vh }, rect: rect };
    }
    return rect;
  }

  if (action === "scroll_tagged_el") {
    const el = document.querySelector("[" + opts.attr + '="' + opts.nonce + '"]');
    if (!el) return false;
    el.scrollIntoView({ block: opts.block || "center", inline: "nearest" });
    return true;
  }

  if (action === "check_inline_open") {
    const it = document.querySelector("[" + opts.attr + '="' + opts.item_nonce + '"]');
    if (!it) return false;
    const box = it.querySelector(".comment-input-inner-container");
    if (!box) return false;
    const r = box.getBoundingClientRect();
    return r.width >= Number(opts.min_w || 120) && (opts.min_h ? r.height >= Number(opts.min_h) : true);
  }

  if (action === "count_all_dom_comments") {
    const root = (opts.item_nonce && opts.attr ? document.querySelector("[" + opts.attr + '="' + opts.item_nonce + '"]') : null)
      || findVisibleCommentList(50, 30, false);
    if (!root) return [];
    const nodes = querySafe(root, '[data-e2e="comment-item"]').filter(n =>
      !(n.closest && n.closest(".comment-input-container, .comment-input-inner-container"))
    );
    const out = [];
    for (const n of nodes) {
      const clone = n.cloneNode(true);
      querySafe(clone, '[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(x => x.remove());
      const txt = String(clone.innerText || "").replace(/\s+/g, " ").trim();
      if (txt) out.push(txt.slice(0, 360));
    }
    return out;
  }

  // --- Read Replies / Comments / Video DOM Actions ---

  if (action === "comment_sort_switch") {
    const visList = findVisibleCommentList(100, 100, false);
    const root = (visList && visList.parentElement) || document.querySelector("#merge-all-comment-container");
    if (!root) return { applied: false, reason: "comment_panel_not_found" };
    const cands = querySafe(root, "span, div, button").filter(el => {
      if (el.children && el.children.length > 0) return false;
      if (el.closest && el.closest('[data-e2e="comment-item"]')) return false;
      const t = (el.textContent || "").trim();
      if (!/^(最新|按时间|时间)$/.test(t)) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && r.width < 120 && r.height < 48;
    });
    if (!cands.length) return { applied: false, reason: "sort_not_supported_on_web" };
    cands[0].click();
    return { applied: true, label: (cands[0].textContent || "").trim() };
  }

  if (action === "comment_list_scroll_probe") {
    const visList = findVisibleCommentList(100, 100, false);
    let sc = null;
    if (visList) {
      let cur = visList;
      while (cur && cur !== document.body && cur !== document.documentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll)/.test(cs.overflowY || "") && cur.scrollHeight > cur.clientHeight + 4) {
          sc = cur;
          break;
        }
        cur = cur.parentElement;
      }
      if (!sc) sc = visList;
    }
    if (!sc) {
      const routeSc = document.querySelector(".parent-route-container.route-scroll-container");
      if (routeSc && routeSc.scrollHeight > routeSc.clientHeight + 4) sc = routeSc;
    }
    if (!sc) {
      return {
        found: false,
        px: vw / 2,
        py: vh / 2,
        top: window.scrollY || 0,
        max_top: Math.max(0, (document.documentElement.scrollHeight || 0) - vh),
        container: "window"
      };
    }
    const r = sc.getBoundingClientRect();
    const visL = Math.max(0, r.left);
    const visR = Math.min(vw, r.right);
    const visT = Math.max(safeTop, r.top);
    const visB = Math.min(vh, r.bottom);
    const px = (visR > visL + 20) ? (visL + visR) / 2 : vw / 2;
    const py = (visB > visT + 20) ? (visT + visB) / 2 : vh / 2;
    return {
      found: true,
      is_self_list: Boolean(visList && sc === visList),
      px: Math.round(px * 10) / 10,
      py: Math.round(py * 10) / 10,
      top: Math.round(sc.scrollTop || 0),
      max_top: Math.round(Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0))),
      container: (typeof sc.className === "string" && sc.className) ? sc.className.slice(0, 60) : sc.tagName
    };
  }

  if (action === "comment_list_reset_scroll") {
    const visList = findVisibleCommentList(100, 100, false);
    if (!visList) return { reset: false, reason: "no_visible_comment_list" };
    let sc = null;
    let cur = visList;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const cs = getStyle(cur);
      if (/(auto|scroll)/.test(cs.overflowY || "") && cur.scrollHeight > cur.clientHeight + 4) {
        sc = cur;
        break;
      }
      cur = cur.parentElement;
    }
    if (sc === visList) {
      const before = Math.round(sc.scrollTop || 0);
      sc.scrollTop = 0;
      sc.dispatchEvent(new Event('scroll', {bubbles: true}));
      return { reset: true, method: "sidebar_scrollTop_0", top_before: before, top_after: Math.round(sc.scrollTop || 0) };
    }
    visList.scrollIntoView({ block: "start", inline: "nearest", behavior: "instant" });
    return { reset: true, method: "comment_list_scrollIntoView" };
  }

  if (action === "locate_expand_reply_btn") {
    const matchedIdx = (typeof opts.matched_idx === "number" && opts.matched_idx >= 0) ? opts.matched_idx : -1;
    const wantAuthor = safeStr(opts.want_author, 80);
    const wantText = safeStr(opts.want_text, 120);
    const allowMoreOnly = Boolean(opts.allow_more_only);
    const hasFilter = Boolean(matchedIdx >= 0 || opts.want_cid || wantAuthor || wantText);

    const list = findVisibleCommentList(100, 100, true);
    if (!list) return { found: false, reason: "no_visible_comment_list" };
    const topItems = querySafe(list, '[data-e2e="comment-item"]').filter(it =>
      !(it.parentElement && it.parentElement.closest && it.parentElement.closest('[data-e2e="comment-item"]'))
    );

    const findExpandBtn = (item) => {
      const cands = [
        ...querySafe(item, "button.comment-reply-expand-btn"),
        ...querySafe(item, "button, span, div")
      ];
      const seen = new Set();
      for (const el of cands) {
        if (seen.has(el)) continue;
        seen.add(el);
        const t = (el.textContent || "").trim();
        const isInitial = /^展开\s*\d+\s*条回复$|^展开回复$/.test(t);
        const isMore = /^展开更多(?:回复)?$/.test(t);
        if (allowMoreOnly ? !isMore : !(isInitial || isMore)) continue;
        if (!(el.matches && el.matches("button.comment-reply-expand-btn"))) {
          const hasMatchingChild = Array.from(el.children || []).some(ch => /^展开/.test((ch.textContent || "").trim()));
          if (hasMatchingChild) continue;
        }
        const target = (el.querySelector && el.querySelector("span")) || el;
        const r = target.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.height < 60) {
          return { btn: el, target: target, label: t };
        }
      }
      return null;
    };

    let picked = null;
    if (matchedIdx >= 0 && matchedIdx < topItems.length) {
      picked = findExpandBtn(topItems[matchedIdx]);
    }
    if (!picked && (wantAuthor || wantText)) {
      for (const it of topItems) {
        const txt = it.innerText || "";
        const authorOk = !wantAuthor || txt.includes(wantAuthor);
        const textOk = !wantText || txt.includes(wantText);
        if (authorOk && textOk) {
          const b = findExpandBtn(it);
          if (b) { picked = b; break; }
        }
      }
    }
    if (!picked && !hasFilter) {
      for (const it of topItems) {
        const b = findExpandBtn(it);
        if (b) { picked = b; break; }
      }
    }
    if (!picked) return { found: false, reason: "expand_button_not_found" };

    const lr = list.getBoundingClientRect();
    const rBefore = picked.target.getBoundingClientRect();
    const wasOffscreen = (
      rBefore.top < Math.max(0, lr.top)
      || rBefore.bottom > Math.min(vh, lr.bottom)
    );
    if (typeof picked.target.scrollIntoView === "function") {
      picked.target.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" });
    }
    const r = picked.target.getBoundingClientRect();
    return {
      found: true,
      label: picked.label,
      was_offscreen: wasOffscreen,
      x: Math.round((r.left + r.width / 2) * 10) / 10,
      y: Math.round((r.top + r.height / 2) * 10) / 10
    };
  }

  if (action === "work_summary_dom") {
    const h1 = document.querySelector('[data-e2e="article-title"], [data-e2e="detail-video-info"] h1, h1');
    let author = "";
    const ui = document.querySelector('[data-e2e="user-info"], [data-e2e="video-author-uniqueid"], [data-e2e="user-info-nickname"]');
    if (ui) {
      const a = ui.querySelector('a[href*="/user/"]');
      author = (a && (a.innerText || "").trim()) || ((ui.innerText || "").split(/\n+/)[0] || "").trim();
    }
    const cIcon = document.querySelector('[data-e2e="feed-comment-icon"], [data-e2e="comment-count"]');
    const cText = cIcon ? (cIcon.innerText || cIcon.textContent || "").trim() : "";
    return {
      title: h1 ? (h1.innerText || "").trim().slice(0, 300) : "",
      page_title: document.title || "",
      author: author,
      ui_comment_text: cText.slice(0, 40)
    };
  }

  if (action === "video_dom_meta") {
    const v = querySafe(document, "video").find(x => x.getBoundingClientRect().width > 100)
      || document.querySelector("video");
    const descEl = document.querySelector('[data-e2e="detail-video-info"] h1, h1, [data-e2e="detail-video-info"]');
    let author = "";
    const authorEl = document.querySelector('[data-e2e="video-author-uniqueid"], [data-e2e="user-info-nickname"]');
    if (authorEl && (authorEl.innerText || "").trim()) {
      author = authorEl.innerText.trim();
    } else {
      const links = querySafe(document, 'a[href*="/user/"]').filter(a => {
        const href = a.getAttribute("href") || "";
        if (href.includes("/user/self")) return false;
        const r = a.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.x > vw * 0.62 && r.y < vh * 0.42 && (a.innerText || "").trim();
      });
      if (links.length) author = links[0].innerText.trim();
    }
    return {
      ua: (typeof navigator !== "undefined" && navigator.userAgent) ? navigator.userAgent : "",
      page_title: document.title || "",
      desc: descEl ? (descEl.innerText || "").trim().slice(0, 600) : "",
      author: author,
      duration: v && Number.isFinite(v.duration) ? +v.duration.toFixed(3) : 0,
      vw: v ? v.videoWidth : 0,
      vh: v ? v.videoHeight : 0,
      current_src: v ? (v.currentSrc || v.src || "") : "",
      sources: v ? querySafe(v, "source").map(s => s.src || "").filter(Boolean) : []
    };
  }

  // --- Browse Discovery & Feed DOM Actions ---

  if (action === "notice_probe_btn") {
    const hdrEl = document.querySelector("#douyin-header, header");
    const hdr = hdrEl ? hdrEl : document;
    const maxHdrBottom = hdrEl
      ? Math.max(80, (hdrEl.getBoundingClientRect().bottom || 56) + 40)
      : Math.max(80, vh * 0.16);
    const matchNotice = (el) => {
      const r = el.getBoundingClientRect();
      if (r.width < 16 || r.height < 16 || r.width > 140 || r.height > 80 || r.bottom > maxHdrBottom) return false;
      const txt = (el.innerText || "").trim().replace(/\s+/g, "");
      return txt === "通知" || /^通知\d*\+?$/.test(txt);
    };
    let target = querySafe(hdr, '[data-e2e="something-button"]').find(matchNotice) || null;
    if (!target) {
      for (const sel of ['[data-e2e="douyin-header-notice"]', '[data-e2e="header-notice"]', '[aria-label*="通知"]']) {
        const cands = querySafe(hdr, sel).filter(el => {
          const r = el.getBoundingClientRect();
          return r.width >= 16 && r.height >= 16 && r.top >= 0 && r.bottom <= maxHdrBottom;
        });
        if (cands.length) { target = cands[0]; break; }
      }
    }
    if (!target) {
      const cands = querySafe(hdr, "div, span, button, a").filter(matchNotice);
      cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
      target = cands[0] || null;
    }
    if (!target) return { found: false };
    const r = target.getBoundingClientRect();
    return {
      found: true,
      e2e: target.getAttribute("data-e2e") || "",
      x: +(r.x + r.width / 2).toFixed(1),
      y: +(r.y + r.height / 2).toFixed(1),
      text: (target.innerText || "").trim().slice(0, 30)
    };
  }

  if (action === "notice_panel_open") {
    const cf = document.querySelector('[data-e2e="cur-filter"]');
    if (!cf) return false;
    const r = cf.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  }

  if (action === "notice_cur_filter") {
    const el = document.querySelector('[data-e2e="cur-filter"]');
    if (!el) return { found: false };
    const r = el.getBoundingClientRect();
    if (r.width <= 4 || r.height <= 4) return { found: false };
    return {
      found: true,
      text: (el.innerText || "").trim(),
      x: +(r.x + r.width / 2).toFixed(1),
      y: +(r.y + r.height / 2).toFixed(1)
    };
  }

  if (action === "notice_filter_option") {
    const label = safeStr(opts.label, 40);
    const isVis = (el) => {
      const r = el.getBoundingClientRect();
      return r.width > 10 && r.height > 10 && r.top >= 0 && r.bottom <= vh;
    };
    const matchOpt = (el) => isVis(el) && (el.innerText || "").trim().replace(/\s+/g, "") === label;
    let opt = querySafe(document, '[role="option"], [role="menuitem"], li').find(matchOpt) || null;
    if (!opt) {
      const cf = document.querySelector('[data-e2e="cur-filter"]');
      const popRoot = cf ? ((cf.closest && cf.closest('[class*="popover"], [role="dialog"]')) || cf.parentElement) : null;
      const root = popRoot ? popRoot : document;
      const cands = querySafe(root, "div, span, li").filter(el => el !== cf && matchOpt(el));
      cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
      opt = cands[0] || null;
    }
    if (!opt) return { found: false };
    const r = opt.getBoundingClientRect();
    return { found: true, x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
  }

  if (action === "notice_dom_fallback") {
    const maxOut = Number(opts.max_out) || 40;
    const nameCards = querySafe(document, '[data-e2e="user-name-card"]');
    const out = [];
    const seenCards = new Set();
    if (nameCards.length) {
      for (let i = 0; i < nameCards.length && out.length < maxOut; i++) {
        const nc = nameCards[i];
        const card = (nc.closest && nc.closest("li")) || (nc.parentElement && nc.parentElement.parentElement) || nc.parentElement || nc;
        if (seenCards.has(card)) continue;
        seenCards.add(card);
        const txt = safeStr((card.innerText || "").trim().replace(/\s+/g, " "), 240);
        if (!txt) continue;
        const userA = card.querySelector('a[href*="/user/"]');
        const workA = card.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
        const secM = userA ? (userA.getAttribute("href") || "").match(/\/user\/([^/?#]+)/) : null;
        const workM = workA ? (workA.getAttribute("href") || "").match(/\/(video|note|article)\/(\d{15,22})/) : null;
        const unreadDot = Boolean(card.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
        const hasFollowBtn = Boolean(card.querySelector('[data-e2e="notice-follow-button"]'));
        out.push({
          notice_id: (card.getAttribute && card.getAttribute("data-notice-id")) || ("dom_" + (i + 1)),
          type: hasFollowBtn && /关注/.test(txt) ? "follow" : undefined,
          from_user: {
            nickname: safeStr((nc.innerText || "").trim(), 60),
            sec_uid: secM ? decodeURIComponent(secM[1]) : "",
            unique_id: ""
          },
          content: txt,
          aweme_id: workM ? workM[2] : "",
          work_url: workM ? ("https://www.douyin.com/" + workM[1] + "/" + workM[2]) : "",
          cid: "",
          time: "",
          is_unread: unreadDot
        });
      }
      return out;
    }
    const pop = document.querySelector('[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"], [class*="notification"]')
      || document.querySelector('[role="dialog"], [class*="popover"]');
    if (!pop) return [];
    const rows = querySafe(pop, 'li, [class*="notice-item"], [class*="NoticeItem"]');
    for (let i = 0; i < rows.length && out.length < maxOut; i++) {
      const row = rows[i];
      const txt = safeStr((row.innerText || "").trim().replace(/\s+/g, " "), 240);
      if (!txt) continue;
      const userA = row.querySelector('a[href*="/user/"]');
      const workA = row.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
      const secM = userA ? (userA.getAttribute("href") || "").match(/\/user\/([^/?#]+)/) : null;
      const workM = workA ? (workA.getAttribute("href") || "").match(/\/(video|note|article)\/(\d{15,22})/) : null;
      const unreadDot = Boolean(row.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
      out.push({
        notice_id: (row.getAttribute && row.getAttribute("data-notice-id")) || ("dom_" + (i + 1)),
        from_user: {
          nickname: userA ? safeStr((userA.innerText || "").trim(), 60) : "",
          sec_uid: secM ? decodeURIComponent(secM[1]) : "",
          unique_id: ""
        },
        content: txt,
        aweme_id: workM ? workM[2] : "",
        work_url: workM ? ("https://www.douyin.com/" + workM[1] + "/" + workM[2]) : "",
        cid: "",
        time: "",
        is_unread: unreadDot
      });
    }
    return out;
  }

  if (action === "notice_dom_online_map") {
    const out = {};
    const isVis = (el) => {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };
    const findPanelRoot = () => {
      const anchor =
        querySafe(document, '[data-e2e="cur-filter"]').find(isVis)
        || querySafe(document, '[data-e2e="user-name-card"]').find(isVis)
        || querySafe(document, '[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"]').find(isVis);
      if (!anchor) return null;
      const best = anchor.closest ? anchor.closest('[data-e2e="notice-list"], [class*="popover"], [role="dialog"]') : null;
      if (best && isVis(best)) {
        const br = best.getBoundingClientRect();
        if (br.width <= 820) return best;
      }
      let cur = anchor.parentElement;
      let chosen = anchor.parentElement || anchor;
      for (let i = 0; i < 8 && cur && cur !== document.body && cur !== document.documentElement; i++) {
        const r = cur.getBoundingClientRect();
        if (r.width >= 220 && r.width <= 760 && r.height >= 120 && r.height <= vh) {
          chosen = cur;
        }
        if (r.width > 820) break;
        cur = cur.parentElement;
      }
      return chosen;
    };
    const panelRoot = findPanelRoot();
    if (!panelRoot) return out;

    const ONLINE_EXACT_RE = /^(?:刚刚在线|刚刚活跃|\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线)$/;
    const ONLINE_STRIP_RE = /(?:刚刚在线|刚刚活跃|\d+\s*(?:分钟|小时|天)前(?:在线|活跃)|当前在线)/g;
    const BADGE_ONLY_RE = /^(?:朋友|互相关注|相互关注|粉丝|作者|刚刚在线|刚刚活跃|\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线|回关|已关注|关注)$/;

    const cleanNick = (raw) => {
      if (!raw) return "";
      const lines = String(raw).split(/[\r\n]+/).map(s => s.trim()).filter(Boolean);
      for (const ln of lines) {
        const s = ln
          .replace(ONLINE_STRIP_RE, "")
          .replace(/(?:\s+(?:朋友|互相关注|相互关注|粉丝|作者))+$/g, "")
          .trim();
        if (s && !BADGE_ONLY_RE.test(s)) return s.slice(0, 60);
      }
      return "";
    };

    const extractCleanText = (rootEl, skipEl) => {
      const parts = [];
      const walk = (node) => {
        if (!node || node === skipEl) return;
        if (node.nodeType === 3) {
          const t = (node.nodeValue || "").trim();
          if (t) parts.push(t);
          return;
        }
        if (node.nodeType === 1) {
          const nt = (node.innerText || "").trim().replace(/^[\s·•・]+|[\s·•・]+$/g, "").replace(/\s+/g, "");
          if (nt && nt.length <= 24 && ONLINE_EXACT_RE.test(nt)) return;
          for (const ch of (node.childNodes || [])) walk(ch);
        }
      };
      walk(rootEl);
      return cleanNick(parts.join("\n"));
    };

    const seenEls = new Set();
    const cands = querySafe(panelRoot, "div, span, p, em, i").filter(el => {
      if (seenEls.has(el)) return false;
      seenEls.add(el);
      if (!isVis(el)) return false;
      const hasTextChild = Array.from(el.children || []).some(ch => (ch.innerText || "").trim().length > 0);
      if (hasTextChild) return false;
      const rawT = (el.innerText || "").trim().replace(/^[\s·•・]+|[\s·•・]+$/g, "").replace(/\s+/g, "");
      if (!rawT || rawT.length > 24) return false;
      return ONLINE_EXACT_RE.test(rawT);
    });

    for (const badge of cands) {
      const rawT = (badge.innerText || "").trim().replace(/^[\s·•・]+|[\s·•・]+$/g, "").replace(/\s+/g, "");
      const m = rawT.match(ONLINE_EXACT_RE);
      if (!m) continue;
      const status = m[0];
      let child = badge;
      let cur = badge.parentElement;
      let nick = "";
      for (let depth = 0; depth < 7 && cur && cur !== panelRoot && cur !== document.body; depth++) {
        const cr = cur.getBoundingClientRect();
        if (cr.height > 220) break;
        const ncs = querySafe(cur, '[data-e2e="user-name-card"]');
        if (ncs.length === 1) {
          nick = extractCleanText(ncs[0], badge);
          if (nick) break;
        } else if (ncs.length > 1) {
          break;
        }
        const userLinks = querySafe(cur, 'a[href*="/user/"]').filter(a => !(a.contains && a.contains(badge)));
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
  }

  if (action === "notice_header_ready") {
    if (document.readyState !== "complete") return false;
    const hdr = document.querySelector("#douyin-header, header");
    if (!hdr) return false;
    const maxHdrBottom = Math.max(80, (hdr.getBoundingClientRect().bottom || 56) + 40);
    const hasE2eBell = querySafe(hdr, '[data-e2e="something-button"]').some(el => {
      const r = el.getBoundingClientRect();
      if (r.width < 16 || r.height < 16 || r.width > 140 || r.bottom > maxHdrBottom) return false;
      const txt = (el.innerText || "").trim().replace(/\s+/g, "");
      return txt === "通知" || /^通知\d*\+?$/.test(txt);
    });
    return hasE2eBell && Boolean(document.querySelector('[data-e2e="user-info"]'));
  }

  if (action === "notice_scroll_popover") {
    const deltaY = Number(opts.delta_y) || 360;
    const cf = document.querySelector('[data-e2e="cur-filter"]');
    if (!cf) return { moved: false, reached_end: true };
    let box = cf;
    for (let i = 0; i < 8 && box.parentElement; i++) {
      const r = box.getBoundingClientRect();
      if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
      box = box.parentElement;
    }
    const sc = querySafe(box, "div").find(el => {
      const cs = getStyle(el);
      return /(auto|scroll)/.test(cs.overflowY || "") && el.scrollHeight > el.clientHeight + 8;
    }) || box;
    const before = sc.scrollTop || 0;
    const maxT = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
    if (maxT <= before + 2) return { moved: false, reached_end: true, top: Math.round(before), max_top: Math.round(maxT) };
    sc.scrollTop = Math.min(maxT, before + deltaY);
    sc.dispatchEvent(new Event('scroll', {bubbles: true}));
    const after = sc.scrollTop || 0;
    return {
      moved: after !== before,
      reached_end: after >= maxT - 4 || /暂时没有更多了/.test(box.innerText || ""),
      top: Math.round(after),
      max_top: Math.round(maxT)
    };
  }

  if (action === "notice_modal_ready") {
    const list = findVisibleCommentList(100, 100, false);
    const items = list ? querySafe(list, '[data-e2e="comment-item"]').length : 0;
    return {
      href: (window.location && window.location.href) ? String(window.location.href) : "",
      has_list: Boolean(list),
      items: items
    };
  }

  if (action === "feed_arrow_btn") {
    const arrowE2e = safeStr(opts.arrow_e2e, 80);
    const el = arrowE2e ? document.querySelector('[data-e2e="' + arrowE2e + '"]') : null;
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (r.width <= 4 || r.height <= 4) return null;
    return { x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1) };
  }

  if (action === "feed_recommend_nav") {
    const a = querySafe(document, "a[href]").find(e =>
      (e.innerText || "").trim() === "推荐" && e.getBoundingClientRect().left < Math.max(200, vw * 0.22)
    );
    if (!a) return null;
    const r = a.getBoundingClientRect();
    return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
  }

  if (action === "hotboard_dom_links") {
    const container = document.querySelector('[data-e2e="feed-right-list-container"]');
    const links = container
      ? querySafe(container, 'li a[href*="/hot/"]')
      : querySafe(document, 'a[href*="/hot/"]').filter(a =>
          !(a.closest && a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]'))
        );
    const out = [];
    for (let i = 0; i < links.length; i++) {
      const a = links[i];
      const href = a.getAttribute("href") || "";
      const li = (a.closest && a.closest("li")) || a;
      const text = safeStr((a.innerText || "").trim().replace(/\s+/g, " "), 160);
      const rowText = safeStr((li.innerText || "").trim().replace(/\s+/g, " "), 220);
      out.push({ dom_index: i, href: href, text: text, row_text: rowText });
    }
    return out;
  }

  // --- Core Declarative Locator Actions ---

  const resolveScopes = () => {
    const scopeSels = Array.isArray(opts.scope_selectors)
      ? opts.scope_selectors
      : (opts.scope_selector ? [opts.scope_selector] : []);
    if (!scopeSels.length) {
      return [{ root: document, scope_selector: null }];
    }
    const scopes = [];
    const seen = new Set();
    for (const sel of scopeSels) {
      const matches = querySafe(document, sel);
      for (const el of matches) {
        if (seen.has(el)) continue;
        if (opts.scope_attr_name && opts.scope_attr_value !== undefined && opts.scope_attr_value !== null) {
          const av = el.getAttribute ? String(el.getAttribute(opts.scope_attr_name) || "") : "";
          if (av && av !== String(opts.scope_attr_value)) continue;
        }
        seen.add(el);
        scopes.push({ root: el, scope_selector: sel });
      }
      if (scopes.length && opts.stop_at_first_scope !== false) break;
    }
    return scopes;
  };

  const checkOcclusionAt = (el, cx, cy, allowParentSel) => {
    if (typeof document.elementFromPoint !== "function") {
      return { ok: true, occluded: false, in_header: false, hit_tag: null, reason: "elementFromPoint_unavailable" };
    }
    const px = Math.max(1, Math.min(vw - 1, cx));
    const py = Math.max(1, Math.min(vh - 1, cy));
    let hit = null;
    try { hit = document.elementFromPoint(px, py); } catch (_) { hit = null; }
    if (!hit) {
      return { ok: false, occluded: true, in_header: false, hit_tag: null, reason: "no_element_at_point" };
    }
    const inHeader = Boolean(hit.closest && hit.closest("#douyin-header, header"));
    const isSelfOrChild = Boolean(hit === el || (el.contains && el.contains(hit)));
    let allowedParent = false;
    if (!isSelfOrChild && allowParentSel && hit.closest) {
      const pEl = el.closest ? el.closest(allowParentSel) : null;
      if (pEl && (hit === pEl || (pEl.contains && pEl.contains(hit)))) {
        allowedParent = true;
      }
    }
    const occluded = !(isSelfOrChild || allowedParent) || inHeader;
    return {
      ok: !occluded,
      occluded: occluded,
      in_header: inHeader,
      hit_tag: safeStr(hit.tagName || "", 24),
      hit_e2e: hit.getAttribute ? (hit.getAttribute("data-e2e") || null) : null,
      reason: inHeader ? "occluded_by_header" : (occluded ? "occluded_by_overlay" : "clear")
    };
  };

  const matchesConstraints = (el, r) => {
    const reasons = [];
    const cs = getStyle(el);
    if (!isDisplayed(el)) reasons.push("hidden_style");
    if (opts.require_pointer_events !== false && String(cs.pointerEvents || "").toLowerCase() === "none") {
      reasons.push("pointer_events_none");
    }
    const minW = typeof opts.min_width === "number" ? opts.min_width : 1.0;
    const minH = typeof opts.min_height === "number" ? opts.min_height : 1.0;
    if (r.width < minW) reasons.push("width_lt_min");
    if (r.height < minH) reasons.push("height_lt_min");
    if (typeof opts.max_width === "number" && r.width > opts.max_width) reasons.push("width_gt_max");
    if (typeof opts.max_height === "number" && r.height > opts.max_height) reasons.push("height_gt_max");

    if (typeof opts.min_left_ratio === "number" && r.left < vw * opts.min_left_ratio) reasons.push("left_lt_ratio");
    if (typeof opts.max_left_ratio === "number" && r.left > vw * opts.max_left_ratio) reasons.push("left_gt_ratio");
    if (typeof opts.min_right_ratio === "number" && r.right < vw * opts.min_right_ratio) reasons.push("right_lt_ratio");
    if (typeof opts.max_right_ratio === "number" && r.right > vw * opts.max_right_ratio) reasons.push("right_gt_ratio");
    if (typeof opts.min_top_ratio === "number" && r.top < vh * opts.min_top_ratio) reasons.push("top_lt_ratio");
    if (typeof opts.max_top_ratio === "number" && r.top > vh * opts.max_top_ratio) reasons.push("top_gt_ratio");
    if (typeof opts.min_width_ratio === "number" && r.width < vw * opts.min_width_ratio) reasons.push("width_lt_ratio");
    if (typeof opts.min_height_ratio === "number" && r.height < vh * opts.min_height_ratio) reasons.push("height_lt_ratio");

    const txt = safeStr((el.innerText || el.textContent || "").replace(/\s+/g, " ").trim(), 160);
    if (opts.text_exact !== undefined && opts.text_exact !== null) {
      if (txt !== String(opts.text_exact).trim()) reasons.push("text_exact_mismatch");
    }
    if (opts.text_regex) {
      try {
        const re = new RegExp(opts.text_regex);
        if (!re.test(txt)) reasons.push("text_regex_mismatch");
      } catch (_) {}
    }
    if (opts.exclude_text_regex) {
      try {
        const re = new RegExp(opts.exclude_text_regex);
        if (re.test(txt)) reasons.push("text_excluded");
      } catch (_) {}
    }
    if (opts.exclude_closest && el.closest) {
      try {
        if (el.closest(opts.exclude_closest)) reasons.push("excluded_ancestor");
      } catch (_) {}
    }
    return { ok: reasons.length === 0, reasons: reasons, text: txt };
  };

  if (action === "clear_tag") {
    const attr = String(opts.tag_attr || "data-douyin-bot-target");
    const nonce = opts.tag_nonce ? String(opts.tag_nonce) : "";
    const sel = nonce ? ("[" + attr + '="' + nonce.replace(/"/g, "") + '"]') : ("[" + attr + "]");
    const nodes = querySafe(document, sel);
    for (const n of nodes) {
      try { n.removeAttribute(attr); } catch (_) {}
    }
    return { ok: true, cleared: nodes.length };
  }

  if (action === "check_occlusion") {
    const sel = String(opts.selector || "");
    const el = sel ? querySafe(document, sel)[0] : null;
    if (!el) return { ok: false, found: false, reason: "element_not_found" };
    const r = toRectObj(el);
    const cx = typeof opts.x === "number" ? opts.x : (r.left + r.width / 2);
    const cy = typeof opts.y === "number" ? opts.y : (r.top + r.height / 2);
    const occ = checkOcclusionAt(el, cx, cy, opts.allow_parent_selector || null);
    const needsHeaderComp = Boolean(r.top < safeTop || occ.in_header);
    return {
      ok: occ.ok,
      found: true,
      rect: r,
      point: { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 },
      header_safe_top: safeTop,
      needs_header_compensation: needsHeaderComp,
      compensation_delta: needsHeaderComp ? Math.round((r.top - safeTop - 16) * 10) / 10 : 0,
      occlusion: occ
    };
  }

  const selectors = Array.isArray(opts.selectors)
    ? opts.selectors
    : (opts.selector ? [opts.selector] : []);
  if (!selectors.length) {
    return { ok: false, found: false, reason: "no_selectors_provided", header: headerInfo };
  }

  const scopes = resolveScopes();
  if (!scopes.length) {
    return { ok: false, found: false, reason: "scope_not_found", header: headerInfo, candidates: [] };
  }

  const includeHidden = Boolean(opts.include_hidden);
  const maxCandidates = Math.max(1, Math.min(200, Number(opts.limit) || 30));
  const candidates = [];
  const rejected = [];
  const seenEls = new Set();

  for (let tierIdx = 0; tierIdx < selectors.length; tierIdx++) {
    const sel = String(selectors[tierIdx] || "").trim();
    if (!sel) continue;
    for (const sc of scopes) {
      const nodes = querySafe(sc.root, sel);
      for (let i = 0; i < nodes.length; i++) {
        const el = nodes[i];
        if (seenEls.has(el)) continue;
        seenEls.add(el);
        const r = toRectObj(el) || { x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 };
        const check = matchesConstraints(el, r);
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const inViewport = Boolean(
          r.width > 0 && r.height > 0 &&
          r.top >= safeTop && r.bottom <= vh - bottomMargin &&
          r.left >= 0 && r.right <= vw
        );
        const visible = Boolean(isDisplayed(el) && r.width > 0 && r.height > 0);
        if (!check.ok && !includeHidden) {
          if (rejected.length < 30) {
            rejected.push({ selector: sel, tier: tierIdx, rect: r, reasons: check.reasons });
          }
          continue;
        }
        candidates.push({
          el: el,
          tier: tierIdx,
          selector: sel,
          scope_selector: sc.scope_selector,
          tag: safeStr(el.tagName || "", 24),
          e2e: el.getAttribute ? (el.getAttribute("data-e2e") || null) : null,
          e2e_state: el.getAttribute ? (el.getAttribute("data-e2e-state") || null) : null,
          aria_label: el.getAttribute ? (el.getAttribute("aria-label") || null) : null,
          aria_pressed: el.getAttribute ? (el.getAttribute("aria-pressed") || null) : null,
          role: el.getAttribute ? (el.getAttribute("role") || null) : null,
          href: el.getAttribute ? (el.getAttribute("href") || null) : null,
          text: check.text,
          visible: visible,
          constraints_ok: check.ok,
          constraint_reasons: check.reasons,
          in_viewport: inViewport,
          rect: r,
          center: { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 },
          dist_center: Math.abs(cy - vh / 2)
        });
      }
    }
    if (candidates.length && opts.stop_at_first_tier) break;
  }

  if (!candidates.length) {
    return {
      ok: false,
      found: false,
      reason: "no_matching_candidates",
      header: headerInfo,
      rejected_count: rejected.length,
      rejected: rejected.slice(0, 10),
      candidates: []
    };
  }

  candidates.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    if (a.constraints_ok !== b.constraints_ok) return a.constraints_ok ? -1 : 1;
    if (a.visible !== b.visible) return a.visible ? -1 : 1;
    if (a.in_viewport !== b.in_viewport) return a.in_viewport ? -1 : 1;
    return a.dist_center - b.dist_center;
  });

  const best = candidates[0];
  let scrolled = false;
  if (opts.scroll_into_view && best.el && best.visible && !best.in_viewport && typeof best.el.scrollIntoView === "function") {
    try {
      best.el.scrollIntoView({ block: opts.scroll_block || "center", inline: "nearest" });
      scrolled = true;
      const r2 = toRectObj(best.el);
      if (r2) {
        best.rect = r2;
        best.center = {
          x: Math.round((r2.left + r2.width / 2) * 10) / 10,
          y: Math.round((r2.top + r2.height / 2) * 10) / 10
        };
        best.in_viewport = Boolean(
          r2.top >= safeTop && r2.bottom <= vh - bottomMargin && r2.left >= 0 && r2.right <= vw
        );
      }
    } catch (_) {}
  }

  let occlusion = null;
  if (opts.check_occlusion && best.el && best.visible) {
    occlusion = checkOcclusionAt(best.el, best.center.x, best.center.y, opts.allow_parent_selector || null);
  }

  let taggedNonce = null;
  if (opts.tag_nonce && best.el && typeof best.el.setAttribute === "function") {
    const attr = String(opts.tag_attr || "data-douyin-bot-target");
    taggedNonce = String(opts.tag_nonce);
    try { best.el.setAttribute(attr, taggedNonce); } catch (_) { taggedNonce = null; }
  }

  const stripEl = (c) => ({
    tier: c.tier,
    selector: c.selector,
    scope_selector: c.scope_selector,
    tag: c.tag,
    e2e: c.e2e,
    e2e_state: c.e2e_state,
    aria_label: c.aria_label,
    aria_pressed: c.aria_pressed,
    role: c.role,
    href: c.href,
    text: c.text,
    visible: c.visible,
    constraints_ok: c.constraints_ok,
    constraint_reasons: c.constraint_reasons,
    in_viewport: c.in_viewport,
    rect: c.rect,
    center: c.center
  });

  const bestOut = stripEl(best);
  bestOut.scrolled = scrolled;
  bestOut.occlusion = occlusion;
  bestOut.tag_nonce = taggedNonce;
  bestOut.needs_header_compensation = Boolean(
    best.rect && (best.rect.top < safeTop || (occlusion && occlusion.in_header))
  );

  return {
    ok: true,
    found: true,
    degraded: best.tier > 0,
    degraded_via: best.tier > 0 ? best.selector : null,
    header: headerInfo,
    match: bestOut,
    total_candidates: candidates.length,
    candidates: opts.return_all ? candidates.slice(0, maxCandidates).map(stripEl) : undefined
  };
})