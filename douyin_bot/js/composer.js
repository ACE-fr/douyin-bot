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

  const toFullRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    const x = Number(r.x !== undefined ? r.x : r.left) || 0;
    const y = Number(r.y !== undefined ? r.y : r.top) || 0;
    const w = Number(r.width) || 0;
    const h = Number(r.height) || 0;
    return {
      x: x,
      y: y,
      width: w,
      height: h,
      top: Number(r.top !== undefined ? r.top : y) || 0,
      bottom: Number(r.bottom !== undefined ? r.bottom : y + h) || 0,
      left: Number(r.left !== undefined ? r.left : x) || 0,
      right: Number(r.right !== undefined ? r.right : x + w) || 0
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
    if (cls.includes("public-DraftEditor-content") || cls.includes("DraftEditor") || (el.closest && el.closest(".DraftEditor-root"))) return "draftjs";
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

  const findEditorInContainer = (container, el) => {
    for (const sel of EDITOR_SELECTORS) {
      let ed = null;
      try { ed = (container && container.querySelector(sel)) || (el && el.querySelector(sel)); } catch (_) { ed = null; }
      if (ed) return ed;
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

  const resolveCommentBox = () => {
    const attr = opts.attr ? String(opts.attr) : "";
    const nonce = opts.nonce ? String(opts.nonce) : "";
    let el = null;
    if (nonce && attr) {
      try { el = document.querySelector("[" + attr + '="' + nonce + '"]'); } catch (_) { el = null; }
    }
    if (!el) {
      const idx = Number(opts.idx) || 0;
      try { el = Array.from(document.querySelectorAll(".comment-input-inner-container"))[idx] || null; } catch (_) { el = null; }
    }
    return el;
  };

  const inspectCommentBox = (el) => {
    const container = (el.closest && el.closest(".comment-input-container")) || el;
    const focusClass = Boolean(
      (container.classList && container.classList.contains("comment-input-container-focus"))
      || (el.classList && el.classList.contains("comment-input-container-focus"))
      || (el.closest && el.closest(".comment-input-container-focus"))
    );
    const editor = findEditorInContainer(container, el);
    const editorEngine = detectEngine(editor);
    const mounted = Boolean(editor);
    const ae = document.activeElement;
    const activeFocused = Boolean(editor && ae && (ae === editor || (editor.contains && editor.contains(ae))));
    const draftText = editor ? readEditorText(editor) : "";
    const phEl = (container.querySelector && container.querySelector('[class*="Placeholder"], [data-placeholder], [placeholder]'))
      || (el.querySelector && el.querySelector('[class*="Placeholder"], [data-placeholder], [placeholder]'));
    const placeholder = String(
      (phEl ? ((phEl.getAttribute && (phEl.getAttribute("placeholder") || phEl.getAttribute("data-placeholder"))) || phEl.innerText) : "") || ""
    ).replace(/\s+/g, " ").trim().slice(0, 80);
    const ctText = String(container.innerText || "").replace(/\s+/g, " ").trim().slice(0, 120);
    const replyBannerMatch = ctText.match(/回复\s*@[^\n]{1,40}/);
    const replyBanner = replyBannerMatch ? replyBannerMatch[0].trim() : "";
    const inModal = Boolean(window.location && String(window.location.search || "").includes("modal_id="));
    const universalReady = Boolean(
      mounted && activeFocused &&
      ["slate", "slate_editor_kit", "lexical", "aria_textbox", "textarea"].includes(editorEngine)
    );
    const editorRect = editor ? (() => {
      const r = editor.getBoundingClientRect();
      return { x: r.x, y: r.y, width: r.width, height: r.height };
    })() : null;
    return {
      container: container,
      editor: editor,
      focusClass: focusClass,
      mounted: mounted,
      editorEngine: editorEngine,
      activeFocused: activeFocused,
      draftText: draftText,
      placeholder: placeholder,
      replyBanner: replyBanner,
      inModal: inModal,
      universalReady: universalReady,
      editorRect: editorRect,
      activeTag: ae ? safeStr(ae.tagName || "", 24) : ""
    };
  };

  // Comment-scoped action: read_comment_signals (shared by comment/reply_modal.py)
  if (action === "read_comment_signals") {
    const el = resolveCommentBox();
    if (!el) {
      return {
        exists: false,
        focus_class: false,
        draft_mounted: false,
        editor_mounted: false,
        editor_engine: "none",
        active_focused: false,
        draft_text: ""
      };
    }
    const st = inspectCommentBox(el);
    return {
      exists: true,
      focus_class: st.focusClass,
      draft_mounted: st.mounted,
      editor_mounted: st.mounted,
      editor_engine: st.editorEngine,
      active_focused: st.activeFocused,
      reply_banner: st.replyBanner,
      in_modal: st.inModal,
      draft_text: st.draftText,
      active_tag: st.activeTag,
      editor_rect: st.editorRect
    };
  }

  // Comment-scoped action: select_all_comment (shared by comment/reply_modal.py)
  if (action === "select_all_comment") {
    const el = resolveCommentBox();
    const container = el ? ((el.closest && el.closest(".comment-input-container")) || el) : null;
    if (!container) return false;
    const ed = findEditorInContainer(container, el);
    if (!ed) return false;
    try { ed.focus(); } catch (_) {}
    if (String(ed.tagName || "").toUpperCase() === "TEXTAREA") {
      if (typeof ed.select === "function") ed.select();
      return true;
    }
    try {
      const range = document.createRange();
      range.selectNodeContents(ed);
      const sel = window.getSelection();
      if (sel) {
        sel.removeAllRanges();
        sel.addRange(range);
      }
    } catch (_) {}
    return true;
  }

  // Comment-scoped action: probe_reply_composer (3-priority: inline / shared / note_main)
  if (action === "probe_reply_composer") {
    const allowNoteMain = Boolean(opts.allow_note_main);
    const attr = opts.attr ? String(opts.attr) : "";
    const itemNonce = opts.item_nonce ? String(opts.item_nonce) : "";
    const minW = Number(opts.min_w) || 120;
    const minH = Number(opts.min_h) || 24;
    const maxH = Number(opts.max_h) || 200;
    let item = null;
    if (attr && itemNonce) {
      try { item = document.querySelector("[" + attr + '="' + itemNonce + '"]'); } catch (_) { item = null; }
    }
    const allInputs = Array.from(document.querySelectorAll(".comment-input-inner-container"));
    const isVisBox = (el) => {
      const r = el.getBoundingClientRect();
      const cs = getStyle(el);
      return r.width >= minW && r.height >= minH && r.height <= maxH
        && cs.display !== "none" && cs.visibility !== "hidden";
    };

    let box = null;
    let replyMode = "";
    if (item) {
      const inlines = Array.from(item.querySelectorAll(".comment-input-inner-container")).filter(isVisBox);
      if (inlines.length) {
        box = inlines[0];
        replyMode = "inline";
      }
    }
    if (!box) {
      for (const cand of allInputs) {
        if (!isVisBox(cand)) continue;
        const ct = (cand.closest && cand.closest(".comment-input-container")) || cand;
        const ctTxt = String(ct.innerText || "").trim();
        const candTxt = String(cand.innerText || "").trim();
        if (/回复/.test(candTxt) || /回复\s*@/.test(ctTxt)) {
          box = cand;
          replyMode = "shared";
          break;
        }
      }
    }
    if (!box && allowNoteMain) {
      const visCands = allInputs.filter(isVisBox);
      for (const cand of visCands) {
        const st = inspectCommentBox(cand);
        if ((st.focusClass || st.replyBanner || st.inModal || st.universalReady) && st.mounted && st.activeFocused) {
          box = cand;
          replyMode = "note_main";
          break;
        }
      }
    }
    if (!box) {
      return { mounted: false, ready: false, focus_class: false, draft_mounted: false, active_focused: false, mode: "", placeholder: "" };
    }
    const idx = allInputs.indexOf(box);
    const st = inspectCommentBox(box);
    const effectivePlaceholder = /回复/.test(st.placeholder) ? st.placeholder : (st.replyBanner || st.placeholder);
    const focusOk = Boolean(st.focusClass || st.replyBanner || st.inModal || st.universalReady);
    const replyModeOk = (replyMode === "inline")
      || /回复/.test(effectivePlaceholder)
      || (replyMode === "note_main" && focusOk && st.mounted && st.activeFocused);
    const rect = toFullRectObj(box);
    const rightCt = box.querySelector ? box.querySelector(".commentInput-right-ct") : null;
    const rr = rightCt ? rightCt.getBoundingClientRect() : null;
    return {
      mounted: true,
      idx: idx,
      mode: replyMode,
      placeholder: effectivePlaceholder,
      reply_banner: st.replyBanner,
      in_modal: st.inModal,
      editor_engine: st.editorEngine,
      reply_mode_ok: replyModeOk,
      focus_class: st.focusClass,
      draft_mounted: st.mounted,
      active_focused: st.activeFocused,
      ready: Boolean(replyModeOk && focusOk && st.mounted && st.activeFocused),
      rect: rect,
      right_ct_rect: rr ? { x: rr.x, y: rr.y, width: rr.width, height: rr.height, left: rr.left, right: rr.right } : null
    };
  }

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