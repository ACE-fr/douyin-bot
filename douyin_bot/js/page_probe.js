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

  return { ok: false, error: "unsupported_action:" + action };
})