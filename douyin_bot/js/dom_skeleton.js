(function(args) {
  "use strict";
  // dom_skeleton.js — minimal sanitized DOM attribute skeleton for canary fixture export.
  // Read-only: walks the target container and serializes ONLY tagName / data-e2e* / role /
  // aria-* / editor structure attributes (contenteditable, data-slate-editor,
  // data-lexical-editor, data-state) / SVG viewBox hierarchy; <svg> subtrees are pruned
  // to the <svg viewBox> element itself. All business text is stripped. Attribute values
  // are whitelist-based: only finite-enum aria state values, standard ARIA roles, and
  // values of known non-ID data-e2e attributes survive; sec_uid-shaped values are
  // replaced with the synthetic sec_uid; everything else (free text, DOM ids, unknown
  // data-e2e-* attributes, aweme-style identifiers) is replaced with [redacted].
  // Depth (<=6) and node count (<=300) are
  // hard-capped in the probe itself so no caller can raise them. Invoked via
  // call_js_file structured args exclusively from the canary failure/degraded +
  // --dump-sanitized-fixture path.
  const opts = (args && typeof args === "object") ? args : {};
  const selectors = Array.isArray(opts.selectors) ? opts.selectors.map(String) : [];
  const scopeSelectors = Array.isArray(opts.scope_selectors) ? opts.scope_selectors.map(String) : [];
  const maxDepth = Math.min(6, Math.max(1, Number(opts.max_depth) || 6));
  const maxNodes = Math.min(300, Math.max(10, Number(opts.max_nodes) || 300));

  // Per-attribute exact ARIA value enumerations. Checking only the string
  // shape is not enough (aria-current="Alice" is shape-valid), so each
  // retained aria-* attribute lists its full finite value domain; any value
  // outside it, and every other aria-* attribute (aria-label, aria-controls,
  // aria-describedby, ... -- page code routinely embeds nicknames, message
  // previews or DOM ids in them), is redacted.
  const ARIA_BOOL = ["true", "false"];
  const ARIA_TRISTATE = ["true", "false", "mixed"];
  const SAFE_ARIA_VALUES = {
    "aria-atomic": ARIA_BOOL,
    "aria-autocomplete": ["none", "inline", "list", "both"],
    "aria-busy": ARIA_BOOL,
    "aria-checked": ARIA_TRISTATE,
    "aria-current": ["page", "step", "location", "date", "time", "true", "false"],
    "aria-disabled": ARIA_BOOL,
    "aria-expanded": ARIA_BOOL,
    "aria-grabbed": ARIA_BOOL,
    "aria-haspopup": ["true", "false", "menu", "listbox", "tree", "grid", "dialog"],
    "aria-hidden": ARIA_BOOL,
    "aria-invalid": ["true", "false", "grammar", "spelling"],
    "aria-live": ["polite", "assertive", "off"],
    "aria-modal": ARIA_BOOL,
    "aria-multiline": ARIA_BOOL,
    "aria-multiselectable": ARIA_BOOL,
    "aria-orientation": ["horizontal", "vertical"],
    "aria-pressed": ARIA_TRISTATE,
    "aria-readonly": ARIA_BOOL,
    "aria-required": ARIA_BOOL,
    "aria-selected": ARIA_TRISTATE,
    "aria-sort": ["ascending", "descending", "none", "other"]
  };
  // Attribute-name whitelist for data-e2e*: only attributes whose known purpose is a
  // selector/state contract may keep their value. ID-bearing attributes used by this
  // codebase (data-e2e-aweme-id, data-e2e-vid, data-e2e-sec-uid) and ANY unknown
  // data-e2e-* attribute are redacted unconditionally — an identifier-shaped value
  // check alone cannot distinguish "conversation-item" from a nickname like "Alice"
  // or an account handle like "user_123". Whitelisted values must still match the
  // short-identifier contract (no long digit strings, no sec_uid-shaped MS4w...
  // tokens, no free text).
  const SAFE_E2E_ATTRS = new Set(["data-e2e", "data-e2e-state"]);
  // Every data-e2e / data-e2e-state value this codebase relies on is a
  // lowercase hyphenated token (conversation-item, msg-input,
  // video-player-is-digged, ...), so require exactly that shape: a value
  // like "Alice", "user_123" or a single bare word is redacted even on a
  // whitelisted attribute. Residual risk, recorded deliberately: a
  // hyphenated lowercase nickname written into data-e2e by page code would
  // still pass; these are selector-contract attributes and the alternative
  // (a full registry of known values) would need syncing on every site
  // redesign, which is what the skeleton exists to diagnose.
  const SAFE_E2E_VALUE = /^[a-z][a-z0-9]*(-[a-z0-9]+)+$/;
  // Standard ARIA role enumeration (WAI-ARIA 1.2 concrete roles). A role value outside
  // this set is not a real role and may be page-written free text, so it is redacted.
  const SAFE_ROLES = new Set([
    "alert", "alertdialog", "application", "article", "banner", "button", "cell",
    "checkbox", "columnheader", "combobox", "complementary", "contentinfo",
    "definition", "dialog", "directory", "document", "feed", "figure", "form",
    "grid", "gridcell", "group", "heading", "img", "link", "list", "listbox",
    "listitem", "log", "main", "marquee", "math", "menu", "menubar", "menuitem",
    "menuitemcheckbox", "menuitemradio", "navigation", "none", "note", "option",
    "presentation", "progressbar", "radio", "radiogroup", "region", "row",
    "rowgroup", "rowheader", "scrollbar", "search", "searchbox", "separator",
    "slider", "spinbutton", "status", "switch", "tab", "table", "tablist",
    "tabpanel", "term", "textbox", "timer", "toolbar", "tooltip", "tree",
    "treegrid", "treeitem"
  ]);
  const SAFE_VIEWBOX = /^[0-9][0-9.\s-]{0,63}$/;
  // sec_uid shape: any retained attribute whose value contains one is emitted as the
  // synthetic sec_uid alone (never the surrounding text), so exported skeletons stay
  // usable as fixtures without leaking the real identifier. sanitize_fixture_text on
  // the Python side applies the same replacement as a second line of defence.
  const SEC_UID_SHAPE = /MS4wLjAB[0-9A-Za-z_-]+/;
  const SYNTHETIC_SEC_UID = "MS4wLjABAAAA_SYNTHETIC_SEC_UID";
  // Editor structure attributes (composer engine detection): boolean/enum-valued, so
  // only enum values survive. data-state is an exact state enumeration (the
  // codebase reads data-state="play" on the player button); an
  // identifier-shaped check would let data-state="Alice" through.
  const EDITOR_ENUM_ATTRS = new Set([
    "contenteditable", "data-slate-editor", "data-lexical-editor"
  ]);
  const SAFE_EDITOR_VALUE = /^(|true|false|plaintext-only)$/i;
  const SAFE_STATE_VALUES = new Set([
    "play", "pause", "open", "closed", "active", "inactive", "on", "off",
    "checked", "unchecked", "visible", "hidden"
  ]);
  const SKIP_CHILDREN = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEXTAREA", "IFRAME"]);
  // Pure-graphics SVG tags: an <svg> is serialized as a single node (viewBox kept)
  // and its subtree is never walked; these tags encountered outside an <svg> are
  // likewise emitted without descending into their children.
  const SVG_GRAPHIC_TAGS = new Set([
    "svg", "path", "g", "defs", "clippath", "use", "symbol", "circle", "rect",
    "line", "polyline", "polygon", "ellipse", "mask", "pattern", "marker",
    "filter", "lineargradient", "radialgradient", "stop", "title", "desc",
    "text", "tspan", "image", "foreignobject", "animate", "animatetransform",
    "animatemotion", "mpath", "set", "metadata", "view", "cursor"
  ]);

  const escAttr = (v) => String(v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  const queryFirstIn = (root, sels) => {
    if (!root || typeof root.querySelector !== "function") return null;
    for (const sel of sels) {
      if (!sel) continue;
      try {
        const el = root.querySelector(sel);
        if (el) return { el: el, matched: sel };
      } catch (_) { /* invalid selector: try next */ }
    }
    return null;
  };

  // Scope first: when the check declares a scope container, search inside it so a
  // same-named anchor elsewhere on the page cannot be captured by mistake. Only when
  // the scope (or the selector inside it) is missing do we fall back to a global
  // search. No <body> fallback: a missing container reports found=false and the
  // Python side records container_not_found without writing a skeleton file.
  let hit = null;
  const scopeHit = queryFirstIn(document, scopeSelectors);
  if (scopeHit) hit = queryFirstIn(scopeHit.el, selectors);
  if (!hit) hit = queryFirstIn(document, selectors);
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
      const retained = lower.startsWith("data-e2e") || lower === "role"
        || lower.startsWith("aria-") || lower === "viewbox"
        || EDITOR_ENUM_ATTRS.has(lower) || lower === "data-state";
      if (!retained) continue;
      // sec_uid anywhere in a retained value: emit the synthetic sec_uid alone,
      // dropping any surrounding free text with it.
      if (SEC_UID_SHAPE.test(value)) {
        const outName = lower === "viewbox" ? "viewBox" : name;
        out.push(outName + '="' + SYNTHETIC_SEC_UID + '"');
      } else if (lower.startsWith("data-e2e")) {
        const safe = SAFE_E2E_ATTRS.has(lower) && value.length <= 64
          && SAFE_E2E_VALUE.test(value);
        out.push(name + '="' + (safe ? escAttr(value) : "[redacted]") + '"');
      } else if (lower === "role") {
        const role = value.toLowerCase();
        out.push('role="' + (SAFE_ROLES.has(role) ? role : "[redacted]") + '"');
      } else if (lower.startsWith("aria-")) {
        const allowed = SAFE_ARIA_VALUES[lower];
        const v = value.toLowerCase();
        const safe = Boolean(allowed) && allowed.includes(v);
        out.push(name + '="' + (safe ? v : "[redacted]") + '"');
      } else if (lower === "viewbox") {
        out.push('viewBox="' + (SAFE_VIEWBOX.test(value) ? escAttr(value) : "[redacted]") + '"');
      } else if (EDITOR_ENUM_ATTRS.has(lower)) {
        const safe = SAFE_EDITOR_VALUE.test(value);
        out.push(lower + '="' + (safe ? escAttr(value.toLowerCase()) : "[redacted]") + '"');
      } else if (lower === "data-state") {
        const v = value.toLowerCase();
        out.push('data-state="' + (SAFE_STATE_VALUES.has(v) ? v : "[redacted]") + '"');
      }
    }
    return out.length ? " " + out.join(" ") : "";
  };

  const serialize = (el, depth) => {
    if (nodeCount >= maxNodes) { truncated = true; return ""; }
    nodeCount += 1;
    const tag = String(el.tagName || "div").toLowerCase();
    const open = "<" + tag + attrsOf(el) + ">";
    if (SKIP_CHILDREN.has(String(el.tagName || "").toUpperCase())
        || SVG_GRAPHIC_TAGS.has(tag)) {
      // <svg> counts as this one node; its graphics subtree is pruned, not
      // truncated, so the truncated flag stays untouched.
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
    found: true,
    matched_selector: hit.matched,
    node_count: nodeCount,
    truncated: truncated,
    html: html
  };
})
