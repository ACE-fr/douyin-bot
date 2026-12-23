(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "page_type_dom");

  if (action === "blur_active") {
    const editableOnly = Boolean(opts.editable_only);
    const ae = document.activeElement;
    if (ae && typeof ae.blur === "function") {
      if (!editableOnly || /^(INPUT|TEXTAREA)$/.test(String(ae.tagName || "")) || ae.isContentEditable) {
        document.activeElement.blur();
      }
    }
    return true;
  }

  if (action === "page_type_dom") {
    const url = (typeof location !== "undefined" && location.href) ? String(location.href) : "";
    const pathname = (typeof location !== "undefined" && location.pathname) ? String(location.pathname) : "";
    const v = Array.from(document.querySelectorAll("video")).find(x => {
      const r = x.getBoundingClientRect();
      return r.width > 100 && r.height > 100;
    });
    const hasVideoReady = Boolean(v && Number.isFinite(v.duration) && v.duration > 0 && v.readyState >= 1);
    const pc = document.querySelector('[data-e2e="player-container"]');
    const hasNoteDetail = Boolean(document.querySelector('[data-e2e="note-detail"]'));
    let hasCarouselCounter = false;
    let hasNoteImages = false;
    if (pc) {
      hasNoteImages = Array.from(pc.querySelectorAll("img")).some(i => i.naturalWidth > 100);
      if (pc.querySelector(".dySwiperSlide")) hasCarouselCounter = true;
      if (!hasCarouselCounter) {
        for (const el of pc.querySelectorAll("div,span")) {
          const txt = (el.innerText || "").trim().replace(/\s+/g, "");
          if (/^\d+\/\d+$/.test(txt)) {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && r.width <= 180 && r.height <= 80) {
              hasCarouselCounter = true;
              break;
            }
          }
        }
      }
    }
    const articleEl = document.querySelector('article, [data-e2e="article-detail"], [data-e2e="article-content"], [class*="article-content"], [class*="articleContent"]');
    const wideParas = Array.from(document.querySelectorAll("p")).filter(p => {
      if (p.closest && p.closest('#douyin-header, header, nav, [data-e2e="comment-list"], #merge-all-comment-container')) return false;
      const r = p.getBoundingClientRect();
      return r.width >= 300 && (p.innerText || "").trim().length >= 15;
    });
    const articleTextLen = articleEl
      ? (articleEl.innerText || "").trim().length
      : wideParas.reduce((acc, p) => acc + (p.innerText || "").trim().length, 0);
    // Live gotcha: /article/ pages can still contain BGM/mini-player <video> elements!
    // Always prioritize pathname '/article/' before checking video elements.
    const hasArticleDom = Boolean(
      pathname.startsWith("/article/")
      || (articleEl && articleTextLen > 60 && !hasVideoReady && !hasNoteDetail)
    );
    return {
      url: url,
      ready_state: document.readyState || "",
      has_video_el: Boolean(v),
      has_video_ready: hasVideoReady,
      has_note_detail: hasNoteDetail,
      has_carousel_counter: hasCarouselCounter,
      has_note_images: hasNoteImages,
      has_article_dom: hasArticleDom,
      article_text_len: articleTextLen
    };
  }

  if (action === "verify_comment_by_insert_ids") {
    const wantAwemeId = String(opts.aweme_id || "").trim();
    const wantCid = String(opts.cid || "").trim();
    if (!/^\d{10,25}$/.test(wantAwemeId) || !/^\d{10,25}$/.test(wantCid)) {
      return {
        ok: false,
        http_status: 0,
        status_code: null,
        matched: false,
        matched_index: -1,
        pinned_comment: null,
        error: "invalid_aweme_id_or_cid"
      };
    }
    const countVal = Math.max(1, Math.min(20, Number(opts.count) || 5));
    const timeoutMs = Math.max(1000, Math.min(15000, Number(opts.timeout_ms) || 6000));
    const tplRaw = String(opts.template_query || "").replace(/^\?/, "").trim();
    const params = new URLSearchParams();
    if (tplRaw) {
      const srcParams = new URLSearchParams(tplRaw);
      const skipKeys = new Set(["a_bogus", "X-Bogus", "_signature", "cursor", "count", "insert_ids", "aweme_id"]);
      srcParams.forEach((v, k) => {
        if (!skipKeys.has(k) && !params.has(k)) {
          params.set(k, v);
        }
      });
    }
    if (!params.has("device_platform")) params.set("device_platform", "webapp");
    if (!params.has("aid")) params.set("aid", "6383");
    if (!params.has("channel")) params.set("channel", "channel_pc_web");
    if (!params.has("item_type")) params.set("item_type", "0");
    params.set("aweme_id", wantAwemeId);
    params.set("cursor", "0");
    params.set("count", String(countVal));
    params.set("insert_ids", wantCid);
    const reqUrl = "/aweme/v1/web/comment/list/?" + params.toString();

    return new Promise((resolve) => {
      try {
        const xhr = new XMLHttpRequest();
        xhr.open("GET", reqUrl, true);
        xhr.withCredentials = true;
        xhr.timeout = timeoutMs;
        xhr.onload = function() {
          const httpStatus = Number(xhr.status) || 0;
          let data = null;
          try {
            data = JSON.parse(xhr.responseText || "");
          } catch (_) {
            data = null;
          }
          if (!data || typeof data !== "object") {
            resolve({
              ok: false,
              http_status: httpStatus,
              status_code: null,
              matched: false,
              matched_index: -1,
              pinned_comment: null,
              error: "json_parse_failed"
            });
            return;
          }
          const statusCode = typeof data.status_code === "number" ? data.status_code : null;
          const comments = Array.isArray(data.comments) ? data.comments : [];
          let pinned = null;
          let matchedIndex = -1;
          for (let i = 0; i < comments.length; i++) {
            const c = comments[i];
            if (c && String(c.cid || "") === wantCid) {
              matchedIndex = i;
              const u = (c.user && typeof c.user === "object") ? c.user : {};
              const rawReplies = Array.isArray(c.reply_comment) ? c.reply_comment : [];
              const hasSticker = Boolean(c.sticker);
              const hasImage = Boolean(Array.isArray(c.image_list) && c.image_list.length > 0);
              pinned = {
                cid: String(c.cid || ""),
                aweme_id: String(c.aweme_id || wantAwemeId),
                text: String(c.text || "").slice(0, 500),
                create_time: typeof c.create_time === "number" ? c.create_time : 0,
                digg_count: typeof c.digg_count === "number" ? c.digg_count : 0,
                reply_comment_total: typeof c.reply_comment_total === "number" ? c.reply_comment_total : rawReplies.length,
                ip_label: String(c.ip_label || "").slice(0, 40),
                label_type: typeof c.label_type === "number" ? c.label_type : 0,
                label_text: String(c.label_text || "").slice(0, 40),
                is_author_digged: Boolean(c.is_author_digged),
                reply_id: String(c.reply_id || "0"),
                reply_to_reply_id: String(c.reply_to_reply_id || "0"),
                sticker: hasSticker ? { id: 1 } : null,
                image_list: hasImage ? [{ uri: "present" }] : null,
                user: {
                  nickname: String(u.nickname || "").slice(0, 80),
                  sec_uid: String(u.sec_uid || "").slice(0, 140),
                  uid: String(u.uid || "").slice(0, 40)
                },
                reply_comment: rawReplies.slice(0, 10).map(rc => {
                  const ru = (rc && rc.user && typeof rc.user === "object") ? rc.user : {};
                  return {
                    cid: String((rc && rc.cid) || ""),
                    aweme_id: String((rc && rc.aweme_id) || wantAwemeId),
                    root_comment_id: String((rc && rc.root_comment_id) || ""),
                    reply_id: String((rc && rc.reply_id) || ""),
                    reply_to_reply_id: String((rc && rc.reply_to_reply_id) || "0"),
                    reply_to_username: String((rc && rc.reply_to_username) || "").slice(0, 80),
                    text: String((rc && rc.text) || "").slice(0, 400),
                    digg_count: typeof (rc && rc.digg_count) === "number" ? rc.digg_count : 0,
                    create_time: typeof (rc && rc.create_time) === "number" ? rc.create_time : 0,
                    ip_label: String((rc && rc.ip_label) || "").slice(0, 40),
                    label_type: typeof (rc && rc.label_type) === "number" ? rc.label_type : 0,
                    label_text: String((rc && rc.label_text) || "").slice(0, 40),
                    user: {
                      nickname: String(ru.nickname || "").slice(0, 80),
                      sec_uid: String(ru.sec_uid || "").slice(0, 140),
                      uid: String(ru.uid || "").slice(0, 40)
                    }
                  };
                })
              };
              break;
            }
          }
          resolve({
            ok: httpStatus === 200 && statusCode === 0,
            http_status: httpStatus,
            status_code: statusCode,
            total: typeof data.total === "number" ? data.total : null,
            matched: Boolean(pinned),
            matched_index: matchedIndex,
            pinned_comment: pinned
          });
        };
        xhr.onerror = function() {
          resolve({
            ok: false,
            http_status: Number(xhr.status) || 0,
            status_code: null,
            matched: false,
            matched_index: -1,
            pinned_comment: null,
            error: "xhr_network_error"
          });
        };
        xhr.ontimeout = function() {
          resolve({
            ok: false,
            http_status: Number(xhr.status) || 0,
            status_code: null,
            matched: false,
            matched_index: -1,
            pinned_comment: null,
            error: "xhr_timeout"
          });
        };
        xhr.send(null);
      } catch (e) {
        resolve({
          ok: false,
          http_status: 0,
          status_code: null,
          matched: false,
          matched_index: -1,
          pinned_comment: null,
          error: "xhr_exception:" + String(e).slice(0, 120)
        });
      }
    });
  }

  return { ok: false, error: "unsupported_action:" + action };
})