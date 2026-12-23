(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "probe");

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

  // --- Unified Read-Module Media / Note / Article / Comment-List Readiness Probes ---

  if (action === "video_hydrate") {
    const url = (typeof location !== "undefined" && location.href) ? String(location.href) : "";
    const v = querySafe(document, "video").find(x => x.getBoundingClientRect().width > 100);
    const vOk = Boolean(v && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 2);
    return { url: url, vOk: vOk };
  }

  if (action === "note_hydrate") {
    const url = (typeof location !== "undefined" && location.href) ? String(location.href) : "";
    const pc = document.querySelector('[data-e2e="player-container"]');
    const hasImg = pc ? querySafe(pc, "img").some(i => i.naturalWidth > 100) : false;
    const hasCtrl = pc ? Boolean(pc.querySelector("xg-icon.xgplayer-play")) : false;
    return { url: url, hasImg: hasImg, hasCtrl: hasCtrl };
  }

  if (action === "comment_list_ready") {
    const minW = typeof opts.min_w === "number" ? opts.min_w : 0;
    const minH = typeof opts.min_h === "number" ? opts.min_h : 0;
    const countMode = Boolean(opts.count_mode);
    const includeRestricted = Boolean(opts.include_restricted);
    const lists = querySafe(document, '[data-e2e="comment-list"]').map(el => {
      const r = el.getBoundingClientRect();
      const cs = getStyle(el);
      return { el: el, r: r, cs: cs, area: Math.max(0, r.width) * Math.max(0, r.height) };
    }).filter(x => {
      if (minW > 0 || minH > 0) {
        return x.cs.display !== "none" && x.cs.visibility !== "hidden" && x.r.width > minW && x.r.height > minH;
      }
      return x.r.height > 0;
    });
    lists.sort((a, b) => b.area - a.area);
    const list = lists.length ? lists[0].el : null;
    if (!list) return countMode ? -1 : false;
    const items = querySafe(list, '[data-e2e="comment-item"]').length;
    const emptyRe = includeRestricted
      ? /暂时没有更多评论|暂无评论|抢首评|关闭评论|限制评论/
      : /暂时没有更多评论|暂无评论|抢首评/;
    const empty = emptyRe.test(list.innerText || "");
    if (countMode) {
      return items > 0 ? items : (empty ? 0 : -1);
    }
    return items > 0 || empty;
  }

  if (action === "note_carousel_state") {
    const pc = document.querySelector('[data-e2e="player-container"]');
    if (!pc) return { has_pc: false };
    const pcRect = pc.getBoundingClientRect();
    let bestCounter = null;
    for (const el of querySafe(pc, "div,span")) {
      const txt = (el.innerText || "").trim().replace(/\s+/g, "");
      const m = txt.match(/^(\d+)\/(\d+)$/);
      if (!m) continue;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0 || r.width > 180 || r.height > 80) continue;
      const p = el.parentElement;
      const has3 = Boolean(p && p.children && p.children.length === 3 && p.children[1] === el);
      const area = r.width * r.height;
      const cand = {
        cur: parseInt(m[1], 10),
        total: parseInt(m[2], 10),
        text: txt,
        has3: has3,
        area: area,
        rect: [r.x, r.y, r.width, r.height],
        prev_rect: has3 ? (() => { const pr = p.children[0].getBoundingClientRect(); return [pr.x, pr.y, pr.width, pr.height]; })() : null,
        next_rect: has3 ? (() => { const nr = p.children[2].getBoundingClientRect(); return [nr.x, nr.y, nr.width, nr.height]; })() : null
      };
      if (!bestCounter || (cand.has3 && !bestCounter.has3) || (cand.has3 === bestCounter.has3 && cand.area < bestCounter.area)) {
        bestCounter = cand;
      }
    }
    const imgs = querySafe(pc, "img").map(img => {
      const r = img.getBoundingClientRect();
      const cx = r.x + r.width / 2;
      const inPc = cx >= pcRect.x - 10 && cx <= pcRect.x + pcRect.width + 10 && r.width > 100 && r.height > 100;
      return {
        src: img.currentSrc || img.src || "",
        complete: img.complete,
        natW: img.naturalWidth,
        natH: img.naturalHeight,
        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
        cls: String(img.className || ""),
        inPc: inPc
      };
    }).filter(i => i.natW > 100 || i.rect[2] > 100);
    const activeImgs = imgs.filter(i => i.inPc);
    activeImgs.sort((a, b) => (b.cls ? 1 : 0) - (a.cls ? 1 : 0));
    const activeImg = activeImgs[0] || null;
    const uniqueSrcs = Array.from(new Set(imgs.map(i => i.src).filter(Boolean)));
    const swiperSlides = querySafe(pc, ".dySwiperSlide").length;
    return {
      has_pc: true,
      url: (typeof location !== "undefined" && location.href) ? String(location.href) : "",
      pc_rect: { x: pcRect.x, y: pcRect.y, width: pcRect.width, height: pcRect.height },
      counter: bestCounter,
      active_img: activeImg,
      unique_img_count: uniqueSrcs.length,
      swiper_slides: swiperSlides
    };
  }

  if (action === "note_flip_slide") {
    const childIdx = Number(opts.child_idx) || 0;
    const pc = document.querySelector('[data-e2e="player-container"]');
    if (!pc) return false;
    for (const el of querySafe(pc, "div,span")) {
      const txt = (el.innerText || "").trim().replace(/\s+/g, "");
      if (/^\d+\/\d+$/.test(txt) && el.parentElement && el.parentElement.children && el.parentElement.children.length === 3 && el.parentElement.children[1] === el) {
        el.parentElement.children[childIdx].click();
        return true;
      }
    }
    return false;
  }

  if (action === "note_meta") {
    const descOnly = Boolean(opts.desc_only);
    const nd = document.querySelector('[data-e2e="note-detail"]') || document;
    const userInfo = nd.querySelector('[data-e2e="user-info"]');
    if (descOnly) {
      if (userInfo && userInfo.parentElement) {
        const siblings = Array.from(userInfo.parentElement.children || []);
        const uiIdx = siblings.indexOf(userInfo);
        for (let i = uiIdx + 1; i < siblings.length; i++) {
          const txt = (siblings[i].innerText || "").trim();
          if (txt && !/^(相关推荐|评论)/.test(txt)) return txt;
        }
      }
      return "";
    }
    let author = "";
    if (userInfo) {
      for (const a of querySafe(userInfo, 'a[href*="/user/"]')) {
        const t = (a.innerText || "").trim();
        if (t) { author = t; break; }
      }
      if (!author) {
        author = ((userInfo.innerText || "").split(/\n+/)[0] || "").trim();
      }
    }
    let desc = "";
    let descContainer = null;
    if (userInfo && userInfo.parentElement) {
      const siblings = Array.from(userInfo.parentElement.children || []);
      const uiIdx = siblings.indexOf(userInfo);
      for (let i = uiIdx + 1; i < siblings.length; i++) {
        const el = siblings[i];
        const r = el.getBoundingClientRect();
        const txt = (el.innerText || "").trim();
        if (!txt || r.height <= 0) continue;
        if (/^(相关推荐|评论)/.test(txt)) break;
        descContainer = el;
        desc = txt;
        break;
      }
    }
    let expanded = false;
    if (descContainer) {
      const expBtn = querySafe(descContainer, "span,button,div").find(el => {
        if (el.children && el.children.length > 0) return false;
        if ((el.textContent || "").trim() !== "展开") return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      if (expBtn) {
        try { expBtn.click(); expanded = true; } catch (_) {}
      }
    }
    return { author: author, desc: desc, expanded: expanded, page_title: document.title || "" };
  }

  if (action === "article_dom") {
    const pickText = (sels, root) => {
      const base = root || document;
      for (const s of sels) {
        const el = base.querySelector(s);
        if (el && (el.innerText || "").trim()) return (el.innerText || "").trim();
      }
      return "";
    };
    let container = document.querySelector(
      'article, [data-e2e="article-detail"], [data-e2e="article-content"], '
      + '[class*="article-detail"], [class*="articleDetail"], [class*="article-content"], [class*="articleContent"]'
    );
    if (!container) {
      const cands = querySafe(document, "main, section, div").filter(el => {
        if (el.closest && el.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container')) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 320 || r.height < 120) return false;
        const ps = querySafe(el, "p, h1, h2, h3");
        const txt = (el.innerText || "").trim();
        return (ps.length >= 2 || txt.length >= 180) && txt.length < 100000;
      }).sort((a, b) => {
        const pa = querySafe(a, "p").length;
        const pb = querySafe(b, "p").length;
        if (pb !== pa) return pb - pa;
        return (a.innerText || "").length - (b.innerText || "").length;
      });
      container = cands[0] || document.body;
    }
    const title = pickText([
      '[data-e2e="article-title"]',
      '[class*="article-title"]',
      '[class*="articleTitle"]',
      "article h1",
      "h1"
    ]);
    let author = "";
    const userInfo = document.querySelector('[data-e2e="user-info"], [data-e2e="article-author"]');
    if (userInfo) {
      const a = userInfo.querySelector('a[href*="/user/"]');
      author = (a && (a.innerText || "").trim()) || ((userInfo.innerText || "").split(/\n+/)[0] || "").trim();
    }
    if (!author) {
      const authorLink = querySafe(document, 'a[href*="/user/"]').find(a => {
        const href = a.getAttribute("href") || "";
        if (href.includes("/user/self")) return false;
        if (a.closest && a.closest('[data-e2e="comment-list"], #merge-all-comment-container')) return false;
        const r = a.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && (a.innerText || "").trim().length > 0;
      });
      if (authorLink) author = (authorLink.innerText || "").trim();
    }
    let publishTime = "";
    const timeEl = querySafe(document, "span, div, time").find(el => {
      if (el.children && el.children.length > 0) return false;
      if (el.closest && el.closest('[data-e2e="comment-list"], #merge-all-comment-container')) return false;
      const t = (el.textContent || "").trim();
      const pubRe = /^发布时间[:：]?/;
      const dateRe = /^\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}/;
      return pubRe.test(t) || dateRe.test(t);
    });
    if (timeEl) publishTime = (timeEl.textContent || "").trim();

    const paragraphs = [];
    let rawText = "";
    if (container) {
      const clone = container.cloneNode(true);
      querySafe(
        clone,
        '[data-e2e="comment-list"], #merge-all-comment-container, #comment-input-container, '
        + '.comment-input-container, [data-e2e="user-info"], nav, header, footer, script, style'
      ).forEach(n => n.remove());
      const blockEls = querySafe(clone, "p, h1, h2, h3, h4, li, blockquote").filter(el =>
        !el.querySelector("p, h1, h2, h3, h4, blockquote")
      );
      for (const b of blockEls) {
        const t = (b.innerText || b.textContent || "").trim();
        if (t) paragraphs.push(t);
      }
      rawText = (clone.innerText || "").trim();
    }
    if (!paragraphs.length) {
      const liveParas = querySafe(document, "p").filter(p => {
        if (p.closest && p.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container, [data-e2e="user-info"]')) return false;
        const r = p.getBoundingClientRect();
        return r.width >= 260 && r.height > 0 && (p.innerText || "").trim().length > 0;
      });
      for (const p of liveParas) {
        paragraphs.push((p.innerText || "").trim());
      }
    }
    const inlineImages = [];
    const seenSrc = new Set();
    const imgRoot = container || document;
    for (const img of querySafe(imgRoot, "img")) {
      if (img.closest && img.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container, [data-e2e="user-info"]')) {
        continue;
      }
      const src = img.currentSrc || img.src || "";
      if (!src || src.startsWith("data:") || seenSrc.has(src)) continue;
      const r = img.getBoundingClientRect();
      const nw = img.naturalWidth || 0;
      const nh = img.naturalHeight || 0;
      if (nw < 120 && r.width < 120) continue;
      if (nh > 0 && nh < 60 && r.height < 60) continue;
      seenSrc.add(src);
      inlineImages.push({
        index: inlineImages.length + 1,
        url: src,
        alt: (img.alt || "").trim(),
        natural_size: [nw, nh],
        rect: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) }
      });
    }
    return {
      url: (typeof location !== "undefined" && location.href) ? String(location.href) : "",
      page_title: document.title || "",
      title: title,
      author: author,
      publish_time: publishTime,
      paragraphs: paragraphs,
      raw_text: rawText.slice(0, 60000),
      inline_images: inlineImages,
      has_container: Boolean(container && container !== document.body)
    };
  }

  if (action === "article_scroll_image") {
    const targetSrc = safeStr(opts.src, 2000);
    const el = querySafe(document, "img").find(i => (i.currentSrc || i.src) === targetSrc);
    if (!el) return null;
    if (typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ block: "center", inline: "nearest" });
    }
    const r = el.getBoundingClientRect();
    return { x: r.x, y: r.y, width: r.width, height: r.height };
  }

  if (action === "video_seek_check") {
    return (async () => {
      const prevGrid = Array.isArray(opts.prev_grid) ? opts.prev_grid : null;
      const targetTs = Number(opts.ts) || 0;
      const v = querySafe(document, "video").find(x => {
        const r = x.getBoundingClientRect();
        return r.width > 100 && r.height > 100 && Number.isFinite(x.duration) && x.duration > 0;
      }) || querySafe(document, "video").find(x => Number.isFinite(x.duration) && x.duration > 0);
      if (!v) return { ok: false, reason: "no_video_element" };
      v.muted = true;
      if (!v.paused && typeof v.pause === "function") v.pause();

      const sampleCanvas = () => {
        try {
          const c = document.createElement("canvas");
          c.width = 32;
          c.height = 18;
          const ctx = c.getContext("2d");
          ctx.drawImage(v, 0, 0, 32, 18);
          const data = ctx.getImageData(0, 0, 32, 18).data;
          const grid = [];
          let sum = 0;
          let nz = 0;
          for (let i = 0; i < data.length; i += 4) {
            const lum = Math.round((data[i] + data[i + 1] + data[i + 2]) / 3);
            grid.push(lum);
            sum += lum;
            if (lum > 5) nz++;
          }
          return {
            grid: grid,
            luma: +(sum / grid.length).toFixed(2),
            nonZeroPct: +(nz * 100 / grid.length).toFixed(1),
            err: null
          };
        } catch (e) {
          return { grid: null, luma: null, nonZeroPct: null, err: String(e).slice(0, 120) };
        }
      };

      const gridMad = (a, b) => {
        if (!a || !b || a.length !== b.length) return 999;
        let s = 0;
        for (let i = 0; i < a.length; i++) s += Math.abs(a[i] - b[i]);
        return +(s / a.length).toFixed(2);
      };

      const prevT = v.currentTime;
      const target = Math.max(0.05, Math.min(targetTs, Math.max(0.05, v.duration - 0.15)));
      const seeked = await new Promise(resolve => {
        let done = false;
        const finish = (val) => { if (!done) { done = true; resolve(val); } };
        if (Math.abs(v.currentTime - target) < 0.08 && v.readyState >= 2) {
          finish(true);
          return;
        }
        v.addEventListener("seeked", () => finish(true), { once: true });
        setTimeout(() => finish(false), 5000);
        try { v.currentTime = target; } catch (_) { finish(false); }
      });

      const tStart = Date.now();
      while (v.readyState < 2 && Date.now() - tStart < 3000) {
        await new Promise(r => setTimeout(r, 80));
      }
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      if (!v.paused && typeof v.pause === "function") v.pause();

      let sample = sampleCanvas();
      let mad = prevGrid ? gridMad(sample.grid, prevGrid) : 999;
      let kicked = false;

      if (prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.8) {
        for (let i = 0; i < 6; i++) {
          await new Promise(r => setTimeout(r, 150));
          sample = sampleCanvas();
          mad = gridMad(sample.grid, prevGrid);
          if (mad >= 0.8) break;
        }
        if (mad < 0.8) {
          kicked = true;
          try {
            v.muted = true;
            const playPromise = v.play();
            if (playPromise && typeof playPromise.catch === "function") playPromise.catch(() => {});
            await new Promise(resolve => {
              let done = false;
              const fin = () => { if (!done) { done = true; resolve(); } };
              if (typeof v.requestVideoFrameCallback === "function") {
                v.requestVideoFrameCallback(() => fin());
              }
              setTimeout(fin, 450);
            });
            v.pause();
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
          } catch (_) {}
          sample = sampleCanvas();
          mad = gridMad(sample.grid, prevGrid);
        }
      }

      const staleFrame = Boolean(prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.5);
      const r = v.getBoundingClientRect();
      return {
        ok: seeked && v.readyState >= 2 && v.videoWidth > 0,
        seeked: seeked,
        target_t: +target.toFixed(2),
        actual_t: +v.currentTime.toFixed(2),
        readyState: v.readyState,
        vw: v.videoWidth,
        vh: v.videoHeight,
        luma_mean: sample.luma,
        non_zero_pct: sample.nonZeroPct,
        canvas_err: sample.err,
        grid: sample.grid,
        diff_from_prev: prevGrid ? mad : null,
        kicked: kicked,
        stale_frame: staleFrame,
        rect: { x: r.x, y: r.y, width: r.width, height: r.height }
      };
    })();
  }

  return { ok: false, error: "unsupported_action:" + action };
})