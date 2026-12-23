(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "probe"); // "probe" | "disable_autoplay" | "pause_media" | "click_play_btn" | "detail_bar"

  const safeStr = (v, maxLen) => {
    if (v === null || v === undefined) return "";
    const s = String(v).trim();
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const getStyle = (el) => {
    try { return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {}); }
    catch (_) { return {}; }
  };

  const toRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    return {
      x: Math.round((Number(r.x !== undefined ? r.x : r.left) || 0) * 10) / 10,
      y: Math.round((Number(r.y !== undefined ? r.y : r.top) || 0) * 10) / 10,
      width: Math.round((Number(r.width) || 0) * 10) / 10,
      height: Math.round((Number(r.height) || 0) * 10) / 10,
      top: Math.round((Number(r.top !== undefined ? r.top : r.y) || 0) * 10) / 10,
      bottom: Math.round((Number(r.bottom !== undefined ? r.bottom : (r.y + r.height)) || 0) * 10) / 10,
      left: Math.round((Number(r.left !== undefined ? r.left : r.x) || 0) * 10) / 10,
      right: Math.round((Number(r.right !== undefined ? r.right : (r.x + r.width)) || 0) * 10) / 10
    };
  };

  const querySafe = (root, sel) => {
    if (!root || !sel) return [];
    try { return Array.from(root.querySelectorAll(sel)); } catch (_) { return []; }
  };

  // CRITICAL (Live Deviation 6):
  // button.xg-switch statically carries aria-checked="true" EVEN WHEN AUTOPLAY IS OFF!
  // NEVER interpret aria-checked="true" as autoplay ON.
  // Autoplay is ON iff data-e2e-state is "video-player-auto-playing" or "video-player-auto-play-on",
  // OR button.xg-switch has class "xg-switch-checked".
  const AUTOPLAY_ON_STATES = ["video-player-auto-playing", "video-player-auto-play-on"];

  const readPlaybackState = () => {
    const playBtn = document.querySelector("xg-icon.xgplayer-play");
    const root = document.querySelector(".xgplayer");
    const media = querySafe(document, "video, audio").map(m => ({
      tag: safeStr(m.tagName, 12),
      paused: Boolean(m.paused),
      muted: Boolean(m.muted),
      dur: Number.isFinite(m.duration) ? Math.round(m.duration * 100) / 100 : null,
      t: Number.isFinite(m.currentTime) ? Math.round(m.currentTime * 100) / 100 : null
    }));
    const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
    const autoBtn = autoEl ? autoEl.querySelector("button.xg-switch") : null;
    const autoState = autoEl ? (autoEl.getAttribute("data-e2e-state") || null) : null;
    const autoCheckedCls = Boolean(autoBtn && autoBtn.classList && autoBtn.classList.contains("xg-switch-checked"));
    const autoplayOn = Boolean(
      (autoState && AUTOPLAY_ON_STATES.includes(autoState)) || autoCheckedCls
    );
    const anyPlaying = media.some(m => !m.paused);
    return {
      play_data_state: playBtn ? (playBtn.getAttribute("data-state") || null) : null,
      has_pause_cls: root ? Boolean(root.classList && root.classList.contains("xgplayer-pause")) : null,
      media: media,
      all_media_paused: !anyPlaying,
      any_playing: anyPlaying,
      autoplay_exists: Boolean(autoEl),
      autoplay_e2e_state: autoState,
      autoplay_checked_cls: autoCheckedCls,
      autoplay_on: autoplayOn
    };
  };

  if (action === "probe") {
    return readPlaybackState();
  }

  if (action === "disable_autoplay") {
    const st = readPlaybackState();
    if (!st.autoplay_on) {
      return { ok: true, clicked: false, reason: "already_off", state: st };
    }
    const autoEl = document.querySelector('[data-e2e="video-player-auto-play"]');
    const btn = autoEl ? autoEl.querySelector("button.xg-switch") : null;
    if (!btn) {
      return { ok: false, clicked: false, reason: "autoplay_switch_not_found", state: st };
    }
    try { btn.click(); } catch (_) { return { ok: false, clicked: false, reason: "click_failed", state: st }; }
    return { ok: true, clicked: true, state: readPlaybackState() };
  }

  if (action === "pause_media") {
    let count = 0;
    for (const m of querySafe(document, "video, audio")) {
      try {
        m.muted = true;
        if (!m.paused && typeof m.pause === "function") m.pause();
        count++;
      } catch (_) {}
    }
    return { ok: true, paused_count: count, state: readPlaybackState() };
  }

  if (action === "click_play_btn") {
    const playBtn = document.querySelector("xg-icon.xgplayer-play");
    if (playBtn && playBtn.getAttribute("data-state") === "play") {
      try { playBtn.click(); } catch (_) { return { ok: false, clicked: false }; }
      return { ok: true, clicked: true, state: readPlaybackState() };
    }
    return { ok: true, clicked: false, reason: "play_btn_not_in_play_state", state: readPlaybackState() };
  }

  if (action === "detail_bar") {
    // Live Deviation 5:
    // On standalone /video/<id>, [data-e2e="video-player-digg/collect"] are 0x0 (hidden, valid Tier B/C state!),
    // while visible clickable buttons live inside [data-e2e="detail-video-info"][data-e2e-aweme-id] alongside
    // [data-e2e="video-share-icon-container"].
    const actionType = String(opts.action_type || "like"); // "like" | "favorite" | "share"
    const e2eMap = {
      like: "video-player-digg",
      favorite: "video-player-collect",
      share: "video-player-share"
    };
    const targetE2e = e2eMap[actionType] || "video-player-digg";
    const expectedViewBox = actionType === "like" ? "0 0 90 94" : (actionType === "favorite" ? "0 0 100 100" : "0 0 99 99");
    const zeroLabel = actionType === "like" ? "赞" : (actionType === "favorite" ? "收藏" : "分享");

    const readAwemeFiberShallow = (el) => {
      if (!el) return null;
      try {
        const fk = Object.keys(el).find(k => k.startsWith("__reactFiber"));
        let f = fk ? el[fk] : null;
        for (let d = 0; d < 10 && f; d++, f = f.return) {
          const p = f.memoizedProps;
          if (!p || typeof p !== "object") continue;
          const ai = p.awemeInfo || p.item || p.aweme;
          if (ai && typeof ai === "object" && (ai.awemeId || ai.aweme_id || ai.userDigged !== undefined || ai.userCollected !== undefined)) {
            return {
              aweme_id: safeStr(ai.awemeId || ai.aweme_id, 40),
              user_digged: ai.userDigged !== undefined ? Boolean(ai.userDigged) : (ai.user_digged !== undefined ? Boolean(ai.user_digged) : null),
              user_collected: ai.userCollected !== undefined ? Boolean(ai.userCollected) : (ai.collect_stat !== undefined ? Boolean(ai.collect_stat) : null)
            };
          }
        }
      } catch (_) {}
      return null;
    };

    const stateCandidates = querySafe(document, '[data-e2e="' + targetE2e + '"]').map((el, idx) => {
      const cs = getStyle(el);
      const r = toRectObj(el);
      const feedActive = el.closest ? el.closest('[data-e2e="feed-active-video"]') : null;
      const noteDetail = el.closest ? el.closest('[data-e2e="note-detail"]') : null;
      const svg = el.querySelector ? el.querySelector("svg") : null;
      const paths = svg ? querySafe(svg, "path") : [];
      const fills = paths.slice(0, 6).map(p => getStyle(p).fill || "").filter(Boolean);
      const vb = svg ? (svg.getAttribute("viewBox") || "") : "";
      const visible = Boolean(
        r && r.width >= 16 && r.height >= 16 &&
        String(cs.display || "").toLowerCase() !== "none" &&
        String(cs.visibility || "").toLowerCase() !== "hidden" &&
        parseFloat(cs.opacity === "" || cs.opacity === undefined ? "1" : cs.opacity) > 0
      );
      return {
        idx: idx,
        e2e: el.getAttribute("data-e2e"),
        e2e_state: el.getAttribute("data-e2e-state"),
        text: safeStr((el.innerText || el.textContent || "").replace(/\s+/g, " "), 40),
        in_feed_active: Boolean(feedActive),
        feed_active_vid: feedActive ? (feedActive.getAttribute("data-e2e-vid") || null) : null,
        in_note_detail: Boolean(noteDetail),
        visible: visible,
        rect: r,
        svg_rect: toRectObj(svg),
        svg_viewbox: vb,
        svg_path_count: paths.length,
        svg_fills: fills,
        fiber_aweme: readAwemeFiberShallow(el)
      };
    });

    const detailInfo = document.querySelector('[data-e2e="detail-video-info"]');
    let detailBar = {
      exists: false,
      aweme_id_attr: null,
      has_share_anchor: false,
      matched_item: null,
      items: [],
      fiber_aweme: null
    };
    if (detailInfo) {
      const shareEl = detailInfo.querySelector('[data-e2e="video-share-icon-container"]');
      const bar = shareEl ? shareEl.parentElement : null;
      const children = bar ? Array.from(bar.children) : [];
      const items = children.map((el, idx) => {
        const cs = getStyle(el);
        const r = toRectObj(el);
        const svg = el.querySelector ? el.querySelector("svg") : null;
        const vb = svg ? (svg.getAttribute("viewBox") || "") : "";
        const txt = safeStr((el.innerText || el.textContent || "").replace(/\s+/g, " "), 40);
        const visible = Boolean(
          r && r.width >= 16 && r.height >= 16 &&
          String(cs.display || "").toLowerCase() !== "none" &&
          String(cs.visibility || "").toLowerCase() !== "hidden"
        );
        return {
          idx: idx,
          e2e: el.getAttribute("data-e2e") || null,
          text: txt,
          visible: visible,
          rect: r,
          svg_rect: toRectObj(svg),
          svg_viewbox: vb,
          is_share: Boolean(el === shareEl || (el.getAttribute && el.getAttribute("data-e2e") === "video-share-icon-container"))
        };
      });
      // Match inside [data-e2e="detail-video-info"] by semantic viewBox / zeroLabel first, share-container structure fallback
      let matched = null;
      let matchVia = null;
      if (actionType === "share") {
        matched = items.find(it => it.is_share && it.visible) || null;
        if (matched) matchVia = "detail_share_e2e";
      } else {
        matched = items.find(it => it.visible && !it.is_share && it.svg_viewbox === expectedViewBox) || null;
        if (matched) matchVia = "detail_scoped_svg_viewbox";
        if (!matched) {
          matched = items.find(it => it.visible && !it.is_share && it.text === zeroLabel) || null;
          if (matched) matchVia = "detail_scoped_zero_label";
        }
        if (!matched && shareEl && items.length >= 4) {
          const sIdx = items.findIndex(it => it.is_share);
          const candidateIdx = actionType === "like" ? (sIdx - 3) : (sIdx - 1);
          if (candidateIdx >= 0 && candidateIdx < items.length && items[candidateIdx].visible && !items[candidateIdx].is_share) {
            matched = items[candidateIdx];
            matchVia = "detail_share_sibling_fallback";
          }
        }
      }
      detailBar = {
        exists: true,
        aweme_id_attr: detailInfo.getAttribute("data-e2e-aweme-id") || null,
        has_share_anchor: Boolean(shareEl),
        matched_item: matched,
        matched_via: matchVia,
        items: items,
        fiber_aweme: readAwemeFiberShallow(bar || detailInfo)
      };
    }

    return {
      ok: true,
      action_type: actionType,
      state_candidates: stateCandidates,
      detail_bar: detailBar
    };
  }

  return { ok: false, error: "unsupported_action:" + action };
})
