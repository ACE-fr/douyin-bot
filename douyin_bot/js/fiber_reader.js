(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "read");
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

  const querySafe = (root, sel) => {
    if (!root || !sel || typeof root.querySelectorAll !== "function") return [];
    try { return Array.from(root.querySelectorAll(sel)); } catch (_) { return []; }
  };

  const getStyle = (el) => {
    try {
      return (typeof window !== "undefined" && window.getComputedStyle) ? window.getComputedStyle(el) : (el && el.style ? el.style : {});
    } catch (_) {
      return {};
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
        const rawReplyTotal = safeGet(ci, "replyTotal") !== undefined
          ? safeGet(ci, "replyTotal")
          : (safeGet(ci, "reply_comment_total") !== undefined ? safeGet(ci, "reply_comment_total") : safeGet(ci, "reply_count"));
        const user = safeGet(ci, "user") || {};
        const rawText = safeGet(ci, "text");
        const hasText = rawText !== undefined && rawText !== null;
        const secUid = safeStr(safeGet(user, "secUid") || safeGet(user, "sec_uid"), 120);
        const uid = safeStr(safeGet(user, "uid"), 40);
        const createTime = safeGet(ci, "create_time") !== undefined ? safeGet(ci, "create_time") : safeGet(ci, "createTime");
        let isDigged = null;
        if (typeof propIsDigged === "boolean") isDigged = propIsDigged;
        else if (rawUserDigged === 1 || rawUserDigged === true) isDigged = true;
        else if (rawUserDigged === 0 || rawUserDigged === false) isDigged = false;
        return {
          cid: cid,
          aweme_id: safeStr(safeGet(ci, "awemeId") || safeGet(ci, "aweme_id"), 40),
          has_text: hasText,
          text: hasText ? safeStr(rawText, 500) : "",
          author: safeStr(safeGet(user, "nickname") || safeGet(ci, "nickname"), 60),
          author_uid: uid,
          author_sec_uid: secUid,
          uid: uid,
          sec_uid: secUid,
          is_digged: isDigged,
          user_digged: typeof rawUserDigged === "number" ? rawUserDigged : (isDigged === true ? 1 : (isDigged === false ? 0 : null)),
          digg_count: typeof rawDiggCount === "number" ? rawDiggCount : (typeof propOtherDigg === "number" ? propOtherDigg : null),
          user_buried: typeof rawUserBuried === "boolean" ? rawUserBuried : (rawUserBuried === 1 ? true : (rawUserBuried === 0 ? false : null)),
          reply_total: typeof rawReplyTotal === "number" ? rawReplyTotal : null,
          reply_count: typeof rawReplyTotal === "number" ? rawReplyTotal : null,
          create_time: typeof createTime === "number" ? createTime : 0,
          ip_label: safeStr(safeGet(ci, "ip_label") || safeGet(ci, "ipLabel"), 40),
          reply_id: safeStr(safeGet(ci, "reply_id") || safeGet(ci, "replyId"), 40),
          reply_to_reply_id: safeStr(safeGet(ci, "reply_to_reply_id") || safeGet(ci, "replyToReplyId") || "0", 40) || "0",
          reply_to_username: safeStr(safeGet(ci, "reply_to_username") || safeGet(ci, "replyToUsername"), 60),
          root_comment_id: safeStr(safeGet(ci, "root_comment_id") || safeGet(ci, "rootCommentId"), 40),
          is_author: Boolean(safeGet(ci, "is_author") || safeGet(ci, "isAuthor") || safeGet(ci, "label_type") === 1 || safeGet(ci, "labelType") === 1),
          status: safeGet(ci, "status") !== undefined ? safeGet(ci, "status") : null
        };
      }
    }
    const propCid = safeStr(safeGet(p, "cid"), 40);
    if (typeof propIsDigged === "boolean" || propCid) {
      return {
        cid: propCid,
        aweme_id: "",
        has_text: false,
        text: "",
        author: "",
        author_uid: "",
        author_sec_uid: "",
        uid: "",
        sec_uid: "",
        is_digged: typeof propIsDigged === "boolean" ? propIsDigged : null,
        user_digged: typeof propIsDigged === "boolean" ? (propIsDigged ? 1 : 0) : null,
        digg_count: typeof propOtherDigg === "number" ? propOtherDigg : null,
        user_buried: null,
        reply_total: null,
        reply_count: null,
        create_time: 0,
        ip_label: "",
        reply_id: "",
        reply_to_reply_id: "0",
        reply_to_username: "",
        root_comment_id: "",
        is_author: false,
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
    const vidObj = safeGet(it, "video") || {};
    const rawDigged = safeGet(it, "userDigged") !== undefined ? safeGet(it, "userDigged") : safeGet(it, "user_digged");
    const rawCollected = safeGet(it, "userCollected") !== undefined ? safeGet(it, "userCollected") : safeGet(it, "collect_stat");
    if (!awemeId && rawDigged === undefined && rawCollected === undefined && !safeGet(auth, "nickname") && !safeGet(it, "stats") && !safeGet(it, "authorInfo")) {
      return null;
    }
    const normBoolOrInt = (v) => {
      if (v === true || v === 1) return true;
      if (v === false || v === 0) return false;
      return null;
    };
    const rawDur = safeGet(it, "duration") !== undefined
      ? safeGet(it, "duration")
      : (safeGet(vidObj, "duration") !== undefined ? safeGet(vidObj, "duration") : null);
    const descStr = safeStr(safeGet(it, "desc"), 200);
    return {
      aweme_id: awemeId,
      aweme_type: safeGet(it, "awemeType") !== undefined ? safeGet(it, "awemeType") : safeGet(it, "aweme_type"),
      is_live: Boolean(safeGet(it, "isLive") || safeGet(it, "cellRoom") || safeGet(it, "cell_room") || safeGet(it, "roomId") || safeGet(it, "room_id")),
      user_digged: normBoolOrInt(rawDigged),
      user_collected: normBoolOrInt(rawCollected),
      desc: descStr,
      title: descStr,
      duration_ms: rawDur,
      author: safeStr(safeGet(auth, "nickname"), 60),
      author_sec_uid: safeStr(safeGet(auth, "secUid") || safeGet(auth, "sec_uid"), 120),
      follow_status: safeGet(auth, "followStatus") !== undefined ? safeGet(auth, "followStatus") : safeGet(auth, "follow_status"),
      follower_status: safeGet(auth, "followerStatus") !== undefined ? safeGet(auth, "followerStatus") : safeGet(auth, "follower_status"),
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

  const extractShareTarget = (p) => {
    if (!p || typeof p !== "object") return null;
    const convShortId = safeGet(p, "conversationShortId");
    const convId = safeGet(p, "conversationId");
    const pIsGroup = safeGet(p, "isGroup");
    const confirmSharee = safeGet(p, "confirmSharee");
    const friend = safeGet(p, "friend");
    const user = safeGet(p, "user");
    const item = safeGet(p, "item");
    const hasMarker = (
      convShortId !== undefined ||
      convId !== undefined ||
      pIsGroup !== undefined ||
      confirmSharee !== undefined ||
      friend !== undefined ||
      user !== undefined ||
      (item && typeof item === "object" && (
        safeGet(item, "conversationShortId") !== undefined ||
        safeGet(item, "conversationId") !== undefined ||
        safeGet(item, "isGroup") !== undefined ||
        safeGet(item, "uid") !== undefined ||
        safeGet(item, "secUid") !== undefined ||
        safeGet(item, "sec_uid") !== undefined
      ))
    );
    if (!hasMarker) return null;
    const u = (friend && typeof friend === "object")
      ? friend
      : ((user && typeof user === "object")
        ? user
        : ((item && typeof item === "object")
          ? item
          : ((confirmSharee && typeof confirmSharee === "object") ? confirmSharee : {})));
    const uIsGroup = safeGet(u, "isGroup");
    const isGroup = typeof pIsGroup === "boolean"
      ? pIsGroup
      : (typeof uIsGroup === "boolean" ? uIsGroup : null);
    const conversationId = safeStr(
      convShortId || convId || safeGet(u, "conversationShortId") || safeGet(u, "conversationId") || "",
      120
    );
    const uid = safeStr(
      safeGet(u, "uid") || safeGet(u, "sec_uid") || safeGet(u, "secUid") || "",
      120
    );
    return {
      is_group: isGroup,
      conversation_id: conversationId,
      uid: uid
    };
  };

  const extractNoticeCard = (p) => {
    if (!p || typeof p !== "object") return null;
    const cand = safeGet(p, "notice") || safeGet(p, "noticeInfo") || safeGet(p, "data") || safeGet(p, "item");
    if (!cand || typeof cand !== "object") return null;
    if (
      !safeGet(cand, "nid") && !safeGet(cand, "nid_str") &&
      !safeGet(cand, "at") && !safeGet(cand, "comment") &&
      !safeGet(cand, "digg") && !safeGet(cand, "general_notice")
    ) {
      return null;
    }
    const sub = safeGet(cand, "comment") || safeGet(cand, "at") || safeGet(cand, "digg") || safeGet(cand, "interactive_notice") || {};
    const gn = (safeGet(cand, "general_notice") && typeof safeGet(cand, "general_notice") === "object")
      ? safeGet(cand, "general_notice")
      : {};
    const cids = [];
    const addCid = (v) => {
      const s = safeStr(v, 40);
      if (s && s !== "0" && /^\d{10,25}$/.test(s) && !cids.includes(s)) cids.push(s);
    };
    const parseSchema = (u) => {
      const s = safeStr(u, 400);
      if (!s) return { cid: "", aid: "" };
      let cid = "";
      let aid = "";
      const cm = s.match(/[?&](?:cid|comment_id|real_cid)=(\d{10,25})/);
      if (cm) cid = cm[1];
      const am = s.match(/aweme\/detail\/(\d{15,22})/) || s.match(/[?&](?:aweme_id|item_id|gid)=(\d{15,22})/);
      if (am) aid = am[1];
      return { cid: cid, aid: aid };
    };
    const subComment = safeGet(sub, "comment");
    if (subComment && typeof subComment === "object") addCid(safeGet(subComment, "cid"));
    addCid(safeGet(sub, "real_cid"));
    addCid(safeGet(sub, "cid"));
    addCid(safeGet(sub, "comment_id"));
    addCid(safeGet(cand, "cid"));
    const candAt = safeGet(cand, "at");
    if (candAt && typeof candAt === "object") {
      const rc = safeGet(candAt, "reply_comment");
      const l1 = safeGet(candAt, "level1_comment");
      if (rc && typeof rc === "object") addCid(safeGet(rc, "cid"));
      if (l1 && typeof l1 === "object") addCid(safeGet(l1, "cid"));
    }
    const subAweme = safeGet(sub, "aweme");
    let aid = safeStr(
      (subAweme && safeGet(subAweme, "aweme_id"))
      || safeGet(sub, "aweme_id")
      || (subComment && safeGet(subComment, "aweme_id"))
      || safeGet(cand, "aweme_id")
      || "",
      40
    );
    for (const su of [safeGet(sub, "schema_url"), safeGet(gn, "schema_url"), safeGet(cand, "schema_url")]) {
      const ps = parseSchema(su);
      if (ps.cid) addCid(ps.cid);
      if (!aid && ps.aid) aid = ps.aid;
    }
    let uObj = safeGet(sub, "from_user")
      || safeGet(sub, "user_info")
      || safeGet(sub, "user")
      || (subComment && safeGet(subComment, "user"))
      || safeGet(cand, "from_user")
      || safeGet(cand, "user_info")
      || safeGet(cand, "user");
    if (Array.isArray(uObj)) uObj = uObj[0];
    const author = (uObj && typeof uObj === "object") ? safeStr(safeGet(uObj, "nickname"), 60) : "";
    return {
      nid: safeStr(safeGet(cand, "nid_str") || safeGet(cand, "nid") || "", 64),
      aweme_id: aid,
      cids: cids,
      author: author
    };
  };

  const readElementFiber = (el, kind, depthLimit, probeChildSelector) => {
    if (!el) {
      return { ok: false, found: false, kind: kind, data: null, depth: null, fiber_key: null, reason: "target_element_not_found" };
    }
    const probes = [];
    if (probeChildSelector && typeof el.querySelectorAll === "function") {
      const childHits = querySafe(el, String(probeChildSelector));
      if (childHits.length) probes.push(childHits[0]);
    }
    probes.push(el);

    let lastRootKey = null;
    let sawFiber = false;
    let lastReason = "react_fiber_key_not_found";

    for (const target of probes) {
      const root = findFiberRoot(target);
      if (!root.fiber) {
        if (!sawFiber) lastReason = root.reason || "fiber_not_found";
        continue;
      }
      sawFiber = true;
      lastRootKey = root.key;
      let cur = root.fiber;
      for (let depth = 0; depth < depthLimit && cur; depth++, cur = cur.return) {
        const p = safeGet(cur, "memoizedProps") || safeGet(cur, "pendingProps");
        if (!p || typeof p !== "object") continue;

        if (kind === "conversation" || kind === "auto") {
          const convObj = safeGet(p, "conversation")
            || (safeGet(p, "data") && safeGet(safeGet(p, "data"), "conversation"))
            || (safeGet(p, "messageConfig") && safeGet(safeGet(p, "messageConfig"), "conversation"));
          const convData = extractConversation(convObj);
          if (convData) {
            return { ok: true, found: true, kind: "conversation", data: convData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "message" || kind === "auto") {
          const msgObj = safeGet(p, "message") || safeGet(p, "msg");
          const msgData = extractMessage(msgObj, p);
          if (msgData) {
            return { ok: true, found: true, kind: "message", data: msgData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "commentInfo" || kind === "comment" || kind === "auto") {
          const cData = extractCommentInfo(p);
          if (cData) {
            return { ok: true, found: true, kind: "commentInfo", data: cData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "awemeItem" || kind === "aweme" || kind === "auto") {
          const aData = extractAwemeItem(p);
          if (aData) {
            return { ok: true, found: true, kind: "awemeItem", data: aData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "placeholder") {
          const phData = extractPlaceholder(p);
          if (phData) {
            return { ok: true, found: true, kind: "placeholder", data: phData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "shareTarget") {
          const shData = extractShareTarget(p);
          if (shData) {
            return { ok: true, found: true, kind: "shareTarget", data: shData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }

        if (kind === "noticeCard") {
          const nData = extractNoticeCard(p);
          if (nData) {
            return { ok: true, found: true, kind: "noticeCard", data: nData, depth: depth, fiber_key: root.key, reason: "ok" };
          }
        }
      }
    }

    return {
      ok: false,
      found: false,
      kind: kind,
      data: null,
      depth: sawFiber ? depthLimit : null,
      fiber_key: lastRootKey,
      reason: sawFiber ? "props_not_found_within_depth" : lastReason
    };
  };

  // Bounded BFS loginAccount extractor (used by runtime/guards.py)
  if (targetKind === "loginAccount" && action === "read") {
    const maxNodes = Math.max(1, Math.min(200, Number(opts.max_nodes) || 40));
    let rootEl = null;
    if (this && this.nodeType === 1) {
      rootEl = this;
    } else {
      const sel = String(opts.selector || "#root");
      try { rootEl = document.querySelector(sel); } catch (_) { rootEl = null; }
      if (!rootEl) rootEl = document.body || null;
    }
    if (!rootEl) {
      return { ok: false, found: false, kind: "loginAccount", data: null, depth: null, reason: "target_element_not_found" };
    }
    const root = findFiberRoot(rootEl);
    if (!root.fiber) {
      return { ok: false, found: false, kind: "loginAccount", data: null, depth: null, reason: root.reason || "fiber_not_found" };
    }
    const startNode = (safeGet(root.fiber, "current") && !safeGet(root.fiber, "memoizedProps"))
      ? safeGet(root.fiber, "current")
      : root.fiber;
    const queue = startNode ? [startNode] : [];
    const seen = new Set();
    let visited = 0;
    while (queue.length && visited < maxNodes) {
      const node = queue.shift();
      if (!node || seen.has(node)) continue;
      seen.add(node);
      visited++;
      const p = safeGet(node, "memoizedProps") || safeGet(node, "pendingProps");
      const ui = p ? safeGet(p, "userInfo") : null;
      if (ui && typeof ui === "object" && safeGet(ui, "isLogin") === true) {
        const info = (safeGet(ui, "info") && typeof safeGet(ui, "info") === "object") ? safeGet(ui, "info") : ui;
        const id = safeStr(safeGet(info, "uid") || safeGet(info, "secUid") || safeGet(info, "sec_uid"), 120);
        if (id) {
          return {
            ok: true,
            found: true,
            kind: "loginAccount",
            data: { account_id: id, source: "react_fiber:root" },
            depth: visited,
            fiber_key: root.key,
            reason: "ok"
          };
        }
      }
      const ch = safeGet(node, "child");
      const sib = safeGet(node, "sibling");
      if (ch) queue.push(ch);
      if (sib) queue.push(sib);
    }
    return {
      ok: false,
      found: false,
      kind: "loginAccount",
      data: null,
      depth: visited,
      fiber_key: root.key,
      reason: "props_not_found_within_depth"
    };
  }

  // Helper to locate largest visible comment-list
  const findVisibleCommentList = (minW, minH, fallbackNonZero) => {
    const allLists = querySafe(document, '[data-e2e="comment-list"]');
    const sized = allLists.map(el => {
      const r = el.getBoundingClientRect();
      const cs = getStyle(el);
      return { el: el, r: r, cs: cs, area: Math.max(0, r.width) * Math.max(0, r.height) };
    });
    let vis = sized.filter(x =>
      x.cs.display !== "none" && x.cs.visibility !== "hidden" &&
      x.r.width > minW && x.r.height > minH
    );
    if (!vis.length && fallbackNonZero) {
      vis = sized.filter(x =>
        x.cs.display !== "none" && x.cs.visibility !== "hidden" &&
        x.r.width > 0 && x.r.height > 0
      );
    }
    vis.sort((a, b) => b.area - a.area);
    return vis.length ? vis[0].el : null;
  };

  // Composite action: read_dom_comments (unifies read/comments.py + comment/reply_modal.py)
  if (action === "read_dom_comments") {
    const mode = String(opts.mode || "read"); // "read" | "snapshot" | "collect"
    const limit = Math.max(1, Math.min(200, Number(opts.limit) || (mode === "snapshot" ? 30 : 20)));
    const includeNested = Boolean(opts.include_nested);

    const readCommentFiberWithSvgProbe = (it, depthLim) => {
      const ownPs = querySafe(it, "p").filter(p =>
        (!p.closest || p.closest('[data-e2e="comment-item"]') === it) &&
        p.querySelector && p.querySelector('svg[viewBox="0 0 20 20"]')
      );
      if (ownPs.length) {
        const hitP = readElementFiber(ownPs[0], "commentInfo", depthLim, null);
        if (hitP.found && hitP.data && hitP.data.cid) return hitP.data;
      }
      const hitEl = readElementFiber(it, "commentInfo", depthLim, null);
      return (hitEl.found && hitEl.data && hitEl.data.cid) ? hitEl.data : null;
    };

    if (mode === "collect") {
      const list = findVisibleCommentList(50, 30, false);
      if (!list) return { found_list: false, reached_end: false, items: [] };
      const listText = list.innerText || "";
      const reachedEnd = /暂时没有更多评论|没有更多评论|暂无评论/.test(listText);
      const allNodes = querySafe(list, '[data-e2e="comment-item"]');
      const items = [];
      for (let i = 0; i < allNodes.length; i++) {
        const it = allNodes[i];
        if (it.closest && it.closest(".comment-input-container, .comment-input-inner-container")) continue;
        const isNested = Boolean(it.parentElement && it.parentElement.closest && it.parentElement.closest('[data-e2e="comment-item"]'));
        if (!includeNested && isNested) continue;
        const r = it.getBoundingClientRect();
        const cs = getStyle(it);
        if (cs.display === "none" || cs.visibility === "hidden" || r.width <= 0 || r.height <= 0) continue;

        const clone = it.cloneNode(true);
        querySafe(clone, '[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
        const lines = (clone.innerText || "").split(/\n+/).map(s => s.trim()).filter(Boolean);
        const cleaned = lines.filter(l => !/^(分享|回复|\.\.\.|展开\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
        const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : "";
        const domText = cleaned.length > 1 ? cleaned.slice(1).join(" ").slice(0, 300) : (cleaned[0] || "").slice(0, 300);
        const rawText = cleaned.join(" ").slice(0, 360);
        const fi = readCommentFiberWithSvgProbe(it, 16);

        items.push({
          dom_idx: i,
          is_nested: isNested,
          cid: (fi && fi.cid) || "",
          author: (fi && fi.author) || domAuthor,
          text: (fi && fi.text) || domText,
          raw_text: rawText,
          reply_id: (fi && fi.reply_id && fi.reply_id !== "0") ? fi.reply_id : "",
          is_digged: fi ? fi.is_digged : null,
          digg_count: fi ? fi.digg_count : null,
          source: (fi && fi.cid) ? "dom_fiber" : "dom"
        });
      }
      return { found_list: true, reached_end: reachedEnd, total_nodes: allNodes.length, items: items };
    }

    if (mode === "snapshot") {
      const list = findVisibleCommentList(50, 30, false);
      let headerCount = null;
      for (const el of querySafe(document, "div,span")) {
        if (el.children && el.children.length > 0) continue;
        const t = (el.textContent || "").trim();
        const m = t.match(/^(?:全部)?评论\s*[\(（]?(\d+)[\)）]?$/);
        if (m) {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) {
            headerCount = parseInt(m[1], 10);
            break;
          }
        }
      }
      if (!list) {
        return { found_visible_list: false, total_dom_items: 0, empty_hint: false, header_count: headerCount, items: [] };
      }
      const txtAll = list.innerText || "";
      const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(txtAll);
      const allItems = querySafe(list, '[data-e2e="comment-item"]');
      const topItems = allItems.filter(it => {
        if (it.closest && it.closest(".comment-input-container, .comment-input-inner-container")) return false;
        if (it.querySelector && it.querySelector('[contenteditable="true"], textarea, input')) return false;
        let p = it.parentElement;
        while (p && p !== list) {
          if (p.getAttribute && p.getAttribute("data-e2e") === "comment-item") return false;
          p = p.parentElement;
        }
        return true;
      });
      const items = [];
      for (const it of topItems.slice(0, limit)) {
        const fi = readCommentFiberWithSvgProbe(it, 16);
        const fiberCid = fi ? fi.cid : "";
        const fiberAuthor = fi ? safeStr(fi.author, 60) : "";
        const fiberText = fi ? safeStr(fi.text, 300) : "";
        let anchorAuthor = "";
        if (!fiberAuthor) {
          const aNodes = querySafe(it, 'a[href*="/user/"]').filter(a => !a.closest || a.closest('[data-e2e="comment-item"]') === it);
          for (const a of aNodes) {
            const at = String(a.innerText || a.textContent || "").replace(/\s+/g, " ").trim();
            if (at && !at.startsWith("@")) {
              anchorAuthor = at.slice(0, 60);
              break;
            }
          }
        }
        const clone = it.cloneNode(true);
        querySafe(clone, '[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
        const lines = (clone.innerText || "").split(/\n+/).map(s => s.trim()).filter(Boolean);
        const cleaned = lines.filter(l => !/^(分享|回复|\.\.\.|展开\d+条回复|展开更多|收起|留下你的精彩评论吧)$/.test(l));
        if (!cleaned.length && !fiberAuthor) continue;
        const author = fiberAuthor || anchorAuthor || (cleaned[0] || "").slice(0, 60);
        const rest = fiberText || (cleaned.slice(1).join(" ") || cleaned[0] || "").slice(0, 300);
        const rawText = cleaned.join(" ").slice(0, 360);
        items.push({ author: author, text: rest, raw_text: rawText, cid: fiberCid, source: fiberCid ? "dom_fiber" : "dom" });
      }
      return {
        found_visible_list: true,
        total_dom_items: topItems.length,
        empty_hint: emptyHint,
        header_count: headerCount,
        items: items
      };
    }

    // Default mode: "read" (used by features/read/comments.py)
    const list = findVisibleCommentList(100, 100, true);
    const panel = list || document.querySelector("#merge-all-comment-container, #comment-input-container");
    const panelText = panel ? String(panel.innerText || "").slice(0, 1500) : "";
    const restrictedMatch = panelText.match(/作者已关闭评论|作者仅允许[^\n]{0,20}评论|作者设置[^\n]{0,20}评论|作者限制评论|暂不支持评论|评论已关闭|当前作品暂不支持评论/);
    if (!list) {
      return {
        found_visible_list: false,
        total_dom_items: 0,
        empty_hint: /暂时没有更多评论|暂无评论|抢首评/.test(panelText),
        restricted_text: restrictedMatch ? restrictedMatch[0] : "",
        panel_text: panelText.slice(0, 600),
        items: []
      };
    }
    const txtAll = list.innerText || "";
    const emptyHint = /暂时没有更多评论|暂无评论|抢首评/.test(txtAll);
    const allItems = querySafe(list, '[data-e2e="comment-item"]');
    const topItems = allItems.filter(it => {
      if (it.closest && it.closest(".comment-input-container, .comment-input-inner-container")) return false;
      if (it.querySelector && it.querySelector('[contenteditable="true"], textarea, input')) return false;
      let p = it.parentElement;
      while (p && p !== list) {
        if (p.getAttribute && p.getAttribute("data-e2e") === "comment-item") return false;
        p = p.parentElement;
      }
      return true;
    });
    const parsed = [];
    for (const it of topItems.slice(0, limit)) {
      const fHit = readElementFiber(it, "commentInfo", 14, null);
      const fi = (fHit.found && fHit.data && fHit.data.cid) ? fHit.data : null;
      const clone = it.cloneNode(true);
      querySafe(clone, '[data-e2e="comment-item"], .comment-input-container, .comment-input-inner-container, [contenteditable="true"]').forEach(n => n.remove());
      const lines = (clone.innerText || "").split(/\n+/).map(s => s.trim()).filter(Boolean);
      const cleaned = lines.filter(l => !/^(分享|回复|\.\.\.|展开\d+条回复|展开更多回复|收起|留下你的精彩评论吧)$/.test(l));
      if (!cleaned.length && !fi) continue;
      const domAuthor = cleaned.length ? cleaned[0].slice(0, 60) : "";
      const domRest = cleaned.length ? cleaned.slice(1).join(" ").slice(0, 260) : "";
      const isAuthor = lines.includes("作者") || Boolean(fi && fi.is_author);
      const subNodes = querySafe(it, '[data-e2e="comment-item"]');
      const subReplies = [];
      for (const sn of subNodes.slice(0, 20)) {
        const sfHit = readElementFiber(sn, "commentInfo", 14, null);
        const sfi = (sfHit.found && sfHit.data && sfHit.data.cid) ? sfHit.data : null;
        const slines = (sn.innerText || "").split(/\n+/).map(s => s.trim()).filter(Boolean);
        const sclean = slines.filter(l => !/^(分享|回复|\.\.\.|收起)$/.test(l));
        if (!sclean.length && !sfi) continue;
        subReplies.push({
          cid: sfi ? sfi.cid : "",
          reply_id: sfi ? (sfi.reply_id || (fi ? fi.cid : "")) : (fi ? fi.cid : ""),
          reply_to_reply_id: sfi ? (sfi.reply_to_reply_id || "0") : "0",
          reply_to_username: sfi ? sfi.reply_to_username : "",
          author: (sfi && sfi.author) ? sfi.author : (sclean.length ? sclean[0].slice(0, 60) : ""),
          sec_uid: sfi ? sfi.sec_uid : "",
          text: (sfi && sfi.has_text) ? sfi.text : ((sclean.slice(1).join(" ") || (sclean[0] || "")).slice(0, 260)),
          digg_count: sfi ? sfi.digg_count : null,
          create_time: sfi ? sfi.create_time : 0,
          ip_label: sfi ? sfi.ip_label : "",
          is_author: slines.includes("作者") || Boolean(sfi && sfi.is_author)
        });
      }
      parsed.push({
        cid: fi ? fi.cid : "",
        author: (fi && fi.author) ? fi.author : domAuthor,
        sec_uid: fi ? fi.sec_uid : "",
        uid: fi ? fi.uid : "",
        text: (fi && fi.has_text) ? fi.text : (domRest || domAuthor.slice(0, 260)),
        digg_count: fi ? fi.digg_count : null,
        reply_count: (fi && fi.reply_count !== null) ? fi.reply_count : subReplies.length,
        create_time: fi ? fi.create_time : 0,
        ip_label: fi ? fi.ip_label : "",
        is_author: isAuthor,
        replies: subReplies,
        source: fi ? "dom_fiber" : "dom"
      });
    }
    return {
      found_visible_list: true,
      total_dom_items: topItems.length,
      empty_hint: emptyHint,
      restricted_text: restrictedMatch ? restrictedMatch[0] : "",
      panel_text: panelText.slice(0, 600),
      items: parsed
    };
  }

  // Composite action: find_comment_index_by_cid (used by features/read/replies.py)
  if (action === "find_comment_index_by_cid") {
    const wantCid = safeStr(opts.want_cid, 40);
    if (!wantCid) return { ok: false, found: false, index: null };
    const list = findVisibleCommentList(100, 100, true);
    if (!list) return { ok: false, found: false, index: null, reason: "no_visible_comment_list" };
    const topItems = querySafe(list, '[data-e2e="comment-item"]').filter(it =>
      !(it.parentElement && it.parentElement.closest && it.parentElement.closest('[data-e2e="comment-item"]'))
    );
    for (let i = 0; i < topItems.length; i++) {
      const hit = readElementFiber(topItems[i], "commentInfo", 12, null);
      if (hit.found && hit.data && hit.data.cid === wantCid) {
        return { ok: true, found: true, index: i, cid: wantCid };
      }
    }
    return { ok: true, found: false, index: null };
  }

  // Composite actions: scan_notice_cards & prepare_notice_click (used by features/browse/discovery.py)
  if (action === "scan_notice_cards" || action === "prepare_notice_click") {
    const cf = document.querySelector('[data-e2e="cur-filter"]');
    if (!cf) {
      return action === "scan_notice_cards"
        ? { found_panel: false, reached_end: false, cards: [] }
        : null;
    }
    let box = cf;
    for (let i = 0; i < 8 && box.parentElement; i++) {
      const r = box.getBoundingClientRect();
      if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
      box = box.parentElement;
    }
    const br = box.getBoundingClientRect();
    const divs = querySafe(box, "div, li");

    if (action === "scan_notice_cards") {
      const reachedEnd = /暂时没有更多了|没有更多/.test(box.innerText || "");
      const cards = [];
      const seenKey = new Set();
      for (let idx = 0; idx < divs.length; idx++) {
        const el = divs[idx];
        const r = el.getBoundingClientRect();
        if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
        const hit = readElementFiber(el, "noticeCard", 12, null);
        if (!hit.found || !hit.data) continue;
        const meta = hit.data;
        const key = meta.nid || (meta.aweme_id + ":" + (meta.cids[0] || "") + ":" + Math.round(r.top));
        if (seenKey.has(key)) continue;
        seenKey.add(key);
        cards.push({
          nid: meta.nid,
          aweme_id: meta.aweme_id,
          cids: meta.cids,
          author: meta.author,
          dom_idx: idx,
          txt: String(el.innerText || "").trim().replace(/\s+/g, " ").slice(0, 120),
          x: Math.round((r.left + r.width / 2) * 10) / 10,
          y: Math.round((r.top + r.height / 2) * 10) / 10,
          in_view: (r.top >= br.top + 30 && r.bottom <= br.bottom + 4)
        });
      }
      return { found_panel: true, reached_end: reachedEnd, cards: cards };
    }

    const wantNid = safeStr(opts.nid, 64);
    const wantCid = safeStr(opts.target_cid, 40);
    for (const el of divs) {
      const r = el.getBoundingClientRect();
      if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
      const hit = readElementFiber(el, "noticeCard", 12, null);
      if (!hit.found || !hit.data) continue;
      const meta = hit.data;
      const matched = Boolean(
        (wantNid && meta.nid === wantNid) ||
        (wantCid && Array.isArray(meta.cids) && meta.cids.includes(wantCid))
      );
      if (!matched) continue;
      if (typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" });
      }
      const r2 = el.getBoundingClientRect();
      const br2 = box.getBoundingClientRect();
      const cy = Math.max(br2.top + 40, Math.min(br2.bottom - 12, r2.top + r2.height / 2));
      const cx = Math.max(br2.left + 20, Math.min(br2.right - 20, r2.left + r2.width / 2));
      return { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 };
    }
    return null;
  }

  // Composite action: read_active_feed_item (used by features/browse/feed.py)
  if (action === "read_active_feed_item") {
    const vw = (typeof window !== "undefined" && window.innerWidth) || 1280;
    const vh = (typeof window !== "undefined" && window.innerHeight) || 720;
    const pickVisible = (sel) => {
      const nodes = querySafe(document, sel);
      if (!nodes.length) return null;
      let best = null;
      let bestArea = -1;
      for (const el of nodes) {
        const cs = getStyle(el);
        if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 100 || r.height < 100) continue;
        const ow = Math.max(0, Math.min(vw, r.right) - Math.max(0, r.left));
        const oh = Math.max(0, Math.min(vh, r.bottom) - Math.max(0, r.top));
        const area = ow * oh;
        if (area > bestArea) { bestArea = area; best = el; }
      }
      return bestArea > 0 ? best : null;
    };
    const active = pickVisible('[data-e2e="feed-active-video"]')
      || pickVisible('[data-e2e="feed-live"]')
      || pickVisible(".swiper-slide-active")
      || document.querySelector('[data-e2e="feed-active-video"]')
      || document.querySelector('[data-e2e="feed-live"]')
      || document.querySelector(".swiper-slide-active");
    const curUrl = (typeof location !== "undefined" && location.href) ? String(location.href) : "";
    if (!active) return { found: false, url: curUrl };

    const f1 = readElementFiber(active, "awemeItem", 20, null);
    const f2 = (!f1.found && active.firstElementChild) ? readElementFiber(active.firstElementChild, "awemeItem", 20, null) : null;
    const fiber = (f1.found && f1.data) ? f1.data : ((f2 && f2.found && f2.data) ? f2.data : null);

    const vid = safeStr(active.getAttribute ? active.getAttribute("data-e2e-vid") : "", 40);
    const isLiveEl = Boolean(
      (active.getAttribute && active.getAttribute("data-e2e") === "feed-live")
      || (active.querySelector && active.querySelector('[data-e2e="feed-live"], [data-e2e="live-room-entry"], [class*="live-card"], [class*="living"]'))
    );
    const authorEl = active.querySelector ? active.querySelector('[data-e2e="feed-video-nickname"], [data-e2e="video-author-name"], a[href*="/user/"]') : null;
    const closestUserA = (authorEl && authorEl.closest) ? authorEl.closest('a[href*="/user/"]') : null;
    const authorHref = authorEl ? ((authorEl.getAttribute && authorEl.getAttribute("href")) || (closestUserA && closestUserA.getAttribute && closestUserA.getAttribute("href")) || "") : "";
    const secM = authorHref.match(/\/user\/([^/?#]+)/);
    const descEl = active.querySelector ? active.querySelector('[data-e2e="video-desc"]') : null;
    const diggEl = active.querySelector ? active.querySelector('[data-e2e="video-player-digg"]') : null;
    const collectEl = active.querySelector ? active.querySelector('[data-e2e="video-player-collect"]') : null;
    const commentEl = active.querySelector ? active.querySelector('[data-e2e="feed-comment-icon"]') : null;
    const shareEl = active.querySelector ? active.querySelector('[data-e2e="video-player-share"]') : null;
    const vidEl = active.querySelector ? active.querySelector("video") : null;
    const domDur = (vidEl && Number.isFinite(vidEl.duration) && vidEl.duration > 0) ? +vidEl.duration.toFixed(2) : null;
    const hasCarousel = Boolean(active.querySelector && active.querySelector('.dySwiperSlide, [data-e2e="note-detail"]'));
    const bodyTxt = safeStr(active.innerText || "", 240);
    return {
      found: true,
      url: curUrl,
      fiber: fiber,
      aweme_id: vid,
      duration: domDur,
      has_live_el: isLiveEl,
      live_hint_text: bodyTxt,
      author: authorEl ? safeStr((authorEl.innerText || "").trim().replace(/^@/, ""), 60) : "",
      author_sec_uid: (secM && secM[1] !== "self") ? decodeURIComponent(secM[1]) : "",
      title: descEl ? safeStr(descEl.innerText || "", 200) : "",
      is_note: hasCarousel,
      digg_state: diggEl && diggEl.getAttribute ? (diggEl.getAttribute("data-e2e-state") || "") : "",
      digg_count: diggEl ? safeStr((diggEl.innerText || "").replace(/\s+/g, " "), 30) : "",
      collect_state: collectEl && collectEl.getAttribute ? (collectEl.getAttribute("data-e2e-state") || "") : "",
      collect_count: collectEl ? safeStr((collectEl.innerText || "").replace(/\s+/g, " "), 30) : "",
      comment_count: commentEl ? safeStr((commentEl.innerText || "").replace(/\s+/g, " "), 30) : "",
      share_count: shareEl ? safeStr((shareEl.innerText || "").replace(/\s+/g, " "), 30) : ""
    };
  }

  // Batch mode: opts.all === true (single round-trip for share/popover.py & multi-element Fiber reads)
  if (opts.all === true) {
    if (!opts.selector) {
      return { ok: false, found: false, kind: targetKind, items: [], reason: "selector_missing" };
    }
    let scopeRoot = document;
    if (opts.scope_selector) {
      try { scopeRoot = document.querySelector(String(opts.scope_selector)); } catch (_) { scopeRoot = null; }
      if (!scopeRoot) {
        return { ok: false, found: false, kind: targetKind, items: [], reason: "scope_not_found" };
      }
    }
    let nodes = querySafe(scopeRoot, String(opts.selector));
    if (opts.top_level_only) {
      nodes = nodes.filter(it => {
        if (it.closest && it.closest(".comment-input-container, .comment-input-inner-container")) return false;
        if (it.parentElement && it.parentElement.closest && it.parentElement.closest('[data-e2e="comment-item"]')) return false;
        return true;
      });
    }
    const maxItems = Math.max(1, Math.min(500, Number(opts.limit) || 200));
    const items = [];
    for (let i = 0; i < nodes.length && i < maxItems; i++) {
      const r = readElementFiber(nodes[i], targetKind, maxDepth, opts.probe_child_selector || null);
      items.push({
        index: i,
        found: Boolean(r.found),
        data: r.data,
        depth: r.depth,
        reason: r.reason
      });
    }
    return {
      ok: true,
      found: items.some(x => x.found),
      kind: targetKind,
      items: items
    };
  }

  // Single-element mode (100% backward-compatible return format)
  let targetEl = null;
  if (this && this.nodeType === 1) {
    targetEl = this;
  } else if (opts.selector) {
    try {
      let scopeRoot = document;
      if (opts.scope_selector) {
        scopeRoot = document.querySelector(String(opts.scope_selector)) || null;
      }
      const idx = Math.max(0, Number(opts.index) || 0);
      const nodes = scopeRoot ? querySafe(scopeRoot, String(opts.selector)) : [];
      targetEl = nodes[idx] || null;
    } catch (_) {
      targetEl = null;
    }
  }

  return readElementFiber(targetEl, targetKind, maxDepth, opts.probe_child_selector || null);
})