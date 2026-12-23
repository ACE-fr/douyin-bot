(function(args) {
  "use strict";
  const opts = (args && typeof args === "object") ? args : {};
  const action = String(opts.action || "locate");
  const vw = Math.max(1, Number(window.innerWidth) || 0);
  const vh = Math.max(1, Number(window.innerHeight) || 0);

  const safeStr = (v, maxLen) => {
    const s = String(v === null || v === undefined ? "" : v);
    return maxLen ? Array.from(s).slice(0, maxLen).join("") : s;
  };

  const toRectObj = (el) => {
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    const r = el.getBoundingClientRect();
    const x = Number(r.x !== undefined ? r.x : r.left) || 0;
    const y = Number(r.y !== undefined ? r.y : r.top) || 0;
    const w = Number(r.width) || 0;
    const h = Number(r.height) || 0;
    return {
      x: Math.round(x * 10) / 10,
      y: Math.round(y * 10) / 10,
      width: Math.round(w * 10) / 10,
      height: Math.round(h * 10) / 10,
      top: Math.round((Number(r.top !== undefined ? r.top : y) || 0) * 10) / 10,
      bottom: Math.round((Number(r.bottom !== undefined ? r.bottom : y + h) || 0) * 10) / 10,
      left: Math.round((Number(r.left !== undefined ? r.left : x) || 0) * 10) / 10,
      right: Math.round((Number(r.right !== undefined ? r.right : x + w) || 0) * 10) / 10
    };
  };

  const getStyle = (el) => {
    try {
      return window.getComputedStyle ? window.getComputedStyle(el) : (el.style || {});
    } catch (_) {
      return {};
    }
  };

  const isDisplayed = (el) => {
    if (!el) return false;
    const cs = getStyle(el);
    if (String(cs.display || "").toLowerCase() === "none") return false;
    if (String(cs.visibility || "").toLowerCase() === "hidden") return false;
    if (String(cs.visibility || "").toLowerCase() === "collapse") return false;
    const op = cs.opacity === "" || cs.opacity === undefined ? 1 : parseFloat(cs.opacity);
    if (!Number.isNaN(op) && op <= 0) return false;
    return true;
  };

  const measureHeader = () => {
    const fallbackTop = typeof opts.fallback_header_top === "number" ? opts.fallback_header_top : 68.0;
    const pad = typeof opts.header_pad === "number" ? opts.header_pad : 12.0;
    const headerSels = Array.isArray(opts.header_selectors) && opts.header_selectors.length
      ? opts.header_selectors
      : ["#douyin-header", "header"];
    let bestBottom = 0;
    let foundSelector = null;
    for (const sel of headerSels) {
      let el = null;
      try { el = document.querySelector(sel); } catch (_) { el = null; }
      if (!el || !isDisplayed(el)) continue;
      const r = toRectObj(el);
      if (r && r.height > 8 && r.bottom > 0 && r.top <= 40 && r.bottom <= vh * 0.35) {
        if (r.bottom > bestBottom) {
          bestBottom = r.bottom;
          foundSelector = sel;
        }
      }
    }
    const isChatPath = Boolean(window.location && String(window.location.pathname || "").startsWith("/chat"));
    const safeTop = bestBottom > 0
      ? Math.round((bestBottom + pad) * 10) / 10
      : (isChatPath ? Math.round((typeof opts.chat_header_top === "number" ? opts.chat_header_top : 60.0) * 10) / 10 : fallbackTop);
    return {
      exists: bestBottom > 0,
      selector: foundSelector,
      header_bottom: Math.round(bestBottom * 10) / 10,
      safe_top: safeTop,
      fallback_used: bestBottom <= 0,
      is_chat_path: isChatPath,
      viewport: { width: vw, height: vh }
    };
  };

  if (action === "measure_header") {
    return measureHeader();
  }

  const headerInfo = measureHeader();
  const safeTop = typeof opts.header_safe_top === "number" ? opts.header_safe_top : headerInfo.safe_top;
  const bottomMargin = typeof opts.bottom_margin === "number" ? opts.bottom_margin : 8.0;

  const querySafe = (root, sel) => {
    if (!root || !sel) return [];
    try {
      return Array.from(root.querySelectorAll(sel));
    } catch (_) {
      return [];
    }
  };

  const resolveScopes = () => {
    const scopeSels = Array.isArray(opts.scope_selectors)
      ? opts.scope_selectors
      : (opts.scope_selector ? [opts.scope_selector] : []);
    if (!scopeSels.length) {
      return [{ root: document, scope_selector: null }];
    }
    const scopes = [];
    const seen = new Set();
    for (const sel of scopeSels) {
      const matches = querySafe(document, sel);
      for (const el of matches) {
        if (seen.has(el)) continue;
        if (opts.scope_attr_name && opts.scope_attr_value !== undefined && opts.scope_attr_value !== null) {
          const av = el.getAttribute ? String(el.getAttribute(opts.scope_attr_name) || "") : "";
          if (av && av !== String(opts.scope_attr_value)) continue;
        }
        seen.add(el);
        scopes.push({ root: el, scope_selector: sel });
      }
      if (scopes.length && opts.stop_at_first_scope !== false) break;
    }
    return scopes;
  };

  const checkOcclusionAt = (el, cx, cy, allowParentSel) => {
    if (typeof document.elementFromPoint !== "function") {
      return { ok: true, occluded: false, in_header: false, hit_tag: null, reason: "elementFromPoint_unavailable" };
    }
    const px = Math.max(1, Math.min(vw - 1, cx));
    const py = Math.max(1, Math.min(vh - 1, cy));
    let hit = null;
    try { hit = document.elementFromPoint(px, py); } catch (_) { hit = null; }
    if (!hit) {
      return { ok: false, occluded: true, in_header: false, hit_tag: null, reason: "no_element_at_point" };
    }
    const inHeader = Boolean(hit.closest && hit.closest("#douyin-header, header"));
    const isSelfOrChild = Boolean(hit === el || (el.contains && el.contains(hit)));
    let allowedParent = false;
    if (!isSelfOrChild && allowParentSel && hit.closest) {
      const pEl = el.closest ? el.closest(allowParentSel) : null;
      if (pEl && (hit === pEl || (pEl.contains && pEl.contains(hit)))) {
        allowedParent = true;
      }
    }
    const occluded = !(isSelfOrChild || allowedParent) || inHeader;
    return {
      ok: !occluded,
      occluded: occluded,
      in_header: inHeader,
      hit_tag: safeStr(hit.tagName || "", 24),
      hit_e2e: hit.getAttribute ? (hit.getAttribute("data-e2e") || null) : null,
      reason: inHeader ? "occluded_by_header" : (occluded ? "occluded_by_overlay" : "clear")
    };
  };

  const matchesConstraints = (el, r) => {
    const reasons = [];
    const cs = getStyle(el);
    if (!isDisplayed(el)) reasons.push("hidden_style");
    if (opts.require_pointer_events !== false && String(cs.pointerEvents || "").toLowerCase() === "none") {
      reasons.push("pointer_events_none");
    }
    const minW = typeof opts.min_width === "number" ? opts.min_width : 1.0;
    const minH = typeof opts.min_height === "number" ? opts.min_height : 1.0;
    if (r.width < minW) reasons.push("width_lt_min");
    if (r.height < minH) reasons.push("height_lt_min");
    if (typeof opts.max_width === "number" && r.width > opts.max_width) reasons.push("width_gt_max");
    if (typeof opts.max_height === "number" && r.height > opts.max_height) reasons.push("height_gt_max");

    if (typeof opts.min_left_ratio === "number" && r.left < vw * opts.min_left_ratio) reasons.push("left_lt_ratio");
    if (typeof opts.max_left_ratio === "number" && r.left > vw * opts.max_left_ratio) reasons.push("left_gt_ratio");
    if (typeof opts.min_right_ratio === "number" && r.right < vw * opts.min_right_ratio) reasons.push("right_lt_ratio");
    if (typeof opts.max_right_ratio === "number" && r.right > vw * opts.max_right_ratio) reasons.push("right_gt_ratio");
    if (typeof opts.min_top_ratio === "number" && r.top < vh * opts.min_top_ratio) reasons.push("top_lt_ratio");
    if (typeof opts.max_top_ratio === "number" && r.top > vh * opts.max_top_ratio) reasons.push("top_gt_ratio");
    if (typeof opts.min_width_ratio === "number" && r.width < vw * opts.min_width_ratio) reasons.push("width_lt_ratio");
    if (typeof opts.min_height_ratio === "number" && r.height < vh * opts.min_height_ratio) reasons.push("height_lt_ratio");

    const txt = safeStr((el.innerText || el.textContent || "").replace(/\s+/g, " ").trim(), 160);
    if (opts.text_exact !== undefined && opts.text_exact !== null) {
      if (txt !== String(opts.text_exact).trim()) reasons.push("text_exact_mismatch");
    }
    if (opts.text_regex) {
      try {
        const re = new RegExp(opts.text_regex);
        if (!re.test(txt)) reasons.push("text_regex_mismatch");
      } catch (_) {}
    }
    if (opts.exclude_text_regex) {
      try {
        const re = new RegExp(opts.exclude_text_regex);
        if (re.test(txt)) reasons.push("text_excluded");
      } catch (_) {}
    }
    if (opts.exclude_closest && el.closest) {
      try {
        if (el.closest(opts.exclude_closest)) reasons.push("excluded_ancestor");
      } catch (_) {}
    }
    return { ok: reasons.length === 0, reasons: reasons, text: txt };
  };

  if (action === "clear_tag") {
    const attr = String(opts.tag_attr || "data-douyin-bot-target");
    const nonce = opts.tag_nonce ? String(opts.tag_nonce) : "";
    const sel = nonce ? ("[" + attr + '="' + nonce.replace(/"/g, "") + '"]') : ("[" + attr + "]");
    const nodes = querySafe(document, sel);
    for (const n of nodes) {
      try { n.removeAttribute(attr); } catch (_) {}
    }
    return { ok: true, cleared: nodes.length };
  }

  if (action === "check_occlusion") {
    const sel = String(opts.selector || "");
    const el = sel ? querySafe(document, sel)[0] : null;
    if (!el) return { ok: false, found: false, reason: "element_not_found" };
    const r = toRectObj(el);
    const cx = typeof opts.x === "number" ? opts.x : (r.left + r.width / 2);
    const cy = typeof opts.y === "number" ? opts.y : (r.top + r.height / 2);
    const occ = checkOcclusionAt(el, cx, cy, opts.allow_parent_selector || null);
    const needsHeaderComp = Boolean(r.top < safeTop || occ.in_header);
    return {
      ok: occ.ok,
      found: true,
      rect: r,
      point: { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 },
      header_safe_top: safeTop,
      needs_header_compensation: needsHeaderComp,
      compensation_delta: needsHeaderComp ? Math.round((r.top - safeTop - 16) * 10) / 10 : 0,
      occlusion: occ
    };
  }

  const selectors = Array.isArray(opts.selectors)
    ? opts.selectors
    : (opts.selector ? [opts.selector] : []);
  if (!selectors.length) {
    return { ok: false, found: false, reason: "no_selectors_provided", header: headerInfo };
  }

  const scopes = resolveScopes();
  if (!scopes.length) {
    return { ok: false, found: false, reason: "scope_not_found", header: headerInfo, candidates: [] };
  }

  const includeHidden = Boolean(opts.include_hidden);
  const maxCandidates = Math.max(1, Math.min(200, Number(opts.limit) || 30));
  const candidates = [];
  const rejected = [];
  const seenEls = new Set();

  for (let tierIdx = 0; tierIdx < selectors.length; tierIdx++) {
    const sel = String(selectors[tierIdx] || "").trim();
    if (!sel) continue;
    for (const sc of scopes) {
      const nodes = querySafe(sc.root, sel);
      for (let i = 0; i < nodes.length; i++) {
        const el = nodes[i];
        if (seenEls.has(el)) continue;
        seenEls.add(el);
        const r = toRectObj(el) || { x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 };
        const check = matchesConstraints(el, r);
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        const inViewport = Boolean(
          r.width > 0 && r.height > 0 &&
          r.top >= safeTop && r.bottom <= vh - bottomMargin &&
          r.left >= 0 && r.right <= vw
        );
        const visible = Boolean(isDisplayed(el) && r.width > 0 && r.height > 0);
        if (!check.ok && !includeHidden) {
          if (rejected.length < 30) {
            rejected.push({ selector: sel, tier: tierIdx, rect: r, reasons: check.reasons });
          }
          continue;
        }
        candidates.push({
          el: el,
          tier: tierIdx,
          selector: sel,
          scope_selector: sc.scope_selector,
          tag: safeStr(el.tagName || "", 24),
          e2e: el.getAttribute ? (el.getAttribute("data-e2e") || null) : null,
          e2e_state: el.getAttribute ? (el.getAttribute("data-e2e-state") || null) : null,
          aria_label: el.getAttribute ? (el.getAttribute("aria-label") || null) : null,
          aria_pressed: el.getAttribute ? (el.getAttribute("aria-pressed") || null) : null,
          role: el.getAttribute ? (el.getAttribute("role") || null) : null,
          href: el.getAttribute ? (el.getAttribute("href") || null) : null,
          text: check.text,
          visible: visible,
          constraints_ok: check.ok,
          constraint_reasons: check.reasons,
          in_viewport: inViewport,
          rect: r,
          center: { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 },
          dist_center: Math.abs(cy - vh / 2)
        });
      }
    }
    if (candidates.length && opts.stop_at_first_tier) break;
  }

  if (!candidates.length) {
    return {
      ok: false,
      found: false,
      reason: "no_matching_candidates",
      header: headerInfo,
      rejected_count: rejected.length,
      rejected: rejected.slice(0, 10),
      candidates: []
    };
  }

  candidates.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    if (a.constraints_ok !== b.constraints_ok) return a.constraints_ok ? -1 : 1;
    if (a.visible !== b.visible) return a.visible ? -1 : 1;
    if (a.in_viewport !== b.in_viewport) return a.in_viewport ? -1 : 1;
    return a.dist_center - b.dist_center;
  });

  const best = candidates[0];
  let scrolled = false;
  if (opts.scroll_into_view && best.el && best.visible && !best.in_viewport && typeof best.el.scrollIntoView === "function") {
    try {
      best.el.scrollIntoView({ block: opts.scroll_block || "center", inline: "nearest" });
      scrolled = true;
      const r2 = toRectObj(best.el);
      if (r2) {
        best.rect = r2;
        best.center = {
          x: Math.round((r2.left + r2.width / 2) * 10) / 10,
          y: Math.round((r2.top + r2.height / 2) * 10) / 10
        };
        best.in_viewport = Boolean(
          r2.top >= safeTop && r2.bottom <= vh - bottomMargin && r2.left >= 0 && r2.right <= vw
        );
      }
    } catch (_) {}
  }

  let occlusion = null;
  if (opts.check_occlusion && best.el && best.visible) {
    occlusion = checkOcclusionAt(best.el, best.center.x, best.center.y, opts.allow_parent_selector || null);
  }

  let taggedNonce = null;
  if (opts.tag_nonce && best.el && typeof best.el.setAttribute === "function") {
    const attr = String(opts.tag_attr || "data-douyin-bot-target");
    taggedNonce = String(opts.tag_nonce);
    try { best.el.setAttribute(attr, taggedNonce); } catch (_) { taggedNonce = null; }
  }

  const stripEl = (c) => ({
    tier: c.tier,
    selector: c.selector,
    scope_selector: c.scope_selector,
    tag: c.tag,
    e2e: c.e2e,
    e2e_state: c.e2e_state,
    aria_label: c.aria_label,
    aria_pressed: c.aria_pressed,
    role: c.role,
    href: c.href,
    text: c.text,
    visible: c.visible,
    constraints_ok: c.constraints_ok,
    constraint_reasons: c.constraint_reasons,
    in_viewport: c.in_viewport,
    rect: c.rect,
    center: c.center
  });

  const bestOut = stripEl(best);
  bestOut.scrolled = scrolled;
  bestOut.occlusion = occlusion;
  bestOut.tag_nonce = taggedNonce;
  bestOut.needs_header_compensation = Boolean(
    best.rect && (best.rect.top < safeTop || (occlusion && occlusion.in_header))
  );

  return {
    ok: true,
    found: true,
    degraded: best.tier > 0,
    degraded_via: best.tier > 0 ? best.selector : null,
    header: headerInfo,
    match: bestOut,
    total_candidates: candidates.length,
    candidates: opts.return_all ? candidates.slice(0, maxCandidates).map(stripEl) : undefined
  };
})
