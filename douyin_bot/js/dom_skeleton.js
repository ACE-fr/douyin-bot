(function(args) {
  "use strict";
  // dom_skeleton.js — minimal sanitized DOM attribute skeleton for canary fixture export.
  // Read-only: walks the target container and serializes ONLY tagName / data-e2e* / role /
  // aria-* / SVG viewBox hierarchy. All business text is stripped; free-text aria values
  // (aria-label etc.) keep the attribute name but have their value redacted, since they
  // routinely embed nicknames/message previews. Depth and node count are hard-capped so a
  // giant page can never produce a giant fixture. Invoked via call_js_file structured args
  // exclusively from the canary failure/degraded + --dump-sanitized-fixture path.
  const opts = (args && typeof args === "object") ? args : {};
  const selectors = Array.isArray(opts.selectors) ? opts.selectors.map(String) : [];
  const scopeSelectors = Array.isArray(opts.scope_selectors) ? opts.scope_selectors.map(String) : [];
  const maxDepth = Math.min(10, Math.max(1, Number(opts.max_depth) || 6));
  const maxNodes = Math.min(1000, Math.max(10, Number(opts.max_nodes) || 300));

  const FREE_TEXT_ARIA = new Set([
    "aria-label", "aria-description", "aria-placeholder",
    "aria-roledescription", "aria-valuetext", "aria-keyshortcuts"
  ]);
  const SKIP_CHILDREN = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEXTAREA", "IFRAME"]);

  const escAttr = (v) => String(v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  const queryFirst = (sels) => {
    for (const sel of sels) {
      if (!sel) continue;
      try {
        const el = document.querySelector(sel);
        if (el) return { el: el, matched: sel };
      } catch (_) { /* invalid selector: try next */ }
    }
    return null;
  };

  // Prefer the check's own container; fall back to its scope, then <body> (bounded),
  // so a renamed/removed anchor still yields a locatable structural snapshot.
  let hit = queryFirst(selectors);
  let found = Boolean(hit);
  if (!hit) hit = queryFirst(scopeSelectors);
  if (!hit && document.body) hit = { el: document.body, matched: "body" };
  if (!hit) {
    return { ok: false, found: false, matched_selector: null, node_count: 0, truncated: false, html: "" };
  }

  let nodeCount = 0;
  let truncated = false;

  const attrsOf = (el) => {
    const out = [];
    const list = el.attributes || [];
    for (let i = 0; i < list.length; i++) {
      const name = String(list[i].name || "");
      const lower = name.toLowerCase();
      const value = String(list[i].value === null || list[i].value === undefined ? "" : list[i].value);
      if (lower.startsWith("data-e2e") || lower === "role") {
        out.push(name + '="' + escAttr(value.slice(0, 200)) + '"');
      } else if (lower.startsWith("aria-")) {
        out.push(name + '="' + (FREE_TEXT_ARIA.has(lower) ? "[redacted]" : escAttr(value.slice(0, 100))) + '"');
      } else if (lower === "viewbox") {
        out.push('viewBox="' + escAttr(value.slice(0, 100)) + '"');
      }
    }
    return out.length ? " " + out.join(" ") : "";
  };

  const serialize = (el, depth) => {
    if (nodeCount >= maxNodes) { truncated = true; return ""; }
    nodeCount += 1;
    const tag = String(el.tagName || "div").toLowerCase();
    const open = "<" + tag + attrsOf(el) + ">";
    if (SKIP_CHILDREN.has(String(el.tagName || "").toUpperCase())) {
      return open + "</" + tag + ">";
    }
    if (depth >= maxDepth) {
      if (el.children && el.children.length) truncated = true;
      return open + "</" + tag + ">";
    }
    let inner = "";
    const kids = el.children || [];
    for (let i = 0; i < kids.length; i++) {
      if (nodeCount >= maxNodes) { truncated = true; break; }
      inner += serialize(kids[i], depth + 1);
    }
    return open + inner + "</" + tag + ">";
  };

  const html = serialize(hit.el, 0);
  return {
    ok: true,
    found: found,
    matched_selector: hit.matched,
    node_count: nodeCount,
    truncated: truncated,
    html: html
  };
})
