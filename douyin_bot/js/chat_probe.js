(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "inbox"); // "inbox" | "messages" | "snapshot_baseline" | "search_mode" | "scroller"
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    if (v === null || v === undefined) return "";
    const s = String(v).trim();
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const safeGet = (obj, key) => {
    if (!obj || (typeof obj !== "object" && typeof obj !== "function")) return undefined;
    try { return obj[key]; } catch (_) { return undefined; }
  };

  const getStyle = (el) => {
    try { return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {}); }
    catch (_) { return {}; }
  };

  const isVisible = (el, minW, minH) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return false;
    const cs = getStyle(el);
    if (String(cs.display || "").toLowerCase() === "none") return false;
    if (String(cs.visibility || "").toLowerCase() === "hidden") return false;
    const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
    if (!Number.isNaN(op) && op <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= (minW || 1) && r.height >= (minH || 1);
  };

  const querySafe = (root, sel) => {
    if (!root || !sel) return [];
    try { return Array.from(root.querySelectorAll(sel)); } catch (_) { return []; }
  };

  const toTimestampMs = (val) => {
    if (val === null || val === undefined || val === "") return null;
    if (typeof val === "object") {
      try {
        if (typeof val.getTime === "function") {
          const ms = val.getTime();
          if (Number.isFinite(ms) && ms > 0) return ms;
        }
      } catch (_) {}
      return null;
    }
    if (typeof val === "number" && Number.isFinite(val) && val > 0) return val;
    if (typeof val === "string" && /^\d{10,13}$/.test(val.trim())) return Number(val.trim());
    return null;
  };

  const getReactFiber = (el) => {
    if (!el) return null;
    try {
      const fk = Object.keys(el).find(k => k.startsWith("__reactFiber") || k.startsWith("__reactInternalInstance"));
      return fk ? el[fk] : null;
    } catch (_) {
      return null;
    }
  };

  // Live Deviation 3: Direct named property reads penetrate 3-level Object.create prototype chains & getters.
  const readConversationFiber = (el) => {
    let f = getReactFiber(el);
    for (let d = 0; d < 25 && f; d++, f = f.return) {
      const p = safeGet(f, "memoizedProps");
      if (!p || typeof p !== "object") continue;
      const c = safeGet(p, "conversation") || (safeGet(p, "data") && safeGet(safeGet(p, "data"), "conversation"));
      if (!c || typeof c !== "object") continue;
      const id = safeStr(safeGet(c, "id") || safeGet(c, "shortId"), 120);
      const bizType = safeGet(c, "bizType");
      const convType = safeGet(c, "type");
      const unreadCount = safeGet(c, "unreadCount");
      const coreInfo = safeGet(c, "coreInfo");
      if (!id && bizType === undefined && unreadCount === undefined && !coreInfo) continue;
      const settingInfo = safeGet(c, "settingInfo");
      const rawMuted = safeGet(c, "isMuted");
      const isMuted = typeof rawMuted === "boolean" ? rawMuted : Boolean(settingInfo && safeGet(settingInfo, "mute") === 1);
      return {
        id: id,
        short_id: safeStr(safeGet(c, "shortId"), 40),
        name: safeStr(coreInfo ? safeGet(coreInfo, "name") : safeGet(c, "name"), 80),
        biz_type: typeof bizType === "number" ? bizType : null,
        is_group: (bizType === 2) || (convType === 2) || (safeGet(c, "isGroup") === true),
        unread_count: typeof unreadCount === "number" ? unreadCount : null,
        badge_count: typeof safeGet(c, "badgeCount") === "number" ? safeGet(c, "badgeCount") : null,
        is_muted: isMuted,
        updated_at: toTimestampMs(safeGet(c, "updatedAt")),
        depth: d
      };
    }
    return null;
  };

  const readMessageFiber = (el, memberMapOut) => {
    let f = getReactFiber(el);
    let convIsGroup = null;
    const putMember = (uid, nick) => {
      if (!memberMapOut) return;
      const k = safeStr(uid, 64);
      const v = safeStr(nick, 60);
      if (k && v && !memberMapOut[k]) memberMapOut[k] = v;
    };
    const pickNick = (u) => u && typeof u === "object"
      ? safeStr(safeGet(u, "nickname") || safeGet(u, "nickName") || safeGet(u, "remarkName") || safeGet(u, "alias") || safeGet(u, "name") || safeGet(u, "displayName"), 60)
      : "";
    let foundMsg = null;
    for (let d = 0; d < 25 && f; d++, f = f.return) {
      const p = safeGet(f, "memoizedProps");
      if (!p || typeof p !== "object") continue;
      const convObj = safeGet(p, "conversation") || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
      if (convIsGroup === null) {
        if (safeGet(p, "isGroup") === true || safeGet(p, "conversationType") === 2) convIsGroup = true;
        else if (convObj && (safeGet(convObj, "bizType") === 2 || safeGet(convObj, "type") === 2)) convIsGroup = true;
      }
      const convMembers = safeGet(p, "members") || safeGet(p, "memberMap") || safeGet(p, "participants")
        || (convObj && (safeGet(convObj, "members") || safeGet(convObj, "memberMap") || safeGet(convObj, "participants")));
      if (convMembers && typeof convMembers === "object") {
        if (Array.isArray(convMembers)) {
          for (const mem of convMembers.slice(0, 200)) {
            if (mem && typeof mem === "object") {
              putMember(safeGet(mem, "userId") || safeGet(mem, "uid") || safeGet(mem, "id") || safeGet(mem, "secUid"), pickNick(mem));
            }
          }
        } else {
          try {
            for (const [mk, mv] of Object.entries(convMembers).slice(0, 200)) {
              if (typeof mv === "string") putMember(mk, mv);
              else if (mv && typeof mv === "object") putMember(safeGet(mv, "userId") || safeGet(mv, "uid") || mk, pickNick(mv));
            }
          } catch (_) {}
        }
      }
      if (foundMsg) continue;
      const m = safeGet(p, "message") || safeGet(p, "msg");
      if (!m || typeof m !== "object") continue;
      const serverId = safeStr(safeGet(m, "serverId") || safeGet(m, "server_id") || safeGet(m, "msgId"), 64);
      const clientId = safeStr(safeGet(m, "clientId") || safeGet(m, "client_id"), 64);
      const msgType = safeGet(m, "type");
      const rawContent = safeGet(m, "content");
      let parsed = safeGet(m, "parsedContent");
      if ((!parsed || typeof parsed !== "object") && typeof rawContent === "string" && rawContent.trim().startsWith("{")) {
        try { parsed = JSON.parse(rawContent); } catch (_) { parsed = null; }
      }
      if (!serverId && !clientId && msgType === undefined && !parsed) continue;
      // CRITICAL (Bug 8): NEVER read m.isMyMessage! Strictly read m.isFromMe.
      const rawIsFromMe = safeGet(m, "isFromMe");
      const ext = safeGet(m, "ext");
      const flightStatus = safeGet(m, "flightStatus");
      const serverStatus = safeGet(m, "serverStatus");
      const sender = safeStr(safeGet(m, "sender") || safeGet(m, "senderId"), 64);
      const senderNick = pickNick(safeGet(m, "senderInfo")) || pickNick(safeGet(p, "senderInfo")) || pickNick(safeGet(p, "userInfo")) || safeStr(safeGet(m, "senderName"), 60);
      if (sender && senderNick) putMember(sender, senderNick);
      foundMsg = {
        server_id: serverId,
        client_id: clientId,
        msg_type: typeof msgType === "number" ? msgType : null,
        is_from_me: typeof rawIsFromMe === "boolean" ? rawIsFromMe : null,
        sender_id: sender,
        sender_fiber: senderNick,
        created_at: toTimestampMs(safeGet(m, "createdAt")) || toTimestampMs(safeGet(m, "createTime")) || toTimestampMs(ext ? safeGet(ext, "s:server_message_create_time") : null),
        flight_status: typeof flightStatus === "number" ? flightStatus : null,
        server_status: typeof serverStatus === "number" ? serverStatus : null,
        is_delivered: flightStatus === 4,
        is_recalled: Boolean(safeGet(m, "isRecalled")),
        send_response_status: ext && safeGet(ext, "s:send_response_status") !== undefined ? String(safeGet(ext, "s:send_response_status")) : null,
        send_response_check_code: ext && safeGet(ext, "s:send_response_check_code") !== undefined ? String(safeGet(ext, "s:send_response_check_code")) : null,
        send_response_check_msg: ext ? safeStr(safeGet(ext, "s:send_response_check_msg"), 160) : null,
        is_group: convIsGroup !== null ? convIsGroup : (safeGet(m, "conversationBizType") === 2 || safeGet(m, "conversationType") === 2),
        parsed_content: parsed && typeof parsed === "object" ? {
          text: safeGet(parsed, "text") !== undefined ? safeStr(safeGet(parsed, "text"), 500) : null,
          itemId: safeGet(parsed, "itemId") || safeGet(parsed, "aweme_id") || null,
          awemeType: safeGet(parsed, "awemeType") !== undefined ? safeGet(parsed, "awemeType") : safeGet(parsed, "aweme_type"),
          content_name: safeGet(parsed, "content_name") ? safeStr(safeGet(parsed, "content_name"), 80) : null,
          content_title: safeGet(parsed, "content_title") ? safeStr(safeGet(parsed, "content_title"), 200) : null,
          image_count: safeGet(parsed, "image_count") || null
        } : null,
        depth: d
      };
    }
    if (foundMsg && convIsGroup !== null) {
      foundMsg.is_group = convIsGroup;
    }
    return foundMsg;
  };

  if (action === "search_mode") {
    // Sticky search mode detection WITHOUT hardlocking CSS Modules classes
    const searchInput = querySafe(document, 'input[placeholder*="搜索"], input[type="search"], [role="searchbox"]')
      .find(el => {
        if (!isVisible(el, 60, 16)) return false;
        const r = el.getBoundingClientRect();
        return r.left < vw * 0.45 && r.top < vh * 0.25;
      }) || null;
    const cancelBtn = querySafe(document, 'button, [role="button"], span, div')
      .find(el => {
        if (!isVisible(el, 16, 12)) return false;
        const r = el.getBoundingClientRect();
        if (r.left > vw * 0.45 || r.top > vh * 0.25 || r.width > 90 || r.height > 50) return false;
        return safeStr(el.innerText || el.textContent, 12) === "取消";
      }) || null;
    const convItems = querySafe(document, '[data-e2e="conversation-item"]');
    const visibleConvCount = convItems.filter(el => isVisible(el, 100, 36)).length;
    const listHidden = convItems.length > 0 && visibleConvCount === 0;
    const inSearchMode = Boolean(cancelBtn || listHidden);
    let cancelPt = null;
    if (cancelBtn) {
      const r = cancelBtn.getBoundingClientRect();
      cancelPt = { x: Math.round((r.left + r.width / 2) * 10) / 10, y: Math.round((r.top + r.height / 2) * 10) / 10 };
    }
    return {
      ok: true,
      in_search_mode: inSearchMode,
      list_hidden: listHidden,
      visible_conv_count: visibleConvCount,
      has_search_input: Boolean(searchInput),
      cancel_point: cancelPt
    };
  }

  if (action === "scroller") {
    // Live verified: 3rd ancestor of [data-e2e="conversation-item"] is the left scroll container
    const firstConv = querySafe(document, '[data-e2e="conversation-item"]').find(el => isVisible(el, 100, 36));
    let sc = null;
    let degradedVia = null;
    if (firstConv) {
      let cur = firstConv.parentElement;
      for (let d = 0; d < 6 && cur && cur !== document.body; d++, cur = cur.parentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) && cur.scrollHeight > cur.clientHeight + 8) {
          sc = cur;
          break;
        }
      }
    }
    if (!sc) {
      degradedVia = "geometry_left_scroll_scan";
      const cands = querySafe(document, "div, ul").filter(el => {
        if (!isVisible(el, vw * 0.12, vh * 0.22)) return false;
        const r = el.getBoundingClientRect();
        const cs = getStyle(el);
        return r.left < vw * 0.35 && r.right <= vw * 0.45 &&
          /(auto|scroll|overlay)/.test(String(cs.overflowY || "")) &&
          el.scrollHeight > el.clientHeight + 8;
      });
      cands.sort((a, b) => (b.getBoundingClientRect().height * b.getBoundingClientRect().width) - (a.getBoundingClientRect().height * a.getBoundingClientRect().width));
      sc = cands[0] || null;
    }
    if (!sc) return { ok: false, found: false, reason: "left_scroller_not_found" };
    const r = sc.getBoundingClientRect();
    const visT = Math.max(40, r.top);
    const visB = Math.min(vh - 10, r.bottom);
    return {
      ok: true,
      found: true,
      degraded_via: degradedVia,
      px: Math.round((r.left + r.width / 2) * 10) / 10,
      py: Math.round(((visT + visB) / 2) * 10) / 10,
      scroll_top: Math.round(sc.scrollTop || 0),
      scroll_height: Math.round(sc.scrollHeight || 0),
      client_height: Math.round(sc.clientHeight || 0),
      max_top: Math.max(0, Math.round((sc.scrollHeight || 0) - (sc.clientHeight || 0)))
    };
  }

  if (action === "inbox") {
    const limit = Math.max(1, Math.min(50, Number(opts.limit) || 15));
    const noiseRe = /^(保存登录信息|批量管理|日期筛选|消息|友情链接|站点地图|下载抖音|抖音电商|电子营业执照|京ICP|｜)/;
    const timeRe = /(刚刚|\d+秒前|\d+分钟前|\d+小时前|\d+天前|\d{2}:\d{2}|昨天(\s*\d{2}:\d{2})?|前天(\s*\d{2}:\d{2})?|\d{2}-\d{2})/;

    const extractDomBadges = (root) => {
      // Strictly separate real unread badge from 🔥 streak (heat_days)
      let heatDays = null;
      let heatRaw = "";
      const streakEl = root.querySelector('[class*="Streak"][class*="Text"], [class*="streakContainer"], [class*="Streak"]');
      if (streakEl && isVisible(streakEl, 4, 4)) {
        heatRaw = safeStr(streakEl.innerText || streakEl.textContent, 20);
        const m = heatRaw.match(/\d+/);
        if (m) heatDays = parseInt(m[0], 10);
      }
      let unread = "";
      const badgeNodes = querySafe(root, '.semi-badge-count, [class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], [class*="UnreadCount"]');
      for (const b of badgeNodes) {
        if (!isVisible(b, 6, 6)) continue;
        if (b.closest && b.closest('[class*="streakContainer"], [class*="Streak"]')) continue;
        const txt = safeStr(b.innerText || b.textContent, 10);
        if (/^[1-9]\d{0,2}\+?$|^99\+$/.test(txt)) {
          unread = txt;
          break;
        }
      }
      const mutedDot = root.querySelector('[class*="mutedUnread"], [class*="MutedUnread"]');
      const mutedUnread = Boolean(mutedDot && isVisible(mutedDot, 4, 4));
      const failIcon = root.querySelector('[class*="failIcon"], [class*="FailIcon"]');
      const hasFailIcon = Boolean(failIcon && isVisible(failIcon, 6, 6));
      return { unread: unread, muted_unread: mutedUnread, heat_days: heatDays, heat_raw: heatRaw, has_fail_icon: hasFailIcon };
    };

    const convItems = querySafe(document, '[data-e2e="conversation-item"]')
      .filter(el => {
        if (!isVisible(el, 120, 36)) return false;
        const r = el.getBoundingClientRect();
        return r.top >= 30 && r.bottom <= vh + 20;
      })
      .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);

    const conversations = [];
    let degradedVia = null;

    if (convItems.length) {
      for (const el of convItems.slice(0, limit)) {
        const fiber = readConversationFiber(el);
        const badges = extractDomBadges(el);
        const rawLines = String(el.innerText || el.textContent || "").split("\n").map(s => s.trim()).filter(Boolean);
        const filteredLines = [];
        let skipHeat = false;
        let skipUnread = false;
        for (const ln of rawLines) {
          if (!skipHeat && badges.heat_days !== null && (ln === String(badges.heat_days) || (badges.heat_raw && ln === badges.heat_raw))) {
            skipHeat = true;
            continue;
          }
          if (!skipUnread && badges.unread && ln === badges.unread) {
            skipUnread = true;
            continue;
          }
          filteredLines.push(ln);
        }
        const timeIdx = filteredLines.findIndex(x => timeRe.test(x));
        const domName = filteredLines[0] || "";
        const timeStr = timeIdx >= 0 ? filteredLines[timeIdx] : "";
        const preview = timeIdx >= 0 ? filteredLines.slice(timeIdx + 1).join(" ") : filteredLines.slice(1).join(" ");
        const name = (fiber && fiber.name) || domName;
        if (!name || noiseRe.test(name)) continue;

        let unreadStr = badges.unread;
        if (!unreadStr && fiber && typeof fiber.unread_count === "number" && fiber.unread_count > 0 && !fiber.is_muted) {
          unreadStr = fiber.unread_count > 99 ? "99+" : String(fiber.unread_count);
        }
        const mutedUnread = badges.muted_unread || Boolean(fiber && fiber.is_muted && typeof fiber.unread_count === "number" && fiber.unread_count > 0);
        const r = el.getBoundingClientRect();

        conversations.push({
          name: safeStr(name, 80),
          unread: unreadStr,
          unread_count_fiber: fiber ? fiber.unread_count : null,
          muted_unread: mutedUnread,
          is_muted: fiber ? fiber.is_muted : mutedUnread,
          heat_days: badges.heat_days,
          is_group: fiber ? fiber.is_group : null,
          conversation_id: fiber ? fiber.id : "",
          has_fail_icon: badges.has_fail_icon,
          time: safeStr(timeStr, 40),
          preview: safeStr(preview, 90),
          source: fiber ? "data-e2e+fiber" : "data-e2e+dom",
          center: { x: Math.round((r.left + r.width / 2) * 10) / 10, y: Math.round((r.top + r.height / 2) * 10) / 10 }
        });
      }
    } else {
      degradedVia = "geometry_zone_fallback";
      const isChatPath = Boolean(window.location && String(window.location.pathname || "").startsWith("/chat"));
      const rows = querySafe(document, "div, li").filter(el => {
        if (!isVisible(el, 150, 44)) return false;
        const r = el.getBoundingClientRect();
        if (r.height > 110) return false;
        const inZone = isChatPath
          ? (r.left >= 0 && r.left < vw * 0.32 && r.top >= 40)
          : (r.left >= vw * 0.58 && r.top >= 50);
        if (!inZone) return false;
        const t = safeStr(el.innerText || el.textContent, 200);
        return Boolean(t && timeRe.test(t) && !noiseRe.test(t) && !t.includes("隐私设置"));
      });
      const byY = new Map();
      for (const el of rows) {
        const r = el.getBoundingClientRect();
        const key = Math.round(r.top / 20);
        const badges = extractDomBadges(el);
        const lines = String(el.innerText || el.textContent || "").split("\n").map(s => s.trim()).filter(Boolean);
        const prev = byY.get(key);
        if (!prev || lines.length >= prev.lines.length) {
          byY.set(key, { y: r.top, lines: lines, badges: badges, r: r });
        }
      }
      for (const row of Array.from(byY.values()).sort((a, b) => a.y - b.y).slice(0, limit)) {
        const tIdx = row.lines.findIndex(x => timeRe.test(x));
        const name = row.lines[0] || "";
        if (!name || noiseRe.test(name)) continue;
        conversations.push({
          name: safeStr(name, 80),
          unread: row.badges.unread,
          unread_count_fiber: null,
          muted_unread: row.badges.muted_unread,
          is_muted: row.badges.muted_unread,
          heat_days: row.badges.heat_days,
          is_group: null,
          conversation_id: "",
          has_fail_icon: row.badges.has_fail_icon,
          time: tIdx >= 0 ? safeStr(row.lines[tIdx], 40) : "",
          preview: safeStr(tIdx >= 0 ? row.lines.slice(tIdx + 1).join(" ") : row.lines.slice(1).join(" "), 90),
          source: "geometry_fallback",
          center: { x: Math.round((row.r.left + row.r.width / 2) * 10) / 10, y: Math.round((row.r.top + row.r.height / 2) * 10) / 10 }
        });
      }
    }

    // Header unread badges using relative viewport coordinates (right 35% of header, never r.left > 1000!)
    const headerBadges = [];
    const headerRoot = document.querySelector("#douyin-header, header");
    if (headerRoot) {
      for (const el of querySafe(headerRoot, "*")) {
        const t = safeStr(el.innerText || el.textContent, 8);
        if (!/^[1-9]\d{0,2}$|^99\+$/.test(t)) continue;
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0 && r.left >= vw * 0.60 && r.top <= vh * 0.15) {
          if (!headerBadges.includes(t)) headerBadges.push(t);
        }
      }
    }

    return {
      ok: true,
      degraded: Boolean(degradedVia),
      degraded_via: degradedVia,
      anchor_count: convItems.length,
      header_badges: headerBadges,
      conversations: conversations
    };
  }

  // action === "messages" or "snapshot_baseline"
  // Live Discovery 2: [data-e2e="msg-item-content"] is the native anchor for every message bubble!
  const findMessageListAndBoxes = () => {
    const contentAnchors = querySafe(document, '[data-e2e="msg-item-content"]');
    let listEl = null;
    let boxes = [];
    let degradedVia = null;

    if (contentAnchors.length) {
      // Walk up from first anchor to find the scrollable column-reverse/vertical list container
      let cur = contentAnchors[0].parentElement;
      for (let d = 0; d < 8 && cur && cur !== document.body; d++, cur = cur.parentElement) {
        const cs = getStyle(cur);
        if (/(auto|scroll|overlay)/.test(String(cs.overflowY || "")) || String(cs.flexDirection || "").includes("column-reverse")) {
          if (cur.querySelectorAll('[data-e2e="msg-item-content"]').length === contentAnchors.length) {
            listEl = cur;
            break;
          }
        }
      }
      if (!listEl) {
        listEl = document.querySelector('.messageMessageListlist') || contentAnchors[0].parentElement?.parentElement || document.body;
      }
      // Each message box is the direct child of listEl that contains a msg-item-content
      const seenBoxes = new Set();
      for (const anchor of contentAnchors) {
        let box = anchor;
        while (box && box.parentElement && box.parentElement !== listEl) {
          box = box.parentElement;
        }
        if (box && !seenBoxes.has(box)) {
          seenBoxes.add(box);
          boxes.push({ box: box, content: anchor });
        }
      }
    } else {
      degradedVia = "legacy_message_list_fallback";
      listEl = document.querySelector('.messageMessageListlist');
      if (listEl) {
        const rawBoxes = querySafe(listEl, '.messageMessageBoxmessageBox');
        boxes = rawBoxes.map(b => ({ box: b, content: b.querySelector('[data-e2e="msg-item-content"]') || b }));
      }
    }
    return { listEl: listEl, boxes: boxes, degradedVia: degradedVia };
  };

  const found = findMessageListAndBoxes();
  if (!found.listEl) {
    return { ok: false, error: "message_list_not_found", total_boxes: 0, items: [] };
  }

  const listRect = found.listEl.getBoundingClientRect();
  const listCs = getStyle(found.listEl);
  const isColumnReverse = String(listCs.flexDirection || "").includes("column-reverse");
  const listWidth = Math.max(1, listRect.width || vw * 0.7);
  const limit = Math.max(1, Math.min(200, Number(opts.limit) || 30));

  const failSel = ".ContentSideSendStatusretry, .ContentSideSendStatustoRetry, .ContentSideSendStatusicon, [class*='SendStatus'][class*='retry'], [class*='SendStatus'][class*='fail'], [aria-label*='重发'], [title*='重发']";
  const sendingSel = ".ContentSideSendStatussending, .ContentSideSendStatussendingText, .im-saas-message-spin, .semi-spin-wrapper, [class*='SendStatus'][class*='sending']";
  const sendedSel = ".ContentSideSendStatussended";

  let isGroup = Boolean(document.querySelector('#semiTabannouncement, #semiTabPanelannouncement, [class*="groupMember"], [class*="GroupMember"]'));
  const memberMap = {};
  let totalErrorIcons = 0;
  let selfCount = 0;
  const items = [];
  const timeSepRe = /^(?:刚刚|\d+秒前|\d+分钟前|\d+小时前|\d+天前|\d{1,2}:\d{2}|(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])(?:\s*\d{1,2}:\d{2})?|\d{2,4}[-年/]\d{1,2}[-月/]\d{1,2}日?(?:\s*\d{1,2}:\d{2})?)$/;

  const extractDomContentWithoutRef = (contentEl, refEl, quotedText) => {
    if (!contentEl) return "";
    if (refEl && typeof contentEl.cloneNode === "function") {
      try {
        const clone = contentEl.cloneNode(true);
        if (clone && typeof clone.querySelectorAll === "function") {
          for (const rn of Array.from(clone.querySelectorAll('[data-e2e="msg-item-reference"]'))) {
            if (typeof rn.remove === "function") rn.remove();
            else if (rn.parentElement && typeof rn.parentElement.removeChild === "function") rn.parentElement.removeChild(rn);
          }
          return safeStr(clone.innerText !== undefined ? clone.innerText : clone.textContent, 500);
        }
      } catch (_) {}
    }
    let raw = safeStr(contentEl.innerText !== undefined ? contentEl.innerText : contentEl.textContent, 500);
    if (quotedText && raw.includes(quotedText)) {
      raw = raw.replace(quotedText, "").trim();
    }
    return safeStr(raw, 500);
  };

  for (let i = 0; i < found.boxes.length; i++) {
    const entry = found.boxes[i];
    const box = entry.box;
    const content = entry.content;
    const fiber = readMessageFiber(content, memberMap) || readMessageFiber(box, memberMap);
    if (fiber && fiber.is_group === true) isGroup = true;

    // Zero-class geometry self/other fallback (Live Discovery 2):
    // self: avatar right of content (avatar.x > content.x) & content center ratio > 0.5
    const cr = content.getBoundingClientRect();
    const contentCenterRatio = (cr.left + cr.width / 2 - listRect.left) / listWidth;
    const avatarEl = box.querySelector('img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]');
    let geomIsFromMe = contentCenterRatio > 0.52;
    if (avatarEl && isVisible(avatarEl, 12, 12) && cr.width > 0) {
      const ar = avatarEl.getBoundingClientRect();
      if (Math.abs(ar.left - cr.left) > 20) {
        geomIsFromMe = ar.left > cr.left;
      }
    }

    const isFromMe = (fiber && fiber.is_from_me !== null) ? fiber.is_from_me : geomIsFromMe;
    if (isFromMe) selfCount++;

    const rawAvatarAlt = avatarEl && avatarEl.getAttribute
      ? safeStr(avatarEl.getAttribute("alt") || avatarEl.getAttribute("title") || "", 60)
      : "";
    const avatarAlt = /^(?:avatar|user|头像|用户头像)$/i.test(rawAvatarAlt) ? "" : rawAvatarAlt;

    // Extract DOM sender nickname & DOM time separator outside [data-e2e="msg-item-content"]
    let senderDom = "";
    const explicitNameEl = box.querySelector('[class*="avatarName"], [class*="AvatarName"], [data-e2e="msg-sender-name"]');
    if (explicitNameEl && isVisible(explicitNameEl, 4, 4)) {
      senderDom = safeStr(explicitNameEl.innerText || explicitNameEl.textContent, 60);
    }
    let timeDom = "";
    const explicitTimeEl = box.querySelector('[class*="timeLayout"], [class*="TimeLayout"], time');
    if (explicitTimeEl && isVisible(explicitTimeEl, 4, 4)) {
      timeDom = safeStr(explicitTimeEl.innerText || explicitTimeEl.textContent, 40);
    }
    if (!senderDom || !timeDom) {
      for (const el of querySafe(box, "span, div, p")) {
        if (el === content || (content.contains && content.contains(el))) continue;
        if (el.closest && el.closest('[data-e2e="msg-item-content"], [data-e2e="msg-item-reference"]')) continue;
        if (el.children && el.children.length > 0) continue;
        if (!isVisible(el, 4, 4)) continue;
        const txt = safeStr(el.innerText || el.textContent, 60);
        if (!txt) continue;
        if (!timeDom && timeSepRe.test(txt)) {
          timeDom = txt;
          continue;
        }
        if (!senderDom && !isFromMe && !timeSepRe.test(txt) && txt.length <= 32 && !/^(?:已送达|已读|重发|!|！)$/.test(txt)) {
          const er = el.getBoundingClientRect();
          if (cr.top > 0 && er.bottom <= cr.top + 8) {
            senderDom = txt;
          }
        }
      }
    }
    if (fiber && fiber.sender_id && senderDom && !memberMap[fiber.sender_id]) {
      memberMap[fiber.sender_id] = senderDom;
    }

    const hasFailedIcon = Boolean(querySafe(box, failSel).some(el => isVisible(el, 6, 6)));
    if (hasFailedIcon) totalErrorIcons++;
    const isSending = Boolean(querySafe(box, sendingSel).some(el => isVisible(el, 6, 6)));
    const hasSendedBadge = Boolean(querySafe(box, sendedSel).some(el => isVisible(el, 4, 4)));

    const refEl = box.querySelector('[data-e2e="msg-item-reference"]');
    const quotedText = refEl ? safeStr(refEl.innerText || refEl.textContent, 200) : "";

    const rawTextDom = extractDomContentWithoutRef(content, refEl, quotedText);
    const fiberText = (fiber && fiber.parsed_content && fiber.parsed_content.text) ? fiber.parsed_content.text : "";
    const hasImgBubble = Boolean(querySafe(content, "img").some(img => {
      const ir = img.getBoundingClientRect();
      return ir.width >= 40 && ir.height >= 40;
    }));

    let kind = "text";
    if (fiber && fiber.msg_type === 77) kind = "share_aweme";
    else if (fiber && (fiber.msg_type === 27 || fiber.msg_type === 111)) kind = "image";
    else if (hasImgBubble && !fiberText && !rawTextDom) kind = "image";
    else if (!rawTextDom && !fiberText) kind = "other";

    const msgId = (fiber && (fiber.server_id || fiber.client_id)) || "";
    const delivered = Boolean(
      !hasFailedIcon && !isSending && (
        (fiber && fiber.is_delivered) ||
        (fiber && Boolean(fiber.server_id)) ||
        hasSendedBadge
      )
    );
    const contentRect = {
      x: Math.round((Number(cr.x !== undefined ? cr.x : cr.left) || 0) * 10) / 10,
      y: Math.round((Number(cr.y !== undefined ? cr.y : cr.top) || 0) * 10) / 10,
      width: Math.round((Number(cr.width) || 0) * 10) / 10,
      height: Math.round((Number(cr.height) || 0) * 10) / 10,
      top: Math.round((Number(cr.top) || 0) * 10) / 10,
      bottom: Math.round((Number(cr.bottom) || 0) * 10) / 10,
      left: Math.round((Number(cr.left) || 0) * 10) / 10,
      right: Math.round((Number(cr.right) || 0) * 10) / 10
    };
    const contentCenter = {
      x: Math.round((contentRect.left + contentRect.width / 2) * 10) / 10,
      y: Math.round((contentRect.top + contentRect.height / 2) * 10) / 10
    };

    items.push({
      box_idx: i,
      msg_id: msgId,
      server_id: fiber ? fiber.server_id : "",
      client_id: fiber ? fiber.client_id : "",
      msg_type: fiber ? fiber.msg_type : null,
      is_from_me: isFromMe,
      is_from_me_source: (fiber && fiber.is_from_me !== null) ? "fiber" : "geometry",
      sender_id: fiber ? fiber.sender_id : "",
      sender_dom: senderDom,
      sender_fiber: fiber ? fiber.sender_fiber : "",
      avatar_alt: avatarAlt,
      created_at: fiber ? fiber.created_at : null,
      time_dom: timeDom,
      flight_status: fiber ? fiber.flight_status : null,
      server_status: fiber ? fiber.server_status : null,
      is_delivered: delivered,
      is_sending: isSending,
      has_failed_icon: hasFailedIcon,
      send_response_status: fiber ? fiber.send_response_status : null,
      send_response_check_code: fiber ? fiber.send_response_check_code : null,
      send_response_check_msg: fiber ? fiber.send_response_check_msg : null,
      kind: kind,
      text: fiberText || rawTextDom,
      quoted: quotedText || null,
      parsed_content: fiber ? fiber.parsed_content : null,
      rect: contentRect,
      center: contentCenter,
      content_center_ratio: Math.round(contentCenterRatio * 1000) / 1000
    });
  }

  // In column-reverse, index 0 is the newest message; in normal column, index len-1 is newest.
  const newestItem = items.length ? (isColumnReverse ? items[0] : items[items.length - 1]) : null;
  const tailKey = newestItem
    ? (newestItem.server_id || newestItem.client_id || (newestItem.kind + ":" + safeStr(newestItem.text, 40) + ":" + items.length))
    : "";

  if (action === "snapshot_baseline") {
    return {
      ok: true,
      degraded: Boolean(found.degradedVia),
      degraded_via: found.degradedVia,
      title: safeStr(document.title, 80),
      total_boxes: items.length,
      is_column_reverse: isColumnReverse,
      baseline_tail_msg_key: tailKey,
      baseline_self_count: selfCount,
      baseline_error_icon_count: totalErrorIcons,
      tail_msg: newestItem
    };
  }

  const sliced = isColumnReverse ? items.slice(0, limit) : items.slice(Math.max(0, items.length - limit));
  return {
    ok: true,
    degraded: Boolean(found.degradedVia),
    degraded_via: found.degradedVia,
    title: safeStr(document.title, 80),
    is_group: isGroup,
    member_map: memberMap,
    is_column_reverse: isColumnReverse,
    total_dom_boxes: items.length,
    self_count: selfCount,
    error_icon_count: totalErrorIcons,
    tail_msg_key: tailKey,
    tail_msg: newestItem,
    scroll_top: Math.round(found.listEl.scrollTop || 0),
    scroll_height: Math.round(found.listEl.scrollHeight || 0),
    client_height: Math.round(found.listEl.clientHeight || 0),
    items: sliced
  };
})
