#!/usr/bin/env python3
"""
douyin_bot.features.chat.helpers — Pure offline-testable helpers & CDP call adapters for /chat.

Zero CSS Modules hard-locks, zero Draft.js hard-locks, zero eval_js(f"...").
"""
from __future__ import annotations

import datetime as _dt
import os
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, guards

SAFE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_SCROLL_UP_STEPS = 10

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
# Safe CDP Helpers (Zero eval_js(f"..."), Mock-Friendly)
# ---------------------------------------------------------------------------

def call_js_file(cdp: Any, js_name: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    """Invoke a packaged JS asset under douyin_bot/js/ via structured JSON arguments."""
    fn = getattr(cdp, "call_js_file", None)
    if callable(fn):
        return fn(js_name, args=args or {}, timeout=timeout)
    call_fn = getattr(cdp, "call_js_fn", None)
    if callable(call_fn):
        src = cdp_rt.load_js_fn(js_name)
        return call_fn(src, args=args or {}, timeout=timeout)
    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        return eval_fn(js_name)
    return None


def call_js_fn(cdp: Any, fn_decl: str, args: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Any:
    """Invoke a JS function declaration with structured JSON arguments (no f-string interpolation)."""
    fn = getattr(cdp, "call_js_fn", None)
    if callable(fn):
        return fn(fn_decl, args=args, timeout=timeout)
    eval_fn = getattr(cdp, "eval_js", None)
    if callable(eval_fn):
        return eval_fn(fn_decl)
    return None


def click_point(cdp: Any, x: float, y: float, *, human: bool = True) -> None:
    """Left-click a viewport point using human_click when available, else raw Input.dispatchMouseEvent."""
    fx, fy = float(x), float(y)
    if human and hasattr(cdp, "human_click") and callable(cdp.human_click):
        cdp.human_click(fx, fy)
        return
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx, "y": fy})
    time.sleep(0.03)
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": fx, "y": fy, "button": "left", "clickCount": 1})
    time.sleep(0.03)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": fx, "y": fy, "button": "left", "clickCount": 1})


def human_move_and_click(cdp: Any, x: float, y: float) -> None:
    """Jittered two-step mouse approach + click."""
    jx = max(0.0, float(x) + random.uniform(-2.2, 2.2))
    jy = max(0.0, float(y) + random.uniform(-1.8, 1.8))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, jx - 12.0), "y": max(0.0, jy - 8.0)})
    time.sleep(random.uniform(0.04, 0.10))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jx, "y": jy})
    time.sleep(random.uniform(0.05, 0.11))
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": jx, "y": jy, "button": "left", "clickCount": 1})
    time.sleep(random.uniform(0.04, 0.09))
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": jx, "y": jy, "button": "left", "clickCount": 1})


def drain_network_tap(tap: Any, cdp: Any) -> int:
    """
    Drain CDPNetworkTap safely on both real CDPClient and unittest mocks whose
    auto-generated drain_events() does not pop cdp.events.
    """
    count = int(tap.drain(cdp) or 0)
    raw_events = getattr(cdp, "events", None)
    if isinstance(raw_events, list) and raw_events:
        batch = list(raw_events)
        raw_events.clear()
        for ev in batch:
            count += int(tap._process_event(cdp, ev) or 0)
    return count


# ---------------------------------------------------------------------------
# Pure Helpers (Testable Offline)
# ---------------------------------------------------------------------------

def normalize_inbox_conversation(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Normalize one inbox conversation row extracted from /chat or IM drawer DOM.
    Ensures:
      - Real numeric `unread` comes ONLY from explicit unread badges / Fiber unreadCount (never 🔥 streak).
      - `muted_unread` is an explicit boolean from muted unread dot or Fiber isMuted+unreadCount.
      - `heat_days` (🔥 streak counter) is separated cleanly as positive int.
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
    if row.get("has_fail_icon") is True:
        out["has_fail_icon"] = True
    return out


def build_share_work_info(parsed_content: Any) -> Optional[Dict[str, Any]]:
    """Parse Douyin IM share-aweme message JSON (type 77) into structured work info."""
    return endpoints.parse_share_work_content(parsed_content)


def extract_urls_from_text(text: str) -> List[Dict[str, Any]]:
    """Extract Douyin work URLs / aweme_ids mentioned in plain chat text."""
    if not text:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for m in re.finditer(r"https?://(?:www\.|m\.)?douyin\.com/(video|note|slides|article)/(\d{15,22})", text):
        raw_kind = m.group(1)
        kind = "note" if raw_kind in ("note", "slides") else raw_kind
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
    if ":" in q or "：" in q:
        sep = "：" if "：" in q else ":"
        s_part, t_part = q.split(sep, 1)
        sp = s_part.strip().lower()
        tp = t_part.strip().lower()
        if sp and tp:
            for m in reversed(messages):
                sender = str(m.get("sender") or "").lower()
                hay = (
                    str(m.get("text") or "")
                    + " "
                    + str((m.get("share") or {}).get("title") or "")
                    + " "
                    + str((m.get("share") or {}).get("author") or "")
                ).lower()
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
    Evaluate one chat-history scroll-up step.
    Handles Chromium flex-direction: column-reverse (scrollTop moves negatively toward -(scrollHeight - clientHeight))
    as well as standard vertical containers (scrollTop moves toward 0).
    """
    b0 = max(0, int(boxes_before))
    b1 = max(0, int(boxes_after))
    loaded_more = b1 > b0
    moved = abs(float(top_after) - float(top_before)) >= 2.0
    max_span = max(0.0, float(scroll_height_after) - float(client_height_after))
    if is_column_reverse:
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

    alias_tokens = {q_norm, q_raw.lower()}
    for grp in EMOJI_ALIAS_GROUPS:
        grp_low = {g.lower() for g in grp}
        if q_norm in grp_low or q_raw.lower() in grp_low:
            alias_tokens.update(grp_low)

    def _item_tokens(it: Dict[str, Any]) -> List[str]:
        vals: List[str] = []
        for k in ("label", "name", "alt", "title", "emoji", "aria_label"):
            v = str(it.get(k) or "").strip()
            if v:
                vals.append(v.lower())
                vals.append(_strip_emoji_brackets(v))
        return [v for v in vals if v]

    for it in items:
        toks = _item_tokens(it)
        if q_norm in toks or q_raw.lower() in toks:
            return it
    for it in items:
        toks = set(_item_tokens(it))
        if toks & alias_tokens:
            return it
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
        if cdp_rt.is_chat_url(s):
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
        if 1_000_000_000 <= val <= 4_102_444_800:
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
            m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
            if m:
                if not m.group(3):
                    return f"{m.group(1)} {m.group(2)}"
                try:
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
        DOM separator timestamp as fallback.
    """
    all_items = list(raw_items or [])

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

    effective_is_group = bool(
        is_group
        or len(distinct_other_sids) >= 2
        or len(distinct_other_dom_names) >= 2
    )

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
                    sender = f"user:{sid}" if sid else "unknown"
                else:
                    sender = chat_name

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


def evaluate_chat_send_gates(
    chat: str,
    send_flag: bool,
    text: str = "",
    *,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Evaluate all 3 chat write gates (--send, send.env allow switch, allowed_chats whitelist)
    plus sensitive content patterns. Shared by reply/say, chat-react, chat-recall, and share_note.
    """
    env_file = Path(send_env_file) if send_env_file is not None else config.SEND_ENV_FILE
    env = config.load_send_env(env_file)
    blocked_by: List[str] = []
    if not send_flag:
        blocked_by.append("missing_--send_flag")
    if not config.is_send_allowed(env_file):
        blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    if text:
        hit = guards.check_sensitive_text(text, send_env_file=env_file)
        if hit:
            blocked_by.append(hit)
    last_sec = None
    with db.open_db(db_path) as con:
        allowed = con.execute(
            "SELECT 1 FROM allowed_chats WHERE chat_name IN (?, '*')",
            (chat,),
        ).fetchone()
        if not allowed:
            blocked_by.append(f"chat_not_in_whitelist:{chat}")
        row = con.execute(
            "SELECT CAST((julianday('now') - julianday(MAX(sent_at))) * 86400 AS INT) s FROM send_log"
        ).fetchone()
        last_sec = row["s"] if row else None
    return {"blocked_by": blocked_by, "env": env, "last_sec": last_sec}


__all__ = [
    "SAFE_IMAGE_EXTS",
    "MAX_IMAGE_BYTES",
    "MAX_SCROLL_UP_STEPS",
    "EMOJI_ALIAS_GROUPS",
    "call_js_file",
    "call_js_fn",
    "click_point",
    "human_move_and_click",
    "drain_network_tap",
    "normalize_inbox_conversation",
    "build_share_work_info",
    "extract_urls_from_text",
    "select_mention_candidate",
    "select_quote_message_candidate",
    "validate_local_image",
    "clamp_scroll_up_steps",
    "evaluate_scroll_up_progress",
    "select_emoji_reaction_candidate",
    "normalize_dm_profile_url",
    "format_chat_timestamp",
    "resolve_chat_messages",
    "evaluate_chat_send_gates",
]
