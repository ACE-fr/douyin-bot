(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "all"); // "all" | "safety" | "toast" | "error_icons"
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    const s = String(v === null || v === undefined ? "" : v);
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const getStyle = (el) => {
    try { return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {}); }
    catch (_) { return {}; }
  };

  const isVisibleRect = (el, minW, minH, minOpacity) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const cs = getStyle(el);
    if (String(cs.display || "").toLowerCase() === "none") return null;
    if (String(cs.visibility || "").toLowerCase() === "hidden") return null;
    const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
    if (!Number.isNaN(op) && op <= (minOpacity !== undefined ? minOpacity : 0)) return null;
    const r = el.getBoundingClientRect();
    if (r.width < (minW || 1) || r.height < (minH || 1)) return null;
    if (r.right <= 0 || r.left >= vw || r.bottom <= 0 || r.top >= vh) return null;
    return { r: r, cs: cs };
  };

  const querySafe = (root, sel) => {
    try { return Array.from(root.querySelectorAll(sel)); } catch (_) { return []; }
  };

  const probeToasts = () => {
    const toastSel = '.semi-toast, .semi-toast-content, [role="alert"], [class*="toast"], [class*="Toast"], [class*="ux-toast"]';
    const nodes = querySafe(document, toastSel);
    const cands = [];
    for (const el of nodes) {
      const vis = isVisibleRect(el, 10, 10, 0.05);
      if (!vis) continue;
      const txt = safeStr((el.innerText || el.textContent || "").replace(/\s+/g, " ").trim(), 200);
      if (txt.length < 2) continue;
      cands.push({ txt: txt, area: vis.r.width * vis.r.height });
    }
    cands.sort((a, b) => a.area - b.area);
    const dedup = [];
    for (const c of cands) {
      if (dedup.some(prev => prev === c.txt || prev.includes(c.txt) || c.txt.includes(prev))) continue;
      dedup.push(c.txt);
      if (dedup.length >= 4) break;
    }
    return { toasts: dedup, toast_text: dedup.join(" | ") };
  };

  const probeChatErrorIcons = () => {
    // Live Discovery 4: real /chat failed send status selectors + semantic fallbacks
    const errSel = [
      ".ContentSideSendStatusretry",
      ".ContentSideSendStatustoRetry",
      ".ContentSideSendStatusicon",
      '[class*="SendStatus"][class*="retry"]',
      '[class*="SendStatus"][class*="fail"]',
      '[class*="sendStatus"][class*="retry"]',
      '[class*="sendStatus"][class*="fail"]',
      '[aria-label*="重发"]',
      '[aria-label*="发送失败"]',
      '[title*="重发"]',
      '[title*="发送失败"]'
    ].join(",");
    const scope = (opts.scope_selector && document.querySelector(String(opts.scope_selector)))
      || document.querySelector('[data-e2e="msg-item-content"]')?.parentElement?.parentElement?.parentElement
      || document.querySelector('.messageMessageListlist')
      || document;
    const nodes = querySafe(scope, errSel);
    const visibleItems = [];
    const seen = new Set();
    for (const el of nodes) {
      if (seen.has(el)) continue;
      // Avoid counting nested SVG inside a matched retry container twice
      if (el.parentElement && seen.has(el.parentElement)) continue;
      const vis = isVisibleRect(el, 8, 8, 0.05);
      if (!vis) continue;
      seen.add(el);
      visibleItems.push({
        cls: safeStr(typeof el.className === "string" ? el.className : "", 80),
        aria_label: el.getAttribute ? (el.getAttribute("aria-label") || null) : null,
        title: el.getAttribute ? (el.getAttribute("title") || null) : null,
        x: Math.round(vis.r.left * 10) / 10,
        y: Math.round(vis.r.top * 10) / 10
      });
    }
    const sendingSel = ".ContentSideSendStatussending, .ContentSideSendStatussendingText, .im-saas-message-spin, [class*='SendStatus'][class*='sending']";
    const sendingCount = querySafe(scope, sendingSel).filter(el => Boolean(isVisibleRect(el, 6, 6, 0.05))).length;
    return {
      error_icon_count: visibleItems.length,
      error_icons: visibleItems.slice(0, 10),
      sending_indicator_count: sendingCount
    };
  };

  if (action === "toast") {
    return probeToasts();
  }
  if (action === "error_icons") {
    return probeChatErrorIcons();
  }

  const bodyText = document.body ? safeStr(document.body.innerText || document.body.textContent || "", 4000) : "";
  const hasCaptchaText = /请完成下列验证|向右拖动滑块|点击.*验证|安全验证|验证后继续访问/.test(bodyText);
  const captchaSel = "[class*=captcha],[id*=captcha],[class*=verify],[id*=secsdk],[class*=secsdk]";
  const visibleCaptchaBoxes = querySafe(document, captchaSel).filter(el => Boolean(isVisibleRect(el, 120, 120, 0))).length;

  // Viewport-overlaying visible login modal (verified via elementFromPoint, never background text)
  const loginRe = /扫码登录|验证码登录|手机号登录|密码登录|一键登录|登录后免费畅享|登录后即可/;
  const modalSel = [
    '[role="dialog"]',
    '[aria-modal="true"]',
    '[id*="login-full"]',
    '[id*="login_modal"]',
    '[class*="login-modal"]',
    '[class*="loginModal"]',
    '[class*="LoginModal"]',
    '[class*="login-guide"]',
    '[class*="loginGuide"]',
    '[class*="web-login"]',
    '.semi-modal',
    '[class*="modal-mask"]'
  ].join(",");

  let visibleLoginModal = false;
  for (const el of querySafe(document, modalSel)) {
    if (el.closest && el.closest('.search-result-card, [data-e2e="comment-list"], [data-e2e="comment-item"], [data-e2e="msg-item-content"], .messageMessageListlist')) {
      continue;
    }
    const vis = isVisibleRect(el, 200, 160, 0.1);
    if (!vis) continue;
    if (String(vis.cs.pointerEvents || "").toLowerCase() === "none") continue;
    let isOverlay = (el.getAttribute && (el.getAttribute("role") === "dialog" || el.getAttribute("aria-modal") === "true"));
    let cur = el;
    while (cur && cur !== document.body && cur !== document.documentElement && !isOverlay) {
      const ccs = getStyle(cur);
      const zi = parseInt(ccs.zIndex || "0", 10);
      if (ccs.position === "fixed" || (ccs.position === "absolute" && zi >= 50) || zi >= 100) {
        isOverlay = true;
        break;
      }
      cur = cur.parentElement;
    }
    if (!isOverlay) continue;
    const txt = safeStr(el.innerText || el.textContent || "", 600);
    if (!loginRe.test(txt)) continue;
    if (typeof document.elementFromPoint === "function") {
      const cx = Math.min(vw - 2, Math.max(2, (Math.max(0, vis.r.left) + Math.min(vw, vis.r.right)) / 2));
      const cy = Math.min(vh - 2, Math.max(2, (Math.max(0, vis.r.top) + Math.min(vh, vis.r.bottom)) / 2));
      const hit = document.elementFromPoint(cx, cy);
      if (hit && (hit === el || (el.contains && el.contains(hit)))) {
        visibleLoginModal = true;
        break;
      }
    } else {
      visibleLoginModal = true;
      break;
    }
  }

  const unavailable = /你要观看的视频不存在|该作品已被删除|作品已删除|当前视频暂无法观看|私密账号|设为私密|该内容已被删除|文章不存在/.test(bodyText)
    || Boolean(document.querySelector('[data-e2e="error-page"]'));

  const videos = querySafe(document, "video");
  const playingVideos = videos.filter(v => !v.paused && (v.readyState === undefined || v.readyState >= 2)).length;

  const result = {
    url: window.location ? String(window.location.href || "") : "",
    title: safeStr(document.title || "", 80),
    has_captcha_text: hasCaptchaText,
    visible_captcha_boxes: visibleCaptchaBoxes,
    captcha_detected: Boolean(hasCaptchaText || visibleCaptchaBoxes > 0),
    visible_login_modal: visibleLoginModal,
    unavailable: unavailable,
    video_count: videos.length,
    playing_videos: playingVideos
  };

  if (action === "all") {
    const toastInfo = probeToasts();
    const errInfo = probeChatErrorIcons();
    result.toasts = toastInfo.toasts;
    result.toast_text = toastInfo.toast_text;
    result.error_icon_count = errInfo.error_icon_count;
    result.error_icons = errInfo.error_icons;
    result.sending_indicator_count = errInfo.sending_indicator_count;
  }

  return result;
})
