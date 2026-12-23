(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "probe");
  const mode = String(opts.mode || "auto"); // "auto" | "chat" | "comment"
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    const s = String(v === null || v === undefined ? "" : v);
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const cleanText = (s) => String(s || "").replace(/[\u200b\u200c\u200d\ufeff]/g, "").trim();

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

  const toRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    return {
      x: Math.round((Number(r.x !== undefined ? r.x : r.left) || 0) * 10) / 10,
      y: Math.round((Number(r.y !== undefined ? r.y : r.top) || 0) * 10) / 10,
      width: Math.round((Number(r.width) || 0) * 10) / 10,
      height: Math.round((Number(r.height) || 0) * 10) / 10
    };
  };

  const isSearchInput = (el) => {
    if (!el) return false;
    const ph = safeStr((el.getAttribute && (el.getAttribute("placeholder") || el.getAttribute("aria-label"))) || "", 80);
    if (/搜索/.test(ph)) return true;
    const typeAttr = el.getAttribute ? String(el.getAttribute("type") || "").toLowerCase() : "";
    if (typeAttr === "search") return true;
    if (el.getAttribute && el.getAttribute("role") === "searchbox") return true;
    if (el.closest) {
      try {
        if (el.closest('[role="search"], [data-e2e="searchbar-input"], #douyin-header')) return true;
      } catch (_) {}
    }
    return false;
  };

  const detectEngine = (el) => {
    if (!el) return "none";
    const tag = String(el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA" || tag === "INPUT") return "textarea";
    const cls = String(typeof el.className === "string" ? el.className : "");
    if (el.getAttribute && el.getAttribute("data-slate-editor") === "true") return "slate";
    if (cls.includes("editor-kit-container") || (el.querySelector && el.querySelector(".ace-line"))) return "slate_editor_kit";
    if (el.getAttribute && el.getAttribute("data-lexical-editor") === "true") return "lexical";
    if (cls.includes("public-DraftEditor-content") || (el.closest && el.closest(".DraftEditor-root"))) return "draftjs";
    if (el.getAttribute && el.getAttribute("role") === "textbox") return "aria_textbox";
    if (el.isContentEditable || (el.getAttribute && el.getAttribute("contenteditable") === "true")) return "contenteditable";
    return "unknown";
  };

  // Live Deviation 1: Slate / editor-kit replaced Draft.js on both /chat and /video/ comments!
  // Priority order avoids Draft.js hardlock while remaining compatible with Lexical/Slate/Draft/contenteditable/textarea.
  const EDITOR_SELECTORS = [
    '[data-slate-editor="true"][contenteditable="true"]',
    '[data-lexical-editor="true"][contenteditable="true"]',
    '[role="textbox"][contenteditable="true"]',
    '.editor-kit-container[contenteditable="true"]',
    '.public-DraftEditor-content[contenteditable="true"]',
    '[contenteditable="true"]',
    'textarea'
  ];

  const resolveScopeRoot = () => {
    if (opts.scope_selector) {
      try {
        const s = document.querySelector(String(opts.scope_selector));
        if (s) return s;
      } catch (_) {}
    }
    if (mode === "chat") {
      try {
        const msgInput = document.querySelector('[data-e2e="msg-input"]');
        if (msgInput && isVisible(msgInput, 80, 20)) return msgInput;
      } catch (_) {}
    }
    if (mode === "comment") {
      const commentScopes = [
        '[data-e2e="feed-active-video"] #merge-all-comment-container',
        '#merge-all-comment-container',
        '#comment-input-container',
        '.comment-input-container'
      ];
      for (const cs of commentScopes) {
        try {
          const el = document.querySelector(cs);
          if (el && isVisible(el, 80, 20)) return el;
        } catch (_) {}
      }
    }
    return document;
  };

  const findEditor = (scopeRoot) => {
    const minW = typeof opts.min_width === "number" ? opts.min_width : 60;
    const minH = typeof opts.min_height === "number" ? opts.min_height : 16;
    for (let tier = 0; tier < EDITOR_SELECTORS.length; tier++) {
      const sel = EDITOR_SELECTORS[tier];
      let nodes = [];
      try { nodes = Array.from(scopeRoot.querySelectorAll(sel)); } catch (_) { nodes = []; }
      const valid = nodes.filter(el => {
        if (isSearchInput(el)) return false;
        if (!isVisible(el, minW, minH)) return false;
        const r = el.getBoundingClientRect();
        return r.bottom > 0 && r.top < vh && r.right > 0 && r.left < vw;
      });
      if (valid.length) {
        // Prefer lowest visible composer box (largest area on tie)
        valid.sort((a, b) => {
          const ra = a.getBoundingClientRect();
          const rb = b.getBoundingClientRect();
          return (rb.bottom - ra.bottom) || (rb.width * rb.height - ra.width * ra.height);
        });
        return { el: valid[0], selector: sel, tier: tier };
      }
    }
    return null;
  };

  const readEditorText = (el) => {
    if (!el) return "";
    const tag = String(el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA" || tag === "INPUT") {
      return String(el.value || "");
    }
    return String(el.innerText !== undefined ? el.innerText : (el.textContent || ""));
  };

  const findLazyTrigger = (scopeRoot) => {
    // Live Deviation 1: On /video/<id>, .comment-input-inner-container mounts no [contenteditable] until clicked.
    const triggerSels = [
      ".comment-input-inner-container",
      "#comment-input-container",
      '[data-e2e="msg-input"]'
    ];
    for (const sel of triggerSels) {
      let nodes = [];
      try { nodes = Array.from(scopeRoot.querySelectorAll(sel)); } catch (_) { nodes = []; }
      const vis = nodes.filter(el => isVisible(el, 100, 20));
      if (vis.length) {
        const box = vis[0];
        const r = box.getBoundingClientRect();
        const rightCt = box.querySelector ? box.querySelector(".commentInput-right-ct") : null;
        let clickX = r.left + Math.min(80, Math.max(20, r.width * 0.30));
        if (rightCt && isVisible(rightCt, 10, 10)) {
          const rr = rightCt.getBoundingClientRect();
          if (rr.left > r.left + 24) {
            clickX = Math.max(r.left + 16, Math.min(clickX, rr.left - 16));
          }
        }
        return {
          selector: sel,
          rect: toRectObj(box),
          safe_click_point: {
            x: Math.round(clickX * 10) / 10,
            y: Math.round((r.top + r.height / 2) * 10) / 10
          }
        };
      }
    }
    return null;
  };

  const scopeRoot = resolveScopeRoot();
  const hit = findEditor(scopeRoot);
  const lazyTrigger = !hit ? findLazyTrigger(scopeRoot) : null;

  if (!hit) {
    return {
      ok: false,
      found: false,
      mounted: false,
      focused: false,
      engine: "none",
      draft_text: "",
      clean_text: "",
      composer_cleared: true,
      needs_lazy_wake_click: Boolean(lazyTrigger),
      lazy_trigger: lazyTrigger
    };
  }

  const editor = hit.el;
  const engine = detectEngine(editor);

  const focusAndCaret = (moveCaretEnd) => {
    try {
      editor.focus({ preventScroll: true });
    } catch (_) {
      try { editor.focus(); } catch (__) {}
    }
    if (moveCaretEnd) {
      try {
        const tag = String(editor.tagName || "").toUpperCase();
        if (tag === "TEXTAREA" || tag === "INPUT") {
          const n = String(editor.value || "").length;
          if (typeof editor.setSelectionRange === "function") editor.setSelectionRange(n, n);
        } else if (typeof document.createRange === "function" && typeof window.getSelection === "function") {
          const range = document.createRange();
          range.selectNodeContents(editor);
          range.collapse(false);
          const sel = window.getSelection();
          if (sel) {
            sel.removeAllRanges();
            sel.addRange(range);
          }
        }
      } catch (_) {}
    }
  };

  if (action === "focus") {
    focusAndCaret(Boolean(opts.move_caret_end));
  } else if (action === "clear") {
    focusAndCaret(false);
    const tag = String(editor.tagName || "").toUpperCase();
    if (tag === "TEXTAREA" || tag === "INPUT") {
      try { editor.value = ""; } catch (_) {}
    } else {
      try {
        if (typeof document.createRange === "function" && typeof window.getSelection === "function") {
          const range = document.createRange();
          range.selectNodeContents(editor);
          const sel = window.getSelection();
          if (sel) {
            sel.removeAllRanges();
            sel.addRange(range);
          }
        }
        if (typeof document.execCommand === "function") {
          document.execCommand("delete", false, null);
        }
      } catch (_) {}
      if (cleanText(readEditorText(editor))) {
        try { editor.textContent = ""; } catch (_) {}
      }
    }
  } else if (action === "select_all") {
    focusAndCaret(false);
    try {
      const tag = String(editor.tagName || "").toUpperCase();
      if (tag === "TEXTAREA" || tag === "INPUT") {
        if (typeof editor.select === "function") editor.select();
      } else if (typeof document.createRange === "function" && typeof window.getSelection === "function") {
        const range = document.createRange();
        range.selectNodeContents(editor);
        const sel = window.getSelection();
        if (sel) {
          sel.removeAllRanges();
          sel.addRange(range);
        }
      }
    } catch (_) {}
  }

  const ae = document.activeElement;
  const focused = Boolean(ae && (ae === editor || (editor.contains && editor.contains(ae))));
  const rawDraft = readEditorText(editor);
  const cleaned = cleanText(rawDraft);
  const rect = toRectObj(editor);

  const container = (editor.closest && (editor.closest(".comment-input-container") || editor.closest('[data-e2e="msg-input"]'))) || editor.parentElement || editor;
  const ctText = safeStr((container && (container.innerText || container.textContent) || "").replace(/\s+/g, " ").trim(), 160);
  const replyMatch = ctText.match(/回复\s*@[^\n]{1,40}/);
  const focusClass = Boolean(
    container && container.classList && container.classList.contains("comment-input-container-focus")
  );
  const inModal = Boolean(window.location && String(window.location.search || "").includes("modal_id="));

  return {
    ok: true,
    found: true,
    mounted: true,
    engine: engine,
    selector: hit.selector,
    tier: hit.tier,
    focused: focused,
    focus_class: focusClass,
    reply_banner: replyMatch ? replyMatch[0].trim() : "",
    in_modal: inModal,
    draft_text: safeStr(rawDraft, 500),
    clean_text: safeStr(cleaned, 500),
    composer_cleared: cleaned.length === 0,
    rect: rect,
    center: rect ? { x: Math.round((rect.x + rect.width / 2) * 10) / 10, y: Math.round((rect.y + rect.height / 2) * 10) / 10 } : null,
    active_tag: ae ? safeStr(ae.tagName || "", 24) : ""
  };
})
