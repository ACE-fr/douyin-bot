#!/usr/bin/env python3
"""
tests/test_selectors_and_fixtures.py — Phase 2 contract, JS syntax/execution, and fixture regression tests.

Covers:
  - All `douyin_bot/js/*.js` wrapper invariants, zero `Runtime.enable`/`window.__`/obfuscated hashes,
    balanced brackets, and real `node --check` + Node `vm` execution against live-aligned DOM/Fiber mocks.
  - All 8 live Pi 5 deviations from Step 1 (Slate/editor-kit replacing Draft.js, 4 native /chat data-e2e
    anchors, 3-level Object.create Fiber prototype getters & Bug 8 isFromMe, red fail exclamation icon,
    standalone /video/ 0x0 player-e2e + detail-video-info Lottie bar, xg-switch false-positive aria-checked,
    dual-domain header height, and www-hj.douyin.com /hot + non-live feed sample extraction).
  - Declarative `selectors.py`, `endpoints.py`, `errors.py`, `evidence.py` (tiered arbitration & 3-modality
    anti-optimistic chat send verification), and PII-clean `tests/fixtures/`.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from douyin_bot.adapters.douyin import (
    ENDPOINTS,
    SELECTORS,
    EvidenceSignal,
    arbitrate_binary_state,
    arbitrate_chat_send,
    arbitrate_comment_like_state,
    arbitrate_work_react_state,
    classify_toast,
    classify_work_type,
    compute_popover_upward_safe_top,
    extract_feed_sample_aweme_ids,
    match_endpoint,
    translate_douyin_error,
)
from douyin_bot.adapters.douyin.endpoints import (
    parse_aweme_detail,
    parse_comment_list,
    parse_hot_search_list,
    parse_im_send_response,
    parse_share_work_content,
)
from douyin_bot.js import JS_DIR, JS_MODULES, list_js_files, load_js_source, validate_js_wrapper
from douyin_bot.runtime.diag import scan_text_for_pii
from douyin_bot.runtime.io_contract import (
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
)

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
FORBIDDEN_JS_TOKENS = (
    "Runtime.enable",
    "window.__",
    ".zO7imT_G",
    ".dGX2pCQi",
    "zO7imT_G",
    "dGX2pCQi",
)


def _find_node_binary() -> Optional[str]:
    found = shutil.which("node")
    if found:
        return found
    candidates = [
        Path("/opt/homebrew/bin/node"),
        Path("/usr/local/bin/node"),
    ]
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


NODE_BIN = _find_node_binary()


def _check_brackets_balanced(js_source: str) -> bool:
    """Lightweight JS delimiter balance checker handling strings, comments, and regex literals."""
    stack = []
    pairs = {")": "(", "]": "[", "}": "{"}
    prev_sig = ""
    i = 0
    n = len(js_source)
    while i < n:
        ch = js_source[i]
        nxt = js_source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i = js_source.find("\n", i)
            if i < 0:
                break
            i += 1
            continue
        if ch == "/" and nxt == "*":
            end = js_source.find("*/", i + 2)
            if end < 0:
                return False
            i = end + 2
            continue
        if ch == "/" and prev_sig in ("", "(", "[", "{", ",", ";", "=", ":", "!", "&", "|", "?", "+", "-", "*", "%", "\n"):
            # Skip JS regex literal `/.../` (respecting character classes `[...]`)
            i += 1
            in_class = False
            while i < n:
                rc = js_source[i]
                if rc == "\\":
                    i += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    while i < n and js_source[i].isalpha():
                        i += 1
                    break
                i += 1
            prev_sig = "/"
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if js_source[i] == "\\":
                    i += 2
                    continue
                if js_source[i] == quote:
                    i += 1
                    break
                i += 1
            prev_sig = quote
            continue
        if ch in "([{":
            stack.append(ch)
            prev_sig = ch
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
            prev_sig = ch
        elif not ch.isspace():
            prev_sig = ch
        i += 1
    return len(stack) == 0


def _run_node_eval(script: str) -> Any:
    assert NODE_BIN is not None
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


class TestJsAssetsContract(unittest.TestCase):
    def test_all_expected_js_modules_exist_and_pass_wrapper_invariants(self) -> None:
        files = {p.name for p in list_js_files()}
        for name in JS_MODULES:
            self.assertIn(name, files)
            raw = (JS_DIR / name).read_text(encoding="utf-8")
            err = validate_js_wrapper(raw)
            self.assertIsNone(err, f"{name} failed wrapper check: {err}")
            self.assertTrue(_check_brackets_balanced(raw), f"{name} has unbalanced brackets")
            for forbidden in FORBIDDEN_JS_TOKENS:
                self.assertNotIn(forbidden, raw, f"{name} contains forbidden token {forbidden!r}")
            loaded = load_js_source(name)
            self.assertEqual(loaded, raw.strip())

    def test_node_check_syntax_for_all_js_files(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        for js_path in list_js_files():
            proc = subprocess.run(
                [NODE_BIN, "--check", str(js_path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js_path.name}: {proc.stderr}")

    def test_node_vm_executes_fiber_reader_prototype_chain_and_bug8(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "fiber_reader.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

// Live Deviation 3: 3-level Object.create prototype chain with getters
const convProto = {{
  get unreadCount() {{ return 4; }},
  get isMuted() {{ return true; }},
  get type() {{ return 2; }},
  get updatedAt() {{ return new Date(1735000000000); }}
}};
const convInstance = Object.create(convProto);
convInstance.id = '7000000000000000088';
convInstance.shortId = '7000000000000000088';
convInstance.bizType = 2;
convInstance.coreInfo = {{ name: 'SampleGroup' }};
const convWrapper = Object.create(convInstance);
convWrapper.sortOrder = 99;

// Live Bug 8: isMyMessage is own property TRUE on peer message, while prototype getter isFromMe is FALSE!
const msgProto = {{
  get clientId() {{ return 'uuid-client-1'; }},
  get isFromMe() {{ return false; }},
  get conversationType() {{ return 2; }},
  get isRecalled() {{ return false; }}
}};
const msgInstance = Object.create(msgProto);
msgInstance.serverId = '7000000000000000501';
msgInstance.type = 7;
msgInstance.sender = '10000002';
msgInstance.flightStatus = 4;
msgInstance.serverStatus = 0;
msgInstance.createdAt = new Date(1735000123000);
msgInstance.content = JSON.stringify({{ text: 'hello from peer' }});
const msgWrapper = Object.create(msgInstance);
msgWrapper.isMyMessage = true; // Trap that MUST be ignored!

// Live camelCase commentInfo Fiber
const commentEl = {{
  nodeType: 1,
  __reactFiber$abc: {{
    memoizedProps: {{}},
    return: {{
      memoizedProps: {{
        isDigged: false,
        otherDiggCount: 12,
        commentInfo: {{ cid: '7000000000000000101', userDigged: 0, diggCount: 12, userBuried: false, replyTotal: 1, user: {{ nickname: 'SampleCommenter' }} }}
      }},
      return: null
    }}
  }}
}};

const convEl = {{
  nodeType: 1,
  __reactFiber$xyz: {{
    memoizedProps: {{ conversation: convWrapper }},
    return: null
  }}
}};
const msgEl = {{
  nodeType: 1,
  __reactFiber$xyz: {{
    memoizedProps: {{ message: msgWrapper }},
    return: null
  }}
}};
const noFiberEl = {{ nodeType: 1 }};

const sandbox = {{
  document: {{
    querySelectorAll(sel) {{
      if (sel === '[data-e2e="conversation-item"]') return [convEl];
      if (sel === '[data-e2e="msg-item-content"]') return [msgEl];
      if (sel === '[data-e2e="comment-item"]') return [commentEl];
      if (sel === '#no-fiber') return [noFiberEl];
      return [];
    }}
  }}
}};
const fn = vm.runInNewContext(src, sandbox);
const out = {{
  conv: fn({{ selector: '[data-e2e="conversation-item"]', kind: 'conversation' }}),
  msg: fn({{ selector: '[data-e2e="msg-item-content"]', kind: 'message' }}),
  comment: fn({{ selector: '[data-e2e="comment-item"]', kind: 'commentInfo' }}),
  missing: fn({{ selector: '#no-fiber', kind: 'message' }})
}};
console.log(JSON.stringify(out));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["conv"]["ok"])
        self.assertEqual(res["conv"]["data"]["id"], "7000000000000000088")
        self.assertEqual(res["conv"]["data"]["unread_count"], 4)
        self.assertTrue(res["conv"]["data"]["is_muted"])
        self.assertTrue(res["conv"]["data"]["is_group"])
        self.assertEqual(res["conv"]["data"]["updated_at"], 1735000000000)

        self.assertTrue(res["msg"]["ok"])
        self.assertEqual(res["msg"]["data"]["server_id"], "7000000000000000501")
        self.assertEqual(res["msg"]["data"]["client_id"], "uuid-client-1")
        # Bug 8 verification: MUST be False despite isMyMessage=True!
        self.assertIs(res["msg"]["data"]["is_from_me"], False)
        self.assertTrue(res["msg"]["data"]["is_delivered"])
        self.assertEqual(res["msg"]["data"]["created_at"], 1735000123000)

        self.assertTrue(res["comment"]["ok"])
        self.assertEqual(res["comment"]["data"]["cid"], "7000000000000000101")
        self.assertIs(res["comment"]["data"]["is_digged"], False)
        self.assertEqual(res["comment"]["data"]["digg_count"], 12)

        self.assertFalse(res["missing"]["ok"])
        self.assertEqual(res["missing"]["reason"], "react_fiber_key_not_found")

    def test_node_vm_executes_media_probe_autoplay_deviation6_and_detail_bar_deviation5(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        js_path = str(JS_DIR / "media_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(js_path)}, 'utf8');

let switchClicks = 0;
function makeEl(cfg) {{
  const attrs = cfg.attrs || {{}};
  const clsList = new Set((cfg.className || '').split(/\\s+/).filter(Boolean));
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    classList: {{ contains: (c) => clsList.has(c) }},
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    children: cfg.children || [],
    parentElement: null,
    style: cfg.style || {{ display: 'flex', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    click: () => {{ if (cfg.onClick) cfg.onClick(); }}
  }};
  for (const ch of el.children) ch.parentElement = el;
  return el;
}}

// Live Deviation 6: autoplay OFF with static aria-checked="true"!
const xgSwitchOff = makeEl({{
  tag: 'button',
  className: 'xg-switch',
  attrs: {{ 'aria-checked': 'true' }},
  onClick: () => {{ switchClicks++; }}
}});
const autoElOff = makeEl({{
  attrs: {{ 'data-e2e': 'video-player-auto-play', 'data-e2e-state': 'video-player-no-auto-play' }},
  qs: {{ 'button.xg-switch': xgSwitchOff }}
}});

// Live Deviation 5: 0x0 hidden video-player-digg + visible detail-video-info with 31-path Lottie SVG
const hiddenDigg = makeEl({{
  attrs: {{ 'data-e2e': 'video-player-digg', 'data-e2e-state': 'video-player-no-digged' }},
  rect: {{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }},
  text: '128'
}});
const lottieLikeSvg = makeEl({{
  tag: 'svg',
  attrs: {{ viewBox: '0 0 90 94' }},
  rect: {{ x: 200, y: 600, width: 32, height: 32, top: 600, bottom: 632, left: 200, right: 232 }}
}});
const shareItem = makeEl({{
  attrs: {{ 'data-e2e': 'video-share-icon-container' }},
  rect: {{ x: 400, y: 600, width: 36, height: 36, top: 600, bottom: 636, left: 400, right: 436 }},
  text: '9'
}});
const likeItem = makeEl({{
  rect: {{ x: 200, y: 600, width: 48, height: 36, top: 600, bottom: 636, left: 200, right: 248 }},
  text: '128',
  qs: {{ svg: lottieLikeSvg }}
}});
const barEl = makeEl({{ children: [likeItem, makeEl({{ rect: {{ x: 260, y: 600, width: 40, height: 36 }} }}), makeEl({{ rect: {{ x: 320, y: 600, width: 40, height: 36 }} }}), shareItem] }});
const detailInfo = makeEl({{
  attrs: {{ 'data-e2e': 'detail-video-info', 'data-e2e-aweme-id': '7000000000000000001' }},
  qs: {{ '[data-e2e="video-share-icon-container"]': shareItem }}
}});

const sandbox = {{
  window: {{ getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    querySelector(s) {{
      if (s === '[data-e2e="video-player-auto-play"]') return autoElOff;
      if (s === '[data-e2e="detail-video-info"]') return detailInfo;
      return null;
    }},
    querySelectorAll(s) {{
      if (s === '[data-e2e="video-player-digg"]') return [hiddenDigg];
      if (s === 'video, audio') return [{{ tagName: 'VIDEO', paused: true, muted: true, duration: 18.5, currentTime: 0 }}];
      return [];
    }}
  }}
}};
const fn = vm.runInNewContext(src, sandbox);
const probeOff = fn({{ action: 'probe' }});
const disableOff = fn({{ action: 'disable_autoplay' }});
const detailBar = fn({{ action: 'detail_bar', action_type: 'like' }});
console.log(JSON.stringify({{ probeOff, disableOff, switchClicks, detailBar }}));
"""
        res = _run_node_eval(harness)
        # Live Deviation 6: MUST NOT click or report autoplay_on when only aria-checked="true" is present!
        self.assertFalse(res["probeOff"]["autoplay_on"])
        self.assertEqual(res["probeOff"]["autoplay_e2e_state"], "video-player-no-auto-play")
        self.assertFalse(res["disableOff"]["clicked"])
        self.assertEqual(res["switchClicks"], 0)
        # Live Deviation 5: 0x0 video-player-digg is state anchor, detail-video-info Lottie item is visible target
        self.assertEqual(res["detailBar"]["state_candidates"][0]["e2e_state"], "video-player-no-digged")
        self.assertFalse(res["detailBar"]["state_candidates"][0]["visible"])
        self.assertEqual(res["detailBar"]["detail_bar"]["aweme_id_attr"], "7000000000000000001")
        self.assertEqual(res["detailBar"]["detail_bar"]["matched_via"], "detail_scoped_svg_viewbox")
        self.assertEqual(res["detailBar"]["detail_bar"]["matched_item"]["idx"], 0)

    def test_node_vm_executes_composer_slate_and_lazy_trigger_and_locator_header(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        comp_path = str(JS_DIR / "composer.js")
        loc_path = str(JS_DIR / "locator.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const compSrc = fs.readFileSync({json.dumps(comp_path)}, 'utf8');
const locSrc = fs.readFileSync({json.dumps(loc_path)}, 'utf8');

const slateEl = {{
  tagName: 'DIV',
  className: 'zone-container editor-kit-container messageEditorinputArea',
  isContentEditable: true,
  innerText: '\\u200b',
  style: {{ display: 'block', visibility: 'visible', opacity: '1' }},
  getAttribute: (k) => ({{ 'data-slate-editor': 'true', contenteditable: 'true' }}[k] || null),
  getBoundingClientRect: () => ({{ x: 320, y: 650, width: 900, height: 48, top: 650, bottom: 698, left: 320, right: 1220 }}),
  focus() {{ sandbox.document.activeElement = slateEl; }},
  contains: (n) => n === slateEl,
  closest: () => null,
  querySelector: () => null
}};
const headerEl = {{
  tagName: 'HEADER',
  style: {{ display: 'flex', visibility: 'visible', opacity: '1' }},
  getBoundingClientRect: () => ({{ x: 160, y: 0, width: 1120, height: 56, top: 0, bottom: 56, left: 160, right: 1280 }})
}};
const hiddenHotLink = {{
  tagName: 'A',
  innerText: '',
  textContent: '',
  style: {{ display: 'inline', visibility: 'visible', opacity: '1' }},
  getAttribute: (k) => ({{ 'data-e2e': 'alink-item', href: '/video/7000000000000000015' }}[k] || null),
  getBoundingClientRect: () => ({{ x: 0, y: 0, width: 0, height: 0, top: 0, bottom: 0, left: 0, right: 0 }})
}};

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ pathname: '/video/7000000000000000001', search: '' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    activeElement: null,
    querySelector(s) {{
      if (s === '#douyin-header') return headerEl;
      if (s === '[data-e2e="msg-input"]') return {{
        style: {{ display: 'block', visibility: 'visible', opacity: '1' }},
        getBoundingClientRect: () => ({{ x: 304, y: 644, width: 976, height: 76, top: 644, bottom: 720, left: 304, right: 1280 }}),
        querySelectorAll: (sel) => sel === '[data-slate-editor="true"][contenteditable="true"]' ? [slateEl] : []
      }};
      return null;
    }},
    querySelectorAll(s) {{
      if (s === 'a[data-e2e="alink-item"][href*="/video/"]') return [hiddenHotLink];
      return [];
    }}
  }}
}};

const compFn = vm.runInNewContext(compSrc, sandbox);
const locFn = vm.runInNewContext(locSrc, sandbox);
const compRes = compFn({{ action: 'focus', mode: 'chat' }});
const hdrRes = locFn({{ action: 'measure_header' }});
const linkRes = locFn({{
  action: 'locate',
  selectors: ['a[data-e2e="alink-item"][href*="/video/"]'],
  include_hidden: true,
  return_all: true
}});
console.log(JSON.stringify({{ compRes, hdrRes, linkRes }}));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["compRes"]["ok"])
        self.assertEqual(res["compRes"]["engine"], "slate")
        self.assertTrue(res["compRes"]["focused"])
        self.assertTrue(res["compRes"]["composer_cleared"])  # stripped \u200b
        self.assertTrue(res["hdrRes"]["exists"])
        self.assertEqual(res["hdrRes"]["header_bottom"], 56.0)
        self.assertEqual(res["hdrRes"]["safe_top"], 68.0)
        self.assertTrue(res["linkRes"]["found"])
        self.assertEqual(res["linkRes"]["candidates"][0]["href"], "/video/7000000000000000015")

    def test_node_vm_executes_safety_and_chat_probe_streak_vs_unread_and_red_exclamation(self) -> None:
        if NODE_BIN is None:
            self.skipTest("node binary not available on host")
        safety_path = str(JS_DIR / "safety.js")
        chat_path = str(JS_DIR / "chat_probe.js")
        harness = f"""
const fs = require('fs');
const vm = require('vm');
const safetySrc = fs.readFileSync({json.dumps(safety_path)}, 'utf8');
const chatSrc = fs.readFileSync({json.dumps(chat_path)}, 'utf8');

function mk(cfg) {{
  const attrs = cfg.attrs || {{}};
  const el = {{
    tagName: (cfg.tag || 'DIV').toUpperCase(),
    className: cfg.className || '',
    innerText: cfg.text || '',
    textContent: cfg.text || '',
    parentElement: null,
    style: cfg.style || {{ display: 'block', visibility: 'visible', opacity: '1' }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    getBoundingClientRect: () => cfg.rect || {{ x: 0, y: 0, width: 100, height: 40, top: 0, bottom: 40, left: 0, right: 100 }},
    querySelector: (s) => (cfg.qs && cfg.qs[s]) || null,
    querySelectorAll: (s) => (cfg.qsa && cfg.qsa[s]) || [],
    closest: (s) => (cfg.closest && cfg.closest[s]) || null,
    contains: (n) => n === el
  }};
  if (cfg.fiber) el.__reactFiber$mock = cfg.fiber;
  return el;
}}

// Conversation item with BOTH streak (42) and real unread (3), plus 3-level prototype Fiber
const convProto = {{ get unreadCount() {{ return 3; }}, get isMuted() {{ return false; }}, get type() {{ return 1; }} }};
const convInst = Object.create(convProto);
convInst.id = '0:1:100:200';
convInst.bizType = 1;
convInst.coreInfo = {{ name: 'SamplePeer' }};
const streakEl = mk({{ text: '42', rect: {{ left: 100, top: 80, width: 20, height: 16, right: 120, bottom: 96 }} }});
const badgeEl = mk({{ text: '3', rect: {{ left: 260, top: 80, width: 18, height: 18, right: 278, bottom: 98 }} }});
const convItem = mk({{
  text: 'SamplePeer\\n42\\n14:20\\n最新消息\\n3',
  rect: {{ left: 0, top: 64, width: 300, height: 64, right: 300, bottom: 128 }},
  qs: {{ '[class*="Streak"][class*="Text"], [class*="streakContainer"], [class*="Streak"]': streakEl }},
  qsa: {{ '.semi-badge-count, [class*="unreadCount"] .semi-badge-count, [class*="unreadCount"], [class*="UnreadCount"]': [badgeEl] }},
  fiber: {{ memoizedProps: {{ conversation: Object.create(convInst) }}, return: null }}
}});

// Column-reverse message list with 1 failed self message (red exclamation) + 1 peer message (geometry fallback)
const retryIcon = mk({{
  className: 'ContentSideSendStatusretry',
  attrs: {{ 'aria-label': '发送失败，点击重发' }},
  rect: {{ left: 820, top: 520, width: 18, height: 18, right: 838, bottom: 538 }}
}});
const selfAvatar = mk({{ tag: 'IMG', rect: {{ left: 1200, top: 510, width: 36, height: 36, right: 1236, bottom: 546 }} }});
const selfContent = mk({{
  text: '发送受限测试',
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  rect: {{ left: 950, top: 510, width: 220, height: 36, right: 1170, bottom: 546 }}
}});
const selfBox = mk({{
  qs: {{ 'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': selfAvatar }},
  qsa: {{ ".ContentSideSendStatusretry, .ContentSideSendStatustoRetry, .ContentSideSendStatusicon, [class*='SendStatus'][class*='retry'], [class*='SendStatus'][class*='fail'], [aria-label*='重发'], [title*='重发']": [retryIcon] }}
}});
selfContent.parentElement = selfBox;

const peerAvatar = mk({{ tag: 'IMG', attrs: {{ alt: 'GroupMemberA' }}, rect: {{ left: 320, top: 440, width: 36, height: 36, right: 356, bottom: 476 }} }});
const peerRef = mk({{ text: '引用原文: 周末去哪', attrs: {{ 'data-e2e': 'msg-item-reference' }}, rect: {{ left: 370, top: 440, width: 140, height: 18, right: 510, bottom: 458 }} }});
const peerSenderEl = mk({{ className: 'MessageBoxMessageTitleavatarName', text: 'GroupMemberA', rect: {{ left: 370, top: 420, width: 90, height: 16, right: 460, bottom: 436 }} }});
const peerTimeEl = mk({{ className: 'MessageBoxTimetimeLayout', text: '14:15', rect: {{ left: 720, top: 400, width: 40, height: 16, right: 760, bottom: 416 }} }});
const peerContent = mk({{
  text: '引用原文: 周末去哪\\n去美术馆看展',
  attrs: {{ 'data-e2e': 'msg-item-content' }},
  rect: {{ left: 370, top: 440, width: 160, height: 48, right: 530, bottom: 488 }},
  fiber: {{
    memoizedProps: {{
      members: [{{ userId: '10000099', nickname: 'GroupMemberA' }}],
      isGroup: true,
      message: Object.assign(Object.create({{ get isFromMe() {{ return false; }} }}), {{ serverId: '7000000000000000509', sender: '10000099', type: 7 }})
    }},
    return: null
  }}
}});
const peerBox = mk({{
  qs: {{
    'img[class*="avatar"], img[class*="Avatar"], .semi-avatar img, img, [role="img"]': peerAvatar,
    '[data-e2e="msg-item-reference"]': peerRef,
    '[class*="avatarName"], [class*="AvatarName"], [data-e2e="msg-sender-name"]': peerSenderEl,
    '[class*="timeLayout"], [class*="TimeLayout"], time': peerTimeEl
  }}
}});
peerContent.parentElement = peerBox;

const msgList = mk({{
  style: {{ display: 'flex', flexDirection: 'column-reverse', overflowY: 'auto', visibility: 'visible', opacity: '1' }},
  rect: {{ left: 304, top: 60, width: 976, height: 584, right: 1280, bottom: 644 }},
  qsa: {{ '[data-e2e="msg-item-content"]': [selfContent, peerContent] }}
}});
selfBox.parentElement = msgList;
peerBox.parentElement = msgList;

const toastEl = mk({{
  className: 'semi-toast',
  attrs: {{ role: 'alert' }},
  text: '对方未关注你，回复前最多发送1条消息',
  rect: {{ left: 500, top: 40, width: 260, height: 32, right: 760, bottom: 72 }}
}});
const secsdkEl = mk({{
  attrs: {{ id: 'secsdk-captcha-drag-wrapper' }},
  rect: {{ left: 400, top: 200, width: 320, height: 240, right: 720, bottom: 440 }}
}});

const sandbox = {{
  window: {{ innerWidth: 1280, innerHeight: 720, location: {{ href: 'https://www.douyin.com/chat', pathname: '/chat' }}, getComputedStyle: (el) => el.style || {{}} }},
  document: {{
    title: 'SamplePeer',
    body: {{ innerText: '' }},
    querySelector: () => null,
    querySelectorAll(s) {{
      if (s === '[data-e2e="conversation-item"]') return [convItem];
      if (s === '[data-e2e="msg-item-content"]') return [selfContent, peerContent];
      if (s.includes('semi-toast')) return [toastEl];
      if (s.includes('secsdk')) return [secsdkEl];
      if (s.includes('ContentSideSendStatusretry')) return [retryIcon];
      return [];
    }}
  }}
}};

const safetyFn = vm.runInNewContext(safetySrc, sandbox);
const chatFn = vm.runInNewContext(chatSrc, sandbox);
console.log(JSON.stringify({{
  safety: safetyFn({{ action: 'all' }}),
  inbox: chatFn({{ action: 'inbox', limit: 5 }}),
  baseline: chatFn({{ action: 'snapshot_baseline' }}),
  messages: chatFn({{ action: 'messages', limit: 10 }})
}}));
"""
        res = _run_node_eval(harness)
        self.assertTrue(res["safety"]["captcha_detected"])
        self.assertEqual(res["safety"]["visible_captcha_boxes"], 1)
        self.assertIn("对方未关注你", res["safety"]["toast_text"])
        self.assertEqual(res["safety"]["error_icon_count"], 1)

        # Inbox strictly separates unread="3" from streak heat_days=42!
        conv0 = res["inbox"]["conversations"][0]
        self.assertEqual(conv0["name"], "SamplePeer")
        self.assertEqual(conv0["unread"], "3")
        self.assertEqual(conv0["heat_days"], 42)
        self.assertIs(conv0["is_group"], False)

        # Message baseline detects column-reverse, zero-class geometry self=True, and red exclamation!
        self.assertTrue(res["baseline"]["is_column_reverse"])
        self.assertEqual(res["baseline"]["baseline_self_count"], 1)
        self.assertEqual(res["baseline"]["baseline_error_icon_count"], 1)
        self.assertTrue(res["baseline"]["tail_msg"]["is_from_me"])
        self.assertTrue(res["baseline"]["tail_msg"]["has_failed_icon"])

        # Messages mode extracts group sender_dom/avatar_alt/time_dom/member_map/rect/center
        # and strips nested [data-e2e="msg-item-reference"] from message body text!
        msgs = res["messages"]
        self.assertTrue(msgs["is_group"])
        self.assertEqual(msgs["member_map"].get("10000099"), "GroupMemberA")
        peer_msg = msgs["items"][1]
        self.assertEqual(peer_msg["sender_dom"], "GroupMemberA")
        self.assertEqual(peer_msg["avatar_alt"], "GroupMemberA")
        self.assertEqual(peer_msg["time_dom"], "14:15")
        self.assertEqual(peer_msg["quoted"], "引用原文: 周末去哪")
        self.assertEqual(peer_msg["text"], "去美术馆看展")
        self.assertEqual(peer_msg["center"], {"x": 450.0, "y": 464.0})
        self.assertEqual(peer_msg["rect"]["width"], 160.0)


class TestAdaptersAndFixtures(unittest.TestCase):
    def test_selectors_registry_has_no_obfuscated_hashes_or_hardcoded_pixels(self) -> None:
        self.assertGreaterEqual(len(SELECTORS), 20)
        for key, spec in SELECTORS.items():
            blob = " ".join(spec.selectors) + " " + " ".join(spec.scope_selectors)
            self.assertNotIn("zO7imT_G", blob, key)
            self.assertNotIn("dGX2pCQi", blob, key)
            self.assertNotIn("1280", blob, key)
            args = spec.to_locator_args()
            self.assertEqual(args["action"], "locate")
            self.assertTrue(args["selectors"])
        self.assertEqual(compute_popover_upward_safe_top(720), 540.0)
        self.assertEqual(compute_popover_upward_safe_top(1080), 810.0)

    def test_endpoints_match_dual_subdomains_and_parse_fixtures(self) -> None:
        # Live Deviation 8: both www.douyin.com and www-hj.douyin.com match hot_search_list
        self.assertEqual(
            match_endpoint("https://www.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp"),
            "hot_search_list",
        )
        self.assertEqual(
            match_endpoint("https://www-hj.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp"),
            "hot_search_list",
        )
        self.assertEqual(
            match_endpoint("https://imapi.douyin.com/v1/message/send"),
            "im_send",
        )
        self.assertIn("tab_feed", ENDPOINTS)

        detail_raw = json.loads((FIXTURES_DIR / "xhr_aweme_detail.json").read_text(encoding="utf-8"))
        detail = parse_aweme_detail(detail_raw)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["aweme_id"], "7000000000000000001")
        self.assertEqual(detail["kind"], "video")
        self.assertEqual(detail["user_digged"], 0)
        self.assertEqual(detail["collect_stat"], 0)
        self.assertEqual(classify_work_type("https://www.douyin.com/article/7000000000000000005")[0], "article")

        comment_raw = json.loads((FIXTURES_DIR / "xhr_comment_list.json").read_text(encoding="utf-8"))
        comments = parse_comment_list(comment_raw, expected_aweme_id="7000000000000000001")
        self.assertTrue(comments["ok"])
        self.assertEqual(len(comments["comments"]), 2)
        self.assertEqual(comments["comments"][0]["cid"], "7000000000000000101")

        hot_raw = json.loads((FIXTURES_DIR / "xhr_hot_search_list.json").read_text(encoding="utf-8"))
        hot = parse_hot_search_list(hot_raw)
        self.assertTrue(hot["ok"])
        self.assertEqual(hot["items"][0]["hot_group_id"], "7000000000000000901")
        self.assertNotIn("aweme_id", hot["items"][0])

        feed_raw = json.loads((FIXTURES_DIR / "xhr_tab_feed.json").read_text(encoding="utf-8"))
        sample_ids = extract_feed_sample_aweme_ids(feed_raw)
        self.assertEqual(sample_ids, ["7000000000000000002"])

        bin_im = parse_im_send_response(200, None, is_binary=True)
        self.assertTrue(bin_im["http_ok"])
        self.assertFalse(bin_im["rejected"])

        share_info = parse_share_work_content({"itemId": "7000000000000000001", "awemeType": 68, "image_count": 3})
        self.assertIsNotNone(share_info)
        assert share_info is not None
        self.assertEqual(share_info["type"], "note")

    def test_errors_and_toast_classification(self) -> None:
        err = translate_douyin_error(3002123)
        self.assertEqual(err["error_category"], "permission_denied")
        self.assertFalse(err["pause_for_human"])

        chat_reject = classify_toast("对方未关注你，回复前最多发送1条消息", domain="chat")
        self.assertTrue(chat_reject["is_definite_failure"])
        self.assertFalse(chat_reject["pause_for_human"])

        captcha_toast = classify_toast("请完成安全验证后继续", domain="chat")
        self.assertTrue(captcha_toast["pause_for_human"])

        share_ok = classify_toast("已分享", domain="share")
        self.assertEqual(share_ok["polarity"], "positive")
        self.assertFalse(share_ok["is_definite_failure"])

    def test_evidence_arbiter_never_lets_rgb_veto_authoritative_tiers(self) -> None:
        # Tier A (XHR=0) + Tier B (no-digged) + Tier D contradictory red RGB -> STILL reliable=True, degraded_warning!
        res = arbitrate_work_react_state(
            "like",
            anchor={
                "e2e_state": "video-player-no-digged",
                "svg_fills": ["rgb(255, 44, 85)"],
            },
            detail_xhr={"user_digged": 0},
        )
        self.assertTrue(res["reliable"])
        self.assertEqual(res["state"], "inactive")
        self.assertEqual(res["winning_tier"], "A")
        self.assertTrue(any("tier_d_mismatch" in w for w in res["degraded_warnings"]))

        # Tier A vs Tier B direct conflict -> conservative unclear (never blindly toggle!)
        conflict = arbitrate_work_react_state(
            "like",
            anchor={"e2e_state": "video-player-is-digged"},
            detail_xhr={"user_digged": 0},
        )
        self.assertFalse(conflict["reliable"])
        self.assertEqual(conflict["state"], "unclear")

        # Comment like: Tier C Fiber resolves cleanly even when visual color is unknown/gradient
        c_res = arbitrate_comment_like_state(
            dom_btn={"svg_fills": ["rgb(10, 120, 200)"]},
            fiber_comment={"is_digged": True},
            check_xhr=False,
        )
        self.assertTrue(c_res["reliable"])
        self.assertEqual(c_res["state"], "active")
        self.assertEqual(c_res["winning_tier"], "C")
        self.assertTrue(c_res["degraded_warnings"])

        # Direct binary arbiter sanity
        arb = arbitrate_binary_state([
            EvidenceSignal("B", "dom", "active"),
            EvidenceSignal("D", "rgb", "inactive"),
        ])
        self.assertTrue(arb["reliable"])
        self.assertEqual(arb["state"], "active")

    def test_three_modality_chat_send_arbitration(self) -> None:
        baseline = {
            "baseline_tail_msg_key": "7000000000000000501",
            "baseline_self_count": 2,
            "baseline_error_icon_count": 0,
        }
        # Modality A: pure text confirmed
        ok_res = arbitrate_chat_send(
            "text",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000502",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 0,
                "tail_msg": {"is_from_me": True, "flight_status": 4, "server_id": "7000000000000000502", "is_sending": False},
            },
            composer_cleared=True,
            send_xhrs=[{"http_status": 200, "http_ok": True}],
        )
        self.assertTrue(ok_res["verified"])
        self.assertEqual(ok_res["ledger_status"], "CONFIRMED")
        self.assertEqual(ok_res["exit_code"], EXIT_OK)

        # Optimistic clear + red exclamation fail icon -> FAILED_DEFINITE (exit 4)
        fail_icon_res = arbitrate_chat_send(
            "text",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000503",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 1,
                "tail_msg": {"is_from_me": True, "has_failed_icon": True},
            },
            composer_cleared=True,
        )
        self.assertFalse(fail_icon_res["verified"])
        self.assertEqual(fail_icon_res["ledger_status"], "FAILED_DEFINITE")
        self.assertEqual(fail_icon_res["exit_code"], EXIT_FAILED_DEFINITE)

        # Unverified timeout (no fail icon, no reject toast) -> UNKNOWN_NEED_AUDIT (exit 6, NEVER 3!)
        timeout_res = arbitrate_chat_send(
            "text",
            baseline,
            baseline,
            composer_cleared=True,
            send_xhrs=[],
        )
        self.assertEqual(timeout_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(timeout_res["exit_code"], EXIT_UNKNOWN_AUDIT)

        # Modality B: image-only ignores composer_cleared
        img_res = arbitrate_chat_send(
            "image",
            baseline,
            {
                "baseline_tail_msg_key": "7000000000000000504",
                "baseline_self_count": 3,
                "baseline_error_icon_count": 0,
                "tail_msg": {"is_from_me": True, "kind": "image", "is_sending": False, "server_id": "7000000000000000504"},
            },
            composer_cleared=False,
            send_xhrs=[{"http_status": 200, "http_ok": True}],
        )
        self.assertTrue(img_res["verified"])
        self.assertEqual(img_res["exit_code"], EXIT_OK)

        # Modality C: image confirmed + text unverified -> UNKNOWN_NEED_AUDIT (exit 6)
        mixed_res = arbitrate_chat_send(
            "image_text",
            baseline,
            baseline,
            composer_cleared=False,
            image_phase_confirmed=True,
        )
        self.assertEqual(mixed_res["ledger_status"], "UNKNOWN_NEED_AUDIT")
        self.assertEqual(mixed_res["exit_code"], EXIT_UNKNOWN_AUDIT)
        self.assertIn("image_confirmed_text_unverified", mixed_res["detail"])

        # Captcha toast -> exit 3
        cap_res = arbitrate_chat_send("text", baseline, baseline, toast_text="请完成安全验证后继续")
        self.assertEqual(cap_res["exit_code"], EXIT_CAPTCHA_OR_AUTH)

    def test_all_committed_fixtures_pass_pii_gate_and_have_valid_format(self) -> None:
        fixture_files = sorted(p for p in FIXTURES_DIR.iterdir() if p.is_file())
        self.assertGreaterEqual(len(fixture_files), 6)
        for fp in fixture_files:
            text = fp.read_text(encoding="utf-8")
            findings = scan_text_for_pii(text, label=fp.name, include_local_blocklist=True)
            self.assertEqual(findings, [], f"Fixture {fp.name} failed PII scan: {findings}")
            if fp.suffix == ".json":
                parsed = json.loads(text)
                self.assertIsInstance(parsed, dict)
            elif fp.suffix == ".html":
                self.assertIn("<!DOCTYPE html>", text)
                self.assertNotIn("zO7imT_G", text)
                self.assertNotIn("dGX2pCQi", text)
                # Ensure all 19-digit IDs in HTML are inside synthetic range
                for m in re.finditer(r"(?<!\d)(7\d{18})(?!\d)", text):
                    val = int(m.group(1))
                    self.assertTrue(7000000000000000001 <= val <= 7000000000000009999)


if __name__ == "__main__":
    unittest.main()
