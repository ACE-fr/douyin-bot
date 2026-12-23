(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const targetKind = String(opts.kind || "auto");
  const maxDepth = Math.max(1, Math.min(40, Number(opts.max_depth) || 25));

  const safeStr = (v, maxLen) => {
    if (v === null || v === undefined) return "";
    const s = String(v).trim();
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const safeGet = (obj, key) => {
    if (!obj || (typeof obj !== "object" && typeof obj !== "function")) return undefined;
    try {
      return obj[key];
    } catch (_) {
      return undefined;
    }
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
    if (typeof val === "string") {
      const trimmed = val.trim();
      if (!trimmed) return null;
      if (/^\d{10,13}$/.test(trimmed)) return Number(trimmed);
      return trimmed;
    }
    return null;
  };

  const findFiberRoot = (el) => {
    if (!el || typeof el !== "object") return { fiber: null, key: null, reason: "element_missing" };
    let keys = [];
    try { keys = Object.keys(el); } catch (_) { return { fiber: null, key: null, reason: "element_keys_unreadable" }; }
    const fk = keys.find(k => k.startsWith("__reactFiber$") || k.startsWith("__reactFiber") || k.startsWith("__reactInternalInstance"));
    if (fk && el[fk]) {
      return { fiber: el[fk], key: fk, reason: null };
    }
    const ck = keys.find(k => k.startsWith("__reactContainer$"));
    if (ck && el[ck]) {
      return { fiber: el[ck], key: ck, reason: null };
    }
    const pk = keys.find(k => k.startsWith("__reactProps$"));
    if (pk && el[pk]) {
      return { fiber: { memoizedProps: el[pk], return: null }, key: pk, reason: null };
    }
    return { fiber: null, key: null, reason: "react_fiber_key_not_found" };
  };

  // CRITICAL (Live Deviation 3): conversation & message are 3-level Object.create(sdkInstance)
  // objects with prototype getters. NEVER use Object.keys() or {...obj} spread on them!
  const extractConversation = (conv) => {
    if (!conv || typeof conv !== "object") return null;
    const id = safeStr(safeGet(conv, "id") || safeGet(conv, "conversationId") || "", 120);
    const shortId = safeStr(safeGet(conv, "shortId") || safeGet(conv, "conversationShortId") || "", 40);
    const bizType = safeGet(conv, "bizType");
    const convType = safeGet(conv, "type");
    const unreadCount = safeGet(conv, "unreadCount");
    const badgeCount = safeGet(conv, "badgeCount");
    const coreInfo = safeGet(conv, "coreInfo");
    const settingInfo = safeGet(conv, "settingInfo");
    const isMuted = safeGet(conv, "isMuted");
    const isStickOnTop = safeGet(conv, "isStickOnTop");
    const isStranger = safeGet(conv, "isStrangerConversation");
    const isBlocked = safeGet(conv, "isBlocked");
    const participantCount = safeGet(conv, "participantCount");
    const toUid = safeStr(safeGet(conv, "toParticipantUserId") || "", 40);
    const toSecUid = safeStr(safeGet(conv, "toParticipantSecUserId") || "", 120);
    const updatedAt = toTimestampMs(safeGet(conv, "updatedAt"));
    const lastMsg = safeGet(conv, "lastMessage");

    const hasIdentity = Boolean(
      id || shortId || bizType !== undefined || convType !== undefined ||
      unreadCount !== undefined || (coreInfo && typeof coreInfo === "object")
    );
    if (!hasIdentity) return null;

    const muteSetting = settingInfo ? safeGet(settingInfo, "mute") : undefined;
    const effectiveMuted = typeof isMuted === "boolean"
      ? isMuted
      : (muteSetting === 1 || muteSetting === true);
    const isGroup = (bizType === 2) || (convType === 2) || (safeGet(conv, "isGroup") === true);

    return {
      id: id,
      short_id: shortId,
      biz_type: typeof bizType === "number" ? bizType : null,
      type: typeof convType === "number" ? convType : null,
      is_group: isGroup,
      name: safeStr(coreInfo ? safeGet(coreInfo, "name") : safeGet(conv, "name"), 80),
      participant_count: typeof participantCount === "number" ? participantCount : null,
      unread_count: typeof unreadCount === "number" ? unreadCount : null,
      badge_count: typeof badgeCount === "number" ? badgeCount : null,
      is_muted: Boolean(effectiveMuted),
      is_stick_on_top: Boolean(isStickOnTop || (settingInfo && safeGet(settingInfo, "stickTop") === 1)),
      is_stranger: Boolean(isStranger),
      is_blocked: Boolean(isBlocked),
      to_user_id: toUid,
      to_sec_uid: toSecUid,
      updated_at: updatedAt,
      last_message_id: lastMsg ? safeStr(safeGet(lastMsg, "serverId") || safeGet(lastMsg, "clientId"), 64) : ""
    };
  };

  const extractMessage = (m, parentProps) => {
    if (!m || typeof m !== "object") return null;
    const serverId = safeStr(safeGet(m, "serverId") || safeGet(m, "server_id") || safeGet(m, "msgId") || "", 64);
    const clientId = safeStr(safeGet(m, "clientId") || safeGet(m, "client_id") || "", 64);
    const msgType = safeGet(m, "type");
    const rawContent = safeGet(m, "content");
    let parsed = safeGet(m, "parsedContent");
    if ((!parsed || typeof parsed !== "object") && typeof rawContent === "string" && rawContent.trim().startsWith("{")) {
      try { parsed = JSON.parse(rawContent); } catch (_) { parsed = null; }
    }
    const hasIdentity = Boolean(serverId || clientId || msgType !== undefined || rawContent !== undefined || parsed);
    if (!hasIdentity) return null;

    // CRITICAL (Bug 8 live-verified): NEVER read m.isMyMessage (always true on peers!).
    // Strictly read prototype getter m.isFromMe!
    const rawIsFromMe = safeGet(m, "isFromMe");
    const isFromMe = typeof rawIsFromMe === "boolean" ? rawIsFromMe : null;

    const ext = safeGet(m, "ext");
    const extSendStatus = ext ? safeGet(ext, "s:send_response_status") : undefined;
    const extCheckCode = ext ? safeGet(ext, "s:send_response_check_code") : undefined;
    const extCheckMsg = ext ? safeStr(safeGet(ext, "s:send_response_check_msg"), 160) : "";
    const extServerTs = ext ? safeGet(ext, "s:server_message_create_time") : undefined;
    const extClientTs = ext ? safeGet(ext, "s:client_message_create_time") : undefined;

    const createdAt = toTimestampMs(safeGet(m, "createdAt"))
      || toTimestampMs(safeGet(m, "createTime"))
      || toTimestampMs(safeGet(m, "create_time"))
      || toTimestampMs(safeGet(m, "timestamp"))
      || toTimestampMs(extServerTs)
      || toTimestampMs(extClientTs);

    const serverStatus = safeGet(m, "serverStatus");
    const flightStatus = safeGet(m, "flightStatus");
    const isRecalled = Boolean(safeGet(m, "isRecalled"));
    const isMentioned = Boolean(safeGet(m, "isMentioned"));
    const convBizType = safeGet(m, "conversationBizType");
    const convType = safeGet(m, "conversationType");
    const sender = safeStr(safeGet(m, "sender") || safeGet(m, "senderId") || safeGet(m, "fromUserId"), 64);
    const secSender = safeStr(safeGet(m, "secSender") || "", 120);

    const pickNick = (u) => {
      if (!u || typeof u !== "object") return "";
      return safeStr(
        safeGet(u, "nickname") || safeGet(u, "nickName") || safeGet(u, "remarkName") ||
        safeGet(u, "alias") || safeGet(u, "name") || safeGet(u, "displayName"),
        60
      );
    };
    const senderNickname = pickNick(safeGet(m, "senderInfo"))
      || pickNick(safeGet(m, "senderUser"))
      || pickNick(safeGet(m, "userInfo"))
      || pickNick(parentProps ? safeGet(parentProps, "senderInfo") : null)
      || pickNick(parentProps ? safeGet(parentProps, "userInfo") : null)
      || safeStr(safeGet(m, "senderName") || safeGet(m, "senderNickname"), 60);

    const refInfo = safeGet(m, "referenceInfo");
    let parsedSummary = null;
    if (parsed && typeof parsed === "object") {
      parsedSummary = {
        text: safeGet(parsed, "text") !== undefined ? safeStr(safeGet(parsed, "text"), 500) : null,
        itemId: safeGet(parsed, "itemId") || safeGet(parsed, "aweme_id") || safeGet(parsed, "awemeId") || null,
        awemeType: safeGet(parsed, "awemeType") !== undefined ? safeGet(parsed, "awemeType") : safeGet(parsed, "aweme_type"),
        content_name: safeGet(parsed, "content_name") ? safeStr(safeGet(parsed, "content_name"), 80) : null,
        content_title: safeGet(parsed, "content_title") ? safeStr(safeGet(parsed, "content_title"), 200) : null,
        image_count: safeGet(parsed, "image_count") || null
      };
    }

    return {
      server_id: serverId,
      client_id: clientId,
      conversation_id: safeStr(safeGet(m, "conversationId") || "", 120),
      conversation_short_id: safeStr(safeGet(m, "conversationShortId") || "", 40),
      conversation_biz_type: typeof convBizType === "number" ? convBizType : null,
      conversation_type: typeof convType === "number" ? convType : null,
      type: typeof msgType === "number" ? msgType : null,
      sender: sender,
      sec_sender: secSender,
      sender_nickname: senderNickname,
      is_from_me: isFromMe,
      created_at: createdAt,
      server_status: typeof serverStatus === "number" ? serverStatus : null,
      flight_status: typeof flightStatus === "number" ? flightStatus : null,
      is_delivered: flightStatus === 4,
      is_recalled: isRecalled,
      is_mentioned: isMentioned,
      is_stranger: Boolean(safeGet(m, "isStrangerMessage")),
      has_reference: Boolean(refInfo && typeof refInfo === "object"),
      reference_hint: refInfo ? safeStr(safeGet(refInfo, "hint"), 120) : "",
      send_response_status: extSendStatus !== undefined ? String(extSendStatus) : null,
      send_response_check_code: extCheckCode !== undefined ? String(extCheckCode) : null,
      send_response_check_msg: extCheckMsg || null,
      parsed_content: parsedSummary
    };
  };

  const extractCommentInfo = (p) => {
    if (!p || typeof p !== "object") return null;
    const ci = safeGet(p, "commentInfo") || safeGet(p, "comment") || safeGet(p, "data");
    const propIsDigged = safeGet(p, "isDigged");
    const propOtherDigg = safeGet(p, "otherDiggCount");
    if (ci && typeof ci === "object") {
      const cid = safeStr(safeGet(ci, "cid") || safeGet(ci, "comment_id") || safeGet(ci, "commentId"), 40);
      if (cid || typeof propIsDigged === "boolean") {
        // Handle both camelCase (live Fiber: userDigged/diggCount) and snake_case (XHR/legacy: user_digged/digg_count)
        const rawUserDigged = safeGet(ci, "userDigged") !== undefined ? safeGet(ci, "userDigged") : safeGet(ci, "user_digged");
        const rawDiggCount = safeGet(ci, "diggCount") !== undefined ? safeGet(ci, "diggCount") : safeGet(ci, "digg_count");
        const rawUserBuried = safeGet(ci, "userBuried") !== undefined ? safeGet(ci, "userBuried") : safeGet(ci, "user_buried");
        const rawReplyTotal = safeGet(ci, "replyTotal") !== undefined ? safeGet(ci, "replyTotal") : safeGet(ci, "reply_comment_total");
        const user = safeGet(ci, "user") || {};
        let isDigged = null;
        if (typeof propIsDigged === "boolean") isDigged = propIsDigged;
        else if (rawUserDigged === 1 || rawUserDigged === true) isDigged = true;
        else if (rawUserDigged === 0 || rawUserDigged === false) isDigged = false;
        return {
          cid: cid,
          aweme_id: safeStr(safeGet(ci, "awemeId") || safeGet(ci, "aweme_id"), 40),
          text: safeStr(safeGet(ci, "text"), 500),
          author: safeStr(safeGet(user, "nickname") || safeGet(ci, "nickname"), 60),
          author_uid: safeStr(safeGet(user, "uid"), 40),
          author_sec_uid: safeStr(safeGet(user, "secUid") || safeGet(user, "sec_uid"), 120),
          is_digged: isDigged,
          user_digged: typeof rawUserDigged === "number" ? rawUserDigged : (isDigged === true ? 1 : (isDigged === false ? 0 : null)),
          digg_count: typeof rawDiggCount === "number" ? rawDiggCount : (typeof propOtherDigg === "number" ? propOtherDigg : null),
          user_buried: typeof rawUserBuried === "boolean" ? rawUserBuried : (rawUserBuried === 1 ? true : (rawUserBuried === 0 ? false : null)),
          reply_total: typeof rawReplyTotal === "number" ? rawReplyTotal : null,
          status: safeGet(ci, "status") !== undefined ? safeGet(ci, "status") : null
        };
      }
    }
    if (typeof propIsDigged === "boolean") {
      return {
        cid: safeStr(safeGet(p, "cid"), 40),
        aweme_id: "",
        text: "",
        author: "",
        author_uid: "",
        author_sec_uid: "",
        is_digged: propIsDigged,
        user_digged: propIsDigged ? 1 : 0,
        digg_count: typeof propOtherDigg === "number" ? propOtherDigg : null,
        user_buried: null,
        reply_total: null,
        status: null
      };
    }
    return null;
  };

  const extractAwemeItem = (p) => {
    if (!p || typeof p !== "object") return null;
    const it = safeGet(p, "awemeInfo") || safeGet(p, "item") || safeGet(p, "aweme");
    if (!it || typeof it !== "object") return null;
    const awemeId = safeStr(safeGet(it, "awemeId") || safeGet(it, "aweme_id"), 40);
    const stats = safeGet(it, "stats") || safeGet(it, "statistics") || {};
    const auth = safeGet(it, "authorInfo") || safeGet(it, "author") || {};
    const rawDigged = safeGet(it, "userDigged") !== undefined ? safeGet(it, "userDigged") : safeGet(it, "user_digged");
    const rawCollected = safeGet(it, "userCollected") !== undefined ? safeGet(it, "userCollected") : safeGet(it, "collect_stat");
    if (!awemeId && rawDigged === undefined && rawCollected === undefined && !safeGet(auth, "nickname")) {
      return null;
    }
    const normBoolOrInt = (v) => {
      if (v === true || v === 1) return true;
      if (v === false || v === 0) return false;
      return null;
    };
    return {
      aweme_id: awemeId,
      aweme_type: safeGet(it, "awemeType") !== undefined ? safeGet(it, "awemeType") : safeGet(it, "aweme_type"),
      is_live: Boolean(safeGet(it, "isLive") || safeGet(it, "cellRoom") || safeGet(it, "cell_room") || safeGet(it, "roomId") || safeGet(it, "room_id")),
      user_digged: normBoolOrInt(rawDigged),
      user_collected: normBoolOrInt(rawCollected),
      desc: safeStr(safeGet(it, "desc"), 200),
      author: safeStr(safeGet(auth, "nickname"), 60),
      author_sec_uid: safeStr(safeGet(auth, "secUid") || safeGet(auth, "sec_uid"), 120),
      digg_count: typeof safeGet(stats, "diggCount") === "number" ? safeGet(stats, "diggCount") : (typeof safeGet(stats, "digg_count") === "number" ? safeGet(stats, "digg_count") : null),
      comment_count: typeof safeGet(stats, "commentCount") === "number" ? safeGet(stats, "commentCount") : (typeof safeGet(stats, "comment_count") === "number" ? safeGet(stats, "comment_count") : null),
      collect_count: typeof safeGet(stats, "collectCount") === "number" ? safeGet(stats, "collectCount") : (typeof safeGet(stats, "collect_count") === "number" ? safeGet(stats, "collect_count") : null),
      share_count: typeof safeGet(stats, "shareCount") === "number" ? safeGet(stats, "shareCount") : (typeof safeGet(stats, "share_count") === "number" ? safeGet(stats, "share_count") : null)
    };
  };

  const extractPlaceholder = (p) => {
    if (!p || typeof p !== "object") return null;
    const ph = safeGet(p, "placeholder");
    if (typeof ph === "string" && ph.trim()) {
      return { placeholder: safeStr(ph, 120) };
    }
    return null;
  };

  let targetEl = null;
  if (this && this.nodeType === 1) {
    targetEl = this;
  } else if (opts.selector) {
    try {
      const idx = Math.max(0, Number(opts.index) || 0);
      const nodes = Array.from(document.querySelectorAll(String(opts.selector)));
      targetEl = nodes[idx] || null;
    } catch (_) {
      targetEl = null;
    }
  }

  if (!targetEl) {
    return { ok: false, found: false, kind: targetKind, data: null, depth: null, reason: "target_element_not_found" };
  }

  const root = findFiberRoot(targetEl);
  if (!root.fiber) {
    return { ok: false, found: false, kind: targetKind, data: null, depth: null, reason: root.reason || "fiber_not_found" };
  }

  let cur = root.fiber;
  for (let depth = 0; depth < maxDepth && cur; depth++, cur = cur.return) {
    const p = safeGet(cur, "memoizedProps") || safeGet(cur, "pendingProps");
    if (!p || typeof p !== "object") continue;

    if (targetKind === "conversation" || targetKind === "auto") {
      const convObj = safeGet(p, "conversation")
        || (safeGet(p, "data") && safeGet(safeGet(p, "data"), "conversation"))
        || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
      const convData = extractConversation(convObj);
      if (convData) {
        return { ok: true, found: true, kind: "conversation", data: convData, depth: depth, fiber_key: root.key, reason: "ok" };
      }
    }

    if (targetKind === "message" || targetKind === "auto") {
      const msgObj = safeGet(p, "message") || safeGet(p, "msg");
      const msgData = extractMessage(msgObj, p);
      if (msgData) {
        return { ok: true, found: true, kind: "message", data: msgData, depth: depth, fiber_key: root.key, reason: "ok" };
      }
    }

    if (targetKind === "commentInfo" || targetKind === "comment" || targetKind === "auto") {
      const cData = extractCommentInfo(p);
      if (cData) {
        return { ok: true, found: true, kind: "commentInfo", data: cData, depth: depth, fiber_key: root.key, reason: "ok" };
      }
    }

    if (targetKind === "awemeItem" || targetKind === "aweme" || targetKind === "auto") {
      const aData = extractAwemeItem(p);
      if (aData) {
        return { ok: true, found: true, kind: "awemeItem", data: aData, depth: depth, fiber_key: root.key, reason: "ok" };
      }
    }

    if (targetKind === "placeholder") {
      const phData = extractPlaceholder(p);
      if (phData) {
        return { ok: true, found: true, kind: "placeholder", data: phData, depth: depth, fiber_key: root.key, reason: "ok" };
      }
    }
  }

  return {
    ok: false,
    found: false,
    kind: targetKind,
    data: null,
    depth: maxDepth,
    fiber_key: root.key,
    reason: "props_not_found_within_depth"
  };
})
