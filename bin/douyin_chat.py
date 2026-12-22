#!/opt/seestars/venv/bin/python
"""
douyin_chat.py — 抖音网页版 /chat 私聊与群聊增强模块

提供：
  1. read-chat "<会话名>" [--limit 15] [--scroll-up N]：只读提取指定私聊/群聊的最近消息、
     发送者、引用原文、精确 msg_id（React Fiber serverId）、分享卡片作品 URL / aweme_id，
     并支持向上惯性滚动加载更多历史消息。
  2. 可滚动会话查找（ensure_conversation_open）：先查左侧可见会话列表，未命中则平滑滚动
     左侧会话容器（并支持按 /chat 搜索框辅助定位）查找并打开会话。
  3. 单条消息引用回复（--quote <msg_id|文本片段|last|last_other|last_me>）：私聊与群聊通用，
     精准定位气泡 → 右键弹操作菜单 → 点“回复” → 校验 .MsgInputReferenceref_box 引用栏挂载。
  4. 群聊艾特人（--mention "昵称"，可重复多次）：向 .messageEditorinputArea 输入 @ →
     等待 .MsgInputMentionmentionContainer 弹出 → 语义匹配并点击 .MentionMentionItemcontainer →
     校验真实 mention chip 插入（不会变成纯文本假艾特或重复艾特）。
  5. 发送本地图片（--image <path>）：严格校验本地文件存在/可读/安全后缀/大小上限，
     dry-run 绝不触发 setFileInputFiles 自动发图；全三道闸放行后经 CDP DOM.setFileInputFiles 发送并验真。
  6. 消息互动（chat-react 表情回应 / chat-recall 仅撤回自己消息）：默认 dry-run，--send 执行并验真。
  7. 从个人主页发起私信（initiate_dm_from_profile）：严守双 Tab 隔离（绝不让 work Tab 跳转到 /chat）。
  8. dry-run 后自动清理引用栏（点删除引用回复图标）与输入框草稿，绝不留脏状态。
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402

SAFE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_SCROLL_UP_STEPS = 10

# Configurable DOM selectors (live-verified on Douyin Web /chat)
CHAT_MSG_LIST_SELECTOR = ".messageMessageListlist"
CHAT_MSG_BOX_SELECTOR = ".messageMessageBoxmessageBox"
CHAT_ACTIVE_CLICK_SELECTOR = ".MessageBoxContentactiveClickArea"
CHAT_OPERATE_POP_SELECTOR = ".MessageOperatePopWindowwrapper"
CHAT_OPERATE_BTN_SELECTOR = ".MessageOperatePopWindowwrapper .MessageOperatePopBodybuttonItem"
CHAT_EMOJI_CELL_SELECTOR = ".MessageOperatePopWindowwrapper .PopBodyEmojiQuickReplyemojiCell"
CHAT_EMOJI_IMG_SELECTOR = ".MessageOperatePopWindowwrapper img.PopBodyEmojiQuickReplyemojiImg"
CHAT_EMOJI_TOGGLE_SELECTOR = ".MessageOperatePopWindowwrapper .PopBodyEmojiQuickReplytoggleButton"
CHAT_COMPOSER_SELECTOR = '.messageEditorinputArea[contenteditable="true"]'
CHAT_IMAGE_INPUT_SELECTORS = [
    '.MsgInputFileUploadim-saas-fileUploader input.semi-upload-hidden-input[type="file"]',
    '.MsgInputFileUploadim-saas-fileUploader input[type="file"]',
    '.messageEditorwrapper input[type="file"]',
    '.messageEditorcontainer input[type="file"]',
    '[class*="MsgInputFileUpload"] input[type="file"]',
    'input[type="file"][accept*="image"]',
    'input[type="file"]',
]
CHAT_LEFT_LIST_SELECTORS = [
    '.conversationConversationListwrapper',
    '[class*="conversationList"]',
    '[class*="ConversationList"]',
    '[class*="chatList"]',
    '[class*="ChatList"]',
    '[class*="sessionList"]',
]
CHAT_CONVERSATION_ITEM_SELECTOR = '.conversationConversationItemwrapper[data-e2e="conversation-item"]'
CHAT_SEARCH_INPUT_SELECTORS = [
    '.searchSearchInputim-saas-input input.semi-input[placeholder="搜索"]',
    '.searchSearchInputim-saas-input input',
    'input.semi-input[placeholder="搜索"]',
    'input[placeholder*="搜索"]',
]

# Emoji reaction alias groups (Douyin Web titles, Chinese labels, English aliases, Unicode emoji)
EMOJI_ALIAS_GROUPS: List[Tuple[str, ...]] = [
    ("微笑", "笑", "smile", "happy", "🙂", "😊"),
    ("色", "花痴", "心动", "heart_eyes", "😍"),
    ("发呆", "呆", "daze", "stunned", "😳"),
    ("酷拽", "酷", "墨镜", "cool", "😎"),
    ("抠鼻", "挖鼻", "pick_nose", "😏"),
    ("赞", "点赞", "强", "大拇指", "like", "thumbsup", "thumbs_up", "+1", "👍"),
    ("爱心", "比心", "心", "红心", "喜欢", "heart", "love", "❤", "❤️", "♥"),
    ("笑哭", "捂脸", "哈哈", "大笑", "laugh", "joy", "lol", "😂", "🤣"),
    ("玫瑰", "花", "rose", "🌹"),
    ("流泪", "大哭", "哭", "cry", "sob", "😢", "😭"),
    ("震惊", "惊讶", "吃瓜", "wow", "surprised", "😮", "😲"),
    ("鼓掌", "拍手", "clap", "👏"),
    ("ok", "好的", "👌"),
    ("火", "火了", "fire", "🔥"),
    ("加油", "抱拳", "加油鸭", "fight", "💪"),
    ("飞吻", "亲亲", "kiss", "😘"),
    ("666", "牛", "awesome", "🤙"),
]


# ---------------------------------------------------------------------------
# Pure Helpers (Testable Offline)
# ---------------------------------------------------------------------------

def normalize_inbox_conversation(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Pure helper normalizing one inbox conversation row extracted from /chat or IM drawer DOM.
    Ensures:
      - Real numeric `unread` comes ONLY from explicit unread badge selectors (never 🔥 streak/heat).
      - `muted_unread` is an explicit boolean from the muted unread dot badge.
      - `heat_days` (🔥 streak counter from .commonStreaknormalText) is separated cleanly as int.
    """
    if not isinstance(row, dict):
        return None
    name = str(row.get("name") or "").strip()
    if not name:
        return None
    raw_unread = str(row.get("unread") or "").strip()
    unread = raw_unread if re.fullmatch(r"[1-9]\d{0,2}\+?|99\+", raw_unread) else ""
    muted_unread = bool(row.get("muted_unread", False))
    raw_heat = row.get("heat_days")
    heat_days: Optional[int] = None
    if isinstance(raw_heat, int) and not isinstance(raw_heat, bool) and raw_heat > 0:
        heat_days = raw_heat
    elif isinstance(raw_heat, str) and re.fullmatch(r"\d{1,6}", raw_heat.strip()):
        val = int(raw_heat.strip())
        if val > 0:
            heat_days = val

    out: Dict[str, Any] = {
        "name": name[:80],
        "unread": unread,
        "muted_unread": muted_unread,
        "time": str(row.get("time") or "").strip()[:40],
        "preview": str(row.get("preview") or "").strip()[:90],
    }
    if heat_days is not None:
        out["heat_days"] = heat_days
    if row.get("is_group") is not None:
        out["is_group"] = bool(row.get("is_group"))
    return out


def build_share_work_info(parsed_content: Any) -> Optional[Dict[str, Any]]:
    """Parse Douyin IM share-aweme message JSON (type 77) into structured work info."""
    if isinstance(parsed_content, str):
        try:
            parsed_content = json.loads(parsed_content)
        except Exception:
            return None
    if not isinstance(parsed_content, dict):
        return None
    item_id = str(
        parsed_content.get("itemId")
        or parsed_content.get("aweme_id")
        or parsed_content.get("awemeId")
        or ""
    ).strip()
    if not re.fullmatch(r"\d{15,22}", item_id):
        return None
    aweme_type = parsed_content.get("awemeType")
    if aweme_type is None:
        aweme_type = parsed_content.get("aweme_type")
    is_note = (aweme_type == 68) or bool(parsed_content.get("image_count") and int(parsed_content.get("image_count") or 0) > 0)
    work_type = "note" if is_note else "video"
    return {
        "aweme_id": item_id,
        "type": work_type,
        "url": f"https://www.douyin.com/{work_type}/{item_id}",
        "author": str(parsed_content.get("content_name") or "").strip(),
        "title": str(parsed_content.get("content_title") or "").strip()[:160],
        "image_count": int(parsed_content.get("image_count") or 0) or None,
    }


def extract_urls_from_text(text: str) -> List[Dict[str, Any]]:
    """Extract Douyin work URLs / aweme_ids mentioned in plain chat text."""
    if not text:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for m in re.finditer(r"https?://(?:www\.|m\.)?douyin\.com/(video|note|slides)/(\d{15,22})", text):
        kind = "note" if m.group(1) in ("note", "slides") else "video"
        aid = m.group(2)
        if aid not in seen:
            seen.add(aid)
            out.append({"aweme_id": aid, "type": kind, "url": f"https://www.douyin.com/{kind}/{aid}"})
    for m in re.finditer(r"https?://v\.douyin\.com/[A-Za-z0-9_-]+/?", text):
        u = m.group(0)
        if u not in seen:
            seen.add(u)
            out.append({"aweme_id": None, "type": "short_url", "url": u})
    return out


def select_mention_candidate(
    items: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Match a group @mention candidate cleanly:
      1. Exact trimmed match (case-insensitive)
      2. Prefix match (case-insensitive)
      3. Substring match (case-insensitive)
    """
    q = (query or "").strip().lstrip("@").strip()
    if not q or not items:
        return None
    ql = q.lower()

    for it in items:
        name = str(it.get("name") or "").strip()
        if name.lower() == ql:
            return it
    for it in items:
        name = str(it.get("name") or "").strip()
        if name.lower().startswith(ql):
            return it
    for it in items:
        name = str(it.get("name") or "").strip()
        if ql in name.lower():
            return it
    return None


def select_quote_message_candidate(
    messages: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Select a target message from chronological messages (oldest -> newest).
    Supports:
      - 'last': latest message in chat
      - 'last_other' / 'latest_other': latest message NOT sent by self
      - 'last_me' / 'latest_me': latest message sent by self (useful for chat-recall)
      - 15..22 digit msg_id (exact serverId match)
      - 'sender:text' or plain text substring (picks newest matching message)
    """
    q = (query or "").strip()
    if not q or not messages:
        return None
    ql_raw = q.lower()
    if ql_raw == "last":
        return messages[-1]
    if ql_raw in ("last_other", "latest_other"):
        for m in reversed(messages):
            if not m.get("is_from_me"):
                return m
        return None
    if ql_raw in ("last_me", "latest_me"):
        for m in reversed(messages):
            if m.get("is_from_me"):
                return m
        return None
    if re.fullmatch(r"\d{15,22}", q):
        for m in reversed(messages):
            if str(m.get("msg_id") or "") == q:
                return m
        return None

    ql = q.lower()
    # Support "sender:snippet" syntax
    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        s_part, t_part = q.split(sep, 1)
        sp = s_part.strip().lower()
        tp = t_part.strip().lower()
        if sp and tp:
            for m in reversed(messages):
                sender = str(m.get("sender") or "").lower()
                hay = (str(m.get("text") or "") + " " + str((m.get("share") or {}).get("title") or "") + " " + str((m.get("share") or {}).get("author") or "")).lower()
                if sp in sender and tp in hay:
                    return m

    for m in reversed(messages):
        hay = " ".join([
            str(m.get("sender") or ""),
            str(m.get("text") or ""),
            str((m.get("share") or {}).get("title") or ""),
            str((m.get("share") or {}).get("author") or ""),
            str((m.get("share") or {}).get("aweme_id") or ""),
        ]).lower()
        if ql in hay:
            return m
    return None


def validate_local_image(
    image_path: str,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> Dict[str, Any]:
    """
    Validate a local image file path for chat image sending.
    Enforces: non-empty path, exists, regular file, readable, safe image extension,
    non-empty content, and size <= max_bytes (default 20MB).
    """
    raw = (image_path or "").strip()
    if not raw:
        return {"ok": False, "error": "empty_image_path"}
    try:
        p = Path(raw).expanduser().resolve()
    except Exception as e:
        return {"ok": False, "error": f"invalid_image_path:{e}"}

    if not p.exists():
        return {"ok": False, "error": f"image_not_found:{raw}"}
    if not p.is_file():
        return {"ok": False, "error": f"image_not_a_file:{raw}"}

    ext = p.suffix.lower()
    if ext not in SAFE_IMAGE_EXTS:
        return {
            "ok": False,
            "error": f"unsupported_image_extension:{ext or '(none)'}",
            "allowed_extensions": sorted(SAFE_IMAGE_EXTS),
        }

    if not os.access(str(p), os.R_OK):
        return {"ok": False, "error": f"image_not_readable:{raw}"}

    try:
        size = p.stat().st_size
    except OSError as e:
        return {"ok": False, "error": f"image_stat_failed:{e}"}

    if size <= 0:
        return {"ok": False, "error": "image_file_empty", "size_bytes": 0}
    if size > int(max_bytes):
        return {
            "ok": False,
            "error": f"image_too_large:{size}>{int(max_bytes)}",
            "size_bytes": size,
            "max_bytes": int(max_bytes),
        }

    try:
        with p.open("rb") as fh:
            fh.read(16)
    except OSError as e:
        return {"ok": False, "error": f"image_read_failed:{e}"}

    return {
        "ok": True,
        "path": str(p),
        "name": p.name,
        "ext": ext,
        "size_bytes": size,
    }


def clamp_scroll_up_steps(steps: Any, max_steps: int = MAX_SCROLL_UP_STEPS) -> int:
    """Clamp requested --scroll-up steps into [0, max_steps]."""
    try:
        val = int(steps or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(int(max_steps), val))


def evaluate_scroll_up_progress(
    boxes_before: int,
    boxes_after: int,
    top_before: float,
    top_after: float,
    scroll_height_after: float = 0.0,
    client_height_after: float = 0.0,
    is_column_reverse: bool = True,
) -> Dict[str, Any]:
    """
    Pure helper evaluating one chat-history scroll-up step.
    Handles Chromium flex-direction: column-reverse (scrollTop moves negatively toward -(scrollHeight - clientHeight))
    as well as standard vertical containers (scrollTop moves toward 0).
    """
    b0 = max(0, int(boxes_before))
    b1 = max(0, int(boxes_after))
    loaded_more = b1 > b0
    moved = abs(float(top_after) - float(top_before)) >= 2.0
    max_span = max(0.0, float(scroll_height_after) - float(client_height_after))
    if is_column_reverse:
        # In Chromium column-reverse, newest is scrollTop=0; oldest edge is scrollTop <= -(max_span - 4)
        at_top_edge = (max_span <= 4.0) or (float(top_after) <= -(max_span - 6.0))
    else:
        at_top_edge = (max_span <= 4.0) or (float(top_after) <= 6.0)
    return {
        "loaded_more": loaded_more,
        "new_boxes": max(0, b1 - b0),
        "moved": moved,
        "at_top_edge": at_top_edge,
    }


def _strip_emoji_brackets(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("[") and s.endswith("]") and len(s) > 2:
        s = s[1:-1].strip()
    return s.lower()


def select_emoji_reaction_candidate(
    items: List[Dict[str, Any]],
    query: str,
) -> Optional[Dict[str, Any]]:
    """
    Match an emoji reaction query (Chinese label, English alias, or Unicode emoji)
    against candidate emoji items extracted from the message context menu.
    """
    q_raw = (query or "").strip()
    if not q_raw or not items:
        return None
    q_norm = _strip_emoji_brackets(q_raw)

    # Identify matching alias group(s)
    alias_tokens = {q_norm, q_raw.lower()}
    for grp in EMOJI_ALIAS_GROUPS:
        grp_low = {g.lower() for g in grp}
        if q_norm in grp_low or q_raw.lower() in grp_low:
            alias_tokens.update(grp_low)

    def _item_tokens(it: Dict[str, Any]) -> List[str]:
        vals = []
        for k in ("label", "name", "alt", "title", "emoji", "aria_label"):
            v = str(it.get(k) or "").strip()
            if v:
                vals.append(v.lower())
                vals.append(_strip_emoji_brackets(v))
        return [v for v in vals if v]

    # 1. Exact match on raw or bracket-stripped label
    for it in items:
        toks = _item_tokens(it)
        if q_norm in toks or q_raw.lower() in toks:
            return it
    # 2. Alias group match
    for it in items:
        toks = set(_item_tokens(it))
        if toks & alias_tokens:
            return it
    # 3. Substring match
    for it in items:
        toks = _item_tokens(it)
        if any(q_norm in t or t in q_norm for t in toks if len(t) >= 1):
            return it
    return None


def normalize_dm_profile_url(raw_target: str) -> str:
    """
    Normalize a sec_uid or Douyin profile URL for dm-user.
    Hard-refuses /chat URLs and non-douyin URLs so work Tab stays strictly isolated.
    """
    s = (raw_target or "").strip()
    if not s:
        raise ValueError("empty_profile_target")
    if s.lower() == "self":
        raise ValueError("cannot_dm_self_profile")
    if s.startswith(("http://", "https://")):
        if cdpmod.is_chat_url(s):
            raise ValueError("refused_chat_url_on_work_tab")
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if host != "douyin.com" and not host.endswith(".douyin.com"):
            raise ValueError(f"non_douyin_profile_url:{host}")
        if not (parsed.path or "").startswith("/user/"):
            raise ValueError(f"expected_douyin_user_url:{parsed.path}")
        return s
    if s.startswith("/user/"):
        return f"https://www.douyin.com{s}"
    if "/" in s or " " in s:
        raise ValueError(f"invalid_sec_uid:{s}")
    return f"https://www.douyin.com/user/{s}"


# ---------------------------------------------------------------------------
# Live /chat DOM Operations
# ---------------------------------------------------------------------------

def _find_visible_conversation_point(cdp: Any, chat_name: str) -> Optional[Dict[str, Any]]:
    """
    Locate a currently visible conversation entry matching chat_name in the /chat left sidebar.
    Prioritizes .conversationConversationItemwrapper[data-e2e="conversation-item"], with a
    fallback over left-sidebar search result items / leaf nodes.
    """
    chat_json = json.dumps(chat_name)
    return cdp.eval_js(f"""(() => {{
        const vh = window.innerHeight || 720;
        const target = {chat_json};
        // 1. Primary: real conversation list items
        const convItems = [...document.querySelectorAll('.conversationConversationItemwrapper[data-e2e="conversation-item"]')];
        for (const item of convItems) {{
            const cs = getComputedStyle(item);
            if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) continue;
            const r = item.getBoundingClientRect();
            if (r.width <= 10 || r.height <= 10 || r.top < 40 || r.bottom > vh - 4) continue;
            const lines = (item.innerText || "").split("\\n").map(s => s.trim()).filter(Boolean);
            const exactChild = [...item.querySelectorAll("div,span,p")].some(c => (c.innerText || "").trim() === target);
            if ((lines.length && lines[0] === target) || exactChild) {{
                return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
            }}
        }}
        // 2. Fallback: left sidebar & search result popover leaf nodes
        const els = [...document.querySelectorAll("div,span,p,li")].filter(e => {{
            const cs = getComputedStyle(e);
            if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0) return false;
            const t = (e.innerText || "").trim();
            const r = e.getBoundingClientRect();
            return t === target && r.width > 10 && r.height > 10 && r.left < 400 && r.top >= 40 && r.bottom <= vh - 4;
        }});
        if (!els.length) return null;
        els.sort((a, b) => a.children.length - b.children.length);
        const r = els[0].getBoundingClientRect();
        return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
    }})()""")


def _click_and_wait_conversation_open(cdp: Any, pt: Dict[str, Any], chat_name: str) -> Dict[str, Any]:
    if hasattr(cdp, "human_click"):
        cdp.human_click(pt["x"], pt["y"])
    else:
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})

    dl = time.time() + 4.0
    while time.time() < dl:
        time.sleep(0.20)
        st = cdp.eval_js("""(() => ({
            title: (document.title || '').trim(),
            has_list: Boolean(document.querySelector('.messageMessageListlist')),
            msg_count: document.querySelectorAll('.messageMessageBoxmessageBox').length,
        }))()""") or {}
        if st.get("has_list") and (st.get("title") == chat_name or st.get("msg_count", 0) > 0):
            time.sleep(0.25)
            return {"ok": True, "already_open": False, "title": st.get("title")}
    diag = cdpmod.capture_failure_diag(cdp, "chat_open_timeout", hint={"chat": chat_name})
    return {"ok": False, "error": f"chat_open_timeout:{chat_name}", **diag}


def _probe_left_conversation_scroller(cdp: Any) -> Optional[Dict[str, Any]]:
    """Find the scrollable left-sidebar conversation list container on /chat."""
    sels_json = json.dumps(CHAT_LEFT_LIST_SELECTORS)
    return cdp.eval_js(f"""(() => {{
        const vh = window.innerHeight || 720;
        const sels = {sels_json};
        const isScrollableLeft = (el) => {{
            if (!el) return false;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden') return false;
            const r = el.getBoundingClientRect();
            if (r.width < 150 || r.height < 160 || r.left > 360 || r.right > 520) return false;
            return /(auto|scroll|overlay)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 8;
        }};
        let sc = null;
        for (const s of sels) {{
            const nodes = [...document.querySelectorAll(s)];
            const hit = nodes.find(isScrollableLeft);
            if (hit) {{ sc = hit; break; }}
        }}
        if (!sc) {{
            const cands = [...document.querySelectorAll('div,ul')].filter(isScrollableLeft);
            cands.sort((a, b) => {{
                const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                return (rb.width * rb.height) - (ra.width * ra.height);
            }});
            sc = cands[0] || null;
        }}
        if (!sc) return null;
        const r = sc.getBoundingClientRect();
        const visT = Math.max(50, r.top), visB = Math.min(vh - 10, r.bottom);
        return {{
            px: +(r.left + r.width / 2).toFixed(1),
            py: +((visT + visB) / 2).toFixed(1),
            scroll_top: Math.round(sc.scrollTop || 0),
            scroll_height: Math.round(sc.scrollHeight || 0),
            client_height: Math.round(sc.clientHeight || 0),
            max_top: Math.max(0, Math.round((sc.scrollHeight || 0) - (sc.clientHeight || 0))),
            cls: String(typeof sc.className === 'string' ? sc.className : '').slice(0, 80),
        }};
    }})()""")


def _dispatch_inertial_wheel(cdp: Any, x: float, y: float, delta_y: int) -> None:
    """Dispatch smooth multi-step inertial mouseWheel events at (x, y)."""
    cdp.call("Input.dispatchMouseEvent", {
        "type": "mouseMoved",
        "x": max(0.0, float(x) + random.uniform(-4.0, 4.0)),
        "y": max(0.0, float(y) + random.uniform(-3.0, 3.0)),
    })
    time.sleep(random.uniform(0.03, 0.06))
    for sd in cdpmod.compute_scroll_steps(int(delta_y)):
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseWheel",
            "x": max(0.0, float(x) + random.uniform(-2.0, 2.0)),
            "y": max(0.0, float(y) + random.uniform(-2.0, 2.0)),
            "deltaX": 0,
            "deltaY": sd,
        })
        time.sleep(random.uniform(0.025, 0.055))


def exit_chat_search_mode_if_open(cdp: Any) -> bool:
    """
    Exit Douyin /chat sidebar search mode if active by clicking .searchSearchInputsearch_cancel ("取消").
    In Douyin Web /chat, pressing Escape or clearing the search box leaves .searchSearchPanelsearch_result
    masking .componentsLeftPanelboxList (display: none -> all conversation items 0x0) until "取消" is clicked.
    Returns True if search mode was active and exited cleanly, False otherwise.
    """
    probe_js = """(() => {
        const isVis = (el) => {
            if (!el) return false;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
        };
        let cancelBtn = document.querySelector('.searchSearchInputsearch_cancel');
        if (!isVis(cancelBtn)) {
            const hdr = document.querySelector('.LeftPanelHeaderheader');
            cancelBtn = hdr ? [...hdr.querySelectorAll('div,span,button')].find(e => (e.innerText || '').trim() === '取消' && isVis(e)) : null;
        }
        const searchPanel = document.querySelector('.searchSearchPanelsearch_result');
        const panelVis = isVis(searchPanel);
        const boxList = document.querySelector('.componentsLeftPanelboxList');
        const listHidden = Boolean(boxList && getComputedStyle(boxList).display === 'none');
        const inSearchMode = Boolean(isVis(cancelBtn) || panelVis || listHidden);
        let cancelPt = null;
        if (cancelBtn && isVis(cancelBtn)) {
            const r = cancelBtn.getBoundingClientRect();
            cancelPt = {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
        }
        return {in_search_mode: inSearchMode, panel_vis: panelVis, list_hidden: listHidden, cancel_pt: cancelPt};
    })()"""
    try:
        st = cdp.eval_js(probe_js)
    except Exception:
        return False
    if not isinstance(st, dict) or not st.get("in_search_mode"):
        return False

    pt = st.get("cancel_pt")
    try:
        if isinstance(pt, dict) and pt.get("x") is not None and pt.get("y") is not None:
            if hasattr(cdp, "human_click"):
                cdp.human_click(pt["x"], pt["y"])
            else:
                cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})
                time.sleep(0.03)
                cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
                time.sleep(0.03)
                cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        else:
            cdp.eval_js("""(() => {
                const btn = document.querySelector('.searchSearchInputsearch_cancel')
                    || [...document.querySelectorAll('.LeftPanelHeaderheader div, .LeftPanelHeaderheader span, .LeftPanelHeaderheader button')]
                        .find(e => (e.innerText || '').trim() === '取消');
                if (btn) { btn.click(); return true; }
                return false;
            })()""")
    except Exception:
        pass

    dl = time.time() + 1.0
    while time.time() < dl:
        time.sleep(0.12)
        try:
            after = cdp.eval_js(probe_js)
        except Exception:
            break
        if isinstance(after, dict) and not after.get("in_search_mode"):
            return True
    # Final JS .click() fallback if mouse click didn't exit search mode
    try:
        cdp.eval_js("""(() => {
            const btn = document.querySelector('.searchSearchInputsearch_cancel');
            if (btn) { btn.click(); return true; }
            return false;
        })()""")
        time.sleep(0.20)
        after2 = cdp.eval_js(probe_js)
        return bool(isinstance(after2, dict) and not after2.get("in_search_mode"))
    except Exception:
        return False


def _try_search_conversation(cdp: Any, chat_name: str) -> Optional[Dict[str, Any]]:
    """
    Fallback: if /chat exposes a sidebar search input, type chat_name, locate matching entry,
    click it, and return the open result. Always exits /chat search mode via "取消" cleanly.
    """
    sels_json = json.dumps(CHAT_SEARCH_INPUT_SELECTORS)
    inp = cdp.eval_js(f"""(() => {{
        const sels = {sels_json};
        for (const s of sels) {{
            const nodes = [...document.querySelectorAll(s)];
            for (const el of nodes) {{
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                const r = el.getBoundingClientRect();
                if (r.width >= 80 && r.height >= 18 && r.left < 400 && r.top < 200) {{
                    return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
                }}
            }}
        }}
        return null;
    }})()""")
    if not inp:
        return None

    opened_result: Optional[Dict[str, Any]] = None
    try:
        if hasattr(cdp, "human_click"):
            cdp.human_click(inp["x"], inp["y"])
        else:
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": inp["x"], "y": inp["y"], "button": "left", "clickCount": 1})
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": inp["x"], "y": inp["y"], "button": "left", "clickCount": 1})
        time.sleep(0.10)
        # Clear any stale search query
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        time.sleep(0.08)
        cdp.call("Input.insertText", {"text": chat_name})
        time.sleep(0.60)

        pt = _find_visible_conversation_point(cdp, chat_name)
        if pt:
            opened = _click_and_wait_conversation_open(cdp, pt, chat_name)
            if opened.get("ok"):
                opened["found_via"] = "search"
                opened_result = opened
                return opened_result

        # Clear input text on miss before exiting search mode via .searchSearchInputsearch_cancel
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
    except Exception:
        pass
    finally:
        # Always restore left conversation list (.componentsLeftPanelboxList) by clicking "取消" if still in search mode
        exit_chat_search_mode_if_open(cdp)
    return opened_result


def ensure_conversation_open(
    cdp: Any,
    chat_name: str,
    max_scroll_steps: int = 8,
) -> Dict[str, Any]:
    """
    Ensure the specified conversation is open on the /chat tab.
    Lookup order:
      1. Already open check
      2. Self-heal any sticky /chat search mode (.searchSearchInputsearch_cancel)
      3. Visible left sidebar list (fast path)
      4. Smooth inertial scroll of left sidebar conversation list (down, and back to top if initially scrolled)
      5. /chat sidebar search input fallback (if present)
    """
    cur_title = str(cdp.eval_js("document.title || ''") or "").strip()
    has_list = bool(cdp.eval_js("Boolean(document.querySelector('.messageMessageListlist'))"))
    if cur_title == chat_name and has_list:
        return {"ok": True, "already_open": True, "found_via": "already_open", "title": cur_title}

    # Self-heal sticky search mode so .componentsLeftPanelboxList is visible again
    exit_chat_search_mode_if_open(cdp)

    # Fast path: currently visible in left sidebar
    pt = _find_visible_conversation_point(cdp, chat_name)
    if pt:
        res = _click_and_wait_conversation_open(cdp, pt, chat_name)
        if res.get("ok"):
            res["found_via"] = "visible"
        return res

    # Scrollable lookup in left conversation list
    scrolled_steps = 0
    scroller = _probe_left_conversation_scroller(cdp)
    if scroller and max_scroll_steps > 0:
        initial_top = int(scroller.get("scroll_top") or 0)
        step_px = max(240, int((scroller.get("client_height") or 400) * 0.72))

        # Phase A: scroll down from current position
        prev_top = initial_top
        stalled = 0
        for _ in range(max_scroll_steps):
            _dispatch_inertial_wheel(cdp, scroller["px"], scroller["py"], delta_y=step_px)
            scrolled_steps += 1
            time.sleep(0.32)
            pt = _find_visible_conversation_point(cdp, chat_name)
            if pt:
                res = _click_and_wait_conversation_open(cdp, pt, chat_name)
                if res.get("ok"):
                    res["found_via"] = "scroll"
                    res["scrolled_steps"] = scrolled_steps
                return res
            cur_sc = _probe_left_conversation_scroller(cdp) or scroller
            cur_top = int(cur_sc.get("scroll_top") or 0)
            if abs(cur_top - prev_top) < 2 or (cur_sc.get("max_top", 0) > 0 and cur_top >= cur_sc["max_top"] - 2):
                stalled += 1
                if stalled >= 2:
                    break
            else:
                stalled = 0
            prev_top = cur_top

        # Phase B: if list wasn't at top originally, scroll back up to check entries above initial scrollTop
        if initial_top > 20:
            stalled_up = 0
            for _ in range(max_scroll_steps):
                _dispatch_inertial_wheel(cdp, scroller["px"], scroller["py"], delta_y=-step_px)
                scrolled_steps += 1
                time.sleep(0.32)
                pt = _find_visible_conversation_point(cdp, chat_name)
                if pt:
                    res = _click_and_wait_conversation_open(cdp, pt, chat_name)
                    if res.get("ok"):
                        res["found_via"] = "scroll_up"
                        res["scrolled_steps"] = scrolled_steps
                    return res
                cur_sc = _probe_left_conversation_scroller(cdp) or scroller
                cur_top = int(cur_sc.get("scroll_top") or 0)
                if cur_top <= 2 or abs(cur_top - prev_top) < 2:
                    stalled_up += 1
                    if stalled_up >= 2:
                        break
                else:
                    stalled_up = 0
                prev_top = cur_top

    # Fallback: sidebar search box if available
    searched = _try_search_conversation(cdp, chat_name)
    if searched and searched.get("ok"):
        searched["scrolled_steps"] = scrolled_steps
        return searched

    diag = cdpmod.capture_failure_diag(
        cdp,
        "chat_not_visible",
        hint={"chat": chat_name, "scrolled_steps": scrolled_steps},
    )
    return {
        "ok": False,
        "error": f"chat_not_visible:{chat_name}",
        "scrolled_steps": scrolled_steps,
        **diag,
    }


def _probe_message_list_metrics(cdp: Any) -> Optional[Dict[str, Any]]:
    return cdp.eval_js("""(() => {
        const list = document.querySelector('.messageMessageListlist');
        if (!list) return null;
        const r = list.getBoundingClientRect();
        const cs = getComputedStyle(list);
        const boxNodes = [...list.querySelectorAll('.messageMessageBoxmessageBox')];
        const boxes = boxNodes.length;
        const isRev = String(cs.flexDirection || '').includes('column-reverse');
        const newestBox = boxes ? (isRev ? boxNodes[0] : boxNodes[boxes - 1]) : null;
        let latestMsgId = '';
        if (newestBox) {
            try {
                const fk = Object.keys(newestBox).find(k => k.startsWith('__reactFiber'));
                let f = fk ? newestBox[fk] : null;
                for (let d = 0; d < 12 && f; d++, f = f.return) {
                    const m = f.memoizedProps && f.memoizedProps.message;
                    if (m && (m.serverId || m.clientId)) {
                        latestMsgId = String(m.serverId || m.clientId);
                        break;
                    }
                }
            } catch (_) {}
        }
        return {
            ok: true,
            boxes,
            latest_msg_id: latestMsgId,
            scroll_top: Math.round(list.scrollTop || 0),
            scroll_height: Math.round(list.scrollHeight || 0),
            client_height: Math.round(list.clientHeight || 0),
            flex_direction: String(cs.flexDirection || ''),
            is_column_reverse: isRev,
            px: +(r.left + r.width / 2).toFixed(1),
            py: +(r.top + Math.max(40, Math.min(r.height - 40, r.height * 0.45))).toFixed(1),
            title: (document.title || '').trim(),
        };
    })()""")


def scroll_chat_history_up(
    cdp: Any,
    steps: int = 1,
    chat_name: str = "",
    limit: Optional[int] = None,
    wait_per_step: float = 1.6,
) -> Dict[str, Any]:
    """
    Scroll .messageMessageListlist upward using inertial wheel events to load older chat history,
    respecting flex-direction: column-reverse scrollTop behavior and waiting for total_dom_boxes
    to grow between steps. Returns scroll metadata + chronological messages.
    """
    req_steps = clamp_scroll_up_steps(steps, max_steps=MAX_SCROLL_UP_STEPS)
    initial = _probe_message_list_metrics(cdp)
    if not initial or not initial.get("ok"):
        diag = cdpmod.capture_failure_diag(cdp, "chat_message_list_not_found", hint={"chat": chat_name})
        return {"ok": False, "error": "message_list_not_found", "scroll_up_steps": 0, "loaded_more": False, **diag}

    boxes_before = int(initial.get("boxes") or 0)
    cur_metrics = initial
    actual_steps = 0
    reached_top = False
    consecutive_no_growth = 0

    for _ in range(req_steps):
        prev_boxes = int(cur_metrics.get("boxes") or 0)
        prev_top = float(cur_metrics.get("scroll_top") or 0)
        step_px = max(360, int((cur_metrics.get("client_height") or 480) * 0.85))

        # Negative mouseWheel deltaY always scrolls visually UP toward older messages
        _dispatch_inertial_wheel(cdp, cur_metrics["px"], cur_metrics["py"], delta_y=-step_px)
        actual_steps += 1

        # Wait for older history XHR / virtual DOM boxes to mount
        dl = time.time() + max(0.4, float(wait_per_step))
        after = cur_metrics
        while time.time() < dl:
            time.sleep(0.18)
            probe = _probe_message_list_metrics(cdp)
            if not probe:
                break
            after = probe
            if int(after.get("boxes") or 0) > prev_boxes:
                # Brief settle pause for batch render
                time.sleep(0.22)
                after = _probe_message_list_metrics(cdp) or after
                break

        prog = evaluate_scroll_up_progress(
            boxes_before=prev_boxes,
            boxes_after=int(after.get("boxes") or 0),
            top_before=prev_top,
            top_after=float(after.get("scroll_top") or 0),
            scroll_height_after=float(after.get("scroll_height") or 0),
            client_height_after=float(after.get("client_height") or 0),
            is_column_reverse=bool(after.get("is_column_reverse", True)),
        )
        cur_metrics = after

        if prog["loaded_more"]:
            consecutive_no_growth = 0
        else:
            consecutive_no_growth += 1
            if prog["at_top_edge"] and consecutive_no_growth >= 2:
                reached_top = True
                break
            if not prog["moved"] and consecutive_no_growth >= 2:
                reached_top = True
                break

    boxes_after = int(cur_metrics.get("boxes") or boxes_before)
    effective_chat = chat_name or str(cur_metrics.get("title") or "")
    effective_limit = int(limit) if limit is not None else max(15, boxes_after)
    collected = collect_chat_messages(cdp, effective_chat, limit=effective_limit)
    if not collected.get("ok"):
        return {
            "ok": False,
            "error": collected.get("error") or "collect_messages_failed",
            "scroll_up_steps": actual_steps,
            "requested_steps": req_steps,
            "boxes_before": boxes_before,
            "boxes_after": boxes_after,
            "loaded_more": boxes_after > boxes_before,
            "reached_top": reached_top,
        }

    collected["scroll_up_steps"] = actual_steps
    collected["requested_steps"] = req_steps
    collected["boxes_before"] = boxes_before
    collected["boxes_after"] = boxes_after
    collected["loaded_more"] = boxes_after > boxes_before
    collected["reached_top"] = reached_top
    return collected


def format_chat_timestamp(raw_ts: Any) -> str:
    """
    Format a chat message timestamp from React Fiber (epoch s/ms, numeric string, or ISO string)
    into local 'YYYY-MM-DD HH:MM:SS'. Returns '' if missing or unparseable.
    """
    if raw_ts is None or raw_ts == "" or isinstance(raw_ts, bool):
        return ""
    epoch_sec: Optional[float] = None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e12:
            val /= 1000.0
        if 1_000_000_000 <= val <= 4_102_444_800:  # 2001..2100
            epoch_sec = val
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return ""
        if re.fullmatch(r"\d{10,13}(?:\.\d+)?", s):
            val = float(s)
            if val > 1e12:
                val /= 1000.0
            if 1_000_000_000 <= val <= 4_102_444_800:
                epoch_sec = val
        else:
            # Handle ISO-8601 strings such as '2026-12-21T10:15:30.000Z' or '2026-12-21 18:15:30'
            m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
            if m:
                if not m.group(3):
                    return f"{m.group(1)} {m.group(2)}"
                try:
                    import datetime as _dt
                    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
                    dt_obj = _dt.datetime.fromisoformat(iso)
                    epoch_sec = dt_obj.timestamp()
                except Exception:
                    return f"{m.group(1)} {m.group(2)}"
    if epoch_sec is None:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch_sec))
    except Exception:
        return ""


def _clean_sender_candidate(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if s.lower() in ("avatar", "user", "头像", "用户头像"):
        return ""
    return s


def resolve_chat_messages(
    raw_items: List[Dict[str, Any]],
    chat_name: str,
    is_group: bool,
    limit: int = 15,
    member_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Pure post-processor turning raw newest-first DOM/Fiber message dicts into chronological
    messages with accurate group-chat sender attribution and per-message timestamps.

    Key guarantees (Bug 8):
      - Builds sender_id -> nickname table across ALL visible boxes + Fiber member_map.
      - NEVER falls back to chat_name (group name!) for sender when is_group is True.
      - Formats Fiber create_time/created_at into readable 'YYYY-MM-DD HH:MM:SS', keeping
        DOM separator timestamp (.MessageBoxTimetimeLayout) as fallback.
    """
    all_items = list(raw_items or [])

    # 1. Build sender_id -> nickname lookup from member_map and ALL visible boxes
    sender_map: Dict[str, str] = {}
    for sid, nick in (member_map or {}).items():
        s_k = str(sid or "").strip()
        n_v = _clean_sender_candidate(nick)
        if s_k and n_v:
            sender_map[s_k] = n_v

    distinct_other_sids = set()
    distinct_other_dom_names = set()
    for it in all_items:
        sid = str(it.get("sender_id") or "").strip()
        is_me = bool(it.get("is_from_me"))
        cand = (
            _clean_sender_candidate(it.get("sender_dom"))
            or _clean_sender_candidate(it.get("sender_fiber"))
            or _clean_sender_candidate(it.get("sender"))
            or _clean_sender_candidate(it.get("avatar_alt"))
        )
        if cand and cand != "我":
            if sid and sid not in sender_map:
                sender_map[sid] = cand
            if not is_me:
                distinct_other_dom_names.add(cand)
        if sid and not is_me:
            distinct_other_sids.add(sid)

    # Infer group chat even if group sidebar tab isn't mounted (2+ distinct non-self senders/names)
    effective_is_group = bool(
        is_group
        or len(distinct_other_sids) >= 2
        or len(distinct_other_dom_names) >= 2
    )

    # 2. Slice latest `limit` items (newest-first) and reverse to chronological oldest -> newest
    sliced = all_items[: max(1, int(limit))]
    sliced.reverse()

    messages: List[Dict[str, Any]] = []
    shared_works: List[Dict[str, Any]] = []
    seen_aweme = set()

    for it in sliced:
        is_me = bool(it.get("is_from_me"))
        sid = str(it.get("sender_id") or "").strip()
        explicit_sender = (
            _clean_sender_candidate(it.get("sender_dom"))
            or _clean_sender_candidate(it.get("sender_fiber"))
            or _clean_sender_candidate(it.get("sender"))
        )
        if explicit_sender == "我" and not is_me:
            explicit_sender = ""

        if is_me:
            sender = explicit_sender or "我"
        else:
            sender = (
                explicit_sender
                or sender_map.get(sid, "")
                or _clean_sender_candidate(it.get("avatar_alt"))
            )
            if not sender:
                if effective_is_group:
                    # NEVER misattribute a group message's sender as the group chat's name!
                    sender = f"user:{sid}" if sid else "unknown"
                else:
                    sender = chat_name

        # Timestamp: prefer Fiber createTime/createdAt, fallback to DOM separator label
        raw_ts = (
            it.get("created_at")
            if it.get("created_at") not in (None, "")
            else it.get("create_time")
        )
        time_formatted = format_chat_timestamp(raw_ts)
        time_dom = str(it.get("time_dom") or it.get("time") or "").strip()
        final_time = time_formatted or time_dom

        share = build_share_work_info(it.get("parsed_content"))
        text_urls = extract_urls_from_text(it.get("text") or "")

        entry: Dict[str, Any] = {
            "box_idx": it["box_idx"],
            "msg_id": it.get("msg_id") or "",
            "sender": sender,
            "is_from_me": is_me,
            "time": final_time,
            "kind": it.get("kind") or "text",
            "text": it.get("text") or "",
        }
        if sid:
            entry["sender_id"] = sid
        if time_dom and time_formatted and time_dom != time_formatted:
            entry["time_label"] = time_dom
        if it.get("quoted"):
            entry["quoted"] = it["quoted"]
        if share:
            entry["share"] = share
            if share["aweme_id"] not in seen_aweme:
                seen_aweme.add(share["aweme_id"])
                shared_works.append(share)
        if text_urls:
            entry["links"] = text_urls
            for u in text_urls:
                key = u.get("aweme_id") or u.get("url")
                if key and key not in seen_aweme:
                    seen_aweme.add(key)
                    shared_works.append(u)
        messages.append(entry)

    return {
        "is_group": effective_is_group,
        "shared_works": shared_works,
        "messages": messages,
    }


def collect_chat_messages(cdp: Any, chat_name: str, limit: int = 15) -> Dict[str, Any]:
    """
    Read structured messages from the currently open conversation (chronological: oldest -> newest).
    Note (Bug 8): Live Douyin Web sets React Fiber `m.isMyMessage=true` even on other members'
    messages, so we strictly read `m.isFromMe` (plus DOM `isFromMe` class) and NEVER `isMyMessage`.
    """
    raw = cdp.eval_js(f"""(() => {{
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const list = document.querySelector('.messageMessageListlist');
        if (!list) return {{ok: false, error: 'message_list_not_found'}};
        let isGroup = Boolean(document.querySelector('#semiTabannouncement, #semiTabPanelannouncement, .MessageBoxMessageTitleroleTag, [class*="groupTabPane"], [class*="groupMember"], [class*="GroupMember"]'));
        const memberMap = {{}};
        const putMember = (uid, nick) => {{
            const k = String(uid || '').trim();
            const v = safe(String(nick || '').trim(), 60);
            if (k && v && !memberMap[k]) memberMap[k] = v;
        }};
        const pickNick = (obj) => {{
            if (!obj || typeof obj !== 'object') return '';
            return safe(String(obj.nickname || obj.nickName || obj.remarkName || obj.alias || obj.name || obj.displayName || '').trim(), 60);
        }};
        const pickTs = (m) => {{
            if (!m || typeof m !== 'object') return null;
            for (const k of ['createdAt', 'createTime', 'create_time', 'created_at', 'timestamp', 'serverTime', 'sendTime']) {{
                const v = m[k];
                if (v === undefined || v === null || v === '') continue;
                if (typeof v === 'object' && typeof v.getTime === 'function') {{
                    const ms = v.getTime();
                    if (!Number.isNaN(ms) && ms > 0) return ms;
                }}
                if (typeof v === 'number' && v > 0) return v;
                if (typeof v === 'string' && v.trim()) return v.trim();
            }}
            if (m.ext && typeof m.ext === 'object') {{
                for (const ek of ['s:server_message_create_time', 's:client_message_create_time', 'create_time']) {{
                    const ev = m.ext[ek];
                    if (ev !== undefined && ev !== null && String(ev).trim()) return String(ev).trim();
                }}
            }}
            return null;
        }};
        const boxes = [...list.querySelectorAll('.messageMessageBoxmessageBox')];
        // Note: .messageMessageListlist uses flex-direction: column-reverse, so boxes[0] is newest!
        const items = [];
        for (let i = 0; i < boxes.length; i++) {{
            const box = boxes[i];
            const r = box.getBoundingClientRect();
            const shareEl = box.querySelector('.MessageItemShareAwemecontainer');
            const emojiEl = box.querySelector('.MessageItemEmojiemojiBox');
            const activeArea = box.querySelector('.MessageBoxContentactiveClickArea');
            const bubbleEl = box.querySelector('.MessageItemTextbubbleContent');
            const refEl = box.querySelector('.MessageBoxRefContainerrefContainer');
            const timeEl = box.querySelector('.MessageBoxTimetimeLayout');
            const nameEl = box.querySelector('.MessageBoxMessageTitleavatarName');
            const avatarImg = box.querySelector('img[class*="avatar"], img[class*="Avatar"], .semi-avatar img');

            let fiberMsg = null;
            const probeTarget = shareEl || activeArea || box;
            try {{
                const fk = Object.keys(probeTarget).find(k => k.startsWith('__reactFiber'));
                let f = fk ? probeTarget[fk] : null;
                for (let d = 0; d < 22 && f; d++, f = f.return) {{
                    const p = f.memoizedProps || {{}};
                    const convObj = p.conversation || (p.messageConfig && p.messageConfig.conversation) || null;
                    if (p.isGroup === true || p.conversationType === 2 || (convObj && (convObj.type === 2 || convObj.conversationType === 2 || convObj.isGroup === true))) {{
                        isGroup = true;
                    }}
                    const convMembers = p.members || p.memberMap || p.participants || (convObj && (convObj.members || convObj.memberMap || convObj.participants));
                    if (convMembers && typeof convMembers === 'object') {{
                        if (Array.isArray(convMembers)) {{
                            for (const mem of convMembers.slice(0, 200)) {{
                                if (mem && typeof mem === 'object') {{
                                    putMember(mem.userId || mem.uid || mem.id || mem.secUid, pickNick(mem));
                                }}
                            }}
                        }} else {{
                            for (const [mk, mv] of Object.entries(convMembers).slice(0, 200)) {{
                                if (typeof mv === 'string') putMember(mk, mv);
                                else if (mv && typeof mv === 'object') putMember(mv.userId || mv.uid || mk, pickNick(mv));
                            }}
                        }}
                    }}
                    const m = p.message || p.msg;
                    if (!fiberMsg && m && typeof m === 'object' && (m.serverId || m.server_id || m.type !== undefined || m.content !== undefined)) {{
                        let parsed = m.parsedContent || null;
                        if (!parsed && typeof m.content === 'string') {{
                            try {{ parsed = JSON.parse(m.content); }} catch(_) {{}}
                        }}
                        const senderId = String(m.sender || m.senderId || m.fromUserId || m.fromUid || m.secSender || '');
                        const senderFiber = (
                            pickNick(m.senderInfo)
                            || pickNick(m.senderUser)
                            || pickNick(m.userInfo)
                            || pickNick(p.senderInfo)
                            || pickNick(p.userInfo)
                            || pickNick(p.user)
                            || safe(String(m.senderName || m.senderNickname || p.senderName || p.nickname || '').trim(), 60)
                        );
                        if (senderId && senderFiber) putMember(senderId, senderFiber);
                        if (m.conversationType === 2 || m.convType === 2) isGroup = true;
                        fiberMsg = {{
                            serverId: String(m.serverId || m.server_id || m.msgId || ''),
                            type: m.type !== undefined ? m.type : null,
                            senderId,
                            senderFiber,
                            createdAt: pickTs(m),
                            isFromMe: typeof m.isFromMe === 'boolean' ? m.isFromMe : null,
                            parsedContent: parsed && typeof parsed === 'object' ? {{
                                text: parsed.text ? safe(parsed.text, 500) : null,
                                itemId: parsed.itemId || parsed.aweme_id || null,
                                awemeType: parsed.awemeType !== undefined ? parsed.awemeType : null,
                                content_name: parsed.content_name ? safe(parsed.content_name, 80) : null,
                                content_title: parsed.content_title ? safe(parsed.content_title, 200) : null,
                                image_count: parsed.image_count || null,
                            }} : null,
                        }};
                    }}
                }}
            }} catch (_) {{}}

            const isFromMeClass = Boolean(
                box.querySelector('[class*="isFromMe"]')
                || (box.className && String(box.className).includes('isFromMe'))
            );
            const isFromMe = (fiberMsg && fiberMsg.isFromMe !== null) ? fiberMsg.isFromMe : isFromMeClass;
            const senderDom = nameEl ? safe((nameEl.innerText || '').trim(), 60) : '';
            const avatarAlt = avatarImg ? safe((avatarImg.getAttribute('alt') || avatarImg.getAttribute('title') || '').trim(), 60) : '';
            if (fiberMsg && fiberMsg.senderId && senderDom) putMember(fiberMsg.senderId, senderDom);
            const textDom = bubbleEl ? safe((bubbleEl.innerText || '').trim(), 500) : '';
            const textFiber = (fiberMsg && fiberMsg.parsedContent && fiberMsg.parsedContent.text) ? fiberMsg.parsedContent.text : '';
            const quotedDom = refEl ? (() => {{
                const clone = refEl.cloneNode(true);
                clone.querySelectorAll('.MessageItemTextcontainer, .MessageItemTextbubbleContent').forEach(n => n.remove());
                return safe((clone.innerText || '').trim(), 200);
            }})() : '';
            const timeDom = timeEl ? safe((timeEl.innerText || '').trim(), 40) : '';
            let kind = 'text';
            if (shareEl || (fiberMsg && fiberMsg.type === 77)) kind = 'share_aweme';
            else if (emojiEl) kind = 'emoji';
            else if (!textDom && !textFiber) kind = 'other';

            items.push({{
                box_idx: i,
                y: Math.round(r.y),
                msg_id: (fiberMsg && fiberMsg.serverId) || '',
                msg_type: fiberMsg ? fiberMsg.type : null,
                sender_dom: senderDom,
                sender_fiber: (fiberMsg && fiberMsg.senderFiber) || '',
                avatar_alt: avatarAlt,
                sender: senderDom || (fiberMsg && fiberMsg.senderFiber) || (isFromMe ? '我' : ''),
                sender_id: (fiberMsg && fiberMsg.senderId) || '',
                is_from_me: isFromMe,
                created_at: fiberMsg ? fiberMsg.createdAt : null,
                time_dom: timeDom,
                time: timeDom,
                kind,
                text: textDom || textFiber || (kind === 'other' ? safe((activeArea ? activeArea.innerText : '').trim(), 160) : ''),
                quoted: quotedDom || NonePlaceholder,
                parsed_content: fiberMsg ? fiberMsg.parsedContent : null,
            }});
        }}
        return {{
            ok: true,
            title: safe((document.title || '').trim(), 80),
            is_group: isGroup,
            member_map: memberMap,
            total_dom_boxes: boxes.length,
            items,
        }};
    }})()""".replace("NonePlaceholder", "null"))

    if not raw or not raw.get("ok"):
        return raw or {"ok": False, "error": "collect_messages_failed"}

    resolved = resolve_chat_messages(
        raw_items=list(raw.get("items") or []),
        chat_name=chat_name,
        is_group=bool(raw.get("is_group")),
        limit=limit,
        member_map=raw.get("member_map") if isinstance(raw.get("member_map"), dict) else None,
    )

    return {
        "ok": True,
        "chat": chat_name,
        "title": raw.get("title") or chat_name,
        "is_group": bool(resolved["is_group"]),
        "total_dom_boxes": int(raw.get("total_dom_boxes") or len(resolved["messages"])),
        "count": len(resolved["messages"]),
        "shared_works": resolved["shared_works"],
        "messages": resolved["messages"],
    }


def read_quote_bar(cdp: Any) -> Dict[str, Any]:
    return cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const box = document.querySelector('.MsgInputReferenceref_box');
        if (!box) return {active: false, text: ''};
        const r = box.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return {active: false, text: ''};
        const content = box.querySelector('.MsgInputReferencecontent');
        return {
            active: true,
            text: safe((content ? content.innerText : box.innerText || '').trim(), 160),
        };
    })()""") or {"active": False, "text": ""}


def clear_quote_bar(cdp: Any) -> bool:
    """Close .MsgInputReferenceref_box cleanly via its close icon."""
    pt = cdp.eval_js("""(() => {
        const btn = document.querySelector('.MsgInputReferenceref_box .MsgInputReferenceclose, .MsgInputReferenceref_box svg[data-apm-action="删除引用回复"]');
        if (!btn) return null;
        const r = btn.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return null;
        return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    })()""")
    if not pt:
        return not read_quote_bar(cdp).get("active")
    if hasattr(cdp, "human_click"):
        cdp.human_click(pt["x"], pt["y"])
    else:
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
    time.sleep(0.25)
    return not read_quote_bar(cdp).get("active")


def clear_chat_composer(cdp: Any) -> bool:
    """Clear .messageEditorinputArea completely (including @mention chips)."""
    try:
        cdp.eval_js("""(() => {
            const ed = document.querySelector('.messageEditorinputArea[contenteditable="true"]');
            if (ed) ed.focus();
            return Boolean(ed);
        })()""")
        time.sleep(0.05)
        for _ in range(2):
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            time.sleep(0.04)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            time.sleep(0.12)
            rem = cdp.eval_js("""(document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\\u200b/g, '').trim()""")
            if not rem:
                return True
        return False
    except Exception:
        return False


def quote_message_in_open_chat(cdp: Any, chat_name: str, quote_query: str) -> Dict[str, Any]:
    """
    Locate target message in the currently open DM or group chat, right-click its bubble,
    click "回复" in .MessageOperatePopWindowwrapper, and verify .MsgInputReferenceref_box mounted.
    """
    # Clear any stale quote preview bar first
    if read_quote_bar(cdp).get("active"):
        clear_quote_bar(cdp)

    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], quote_query)
    if not target:
        return {
            "ok": False,
            "error": f"quote_target_not_found:{quote_query}",
            "checked_messages": len(collected["messages"]),
        }

    box_idx = int(target["box_idx"])
    # Tag the target .messageMessageBoxmessageBox to prevent DOM index drift
    nonce = cdpmod.tag_element_by_js(
        cdp, f"[...document.querySelectorAll('.messageMessageListlist .messageMessageBoxmessageBox')][{box_idx}]"
    )
    if not nonce:
        diag = cdpmod.capture_failure_diag(cdp, "quote_box_disappeared", hint={"chat": chat_name})
        return {"ok": False, "error": "quote_box_disappeared", **diag}

    try:
        # Scroll bubble into safe middle of message list and measure .MessageBoxContentactiveClickArea
        pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={nonce}]');
            if (!box) return null;
            const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
            area.scrollIntoView({{block: 'center', inline: 'nearest'}});
            return true;
        }})()""")
        if not pt:
            return {"ok": False, "error": "quote_scroll_failed"}
        time.sleep(0.30)

        area_pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}={nonce}]');
            if (!box) return null;
            const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
            const r = area.getBoundingClientRect();
            if (r.width <= 4 || r.height <= 4) return null;
            const cx = Math.max(r.left + 12, Math.min(r.right - 12, r.x + r.width / 2));
            const cy = Math.max(120, Math.min(600, r.y + r.height / 2));
            return {{x: +(cx.toFixed(1)), y: +(cy.toFixed(1)), rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]}};
        }})()""")
        if not area_pt:
            diag = cdpmod.capture_failure_diag(cdp, "quote_area_not_visible", hint={"chat": chat_name})
            return {"ok": False, "error": "quote_area_not_visible", **diag}

        # Right-click the message bubble to open .MessageOperatePopWindowwrapper
        cdp.bring_to_front()
        time.sleep(0.06)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": area_pt["x"], "y": area_pt["y"]})
        time.sleep(0.05)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})

        # Wait for .MessageOperatePopWindowwrapper -> "回复" button
        reply_btn = None
        dl = time.time() + 1.8
        while time.time() < dl:
            time.sleep(0.10)
            reply_btn = cdp.eval_js("""(() => {
                const items = [...document.querySelectorAll('.MessageOperatePopWindowwrapper .MessageOperatePopBodybuttonItem')];
                const btn = items.find(el => (el.innerText || '').trim() === '回复');
                if (!btn) return null;
                const r = btn.getBoundingClientRect();
                if (r.width <= 4 || r.height <= 4) return null;
                return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
            })()""")
            if reply_btn:
                break

        if not reply_btn:
            diag = cdpmod.capture_failure_diag(cdp, "quote_reply_menu_not_found", hint={"chat": chat_name})
            dismiss_context_menu(cdp)
            return {"ok": False, "error": "quote_reply_menu_not_found", **diag}

        # Click "回复"
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": reply_btn["x"], "y": reply_btn["y"]})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": reply_btn["x"], "y": reply_btn["y"], "button": "left", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": reply_btn["x"], "y": reply_btn["y"], "button": "left", "clickCount": 1})

        # Verify .MsgInputReferenceref_box mounted
        bar = {"active": False, "text": ""}
        dl2 = time.time() + 1.6
        while time.time() < dl2:
            time.sleep(0.10)
            bar = read_quote_bar(cdp)
            if bar.get("active"):
                break

        if not bar.get("active"):
            diag = cdpmod.capture_failure_diag(cdp, "quote_preview_bar_not_mounted", hint={"chat": chat_name})
            dismiss_context_menu(cdp)
            return {"ok": False, "error": "quote_preview_bar_not_mounted", **diag}

        return {
            "ok": True,
            "quoted_msg_id": target.get("msg_id") or "",
            "quoted_sender": target.get("sender") or "",
            "quoted_preview": bar.get("text") or "",
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        cdpmod.clear_element_tag(cdp, nonce)


def insert_group_mentions(cdp: Any, mentions: List[str]) -> Dict[str, Any]:
    """
    Insert one or more REAL @mention chips in a group chat via Douyin's .MsgInputMentionmentionContainer popup.
    Prevents fake plain-text '@xxx' or duplicate mentions.
    """
    if not mentions:
        return {"ok": True, "inserted": []}

    inserted: List[Dict[str, Any]] = []
    for raw_name in mentions:
        query = (raw_name or "").strip().lstrip("@").strip()
        if not query:
            continue

        # Dedupe: Douyin group quote-reply automatically inserts @<quoted_sender> in composer!
        existing_comp = str(cdp.eval_js("""(document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\u200b/g, '').trim()""") or "")
        if f"@{query}".lower() in existing_comp.lower():
            inserted.append({"query": query, "matched_name": query, "already_present": True})
            continue

        # Ensure composer focused with caret at end
        focused = cdp.eval_js("""(() => {
            const ed = document.querySelector('.messageEditorinputArea[contenteditable="true"]');
            if (!ed) return false;
            ed.focus();
            try {
                const range = document.createRange();
                range.selectNodeContents(ed);
                range.collapse(false);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
            } catch (_) {}
            return true;
        })()""")
        if not focused:
            diag = cdpmod.capture_failure_diag(cdp, "composer_not_found_for_mention", hint={"query": query})
            return {"ok": False, "error": "composer_not_found_for_mention", "inserted": inserted, **diag}

        time.sleep(0.08)
        cdp.call("Input.insertText", {"text": "@"})

        # Wait for .MsgInputMentionmentionContainer to pop up
        candidates: List[Dict[str, Any]] = []
        dl = time.time() + 1.8
        while time.time() < dl:
            time.sleep(0.10)
            candidates = cdp.eval_js("""(() => {
                const box = document.querySelector('.MsgInputMentionmentionContainer');
                if (!box) return [];
                const br = box.getBoundingClientRect();
                if (br.width <= 10 || br.height <= 10) return [];
                const items = [...box.querySelectorAll('.MentionMentionItemcontainer')];
                return items.map((el, idx) => {
                    const nameEl = el.querySelector('.MentionMentionItemuserName');
                    const roleEl = el.querySelector('.MentionMentionItemroleTag');
                    const name = (nameEl ? nameEl.innerText : el.innerText || '').trim();
                    const role = roleEl ? (roleEl.innerText || '').trim() : '';
                    const r = el.getBoundingClientRect();
                    return {
                        idx,
                        name,
                        role,
                        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                    };
                }).filter(x => x.name);
            })()""") or []
            if candidates:
                break

        if not candidates:
            # Clean up stray '@'
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": "mention_popup_not_available_maybe_not_group_chat",
                "query": query,
                "inserted": inserted,
            }

        picked = select_mention_candidate(candidates, query)
        if not picked:
            # Dismiss mention popup and remove '@'
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            time.sleep(0.05)
            cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
            return {
                "ok": False,
                "error": f"mention_member_not_found:{query}",
                "available_members": [c["name"] for c in candidates[:20]],
                "inserted": inserted,
            }

        p_idx = int(picked["idx"])
        # Scroll matched member item into view inside mention popup and get click point
        pt = cdp.eval_js(f"""(() => {{
            const box = document.querySelector('.MsgInputMentionmentionContainer');
            if (!box) return null;
            const items = [...box.querySelectorAll('.MentionMentionItemcontainer')];
            const el = items[{p_idx}];
            if (!el) return null;
            el.scrollIntoView({{block: 'nearest', inline: 'nearest'}});
            const r = el.getBoundingClientRect();
            if (r.width <= 4 || r.height <= 4) return null;
            return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
        }})()""")
        if not pt:
            diag = cdpmod.capture_failure_diag(cdp, "mention_item_not_clickable", hint={"query": query})
            return {"ok": False, "error": f"mention_item_not_clickable:{picked['name']}", "inserted": inserted, **diag}

        time.sleep(0.08)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})
        time.sleep(0.04)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": pt["x"], "y": pt["y"], "button": "left", "clickCount": 1})

        # Verify mention popup closed and composer holds the @name mention
        closed = False
        comp_txt = ""
        dl2 = time.time() + 1.2
        while time.time() < dl2:
            time.sleep(0.08)
            st = cdp.eval_js("""(() => {
                const box = document.querySelector('.MsgInputMentionmentionContainer');
                const open = Boolean(box && box.getBoundingClientRect().width > 10 && box.getBoundingClientRect().height > 10);
                const txt = (document.querySelector('.messageEditorinputArea')?.innerText || '').replace(/\\u200b/g, '').trim();
                return {open, txt};
            })()""") or {}
            comp_txt = st.get("txt") or ""
            if not st.get("open"):
                closed = True
                break

        if not closed or picked["name"] not in comp_txt:
            return {
                "ok": False,
                "error": f"mention_insert_unverified:{picked['name']}",
                "popup_closed": closed,
                "composer_text": comp_txt[:100],
                "inserted": inserted,
            }

        inserted.append({"query": query, "matched_name": picked["name"], "role": picked.get("role", "")})
        time.sleep(random.uniform(0.15, 0.30))

    return {"ok": True, "inserted": inserted}


# ---------------------------------------------------------------------------
# Chat Image Sending (Safe Dry-Run + CDP DOM.setFileInputFiles)
# ---------------------------------------------------------------------------

def inspect_chat_image_input(cdp: Any) -> Dict[str, Any]:
    """
    Read-only probe for the /chat composer <input type="file"> element.
    NEVER calls DOM.setFileInputFiles, so it is 100% safe for dry-run.
    """
    sels_json = json.dumps(CHAT_IMAGE_INPUT_SELECTORS)
    info = cdp.eval_js(f"""(() => {{
        const sels = {sels_json};
        for (const sel of sels) {{
            const el = document.querySelector(sel);
            if (el) {{
                return {{
                    found: true,
                    selector: sel,
                    accept: el.getAttribute('accept') || '',
                    multiple: Boolean(el.multiple),
                    disabled: Boolean(el.disabled),
                    cls: String(typeof el.className === 'string' ? el.className : '').slice(0, 80),
                }};
            }}
        }}
        return {{found: false, selector: ''}};
    }})()""") or {"found": False, "selector": ""}
    return info


def send_chat_image(
    cdp: Any,
    image_path: str,
    dry_run: bool = True,
    verify_timeout: float = 5.0,
) -> Dict[str, Any]:
    """
    Validate and (when dry_run=False) send a local image via /chat composer <input type="file">.
    CRITICAL SAFETY:
      - In dry_run=True, validates local file and verifies the <input type="file"> element
        exists in DOM WITHOUT calling DOM.setFileInputFiles (prevents accidental auto-send!).
      - In dry_run=False, uses CDP DOM.getDocument + DOM.querySelector + DOM.setFileInputFiles,
        monitors upload/send XHR + DOM message growth, and clicks confirm/Enter if Douyin
        shows a preview dialog instead of auto-sending.
    """
    v = validate_local_image(image_path)
    if not v.get("ok"):
        return {"ok": False, "error": v.get("error") or "invalid_image", "image": v, "sent": False}

    inp = inspect_chat_image_input(cdp)
    if not inp.get("found"):
        return {
            "ok": False,
            "error": "chat_image_file_input_not_found",
            "image": v,
            "image_input": inp,
            "sent": False,
        }
    if inp.get("disabled"):
        return {
            "ok": False,
            "error": "chat_image_file_input_disabled",
            "image": v,
            "image_input": inp,
            "sent": False,
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "sent": False,
            "image_staged": False,
            "image": v,
            "image_input": inp,
        }

    # Live send path: capture baseline DOM box count + newest msg_id (virtualized list caps at ~12 boxes)
    before_metrics = _probe_message_list_metrics(cdp) or {}
    boxes_before = int(before_metrics.get("boxes") or 0)
    latest_id_before = str(before_metrics.get("latest_msg_id") or "")
    try:
        cdp.call("DOM.enable")
    except Exception:
        pass
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.events.clear()
    except Exception:
        pass

    doc = cdp.call("DOM.getDocument", {"depth": 0})
    root_id = (doc.get("root") or {}).get("nodeId")
    if not root_id:
        return {"ok": False, "error": "dom_root_node_unavailable", "image": v, "sent": False}

    qres = cdp.call("DOM.querySelector", {"nodeId": root_id, "selector": inp["selector"]})
    node_id = int(qres.get("nodeId") or 0)
    if node_id <= 0:
        return {"ok": False, "error": "dom_file_input_node_not_found", "image": v, "image_input": inp, "sent": False}

    cdp.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": [v["path"]]})

    # Wait briefly to see whether Douyin auto-sends OR displays a preview/confirm dialog ("发送 (1)")
    time.sleep(0.5)
    preview_send_clicked = False
    after_boxes = boxes_before
    latest_id_after = latest_id_before
    t_start = time.time()
    dl = t_start + max(2.5, float(verify_timeout))
    send_xhrs: List[Dict[str, Any]] = []

    while time.time() < dl:
        cdp.pump_events(0.35)
        batch, cdp.events = cdp.events, []
        for ev in batch:
            if ev.get("method") == "Network.responseReceived":
                resp = ev["params"].get("response", {})
                u = resp.get("url", "")
                if any(k in u for k in ("send_message", "message/send", "/im/", "im_api", "imapi.douyin.com", "imagex", "upload")):
                    entry = {"status": resp.get("status"), "url": u.split("?")[0][-80:]}
                    if entry not in send_xhrs:
                        send_xhrs.append(entry)
        cur = _probe_message_list_metrics(cdp) or {}
        after_boxes = int(cur.get("boxes") or boxes_before)
        latest_id_after = str(cur.get("latest_msg_id") or latest_id_after)
        dom_grew_now = after_boxes > boxes_before
        msg_id_advanced = bool(latest_id_after and latest_id_after != latest_id_before)
        if dom_grew_now or msg_id_advanced:
            break

        # Check for Douyin's file/image preview confirmation dialog (live-verified button text: "发送 (1)")
        if not preview_send_clicked and (time.time() - t_start) >= 0.4:
            btn_pt = cdp.eval_js("""(() => {
                const sendRe = /^(?:确认)?发送(?:\\s*[\\(（]\\d+[\\)）])?$/;
                const modals = [...document.querySelectorAll('.semi-modal-content, .semi-modal, [role="dialog"], [class*="modal"], [class*="Modal"], [class*="preview"], [class*="Preview"], [class*="dialog"], [class*="Dialog"]')];
                for (const m of modals) {
                    const cs = getComputedStyle(m);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
                    const mr = m.getBoundingClientRect();
                    if (mr.width < 120 || mr.height < 80) continue;
                    const btns = [...m.querySelectorAll('button, [role="button"], div, span')].filter(b => {
                        const bcs = getComputedStyle(b);
                        if (bcs.display === 'none' || bcs.visibility === 'hidden') return false;
                        const t = String(b.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (!sendRe.test(t)) return false;
                        const r = b.getBoundingClientRect();
                        if (r.width < 30 || r.height < 20 || r.width > 260 || r.height > 72) return false;
                        // Prefer leaf-like or <button> element
                        if (b.tagName === 'BUTTON' || b.getAttribute('role') === 'button') return true;
                        return ![...b.children].some(ch => sendRe.test(String(ch.innerText || '').replace(/\\s+/g, ' ').trim()));
                    });
                    if (!btns.length) continue;
                    btns.sort((a, b) => {
                        const sa = (a.tagName === 'BUTTON' ? 0 : 1);
                        const sb = (b.tagName === 'BUTTON' ? 0 : 1);
                        return sa - sb;
                    });
                    const sendBtn = btns[0];
                    const r = sendBtn.getBoundingClientRect();
                    return {
                        x: +(r.x + r.width / 2).toFixed(1),
                        y: +(r.y + r.height / 2).toFixed(1),
                        label: String(sendBtn.innerText || '').replace(/\\s+/g, ' ').trim(),
                    };
                }
                return null;
            })()""")
            if isinstance(btn_pt, dict) and btn_pt.get("x") is not None:
                if hasattr(cdp, "human_click"):
                    cdp.human_click(btn_pt["x"], btn_pt["y"])
                else:
                    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": btn_pt["x"], "y": btn_pt["y"], "button": "left", "clickCount": 1})
                    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": btn_pt["x"], "y": btn_pt["y"], "button": "left", "clickCount": 1})
                preview_send_clicked = True
                # Grant extra upload+send settle time after confirming the preview dialog
                dl = max(dl, time.time() + 4.0)

    http_ok = any(x.get("status") == 200 for x in send_xhrs) if send_xhrs else None
    has_send_api_200 = any(
        x.get("status") == 200 and any(k in (x.get("url") or "") for k in ("message/send", "send_message"))
        for x in send_xhrs
    )
    dom_grew = after_boxes > boxes_before
    msg_id_advanced = bool(latest_id_after and latest_id_after != latest_id_before)
    dom_updated = bool(dom_grew or msg_id_advanced)
    verified = bool(
        (dom_updated and (http_ok is True or http_ok is None))
        or (preview_send_clicked and has_send_api_200)
    )

    # Never leave a lingering upload preview modal open on failure/timeout (would block subsequent /chat clicks)
    if not verified:
        try:
            cancel_pt = cdp.eval_js("""(() => {
                const modals = [...document.querySelectorAll('.semi-modal-content, .semi-modal, [role="dialog"]')];
                for (const m of modals) {
                    const r = m.getBoundingClientRect();
                    if (r.width < 120 || r.height < 80) continue;
                    const c = [...m.querySelectorAll('button, [role="button"]')].find(b => (b.innerText || '').trim() === '取消');
                    if (c) {
                        const cr = c.getBoundingClientRect();
                        if (cr.width > 20 && cr.height > 16) return {x: +(cr.x + cr.width / 2).toFixed(1), y: +(cr.y + cr.height / 2).toFixed(1)};
                    }
                }
                return null;
            })()""")
            if isinstance(cancel_pt, dict) and cancel_pt.get("x") is not None:
                if hasattr(cdp, "human_click"):
                    cdp.human_click(cancel_pt["x"], cancel_pt["y"])
                else:
                    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cancel_pt["x"], "y": cancel_pt["y"], "button": "left", "clickCount": 1})
                    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cancel_pt["x"], "y": cancel_pt["y"], "button": "left", "clickCount": 1})
                time.sleep(0.15)
            else:
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        except Exception:
            pass

    return {
        "ok": verified,
        "dry_run": False,
        "sent": True,
        "verified": verified,
        "dom_grew": dom_grew,
        "dom_updated": dom_updated,
        "boxes_before": boxes_before,
        "boxes_after": after_boxes,
        "latest_msg_id_before": latest_id_before,
        "latest_msg_id_after": latest_id_after,
        "preview_send_clicked": preview_send_clicked,
        "send_xhrs": send_xhrs[:8],
        "image": v,
        "image_input": inp,
    }


# ---------------------------------------------------------------------------
# Message Context Menu Actions (chat-react & chat-recall)
# ---------------------------------------------------------------------------

def _probe_context_menu_state(cdp: Any) -> Dict[str, Any]:
    """
    Check if .MessageOperatePopWindowwrapper is currently visible and compute a safe neutral
    click coordinate outside the menu (away from buttons/links/inputs) for fallback dismissal.
    """
    try:
        res = cdp.eval_js("""(() => {
            const pop = document.querySelector('.MessageOperatePopWindowwrapper');
            let open = false;
            let pr = null;
            if (pop) {
                const cs = getComputedStyle(pop);
                const r = pop.getBoundingClientRect();
                if (cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0 && r.width > 10 && r.height > 10) {
                    open = true;
                    pr = r;
                }
            }
            if (!open) return {open: false, neutral_pt: null};

            const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
            const outsideMenu = (x, y) => {
                if (x < 6 || x > vw - 6 || y < 6 || y > vh - 6) return false;
                if (pr && x >= pr.left - 8 && x <= pr.right + 8 && y >= pr.top - 8 && y <= pr.bottom + 8) return false;
                const hit = document.elementFromPoint(x, y);
                if (!hit) return true;
                if (hit.closest('.MessageOperatePopWindowwrapper, button, a, input, textarea, [contenteditable="true"], [role="button"], [role="menuitem"], .MessageBoxContentactiveClickArea')) {
                    return false;
                }
                return true;
            };

            // Try safe empty margins inside chat header / message list corners first
            const list = document.querySelector('.messageMessageListlist');
            const cands = [];
            if (list) {
                const lr = list.getBoundingClientRect();
                cands.push([lr.left + 12, lr.top + 12]);
                cands.push([lr.right - 12, lr.top + 12]);
                cands.push([lr.left + 12, lr.bottom - 12]);
            }
            cands.push([Math.round(vw * 0.5), 16]);
            cands.push([vw - 16, 16]);
            cands.push([16, vh - 16]);
            for (const [cx, cy] of cands) {
                if (outsideMenu(cx, cy)) {
                    return {open: true, neutral_pt: {x: +(cx.toFixed(1)), y: +(cy.toFixed(1))}};
                }
            }
            // Guaranteed fallback point outside menu bounding box
            const fx = (pr && pr.left > 40) ? 20.0 : Math.min(vw - 12, (pr ? pr.right + 24 : 20.0));
            const fy = (pr && pr.top > 40) ? 20.0 : Math.min(vh - 12, (pr ? pr.bottom + 24 : 20.0));
            return {open: true, neutral_pt: {x: +(fx.toFixed(1)), y: +(fy.toFixed(1))}};
        })()""")
        if isinstance(res, dict):
            return res
    except Exception:
        pass
    return {"open": False, "neutral_pt": None}


def _is_context_menu_open(cdp: Any) -> bool:
    return bool(_probe_context_menu_state(cdp).get("open"))


def dismiss_context_menu(cdp: Any) -> bool:
    """
    Dismiss any open .MessageOperatePopWindowwrapper reliably:
      1. Send Escape and verify closure.
      2. If still visible (e.g. expanded emoji picker or unfocused window), left-click a safe
         neutral point outside the menu and re-verify closure.
    Returns True if closed, False if still visible.
    """
    try:
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.03)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        time.sleep(0.12)
        st = _probe_context_menu_state(cdp)
        if not st.get("open"):
            return True

        # Fallback: click a safe neutral area outside .MessageOperatePopWindowwrapper
        pt = st.get("neutral_pt")
        if isinstance(pt, dict) and pt.get("x") is not None and pt.get("y") is not None:
            nx, ny = float(pt["x"]), float(pt["y"])
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": nx, "y": ny})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.03)
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": nx, "y": ny, "button": "left", "clickCount": 1})
            time.sleep(0.14)
        return not _is_context_menu_open(cdp)
    except Exception:
        return False


def open_message_context_menu(cdp: Any, box_idx: int) -> Dict[str, Any]:
    """
    Tag the target .messageMessageBoxmessageBox, scroll its bubble into safe center,
    right-click it, and read .MessageOperatePopWindowwrapper button items and emoji reactions.
    Caller MUST call cdpmod.clear_element_tag(cdp, res.get('nonce')) in a finally block.
    """
    # Clear any stale lingering menu before opening a fresh one
    if _is_context_menu_open(cdp):
        dismiss_context_menu(cdp)

    nonce = cdpmod.tag_element_by_js(
        cdp, f"[...document.querySelectorAll('.messageMessageListlist .messageMessageBoxmessageBox')][{int(box_idx)}]"
    )
    if not nonce:
        diag = cdpmod.capture_failure_diag(cdp, "target_message_box_disappeared", hint={"box_idx": int(box_idx)})
        return {"ok": False, "error": "target_message_box_disappeared", "nonce": None, **diag}

    scrolled = cdp.eval_js(f"""(() => {{
        const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
        if (!box) return false;
        const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
        area.scrollIntoView({{block: 'center', inline: 'nearest'}});
        return true;
    }})()""")
    if not scrolled:
        cdpmod.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_scroll_failed", "nonce": None}
    time.sleep(0.28)

    area_pt = cdp.eval_js(f"""(() => {{
        const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
        if (!box) return null;
        const area = box.querySelector('.MessageBoxContentactiveClickArea') || box;
        const r = area.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return null;
        const cx = Math.max(r.left + 12, Math.min(r.right - 12, r.x + r.width / 2));
        const cy = Math.max(120, Math.min(600, r.y + r.height / 2));
        return {{x: +(cx.toFixed(1)), y: +(cy.toFixed(1))}};
    }})()""")
    if not area_pt:
        diag = cdpmod.capture_failure_diag(cdp, "target_message_area_not_visible", hint={"box_idx": int(box_idx)})
        cdpmod.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "target_message_area_not_visible", "nonce": None, **diag}

    cdp.bring_to_front()
    time.sleep(0.06)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": area_pt["x"], "y": area_pt["y"]})
    time.sleep(0.05)
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})
    time.sleep(0.04)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": area_pt["x"], "y": area_pt["y"], "button": "right", "clickCount": 1})

    menu = None
    dl = time.time() + 1.8
    while time.time() < dl:
        time.sleep(0.10)
        menu = _read_open_context_menu(cdp)
        if menu and (menu.get("buttons") or menu.get("emojis")):
            break

    if not menu:
        diag = cdpmod.capture_failure_diag(cdp, "message_context_menu_not_found", hint={"box_idx": int(box_idx)})
        dismiss_context_menu(cdp)
        cdpmod.clear_element_tag(cdp, nonce)
        return {"ok": False, "error": "message_context_menu_not_found", "nonce": None, **diag}

    return {
        "ok": True,
        "nonce": nonce,
        "buttons": menu.get("buttons") or [],
        "emojis": menu.get("emojis") or [],
        "toggle_button": menu.get("toggle_button"),
    }


def _read_open_context_menu(cdp: Any) -> Optional[Dict[str, Any]]:
    """Read buttons, quick-reply emoji cells, and expand toggle inside .MessageOperatePopWindowwrapper."""
    return cdp.eval_js("""(() => {
        const pop = document.querySelector('.MessageOperatePopWindowwrapper');
        if (!pop) return null;
        const pr = pop.getBoundingClientRect();
        if (pr.width <= 10 || pr.height <= 10) return null;
        const btnEls = [...pop.querySelectorAll('.MessageOperatePopBodybuttonItem')];
        const buttons = btnEls.map((el, idx) => {
            const r = el.getBoundingClientRect();
            return {
                idx,
                label: (el.innerText || '').trim(),
                x: +(r.x + r.width / 2).toFixed(1),
                y: +(r.y + r.height / 2).toFixed(1),
                visible: r.width > 4 && r.height > 4,
            };
        }).filter(b => b.label && b.visible);

        // Live-verified Douyin /chat emoji quick-reply bar:
        // .PopBodyEmojiQuickReplycollapsedRow -> .PopBodyEmojiQuickReplyemojiCell -> img.PopBodyEmojiQuickReplyemojiImg[title="[微笑]"]
        let emojiNodes = [...pop.querySelectorAll('.PopBodyEmojiQuickReplyemojiCell')];
        if (!emojiNodes.length) {
            emojiNodes = [...pop.querySelectorAll('img.PopBodyEmojiQuickReplyemojiImg, [class*="PopBodyEmojiQuickReply"] img, [class*="emoji"] img, [class*="Emoji"] img, [class*="reaction"] img, [class*="emojiItem"], [class*="EmojiItem"]')];
        }
        const emojis = [];
        const seenXY = new Set();
        emojiNodes.forEach((el, idx) => {
            const r = el.getBoundingClientRect();
            if (r.width < 10 || r.height < 10) return;
            const key = Math.round(r.x) + ',' + Math.round(r.y);
            if (seenXY.has(key)) return;
            seenXY.add(key);
            const img = el.tagName === 'IMG' ? el : el.querySelector('img.PopBodyEmojiQuickReplyemojiImg, img');
            const title = (img && img.getAttribute('title')) || el.getAttribute('title') || '';
            const alt = (img && img.getAttribute('alt')) || '';
            const label = (title || el.getAttribute('aria-label') || alt || (el.innerText || '').trim() || '').trim();
            emojis.push({
                idx,
                label,
                alt,
                title,
                x: +(r.x + r.width / 2).toFixed(1),
                y: +(r.y + r.height / 2).toFixed(1),
            });
        });

        let toggleButton = null;
        const tog = pop.querySelector('.PopBodyEmojiQuickReplytoggleButton');
        if (tog) {
            const tr = tog.getBoundingClientRect();
            if (tr.width > 6 && tr.height > 6) {
                toggleButton = {x: +(tr.x + tr.width / 2).toFixed(1), y: +(tr.y + tr.height / 2).toFixed(1)};
            }
        }
        return {buttons, emojis, toggle_button: toggleButton};
    })()""")


def react_to_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str,
    emoji_query: str,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    React with an emoji to a specific message via right-click context menu
    (.PopBodyEmojiQuickReplycollapsedRow -> .PopBodyEmojiQuickReplyemojiCell, expanding via
    .PopBodyEmojiQuickReplytoggleButton if needed).
    Default dry_run=True verifies target & emoji availability and dismisses cleanly with Escape.
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], target_query)
    if not target:
        return {
            "ok": False,
            "error": f"react_target_not_found:{target_query}",
            "checked_messages": len(collected["messages"]),
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {"ok": False, "error": menu.get("error") or "context_menu_failed", "target": target}
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        emojis = menu.get("emojis") or []
        button_labels = [b["label"] for b in (menu.get("buttons") or [])]
        toggle_btn = menu.get("toggle_button")
        expanded_picker = False

        if not emojis and not toggle_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": False,
                "error": "chat_emoji_reaction_not_supported_in_menu",
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_sender": target.get("sender") or "",
            }

        picked = select_emoji_reaction_candidate(emojis, emoji_query)
        # If not in the 5-emoji collapsed row, expand full emoji picker via .PopBodyEmojiQuickReplytoggleButton
        # (Expanding the picker is read-only and does not send any reaction.)
        if not picked and toggle_btn:
            if hasattr(cdp, "human_click"):
                cdp.human_click(toggle_btn["x"], toggle_btn["y"])
            else:
                cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": toggle_btn["x"], "y": toggle_btn["y"], "button": "left", "clickCount": 1})
                cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": toggle_btn["x"], "y": toggle_btn["y"], "button": "left", "clickCount": 1})
            time.sleep(0.30)
            expanded_menu = _read_open_context_menu(cdp) or {}
            if expanded_menu.get("emojis"):
                emojis = expanded_menu["emojis"]
                expanded_picker = True
                picked = select_emoji_reaction_candidate(emojis, emoji_query)

        if not picked:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "supported": True,
                "expanded_picker": expanded_picker,
                "error": f"emoji_reaction_not_found:{emoji_query}",
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:40]],
                "target_msg_id": target.get("msg_id") or "",
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "supported": True,
                "dry_run": True,
                "reacted": False,
                "expanded_picker": expanded_picker,
                "target_msg_id": target.get("msg_id") or "",
                "target_sender": target.get("sender") or "",
                "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
                "available_emojis": [e.get("label") or e.get("alt") or e.get("title") for e in emojis[:20]],
            }

        try:
            cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
            cdp.events.clear()
        except Exception:
            pass

        if hasattr(cdp, "human_click"):
            cdp.human_click(picked["x"], picked["y"])
        else:
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": picked["x"], "y": picked["y"], "button": "left", "clickCount": 1})
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": picked["x"], "y": picked["y"], "button": "left", "clickCount": 1})

        cdp.pump_events(1.5)
        react_xhrs = []
        batch, cdp.events = cdp.events, []
        for ev in batch:
            if ev.get("method") == "Network.responseReceived":
                resp = ev["params"].get("response", {})
                u = resp.get("url", "")
                if any(k in u for k in ("property", "reaction", "emoji", "/im/", "im_api")):
                    react_xhrs.append({"status": resp.get("status"), "url": u.split("?")[0][-70:]})

        # Check menu closed cleanly and check reaction badge on tagged message box
        post = cdp.eval_js(f"""(() => {{
            const pop = document.querySelector('.MessageOperatePopWindowwrapper');
            const menuOpen = Boolean(pop && pop.getBoundingClientRect().width > 10);
            const box = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
            const hasBadge = Boolean(box && box.querySelector('[class*="property"], [class*="Property"], [class*="reaction"], [class*="Reaction"], [class*="emojiLike"], [class*="EmojiReply"]'));
            return {{menu_open: menuOpen, has_reaction_badge: hasBadge}};
        }})()""") or {}

        http_ok = any(x.get("status") == 200 for x in react_xhrs) if react_xhrs else None
        verified = bool((not post.get("menu_open")) and (post.get("has_reaction_badge") or http_ok is True or http_ok is None))
        return {
            "ok": verified,
            "supported": True,
            "dry_run": False,
            "reacted": True,
            "verified": verified,
            "expanded_picker": expanded_picker,
            "target_msg_id": target.get("msg_id") or "",
            "target_sender": target.get("sender") or "",
            "matched_emoji": picked.get("label") or picked.get("alt") or emoji_query,
            "has_reaction_badge": bool(post.get("has_reaction_badge")),
            "react_xhrs": react_xhrs[:6],
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        cdpmod.clear_element_tag(cdp, nonce)


def recall_message_in_open_chat(
    cdp: Any,
    chat_name: str,
    target_query: str = "last_me",
    dry_run: bool = True,
) -> Dict[str, Any]:
    """
    Recall one of OUR OWN messages (is_from_me == True) via right-click -> "撤回".
    Hard-refuses recalling any message not sent by self.
    Default dry_run=True checks "撤回" availability and dismisses cleanly with Escape.
    """
    collected = collect_chat_messages(cdp, chat_name, limit=30)
    if not collected.get("ok"):
        return {"ok": False, "error": collected.get("error") or "cannot_read_messages"}

    target = select_quote_message_candidate(collected["messages"], target_query)
    if not target:
        return {
            "ok": False,
            "error": f"recall_target_not_found:{target_query}",
            "checked_messages": len(collected["messages"]),
        }

    # STRICT OWNERSHIP GUARD: never recall another user's message
    if not target.get("is_from_me"):
        return {
            "ok": False,
            "error": "cannot_recall_other_users_message",
            "target_msg_id": target.get("msg_id") or "",
            "target_sender": target.get("sender") or "",
            "is_from_me": False,
        }

    menu = open_message_context_menu(cdp, int(target["box_idx"]))
    if not menu.get("ok"):
        out = {"ok": False, "error": menu.get("error") or "context_menu_failed", "target_msg_id": target.get("msg_id") or ""}
        for k in ("diag_screenshot", "diag_bytes", "diag_hint"):
            if k in menu:
                out[k] = menu[k]
        return out

    nonce = menu.get("nonce")
    try:
        buttons = menu.get("buttons") or []
        button_labels = [b["label"] for b in buttons]
        recall_btn = next((b for b in buttons if b["label"] == "撤回"), None)
        if not recall_btn:
            dismiss_context_menu(cdp)
            return {
                "ok": False,
                "error": "recall_option_not_available_maybe_expired",
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_text": str(target.get("text") or "")[:80],
            }

        if dry_run:
            dismiss_context_menu(cdp)
            return {
                "ok": True,
                "dry_run": True,
                "recalled": False,
                "recall_available": True,
                "available_menu_items": button_labels,
                "target_msg_id": target.get("msg_id") or "",
                "target_text": str(target.get("text") or "")[:80],
            }

        try:
            cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
            cdp.events.clear()
        except Exception:
            pass

        if hasattr(cdp, "human_click"):
            cdp.human_click(recall_btn["x"], recall_btn["y"])
        else:
            cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": recall_btn["x"], "y": recall_btn["y"], "button": "left", "clickCount": 1})
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": recall_btn["x"], "y": recall_btn["y"], "button": "left", "clickCount": 1})

        # Handle optional confirmation dialog if Douyin asks to confirm recall
        time.sleep(0.35)
        confirm_pt = cdp.eval_js("""(() => {
            const modals = [...document.querySelectorAll('[role="dialog"], .semi-modal, [class*="modal"], [class*="Modal"]')];
            for (const m of modals) {
                const mr = m.getBoundingClientRect();
                if (mr.width < 100 || mr.height < 60) continue;
                if (!/撤回/.test(m.innerText || '')) continue;
                const btns = [...m.querySelectorAll('button, [role="button"]')];
                const okBtn = btns.find(b => /^(确定|确认|撤回)$/.test((b.innerText || '').trim()));
                if (okBtn) {
                    const r = okBtn.getBoundingClientRect();
                    if (r.width > 10 && r.height > 10) {
                        return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
                    }
                }
            }
            return null;
        })()""")
        confirm_clicked = False
        if confirm_pt:
            if hasattr(cdp, "human_click"):
                cdp.human_click(confirm_pt["x"], confirm_pt["y"])
            else:
                cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": confirm_pt["x"], "y": confirm_pt["y"], "button": "left", "clickCount": 1})
                cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": confirm_pt["x"], "y": confirm_pt["y"], "button": "left", "clickCount": 1})
            confirm_clicked = True

        # Verify removal / recall notice in DOM & XHR
        target_mid = str(target.get("msg_id") or "")
        target_text = str(target.get("text") or "").strip()
        removed = False
        recall_notice_seen = False
        dl = time.time() + 3.0
        while time.time() < dl:
            cdp.pump_events(0.35)
            after_col = collect_chat_messages(cdp, chat_name, limit=30)
            after_msgs = after_col.get("messages") or [] if after_col.get("ok") else []
            if target_mid:
                still_there = any(
                    str(m.get("msg_id") or "") == target_mid
                    and "撤回了一条消息" not in str(m.get("text") or "")
                    and (not target_text or str(m.get("text") or "").strip() == target_text)
                    for m in after_msgs
                )
            else:
                still_there = any(
                    m.get("is_from_me") and target_text and str(m.get("text") or "").strip() == target_text
                    for m in after_msgs
                )
            recall_notice_seen = bool(cdp.eval_js("""(() => {
                const list = document.querySelector('.messageMessageListlist');
                return Boolean(list && /撤回了一条消息/.test(list.innerText || ''));
            })()"""))
            if not still_there or recall_notice_seen:
                removed = True
                break

        recall_xhrs = []
        batch, cdp.events = cdp.events, []
        for ev in batch:
            if ev.get("method") == "Network.responseReceived":
                resp = ev["params"].get("response", {})
                u = resp.get("url", "")
                if any(k in u for k in ("recall", "message/recall", "/im/", "im_api")):
                    recall_xhrs.append({"status": resp.get("status"), "url": u.split("?")[0][-70:]})

        return {
            "ok": removed,
            "dry_run": False,
            "recalled": True,
            "verified": removed,
            "recall_notice_seen": recall_notice_seen,
            "confirm_clicked": confirm_clicked,
            "target_msg_id": target_mid,
            "target_text": target_text[:80],
            "recall_xhrs": recall_xhrs[:6],
        }
    finally:
        if _is_context_menu_open(cdp):
            dismiss_context_menu(cdp)
        cdpmod.clear_element_tag(cdp, nonce)


# ---------------------------------------------------------------------------
# Initiate DM from User Profile (Strict Dual-Tab Isolation)
# ---------------------------------------------------------------------------

def locate_profile_dm_button(cdp_work: Any) -> Dict[str, Any]:
    """
    Locate the '私信' button on a Douyin user profile page (/user/<sec_uid>).
    Live-verified selector: button.semi-button-secondary with text '私信' (opens in-page [data-e2e="im-dialog"]).
    """
    res = cdp_work.eval_js("""(() => {
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        const isVisibleDmBtn = (el) => {
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
            const t = (el.innerText || '').trim();
            if (t !== '私信' && t !== '发私信') return false;
            const r = el.getBoundingClientRect();
            return r.width >= 36 && r.height >= 22 && r.top >= 72 && r.top < vh && r.left >= 0 && r.right <= vw;
        };
        // Primary live-verified selector: button.semi-button-secondary
        let cands = [...document.querySelectorAll('button.semi-button-secondary')].filter(isVisibleDmBtn);
        if (!cands.length) {
            cands = [...document.querySelectorAll('button, a, [role="button"], div, span')].filter(isVisibleDmBtn);
        }
        if (!cands.length) return {found: false};
        cands.sort((a, b) => {
            const score = (el) => (el.tagName === 'BUTTON' || el.tagName === 'A' ? 0 : 1) * 100 + el.children.length;
            return score(a) - score(b);
        });
        const el = cands[0];
        const r = el.getBoundingClientRect();
        const a = el.closest('a');
        const pk = Object.keys(el).find(k => k.startsWith('__reactProps'));
        const hasOnClick = Boolean(pk && el[pk] && typeof el[pk].onClick === 'function');
        const hydrated = Boolean(hasOnClick || (document.readyState === 'complete' && Boolean((document.title || '').trim())));
        return {
            found: true,
            hydrated,
            has_onclick: hasOnClick,
            text: (el.innerText || '').trim(),
            tag: el.tagName,
            href: a ? (a.getAttribute('href') || '') : '',
            target_attr: a ? (a.getAttribute('target') || '') : '',
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
            rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
        };
    })()""") or {"found": False}
    return res


def inspect_inline_dm_drawer(cdp_work: Any) -> Dict[str, Any]:
    """
    Check if clicking '私信' opened Douyin's in-page [data-e2e="im-dialog"] modal (or inline IM drawer)
    without leaving the profile URL.
    """
    return cdp_work.eval_js("""(() => {
        const dialog = document.querySelector('[data-e2e="im-dialog"]');
        if (dialog) {
            const r = dialog.getBoundingClientRect();
            if (r.width > 120 && r.height > 80) {
                const header = dialog.querySelector('[class*="header"], [class*="Header"], [class*="title"], [class*="Title"]');
                return {
                    open: true,
                    kind: 'im_dialog',
                    dialog_title: header ? Array.from(String(header.innerText || '').trim()).slice(0, 60).join('') : '',
                    has_composer: Boolean(dialog.querySelector('.messageEditorinputArea[contenteditable="true"], [contenteditable="true"], textarea')),
                    has_msg_list: Boolean(dialog.querySelector('.messageMessageListlist, [class*="messageList"], [class*="MessageList"]')),
                    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                };
            }
        }
        const box = document.querySelector('.messageEditorinputArea[contenteditable="true"], [class*="im-panel"], [class*="ImPanel"], [class*="chatPanel"], [class*="ChatPanel"], .messageMessageListlist');
        if (!box) return {open: false, kind: ''};
        const r = box.getBoundingClientRect();
        return {
            open: r.width > 120 && r.height > 20,
            kind: 'inline_drawer',
            has_composer: Boolean(document.querySelector('.messageEditorinputArea[contenteditable="true"]')),
            has_msg_list: Boolean(document.querySelector('.messageMessageListlist')),
        };
    })()""") or {"open": False, "kind": ""}
