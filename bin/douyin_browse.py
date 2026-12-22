#!/opt/seestars/venv/bin/python
"""
douyin_browse.py — 抖音网页版浏览发现、热榜、用户搜索、主页多 Tab、通知与关注模块
（挂载到 douyin-ctl.py: feed / hotboard / profile / search / notifications / follow / engage）

设计原则：
  1. 模拟真人自然刷抖音逻辑：不设僵硬配额墙，靠单页复用、自然节奏停顿、拟人滚动和精准锚点一次成功。
  2. 强制走 work Tab，绝不动 chat Tab；遇验证码/登录失效立即熔断（退出码 3），绝不硬闯。
  3. 写操作（follow / engage）默认 dry-run，必须 --send + --task-id + SEESTARS_ALLOW_SEND=1，
     先读态再操作（绝不盲目 toggle），接入 SQLite 幂等账本与 XHR/DOM 双验真。
  4. 全部输出紧凑结构化 JSON，省 Token、免截图试错。
"""
from __future__ import annotations

import argparse
import base64
import json
import math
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

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402
import douyin_react as dr  # noqa: E402

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE

POST_LIST_URL_RE = re.compile(r"/aweme/v1/web/aweme/post/")
FAVORITE_LIST_URL_RE = re.compile(r"/aweme/v1/web/aweme/favorite/")
COLLECTION_LIST_URL_RE = re.compile(
    r"/aweme/v1/web/aweme/listcollection/|/aweme/v1/web/collects/"
)
USER_PROFILE_SELF_URL_RE = re.compile(r"/aweme/v1/web/user/profile/self/")
USER_PROFILE_OTHER_URL_RE = re.compile(r"/aweme/v1/web/user/profile/other/")
USER_PROFILE_URL_RE = re.compile(r"/aweme/v1/web/user/profile/(?:other|self)/")
SEARCH_URL_RE = re.compile(
    r"/aweme/v1/web/(?:general/search/(?:single|stream)|search/item)/"
)
USER_SEARCH_URL_RE = re.compile(r"/aweme/v1/web/discover/search/")
NOTIFICATIONS_URL_RE = re.compile(
    r"/aweme/v1/web/(?:notice|im/notice|social/notice)/?(?:\?|$)"
)
FOLLOW_COMMIT_URL_RE = re.compile(r"/aweme/v1/web/commit/follow/user/?(?:\?|$)")
HOT_SEARCH_LIST_URL_RE = re.compile(r"/aweme/v1/web/hot/search/list/?(?:\?|$)")

HOTBOARD_URL = "https://www.douyin.com/hot"
BROWSE_MAX_ITEMS = 12
DWELL_MIN_FLOOR = 0.5
DWELL_MAX_CEIL = 15.0
DEFAULT_BROWSE_DWELL = "1.8,4.0"
DEFAULT_BROWSE_TIMEOUT = 90.0
DEFAULT_BROWSE_HEARTBEAT = 5.0
DEFAULT_HOTBOARD_LIMIT = 20
HOTBOARD_MAX_LIMIT = 60
DEFAULT_HOTBOARD_TIMEOUT = 25.0
DEFAULT_HOTBOARD_HEARTBEAT = 5.0

HOTBOARD_LABEL_MAP: Dict[int, str] = {
    0: "",
    1: "新",
    2: "荐",
    3: "热",
    4: "爆",
    5: "首发",
    8: "独家",
    9: "辟谣",
    16: "挑战",
    17: "热点",
}

PRIVATE_TAB_MSG_RE = re.compile(
    r"私密|隐藏|不可见|仅自己可见|未公开|没有权限|隐私设置|暂不可见|无法查看",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Pure Parsers & State Machines (Offline Testable)
# ---------------------------------------------------------------------------


def normalize_profile_url(raw_target: str) -> str:
    s = (raw_target or "").strip()
    if not s or s.lower() == "self":
        return "https://www.douyin.com/user/self"
    if s.startswith(("http://", "https://")):
        if cdpmod.is_chat_url(s):
            raise ValueError("refuse_chat_url_for_profile")
        return s
    if s.startswith("/user/"):
        return f"https://www.douyin.com{s}"
    return f"https://www.douyin.com/user/{s}"


def extract_sec_uid_from_url(url: str) -> Optional[str]:
    if not url:
        return None
    m = re.search(r"/user/([^/?#]+)", url)
    if not m:
        return None
    uid = urllib.parse.unquote(m.group(1)).strip()
    if not uid or uid.lower() == "self":
        return None
    return uid


def normalize_follow_target(raw_target: str) -> Tuple[str, str]:
    """
    Validate and normalize a follow/unfollow target (sec_uid or /user/<sec_uid> URL).
    Returns (canonical_profile_url, sec_uid). Raises ValueError on self, /chat, or invalid input.
    """
    s = (raw_target or "").strip()
    if not s:
        raise ValueError("empty_follow_target")
    if s.lower() == "self":
        raise ValueError("refuse_self_for_follow")
    if s.startswith(("http://", "https://")):
        if cdpmod.is_chat_url(s):
            raise ValueError("refuse_chat_url_for_follow")
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if not (host == "douyin.com" or host.endswith(".douyin.com")):
            raise ValueError(f"non_douyin_url:{s}")
        sec_uid = extract_sec_uid_from_url(s)
        if not sec_uid:
            raise ValueError(f"cannot_extract_sec_uid:{s}")
        return f"https://www.douyin.com/user/{sec_uid}", sec_uid
    if s.startswith("/user/"):
        sec_uid = extract_sec_uid_from_url(s)
        if not sec_uid:
            raise ValueError(f"cannot_extract_sec_uid:{s}")
        return f"https://www.douyin.com/user/{sec_uid}", sec_uid
    if "/" in s or " " in s or len(s) < 6:
        raise ValueError(f"invalid_sec_uid:{s}")
    return f"https://www.douyin.com/user/{s}", s


def normalize_follow_status_int(
    follow_status: Any,
    follower_status: Any = None,
) -> Optional[int]:
    """Normalize Douyin follow_status + follower_status into 0 (not following), 1 (following), 2 (mutual)."""
    try:
        fs = int(follow_status) if follow_status is not None else None
    except (TypeError, ValueError):
        return None
    try:
        flr = int(follower_status) if follower_status is not None else None
    except (TypeError, ValueError):
        flr = None
    if fs == 2 or (fs == 1 and flr == 1):
        return 2
    if fs in (0, 1):
        return fs
    return None


def follow_status_to_label(
    follow_status: Any,
    follower_status: Any = None,
    is_self: bool = False,
) -> str:
    if is_self:
        return "自己"
    norm = normalize_follow_status_int(follow_status, follower_status)
    if norm == 2:
        return "互相关注"
    if norm == 1:
        return "已关注"
    if norm == 0:
        return "未关注"
    return "未知"


def compute_user_exact_match(
    query: str,
    unique_id: str = "",
    short_id: str = "",
    nickname: str = "",
) -> Tuple[bool, Optional[str]]:
    """
    Case-insensitive exact match check against unique_id (抖音号), short_id, or nickname.
    Priority: unique_id -> short_id -> nickname.
    """
    q = (query or "").strip().lower()
    if not q:
        return False, None
    if unique_id and unique_id.strip().lower() == q:
        return True, "unique_id"
    if short_id and short_id.strip().lower() == q:
        return True, "short_id"
    if nickname and nickname.strip().lower() == q:
        return True, "nickname"
    return False, None


def parse_user_item_dict(raw: Dict[str, Any], query: str = "") -> Optional[Dict[str, Any]]:
    """Parse a Douyin user dict (or wrapper with user_info) into structured search result."""
    if not isinstance(raw, dict):
        return None
    u = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else raw
    if not isinstance(u, dict):
        return None
    sec_uid = str(u.get("sec_uid") or "").strip()
    uid = str(u.get("uid") or "").strip()
    nickname = str(u.get("nickname") or "").strip()[:60]
    if not sec_uid and not uid and not nickname:
        return None
    unique_id = str(u.get("unique_id") or "").strip()
    short_id = str(u.get("short_id") or "").strip()
    verified = str(
        u.get("custom_verify")
        or u.get("enterprise_verify_reason")
        or u.get("verified")
        or ""
    ).strip()[:120]
    fs = normalize_follow_status_int(u.get("follow_status"), u.get("follower_status"))
    fl = follow_status_to_label(u.get("follow_status"), u.get("follower_status"))
    exact_match, exact_match_field = compute_user_exact_match(
        query, unique_id=unique_id, short_id=short_id, nickname=nickname
    )
    is_private = (
        bool(u.get("secret"))
        if u.get("secret") is not None
        else bool(u.get("is_private", False))
    )
    return {
        "nickname": nickname,
        "sec_uid": sec_uid,
        "unique_id": unique_id,
        "short_id": short_id,
        "uid": uid,
        "follower_count": u.get("follower_count"),
        "total_favorited": u.get("total_favorited"),
        "is_private": is_private,
        "signature": str(u.get("signature") or "").strip()[:200],
        "verified": verified,
        "follow_status": fs,
        "follow_label": fl,
        "profile_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else "",
        "exact_match": exact_match,
        "exact_match_field": exact_match_field,
    }


def extract_users_from_search_payloads(
    payloads: List[Dict[str, Any]],
    query: str = "",
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """
    Extract user items from both user-search (/discover/search/) payloads
    and embedded user cards inside general/video search payloads.
    """
    out: List[Dict[str, Any]] = []
    seen = set()

    def _add(candidate: Any) -> bool:
        item = parse_user_item_dict(candidate, query=query)
        if not item:
            return False
        dedup_key = item["sec_uid"] or item["uid"] or item["nickname"]
        if not dedup_key or dedup_key in seen:
            return False
        seen.add(dedup_key)
        out.append(item)
        return len(out) >= limit

    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        # 1. Top-level user_list (/aweme/v1/web/discover/search/)
        for entry in (pl.get("user_list") or []):
            if _add(entry):
                return out

        # 2. Embedded user cards inside data[] (general/stream search)
        for row in (pl.get("data") or []):
            if not isinstance(row, dict):
                continue
            for entry in (row.get("user_list") or []):
                if _add(entry):
                    return out
            if isinstance(row.get("user_info"), dict):
                if _add(row["user_info"]):
                    return out
            card_info = row.get("card_info")
            if isinstance(card_info, dict):
                for entry in (card_info.get("user_list") or []):
                    if _add(entry):
                        return out
                if isinstance(card_info.get("user_info"), dict):
                    if _add(card_info["user_info"]):
                        return out
            for sub in (row.get("sub_card_list") or []):
                if not isinstance(sub, dict):
                    continue
                for entry in (sub.get("user_list") or []):
                    if _add(entry):
                        return out
                sub_card = sub.get("card_info")
                if isinstance(sub_card, dict):
                    for entry in (sub_card.get("user_list") or []):
                        if _add(entry):
                            return out
                    if isinstance(sub_card.get("user_info"), dict):
                        if _add(sub_card["user_info"]):
                            return out
    return out


def parse_aweme_item_dict(ad: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ad, dict):
        return None
    aid = str(ad.get("aweme_id") or "").strip()
    if not re.fullmatch(r"\d{15,22}", aid):
        return None
    aweme_type = ad.get("aweme_type")
    if aweme_type == 163 or ad.get("article_info"):
        kind = "article"
    elif (aweme_type == 68) or bool(ad.get("images")):
        kind = "note"
    else:
        kind = "video"
    st = ad.get("statistics") or {}
    author_obj = ad.get("author") or {}
    return {
        "aweme_id": aid,
        "type": kind,
        "url": f"https://www.douyin.com/{kind}/{aid}",
        "title": str(ad.get("desc") or "").strip()[:160],
        "author": str(author_obj.get("nickname") or "").strip()[:60],
        "author_sec_uid": str(author_obj.get("sec_uid") or "").strip(),
        "author_unique_id": str(author_obj.get("unique_id") or "").strip(),
        "is_top": bool(ad.get("is_top")),
        "digg_count": st.get("digg_count"),
        "comment_count": st.get("comment_count"),
        "collect_count": st.get("collect_count"),
        "is_liked": (ad.get("user_digged") == 1) if ad.get("user_digged") is not None else None,
        "is_collected": (ad.get("collect_stat") == 1) if ad.get("collect_stat") is not None else None,
    }


def extract_works_from_post_payloads(payloads: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        items = pl.get("aweme_list") or pl.get("aweme_info_list") or []
        for ad in items:
            item = parse_aweme_item_dict(ad)
            if item and item["aweme_id"] not in seen:
                seen.add(item["aweme_id"])
                out.append(item)
                if len(out) >= limit:
                    return out
    return out


def extract_works_from_search_payloads(payloads: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        for row in (pl.get("data") or []):
            if not isinstance(row, dict):
                continue
            ad = row.get("aweme_info") or row.get("aweme") or (row if row.get("aweme_id") else None)
            if isinstance(ad, dict):
                item = parse_aweme_item_dict(ad)
                if item and item["aweme_id"] not in seen:
                    seen.add(item["aweme_id"])
                    out.append(item)
                    if len(out) >= limit:
                        return out
            # Nested mix/sub_card items
            for sub in (row.get("aweme_mix_info", {}).get("aweme_list") or []):
                item = parse_aweme_item_dict(sub)
                if item and item["aweme_id"] not in seen:
                    seen.add(item["aweme_id"])
                    out.append(item)
                    if len(out) >= limit:
                        return out
    return out


def extract_raw_profile_user(
    payloads: List[Dict[str, Any]],
    expected_sec_uid: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Find the most recent valid user object from profile detail XHR payloads.
    When expected_sec_uid is given (viewing another user), strictly prefer an exact sec_uid match
    and NEVER return a different user's sec_uid (prevents self-profile pollution).
    """
    exp = (expected_sec_uid or "").strip()
    fallback_without_uid: Optional[Dict[str, Any]] = None
    for pl in reversed(payloads or []):
        if not isinstance(pl, dict):
            continue
        u = pl.get("user") or pl.get("user_info")
        if not (isinstance(u, dict) and (u.get("nickname") or u.get("sec_uid") or u.get("uid"))):
            continue
        if exp:
            u_sec = str(u.get("sec_uid") or "").strip()
            if u_sec == exp:
                return u
            if not u_sec and fallback_without_uid is None:
                fallback_without_uid = u
        else:
            return u
    return fallback_without_uid


def compute_profile_work_counts(
    aweme_count: Any,
    public_aweme_count: Any = None,
) -> Tuple[Optional[int], Optional[int]]:
    """
    Compute (public_aweme_count, private_aweme_count) from total aweme_count and the exact
    integer parsed from /user/self top tab '作品 N'.
    """
    pub: Optional[int] = None
    if isinstance(public_aweme_count, int) and not isinstance(public_aweme_count, bool) and public_aweme_count >= 0:
        pub = public_aweme_count
    elif isinstance(public_aweme_count, str):
        m = re.search(r"(\d+)", public_aweme_count.replace(",", ""))
        if m and not re.search(r"[万wW亿]", public_aweme_count):
            pub = int(m.group(1))

    priv: Optional[int] = None
    if pub is not None and isinstance(aweme_count, int) and not isinstance(aweme_count, bool):
        priv = max(0, aweme_count - pub)
    return pub, priv


def _dedupe_location_parts(raw_parts: List[str]) -> List[str]:
    """Split and deduplicate location segments (avoiding duplicates like '北京·北京' or '北京市·北京')."""
    out: List[str] = []
    seen: set = set()
    for raw in raw_parts or []:
        for seg in re.split(r"[·•/\s]+", str(raw or "").strip()):
            p = seg.strip()
            if not p or p in ("暂不设置", "不展示", "隐藏"):
                continue
            norm = re.sub(r"[省市]$", "", p) if len(p) >= 2 else p
            if norm in seen:
                continue
            seen.add(norm)
            out.append(p)
    return out


def extract_profile_location_fields(
    user: Optional[Dict[str, Any]],
    dom_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """
    Extract ip_location, location, province, city, district from profile XHR + DOM fallback.
    On /user/profile/self/, Douyin omits ip_location and populates location/province/city/district
    instead; derive a clean, duplicate-free ip_location fallback (e.g. '北京·海淀', never '北京·北京').
    """
    u = user if isinstance(user, dict) else {}
    dom = dom_profile if isinstance(dom_profile, dict) else {}

    ip_location = str(u.get("ip_location") or dom.get("ip_location") or "").strip()[:40]
    location = str(u.get("location") or dom.get("location") or "").strip()[:40]
    province = str(u.get("province") or "").strip()[:30]
    city = str(u.get("city") or "").strip()[:30]
    district = str(u.get("district") or "").strip()[:30]

    if not ip_location:
        geo_parts = _dedupe_location_parts([province, city, district])
        loc_parts = _dedupe_location_parts([location])
        if loc_parts and geo_parts and len(geo_parts) > len(loc_parts):
            geo_norms = {re.sub(r"[省市]$", "", y) if len(y) >= 2 else y for y in geo_parts}
            loc_in_geo = all(
                (re.sub(r"[省市]$", "", x) if len(x) >= 2 else x) in geo_norms
                for x in loc_parts
            )
            if loc_in_geo:
                ip_location = "·".join(geo_parts)[:40]
            else:
                ip_location = "·".join(loc_parts)[:40]
        elif loc_parts:
            ip_location = "·".join(loc_parts)[:40]
        elif geo_parts:
            ip_location = "·".join(geo_parts)[:40]

    return {
        "ip_location": ip_location,
        "location": location,
        "province": province,
        "city": city,
        "district": district,
    }


def backfill_profile_works_author_unique_id(
    works: List[Dict[str, Any]],
    profile: Optional[Dict[str, Any]],
    tab: str = "posts",
) -> List[Dict[str, Any]]:
    """
    On tab == 'posts', /aweme/v1/web/aweme/post/ returns compact author objects omitting unique_id.
    Backfill author_unique_id from profile['unique_id'] when empty and author_sec_uid is empty or
    matches profile['sec_uid'] (never on likes/favorites tabs, never overriding another author).
    """
    if tab != "posts" or not isinstance(profile, dict):
        return works
    prof_uid = str(profile.get("unique_id") or "").strip()
    if not prof_uid:
        return works
    prof_sec = str(profile.get("sec_uid") or "").strip()
    for w in works or []:
        if not isinstance(w, dict):
            continue
        if w.get("author_unique_id"):
            continue
        w_sec = str(w.get("author_sec_uid") or "").strip()
        if not w_sec or (prof_sec and w_sec == prof_sec):
            w["author_unique_id"] = prof_uid
    return works


def parse_profile_detail(
    profile_payloads: List[Dict[str, Any]],
    dom_profile: Optional[Dict[str, Any]] = None,
    is_self: bool = False,
    expected_sec_uid: str = "",
) -> Dict[str, Any]:
    """
    Combine profile detail XHR with DOM fallback into a rich profile dict.
    """
    u = extract_raw_profile_user(profile_payloads, expected_sec_uid=expected_sec_uid) or {}
    dom = dom_profile or {}

    nickname = str(u.get("nickname") or dom.get("nickname") or "").strip()[:60]
    sec_uid = str(u.get("sec_uid") or dom.get("sec_uid") or "").strip()
    unique_id = str(u.get("unique_id") or dom.get("unique_id") or "").strip()
    signature = str(u.get("signature") if u.get("signature") is not None else (dom.get("signature") or "")).strip()[:240]
    loc_fields = extract_profile_location_fields(u, dom)

    follower_count = u.get("follower_count") if u.get("follower_count") is not None else dom.get("follower_count")
    following_count = u.get("following_count") if u.get("following_count") is not None else dom.get("following_count")
    total_favorited = u.get("total_favorited") if u.get("total_favorited") is not None else dom.get("total_favorited")
    aweme_count = u.get("aweme_count") if u.get("aweme_count") is not None else dom.get("aweme_count")
    public_aweme_count, private_aweme_count = compute_profile_work_counts(
        aweme_count, dom.get("public_aweme_count")
    )

    if is_self:
        follow_status = None
        follow_label = "自己"
    else:
        follow_status = normalize_follow_status_int(u.get("follow_status"), u.get("follower_status"))
        if follow_status is None and dom.get("follow_btn_text"):
            dom_st = parse_follow_button_state_text(str(dom.get("follow_btn_text") or ""))
            follow_status = {"not_following": 0, "following": 1, "mutual": 2}.get(dom_st)
        follow_label = follow_status_to_label(follow_status, is_self=False)

    return {
        "nickname": nickname,
        "sec_uid": sec_uid,
        "unique_id": unique_id,
        "signature": signature,
        "ip_location": loc_fields["ip_location"],
        "location": loc_fields["location"],
        "province": loc_fields["province"],
        "city": loc_fields["city"],
        "district": loc_fields["district"],
        "follower_count": follower_count,
        "following_count": following_count,
        "total_favorited": total_favorited,
        "aweme_count": aweme_count,
        "public_aweme_count": public_aweme_count,
        "private_aweme_count": private_aweme_count,
        "follow_status": follow_status,
        "follow_label": follow_label,
    }


def parse_json_or_chunked_stream(raw: str) -> List[Dict[str, Any]]:
    """
    Parse either a single JSON object response or a hex-length-framed chunked JSON stream
    (e.g. /aweme/v1/web/general/search/stream/: `15d84\\r\\n{"status_code":0,"data":[...]}\\r\\n...`).
    """
    text = (raw or "").strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
        return [obj] if isinstance(obj, dict) else []
    except Exception:
        pass

    out: List[Dict[str, Any]] = []
    decoder = json.JSONDecoder()
    for line in text.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
                continue
        except Exception:
            pass
        # Handle concatenated JSON objects on one line
        pos = 0
        n = len(s)
        while pos < n:
            while pos < n and s[pos] not in "{":
                pos += 1
            if pos >= n:
                break
            try:
                obj, end = decoder.raw_decode(s, pos)
                if isinstance(obj, dict):
                    out.append(obj)
                pos = end
            except Exception:
                break
    if not out:
        joined = "".join(
            ln for ln in text.splitlines()
            if ln.strip() and not re.fullmatch(r"[0-9a-fA-F]{1,8}", ln.strip())
        )
        pos = 0
        n = len(joined)
        while pos < n:
            while pos < n and joined[pos] != "{":
                pos += 1
            if pos >= n:
                break
            try:
                obj, end = decoder.raw_decode(joined, pos)
                if isinstance(obj, dict):
                    out.append(obj)
                pos = end
            except Exception:
                break
    return out


def _has_notice_list_payload(payloads: List[Dict[str, Any]]) -> bool:
    for pl in payloads or []:
        if isinstance(pl, dict) and any(
            k in pl for k in ("notice_list_v2", "notice_list", "notices")
        ):
            return True
    return False


def detect_private_tab(
    tab: str,
    tab_payloads: List[Dict[str, Any]],
    profile_xhr_user: Optional[Dict[str, Any]] = None,
    dom_notice: str = "",
    has_lock_icon: bool = False,
    is_self: bool = False,
) -> Tuple[bool, str]:
    """
    Detect whether a profile tab (likes / favorites) is private/hidden without crashing.
    NOTE: On /user/self (is_self=True), Douyin still shows the lock SVG and show_favorite_list=False
    as a privacy reminder to the owner, even though the owner CAN view their own likes.
    """
    if tab == "posts":
        return False, ""

    if tab == "likes" and not is_self:
        if isinstance(profile_xhr_user, dict):
            if (
                profile_xhr_user.get("show_favorite_list") is False
                or profile_xhr_user.get("favorite_permission") == 1
            ):
                return True, "该用户已隐藏喜欢列表（私密设置）"
        if has_lock_icon:
            return True, "该用户喜欢列表已设为私密（标签带锁）"

    for pl in tab_payloads or []:
        if not isinstance(pl, dict):
            continue
        sc = pl.get("status_code")
        msg = str(pl.get("status_msg") or "").strip()
        if sc not in (None, 0):
            if PRIVATE_TAB_MSG_RE.search(msg) or not (pl.get("aweme_list") or []):
                return True, msg or f"该用户的{tab}列表不可见（status_code={sc}）"
        if msg and PRIVATE_TAB_MSG_RE.search(msg) and not (pl.get("aweme_list") or []):
            return True, msg

    dom_txt = (dom_notice or "").strip()
    if dom_txt and not is_self and PRIVATE_TAB_MSG_RE.search(dom_txt):
        return True, dom_txt[:160]

    return False, ""


def _payloads_have_more(payloads: List[Dict[str, Any]]) -> Optional[bool]:
    if not payloads:
        return None
    last = payloads[-1]
    if not isinstance(last, dict):
        return None
    if "has_more" in last:
        return bool(last.get("has_more"))
    return None


def is_feed_item_live(raw: Dict[str, Any]) -> bool:
    if raw.get("has_live_el"):
        return True
    txt = str(raw.get("live_hint_text") or "")
    if re.search(r"进入直播间|点击进入直播间|正在直播|直播中", txt):
        return True
    return False


def parse_dwell_range(
    raw: Any,
    default: Tuple[float, float] = (1.8, 4.0),
) -> Tuple[float, float]:
    """
    Parse --dwell range (e.g. '1.8,4.0', '2.5', '1.5~3.5', or (1.8, 4.0)) into safe
    clamped (min_s, max_s) seconds within [DWELL_MIN_FLOOR, DWELL_MAX_CEIL].
    Raises ValueError on malformed, non-finite, or negative inputs.
    """
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"invalid_dwell_range:{raw!r}")

    def _to_safe_float(v: Any) -> float:
        if isinstance(v, bool):
            raise ValueError(f"invalid_dwell_value:{v!r}")
        try:
            f = float(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid_dwell_value:{v!r}") from exc
        if not math.isfinite(f):
            raise ValueError(f"non_finite_dwell_value:{v!r}")
        if f < 0.0:
            raise ValueError(f"negative_dwell_value:{v!r}")
        return max(DWELL_MIN_FLOOR, min(DWELL_MAX_CEIL, f))

    if isinstance(raw, (int, float)):
        val = round(_to_safe_float(raw), 3)
        return (val, val)

    if isinstance(raw, (tuple, list)):
        if len(raw) == 0:
            return default
        if len(raw) == 1:
            val = round(_to_safe_float(raw[0]), 3)
            return (val, val)
        if len(raw) == 2:
            a, b = _to_safe_float(raw[0]), _to_safe_float(raw[1])
            lo, hi = (a, b) if a <= b else (b, a)
            return (round(lo, 3), round(hi, 3))
        raise ValueError(f"invalid_dwell_range:{raw!r}")

    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default
        if "," in s:
            parts = [p.strip() for p in s.split(",")]
        elif "~" in s:
            parts = [p.strip() for p in s.split("~")]
        else:
            parts = [s]
        if len(parts) not in (1, 2) or any(not p for p in parts):
            raise ValueError(f"invalid_dwell_range:{raw!r}")
        if len(parts) == 1:
            val = round(_to_safe_float(parts[0]), 3)
            return (val, val)
        a, b = _to_safe_float(parts[0]), _to_safe_float(parts[1])
        lo, hi = (a, b) if a <= b else (b, a)
        return (round(lo, 3), round(hi, 3))

    raise ValueError(f"invalid_dwell_range:{raw!r}")


# ---------------------------------------------------------------------------
# Hotboard Pure Parsers (Offline Testable)
# ---------------------------------------------------------------------------


def _safe_int_or_default(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_cn_hot_value(text: str) -> int:
    s = str(text or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万亿wW])", s)
    if m:
        num = float(m.group(1))
        unit = m.group(2)
        if unit == "亿":
            return int(round(num * 100_000_000))
        return int(round(num * 10_000))
    m2 = re.search(r"(\d{4,})\s*热度", s)
    if m2:
        return int(m2.group(1))
    return 0


def _parse_hotboard_entry(
    raw: Any,
    is_trending: bool = False,
    trending_rank: int = 0,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    word = str(raw.get("word") or "").strip()
    if not word:
        return None
    sentence_id = str(raw.get("sentence_id") or "").strip()
    group_id = str(raw.get("group_id") or "").strip()
    pos_int = _safe_int_or_default(raw.get("position"), default=None)
    word_type = _safe_int_or_default(raw.get("word_type"), default=None)

    if is_trending:
        is_pinned = False
        rank = trending_rank if trending_rank > 0 else (pos_int or 0)
    else:
        is_pinned = (
            bool(raw.get("is_n1"))
            or (pos_int is None)
            or (pos_int <= 0)
            or (word_type == 14)
        )
        rank = 0 if is_pinned else int(pos_int or 0)

    hot_value = _safe_int_or_default(raw.get("hot_value"), default=0)
    if hot_value is None:
        hot_value = 0
    view_count = _safe_int_or_default(raw.get("view_count"), default=None)
    label = _safe_int_or_default(raw.get("label"), default=0)
    if label is None:
        label = 0
    explicit_label = str(raw.get("label_text") or "").strip()
    label_text = explicit_label if explicit_label else HOTBOARD_LABEL_MAP.get(label, "")
    video_count = _safe_int_or_default(raw.get("video_count"), default=None)
    event_time = _safe_int_or_default(raw.get("event_time"), default=None)

    encoded_word = urllib.parse.quote(word, safe="")
    if sentence_id:
        url = f"https://www.douyin.com/hot/{sentence_id}/{encoded_word}"
    else:
        url = f"https://www.douyin.com/hot/{encoded_word}"

    return {
        "rank": rank,
        "is_pinned": is_pinned,
        "word": word,
        "hot_value": hot_value,
        "view_count": view_count,
        "label": label,
        "label_text": label_text,
        "sentence_id": sentence_id,
        "group_id": group_id,
        "video_count": video_count,
        "event_time": event_time,
        "url": url,
    }


def parse_hotboard_payloads(
    payloads: Any,
    limit: int = DEFAULT_HOTBOARD_LIMIT,
    include_trending: bool = True,
) -> Dict[str, Any]:
    """
    Parse captured /aweme/v1/web/hot/search/list/ XHR payloads into normalized hotboard output.
    Prefers the full ~50-item payload (detail_list=1 / largest word_list) over secondary
    5-item main_billboard_count=5 payloads. Handles pinned top item (is_n1 / position None /
    word_type==14 -> is_pinned=True, rank=0), ranked items, optional trending_list, and active_time.
    """
    eff_limit = max(1, min(HOTBOARD_MAX_LIMIT, int(limit or DEFAULT_HOTBOARD_LIMIT)))
    raw_list = [payloads] if isinstance(payloads, dict) else list(payloads or [])

    candidates: List[Dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("payload"), dict):
            pl = entry["payload"]
            req_url = str(entry.get("url") or "")
        else:
            pl = entry
            req_url = str(entry.get("_url") or "")

        sc = pl.get("status_code")
        if sc not in (None, 0):
            continue
        data = pl.get("data") if isinstance(pl.get("data"), dict) else pl
        wlist = data.get("word_list") if isinstance(data.get("word_list"), list) else []
        tlist = data.get("trending_list") if isinstance(data.get("trending_list"), list) else []
        active_time = str(data.get("active_time") or "").strip()
        trending_desc = str(data.get("trending_desc") or "").strip()
        if not wlist and not tlist:
            continue

        is_detail = "detail_list=1" in req_url
        is_small_billboard = ("main_billboard_count=" in req_url) and not is_detail
        score = (
            len(wlist),
            1 if is_detail else 0,
            0 if is_small_billboard else 1,
            len(tlist),
            1 if active_time else 0,
        )
        candidates.append({
            "score": score,
            "wlist": wlist,
            "tlist": tlist,
            "active_time": active_time,
            "trending_desc": trending_desc,
        })

    if not candidates:
        return {
            "active_time": "",
            "items": [],
            "trending": [],
            "trending_desc": "",
            "total_available": 0,
        }

    best = max(candidates, key=lambda c: c["score"])
    active_time = best["active_time"]
    trending_desc = best["trending_desc"]
    raw_tlist = best["tlist"]
    if not active_time:
        for c in candidates:
            if c["active_time"]:
                active_time = c["active_time"]
                break
    if not raw_tlist:
        t_cands = [c for c in candidates if c["tlist"]]
        if t_cands:
            best_t = max(t_cands, key=lambda c: len(c["tlist"]))
            raw_tlist = best_t["tlist"]
            if not trending_desc:
                trending_desc = best_t["trending_desc"]

    all_items: List[Dict[str, Any]] = []
    seen_words = set()
    for raw_item in best["wlist"]:
        parsed = _parse_hotboard_entry(raw_item, is_trending=False)
        if not parsed:
            continue
        dedup_key = parsed["sentence_id"] or parsed["word"]
        if dedup_key in seen_words:
            continue
        seen_words.add(dedup_key)
        all_items.append(parsed)

    trending: List[Dict[str, Any]] = []
    if include_trending:
        seen_trending = set()
        for raw_t in raw_tlist:
            parsed_t = _parse_hotboard_entry(
                raw_t,
                is_trending=True,
                trending_rank=len(trending) + 1,
            )
            if not parsed_t:
                continue
            dedup_key = parsed_t["sentence_id"] or parsed_t["word"]
            if dedup_key in seen_trending:
                continue
            seen_trending.add(dedup_key)
            trending.append(parsed_t)

    return {
        "active_time": active_time,
        "items": all_items[:eff_limit],
        "trending": trending,
        "trending_desc": trending_desc,
        "total_available": len(all_items),
    }


def parse_hotboard_dom_links(
    raw_links: List[Dict[str, Any]],
    limit: int = DEFAULT_HOTBOARD_LIMIT,
) -> List[Dict[str, Any]]:
    """
    Parse DOM fallback links extracted from `[data-e2e="feed-right-list-container"] li a[href*="/hot/"]`
    into the same normalized item schema as XHR hotboard items.
    """
    eff_limit = max(1, min(HOTBOARD_MAX_LIMIT, int(limit or DEFAULT_HOTBOARD_LIMIT)))
    rows = [r for r in (raw_links or []) if isinstance(r, dict)]
    if not rows:
        return []

    first_row_txt = str(rows[0].get("row_text") or "").strip()
    second_row_txt = str(rows[1].get("row_text") or "").strip() if len(rows) > 1 else ""
    first_is_pinned = (
        bool(rows[0].get("is_pinned"))
        or ("置顶" in first_row_txt)
        or (
            bool(second_row_txt)
            and bool(re.match(r"^1(?:\s|$)", second_row_txt))
            and not bool(re.match(r"^1(?:\s|$)", first_row_txt))
        )
    )

    out: List[Dict[str, Any]] = []
    seen = set()
    next_rank = 1
    for idx, row in enumerate(rows):
        href = str(row.get("href") or "").strip()
        text = str(row.get("text") or "").strip()
        row_text = str(row.get("row_text") or text).strip()

        sentence_id = ""
        word = ""
        m = re.search(r"/hot/([^/?#]+)(?:/([^?#]+))?", href)
        if m:
            seg1 = urllib.parse.unquote(m.group(1) or "").strip()
            seg2 = urllib.parse.unquote(m.group(2) or "").strip() if m.group(2) else ""
            if seg2:
                sentence_id = seg1
                word = seg2
            elif seg1.isdigit():
                sentence_id = seg1
                word = text
            else:
                word = seg1
        else:
            word = text

        word = str(word or "").strip()
        if not word:
            continue
        dedup_key = sentence_id or word
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        is_pinned = (idx == 0 and first_is_pinned) or bool(row.get("is_pinned"))
        if is_pinned:
            rank = 0
        else:
            rank_m = re.match(r"^(\d{1,2})(?:\s|$)", row_text)
            rank = int(rank_m.group(1)) if rank_m else next_rank
            next_rank = max(next_rank + 1, rank + 1)

        encoded_word = urllib.parse.quote(word, safe="")
        if sentence_id:
            url = f"https://www.douyin.com/hot/{sentence_id}/{encoded_word}"
        elif href.startswith(("http://", "https://")):
            url = href
        elif href.startswith("/"):
            url = f"https://www.douyin.com{href}"
        else:
            url = f"https://www.douyin.com/hot/{encoded_word}"

        out.append({
            "rank": rank,
            "is_pinned": is_pinned,
            "word": word,
            "hot_value": _parse_cn_hot_value(row_text),
            "view_count": None,
            "label": 0,
            "label_text": "",
            "sentence_id": sentence_id,
            "group_id": "",
            "video_count": None,
            "event_time": None,
            "url": url,
        })
        if len(out) >= eff_limit:
            break
    return out


# ---------------------------------------------------------------------------
# Notifications Pure Parsers (Offline Testable)
# ---------------------------------------------------------------------------


def classify_notice_type(raw: Dict[str, Any]) -> str:
    """
    Classify a Douyin notification record into {'like', 'comment', 'at', 'follow', 'other'}.
    Checks typed sub-objects first, then numeric Douyin notice type codes, then text hints.
    """
    if not isinstance(raw, dict):
        return "other"
    if isinstance(raw.get("digg"), dict) and raw["digg"]:
        return "like"
    if isinstance(raw.get("at"), dict) and raw["at"]:
        return "at"
    if isinstance(raw.get("comment"), dict) and raw["comment"]:
        return "comment"
    if isinstance(raw.get("follow"), dict) and raw["follow"]:
        return "follow"

    # Explicit string type (e.g. from DOM fallback)
    raw_type = raw.get("type")
    if isinstance(raw_type, str) and raw_type.lower() in ("like", "comment", "at", "follow", "other"):
        return raw_type.lower()

    try:
        t_int = int(raw_type) if raw_type is not None else None
    except (TypeError, ValueError):
        t_int = None

    if t_int in (41, 42, 43):
        return "like"
    if t_int in (31, 32, 44):
        return "comment"
    if t_int in (45, 46):
        return "at"
    if t_int in (33, 21):
        return "follow"
    if t_int == 9009:
        return "other"

    inter = raw.get("interactive_notice") if isinstance(raw.get("interactive_notice"), dict) else {}
    inter_title = (inter.get("title") or {}).get("title") if isinstance(inter.get("title"), dict) else ""
    hint = str(
        raw.get("content")
        or raw.get("title")
        or raw.get("hint")
        or inter.get("content")
        or inter_title
        or ""
    )
    if re.search(r"赞了你|点赞了", hint):
        return "like"
    if re.search(r"@了你|提到了你", hint):
        return "at"
    if re.search(r"评论了你|回复了你", hint):
        return "comment"
    if re.search(r"关注了你|回关了你", hint):
        return "follow"
    return "other"


def _extract_notice_user(obj: Any) -> Dict[str, str]:
    if isinstance(obj, list) and obj:
        obj = obj[0]
    if not isinstance(obj, dict):
        return {"nickname": "", "sec_uid": "", "unique_id": ""}
    unique_id = str(obj.get("unique_id") or "").strip()
    if not unique_id:
        short_id = str(obj.get("short_id") or "").strip()
        if short_id and short_id != "0":
            unique_id = short_id
    return {
        "nickname": str(obj.get("nickname") or "").strip()[:60],
        "sec_uid": str(obj.get("sec_uid") or "").strip(),
        "unique_id": unique_id,
    }


def _extract_notice_schema_ids(schema_urls: List[Any]) -> Tuple[str, str]:
    """
    Extract (cid, aweme_id) from Douyin notice schema URLs such as:
      aweme://aweme/detail/<aweme_id>?cid=<cid>
    """
    found_cid = ""
    found_aweme_id = ""
    for raw_url in schema_urls:
        s = str(raw_url or "").strip()
        if not s:
            continue
        try:
            parsed = urllib.parse.urlparse(s)
            qs = urllib.parse.parse_qs(parsed.query)
        except Exception:
            parsed = None
            qs = {}
        if not found_cid:
            for key in ("cid", "comment_id", "real_cid"):
                vals = qs.get(key) or []
                cand = str(vals[0] if vals else "").strip()
                if cand and cand != "0" and re.fullmatch(r"\d{10,25}", cand):
                    found_cid = cand
                    break
        if not found_aweme_id:
            m = re.search(r"aweme/detail/(\d{15,22})", s)
            if m:
                found_aweme_id = m.group(1)
            else:
                for key in ("aweme_id", "item_id", "gid"):
                    vals = qs.get(key) or []
                    cand = str(vals[0] if vals else "").strip()
                    if cand and re.fullmatch(r"\d{15,22}", cand):
                        found_aweme_id = cand
                        break
        if found_cid and found_aweme_id:
            break
    return found_cid, found_aweme_id


def parse_notice_item(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse a single Douyin notification XHR dict into normalized schema."""
    if not isinstance(raw, dict):
        return None
    ntype = classify_notice_type(raw)
    notice_id = str(
        raw.get("nid_str") or raw.get("nid") or raw.get("notice_id") or ""
    ).strip()

    sub = (
        raw.get("digg")
        or raw.get("comment")
        or raw.get("at")
        or raw.get("follow")
        or raw.get("interactive_notice")
        or {}
    )
    if not isinstance(sub, dict):
        sub = {}

    comment_obj = sub.get("comment") if isinstance(sub.get("comment"), dict) else {}
    reply_comment_obj = sub.get("reply_comment") if isinstance(sub.get("reply_comment"), dict) else {}
    level1_comment_obj = sub.get("level1_comment") if isinstance(sub.get("level1_comment"), dict) else {}
    general_notice = raw.get("general_notice") if isinstance(raw.get("general_notice"), dict) else {}

    schema_cid, schema_aweme_id = _extract_notice_schema_ids([
        sub.get("schema_url"),
        general_notice.get("schema_url"),
        raw.get("schema_url"),
    ])

    # Resolve sender user (preserve raw dict for follow_status/follower_status relation check)
    # Note: Douyin type=45 ("at") stores sender under sub["user_info"] rather than sub["from_user"].
    user_src = (
        sub.get("from_user")
        or sub.get("user_info")
        or sub.get("user")
        or comment_obj.get("user")
        or reply_comment_obj.get("user")
        or level1_comment_obj.get("user")
        or raw.get("from_user")
        or raw.get("user_info")
        or raw.get("user")
    )
    sender_dict = (
        user_src[0] if (isinstance(user_src, list) and user_src and isinstance(user_src[0], dict))
        else (user_src if isinstance(user_src, dict) else {})
    )
    from_user = _extract_notice_user(user_src)

    # Resolve relationship label ("朋友", "互相关注", etc.)
    relation_label = str(sub.get("label_text") or raw.get("label_text") or "").strip()
    if not relation_label and isinstance(sub.get("label_list"), list):
        for lb in sub["label_list"]:
            if isinstance(lb, str) and lb.strip():
                relation_label = lb.strip()
                break
            if isinstance(lb, dict):
                cand = str(lb.get("text") or lb.get("label_text") or lb.get("name") or "").strip()
                if cand:
                    relation_label = cand
                    break
    if not relation_label and sender_dict:
        fs_norm = normalize_follow_status_int(
            sender_dict.get("follow_status"),
            sender_dict.get("follower_status"),
        )
        if fs_norm == 2:
            relation_label = "互相关注"
        elif fs_norm == 1:
            relation_label = "已关注"
    relation_label = relation_label[:30]

    # Resolve content
    sub_title = (sub.get("title") or {}).get("title") if isinstance(sub.get("title"), dict) else ""
    content = str(
        sub.get("content")
        or comment_obj.get("text")
        or general_notice.get("content")
        or sub_title
        or raw.get("content")
        or raw.get("title")
        or ""
    ).strip()[:240]

    # Resolve aweme & work URL
    aweme_obj = sub.get("aweme") if isinstance(sub.get("aweme"), dict) else (
        raw.get("aweme") if isinstance(raw.get("aweme"), dict) else {}
    )
    aweme_id = str(
        aweme_obj.get("aweme_id")
        or sub.get("aweme_id")
        or comment_obj.get("aweme_id")
        or raw.get("aweme_id")
        or schema_aweme_id
        or ""
    ).strip()
    if aweme_id and not re.fullmatch(r"\d{15,22}", aweme_id):
        aweme_id = cdpmod.extract_aweme_id(aweme_id) or ""
    if aweme_obj.get("aweme_type") in (151, 152, 160, 163) or aweme_obj.get("article_info"):
        work_kind = "article"
    elif (
        aweme_obj.get("aweme_type") in (2, 68, 150)
        or bool(aweme_obj.get("images"))
        or aweme_obj.get("media_type") == 2
    ):
        work_kind = "note"
    else:
        work_kind = "video"
    work_url = (
        f"https://www.douyin.com/{work_kind}/{aweme_id}"
        if aweme_id
        else str(raw.get("work_url") or "")
    )

    # Resolve comment id (cid)
    # Note: Douyin type=45 ("at") puts comment cid in schema_url (?cid=...) rather than sub["cid"].
    at_fallback_cid = (
        (reply_comment_obj.get("cid") or level1_comment_obj.get("cid") or "")
        if ntype == "at" else ""
    )
    raw_cid = str(
        comment_obj.get("cid")
        or sub.get("real_cid")
        or sub.get("cid")
        or sub.get("comment_id")
        or raw.get("cid")
        or schema_cid
        or at_fallback_cid
        or ""
    ).strip()
    cid = "" if raw_cid == "0" else raw_cid

    # Resolve fine-grained subtype & action_label (distinguishing work vs comment notices!)
    subtype = ntype
    action_label = ""
    extra_fields: Dict[str, Any] = {}
    if ntype == "comment":
        comment_type = sub.get("comment_type")
        raw_reply_id = str(comment_obj.get("reply_id") or "").strip()
        is_reply = (
            comment_type == 2
            or bool(reply_comment_obj)
            or bool(level1_comment_obj)
            or (raw_reply_id not in ("", "0"))
        )
        if is_reply:
            subtype = "reply_comment"
            action_label = "回复了你的评论"
            replied_text = str(
                reply_comment_obj.get("text")
                or level1_comment_obj.get("text")
                or ""
            ).strip()[:200]
            raw_parent = str(
                sub.get("parent_id")
                or reply_comment_obj.get("cid")
                or level1_comment_obj.get("cid")
                or ""
            ).strip()
            parent_cid = "" if raw_parent == "0" else raw_parent
        else:
            subtype = "comment_work"
            action_label = "评论了你的作品"
            replied_text = ""
            parent_cid = ""
        extra_fields["replied_comment_text"] = replied_text
        extra_fields["parent_cid"] = parent_cid
    elif ntype == "like":
        digg_type = sub.get("digg_type")
        digg_comment_obj = sub.get("comment") if isinstance(sub.get("comment"), dict) else {}
        raw_target_cid = str(
            sub.get("real_cid")
            or sub.get("cid")
            or digg_comment_obj.get("cid")
            or ""
        ).strip()
        target_cid = "" if raw_target_cid == "0" else raw_target_cid
        is_like_comment = (
            digg_type == 3
            or bool(digg_comment_obj)
            or bool(target_cid)
        )
        if is_like_comment:
            subtype = "like_comment"
            action_label = "赞了你的评论"
            liked_comment_text = str(
                digg_comment_obj.get("text")
                or sub.get("desc")
                or ""
            ).strip()[:200]
            if target_cid and not cid:
                cid = target_cid
        else:
            subtype = "like_work"
            action_label = "赞了你的作品"
            target_cid = ""
            liked_comment_text = ""
        extra_fields["target_cid"] = target_cid
        extra_fields["liked_comment_text"] = liked_comment_text
    elif ntype == "follow":
        subtype = "follow"
        action_label = "回关了你" if relation_label in ("朋友", "互相关注") else "关注了你"
    elif ntype == "at":
        subtype = "at_mention"
        at_sub_type = sub.get("sub_type")
        if cid or at_sub_type in (2, 7):
            action_label = "在评论中@了你"
        elif at_sub_type == 1:
            action_label = "在作品中@了你"
        else:
            action_label = "@了你"
    else:
        subtype = "other"
        action_label = str(sub_title or raw.get("title") or "").strip()[:60]

    # Resolve timestamp & unread flag
    create_time = raw.get("create_time") if raw.get("create_time") is not None else raw.get("time")
    if "has_read" in raw:
        is_unread = not bool(raw.get("has_read"))
    elif "is_unread" in raw:
        is_unread = bool(raw.get("is_unread"))
    else:
        is_unread = False

    if not notice_id and not from_user["nickname"] and not content and not aweme_id:
        return None

    item_out: Dict[str, Any] = {
        "notice_id": notice_id,
        "type": ntype,
        "subtype": subtype,
        "action_label": action_label,
        "relation_label": relation_label,
        "online_status": str(raw.get("online_status") or "").strip()[:40],
        "from_user": from_user,
        "content": content,
        "aweme_id": aweme_id,
        "work_url": work_url,
        "cid": cid,
        "time": create_time,
        "is_unread": is_unread,
    }
    item_out.update(extra_fields)
    return item_out


_NOTICE_ONLINE_STRIP_RE = re.compile(
    r"(?:刚刚在线|刚刚活跃|\d+\s*(?:分钟|小时|天)前(?:在线|活跃)|当前在线)"
)
_NOTICE_REL_BADGE_SUFFIX_RE = re.compile(r"(?:\s+(?:朋友|互相关注|相互关注|粉丝|作者))+$")
_NOTICE_BADGE_ONLY_TOKENS = frozenset({"朋友", "互相关注", "相互关注", "粉丝", "作者", "在线", "当前在线", "回关", "已关注", "关注"})


def clean_notification_dom_nickname(raw: str) -> str:
    """Normalize a DOM-scraped notification sender nickname by stripping newlines and inline badges."""
    for ln in re.split(r"[\r\n]+", str(raw or "")):
        s = _NOTICE_ONLINE_STRIP_RE.sub("", ln.strip()).strip()
        s = _NOTICE_REL_BADGE_SUFFIX_RE.sub("", s).strip()
        if s and s not in _NOTICE_BADGE_ONLY_TOKENS:
            return s[:60]
    return ""


def enrich_notifications_with_online_status(
    items: List[Dict[str, Any]],
    online_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Attach DOM-scraped online_status ('1小时前在线' etc.) by sender nickname when available."""
    if not online_map:
        return items
    exact_map: Dict[str, str] = {}
    cleaned_map: Dict[str, str] = {}
    for raw_k, raw_v in online_map.items():
        v = str(raw_v or "").strip()[:40]
        if not v:
            continue
        k_exact = str(raw_k or "").strip()
        if k_exact and k_exact not in exact_map:
            exact_map[k_exact] = v
        k_clean = clean_notification_dom_nickname(k_exact)
        if k_clean and k_clean not in cleaned_map:
            cleaned_map[k_clean] = v

    for it in items:
        if it.get("online_status"):
            continue
        nick = str((it.get("from_user") or {}).get("nickname") or "").strip()
        if not nick:
            continue
        status = (
            exact_map.get(nick)
            or cleaned_map.get(nick)
            or cleaned_map.get(clean_notification_dom_nickname(nick))
        )
        if status:
            it["online_status"] = status
    return items


def extract_notifications_from_payloads(
    payloads: List[Dict[str, Any]],
    category: str = "all",
    limit: int = 20,
    unread_only: bool = False,
) -> Dict[str, Any]:
    """
    Aggregate, deduplicate, and filter notifications from captured XHR payloads.
    """
    all_items: List[Dict[str, Any]] = []
    seen = set()
    reported_unread: Optional[int] = None

    for pl in payloads or []:
        if not isinstance(pl, dict):
            continue
        for key in ("total_unread", "unread_count"):
            if isinstance(pl.get(key), int):
                reported_unread = max(reported_unread or 0, int(pl[key]))
        raw_list = (
            pl.get("notice_list_v2")
            or pl.get("notice_list")
            or pl.get("notices")
            or pl.get("data")
            or []
        )
        if not isinstance(raw_list, list):
            continue
        for raw in raw_list:
            item = parse_notice_item(raw)
            if not item:
                continue
            dedup = item["notice_id"] or f"{item['type']}|{item['from_user']['nickname']}|{item['aweme_id']}|{item['cid']}|{item['time']}|{item['content'][:30]}"
            if dedup in seen:
                continue
            seen.add(dedup)
            all_items.append(item)

    unread_count = (
        reported_unread
        if reported_unread is not None
        else sum(1 for it in all_items if it.get("is_unread"))
    )

    filtered = all_items
    if category and category != "all":
        filtered = [it for it in filtered if it.get("type") == category]
    if unread_only:
        filtered = [it for it in filtered if it.get("is_unread")]

    return {
        "unread_count": unread_count,
        "total_captured": len(all_items),
        "items": filtered[:limit],
    }


# ---------------------------------------------------------------------------
# Follow / Unfollow Pure State Machine & Outcome Classifier (Offline Testable)
# ---------------------------------------------------------------------------


def parse_follow_button_state_text(text: str) -> str:
    """
    Map profile follow button text to {'not_following', 'following', 'mutual', 'unknown'}.
    """
    t = re.sub(r"\s+", "", str(text or "")).strip()
    if not t:
        return "unknown"
    if t in ("互相关注", "相互关注"):
        return "mutual"
    if t in ("已关注", "已请求", "已申请"):
        return "following"
    if t in ("关注", "+关注", "回关", "+回关"):
        return "not_following"
    if "互相关注" in t or "相互关注" in t:
        return "mutual"
    if "已关注" in t:
        return "following"
    if t == "关注" or t == "回关":
        return "not_following"
    return "unknown"


def evaluate_follow_state(
    dom_btn: Optional[Dict[str, Any]],
    profile_xhr: Optional[Dict[str, Any]] = None,
    check_xhr: bool = True,
) -> Dict[str, Any]:
    """
    Conservative multi-signal follow state determination:
      Signal 1: Profile follow button DOM text / attrs
      Signal 2: Profile detail XHR follow_status / follower_status
    Returns dict with state in {'not_following', 'following', 'mutual', 'unclear'}.
    Never guesses when DOM & XHR disagree on followed vs not_following!
    """
    if not dom_btn or not dom_btn.get("found"):
        return {
            "state": "unclear",
            "reliable": False,
            "reason": "follow_button_missing",
            "dom_state": "missing",
            "button_text": "",
            "xhr_state": None,
            "xhr_follow_status": None,
        }

    btn_text = str(dom_btn.get("text") or "").strip()
    dom_state = parse_follow_button_state_text(btn_text)

    xhr_state: Optional[str] = None
    xhr_fs: Optional[int] = None
    if check_xhr and isinstance(profile_xhr, dict):
        xhr_fs = normalize_follow_status_int(
            profile_xhr.get("follow_status"),
            profile_xhr.get("follower_status"),
        )
        xhr_state = {0: "not_following", 1: "following", 2: "mutual"}.get(xhr_fs)

    if dom_state == "unknown":
        return {
            "state": "unclear",
            "reliable": False,
            "reason": f"unknown_follow_button_text:{btn_text!r}",
            "dom_state": dom_state,
            "button_text": btn_text,
            "xhr_state": xhr_state,
            "xhr_follow_status": xhr_fs,
        }

    if check_xhr and xhr_state is not None:
        dom_is_followed = dom_state in ("following", "mutual")
        xhr_is_followed = xhr_state in ("following", "mutual")
        if dom_is_followed != xhr_is_followed:
            return {
                "state": "unclear",
                "reliable": False,
                "reason": f"xhr_dom_conflict:dom={dom_state},xhr={xhr_state}",
                "dom_state": dom_state,
                "button_text": btn_text,
                "xhr_state": xhr_state,
                "xhr_follow_status": xhr_fs,
            }
        final_state = "mutual" if ("mutual" in (dom_state, xhr_state)) else dom_state
    else:
        final_state = dom_state

    return {
        "state": final_state,
        "reliable": True,
        "reason": "signals_consistent",
        "dom_state": dom_state,
        "button_text": btn_text,
        "xhr_state": xhr_state,
        "xhr_follow_status": xhr_fs,
    }


def is_follow_state_satisfied(state: str, unfollow: bool = False) -> Optional[bool]:
    """Return True if already in desired state, False if action needed, None if unclear."""
    if state not in ("not_following", "following", "mutual"):
        return None
    if unfollow:
        return state == "not_following"
    return state in ("following", "mutual")


def parse_follow_submit_payload(
    payload: Any,
    http_status: int,
    action_type: str = "follow",
    toast_text: str = "",
) -> Dict[str, Any]:
    """Parse /aweme/v1/web/commit/follow/user/ JSON receipt and translate any error."""
    if not isinstance(payload, dict):
        err_info = (
            cdpmod.translate_douyin_error(
                None,
                status_msg=f"http_{http_status}" if http_status else "",
                toast_text=toast_text,
                action=action_type,
            )
            if (http_status and http_status >= 400) or toast_text
            else None
        )
        return {
            "http_status": http_status,
            "status_code": None,
            "status_msg": "",
            "follow_status": None,
            "watch_status": None,
            "parse_ok": False,
            "error_info": err_info,
        }

    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except (TypeError, ValueError):
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    follow_status = normalize_follow_status_int(payload.get("follow_status"))
    watch_status = payload.get("watch_status")

    err_info = None
    if (status_code is not None and status_code != 0) or (http_status and http_status >= 400):
        err_info = cdpmod.translate_douyin_error(
            status_code,
            status_msg=status_msg,
            toast_text=toast_text,
            action=action_type,
        )

    return {
        "http_status": http_status,
        "status_code": status_code,
        "status_msg": status_msg[:160],
        "follow_status": follow_status,
        "watch_status": watch_status,
        "parse_ok": True,
        "error_info": err_info,
    }


def classify_follow_outcome(
    action_type: str,
    unfollow: bool,
    submit_res: Optional[Dict[str, Any]],
    submit_failures: List[Dict[str, Any]],
    state_after: Dict[str, Any],
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
) -> Dict[str, Any]:
    """
    Combine follow submit XHR receipt + DOM state flip + safety/drift + toast error translation
    into deterministic ledger status, exit code, and human-readable error info.
    """
    http_status = (submit_res or {}).get("http_status")
    status_code = (submit_res or {}).get("status_code")
    status_msg = (submit_res or {}).get("status_msg") or ""

    xhr_confirmed = bool(submit_res and http_status == 200 and status_code == 0)
    xhr_explicit_reject = bool(
        submit_res is not None
        and (
            (status_code is not None and status_code != 0)
            or (isinstance(http_status, int) and 400 <= http_status < 500)
        )
    )
    desired_met = is_follow_state_satisfied(str(state_after.get("state") or ""), unfollow=unfollow)
    dom_flipped = bool(desired_met is True and not post_drifted)

    # 1. Explicit backend rejection overrides optimistic UI updates
    if xhr_explicit_reject:
        err_info = cdpmod.translate_douyin_error(
            status_code,
            status_msg=status_msg,
            toast_text=toast_text,
            action=action_type,
        )
        pause = bool(post_captcha or post_login_expired or err_info.get("pause_for_human"))
        rate_limited = bool(err_info.get("error_category") == "rate_limited")
        if status_code is not None and status_code != 0:
            reason = f"{action_type}_rejected:code={status_code}:{status_msg[:80]}"
        else:
            reason = f"{action_type}_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH if pause else cdpmod.EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": err_info.get("error_code"),
            "error_category": err_info.get("error_category"),
            "human_message": err_info.get("human_message"),
            "retryable": bool(err_info.get("retryable", False)),
            "toast_text": err_info.get("toast_text") or toast_text,
        }

    # 2. XHR confirmed
    if xhr_confirmed:
        pause = bool(post_captcha or post_login_expired)
        dual = bool(dom_flipped)
        reason = "dual_verified_xhr_and_dom" if dual else "xhr_confirmed_dom_unflipped"
        return {
            "ok": not pause,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH if pause else cdpmod.EXIT_OK,
            "xhr_confirmed": True,
            "dom_flipped": dom_flipped,
            "dual_verified": dual,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text,
        }

    # 3. Post-click captcha / login expiry without XHR confirmation
    if post_captcha or post_login_expired:
        reason = "captcha_after_click" if post_captcha else "login_expired_after_click"
        err_info = cdpmod.translate_douyin_error(
            None,
            status_msg="安全验证" if post_captcha else "登录失效",
            toast_text=toast_text,
            action=action_type,
        )
        ledger = da.STATUS_UNKNOWN_NEED_AUDIT if dom_flipped else da.STATUS_FAILED_DEFINITE
        return {
            "ok": False,
            "ledger_status": ledger,
            "exit_code": cdpmod.EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": reason,
            "error_code": err_info.get("error_code"),
            "error_category": err_info.get("error_category"),
            "human_message": err_info.get("human_message"),
            "retryable": False,
            "toast_text": err_info.get("toast_text") or toast_text,
        }

    # 4. DOM cleanly flipped without XHR capture (only if no network failure/error)
    if dom_flipped and submit_res is None and not submit_failures:
        return {
            "ok": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": cdpmod.EXIT_OK,
            "xhr_confirmed": False,
            "dom_flipped": True,
            "dual_verified": False,
            "rate_limited": False,
            "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended",
            "reason": "dom_flipped_without_xhr",
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text,
        }

    # 5. Ambiguous outcome -> UNKNOWN_NEED_AUDIT (never auto-retry)
    parts: List[str] = []
    if post_drifted:
        parts.append("url_drifted")
    if submit_failures:
        parts.append("xhr_loading_failed")
    if submit_res is None:
        parts.append("no_submit_xhr")
    elif http_status and http_status != 200:
        parts.append(f"http_{http_status}")
    else:
        parts.append("unparseable_submit_response")
    if not dom_flipped:
        parts.append(f"dom_state_{state_after.get('state', 'unknown')}")

    err_info = (
        cdpmod.translate_douyin_error(None, status_msg="", toast_text=toast_text, action=action_type)
        if toast_text
        else {}
    )
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": cdpmod.EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False,
        "dom_flipped": dom_flipped,
        "dual_verified": False,
        "rate_limited": bool(err_info.get("error_category") == "rate_limited"),
        "pause_for_human": bool(err_info.get("pause_for_human", False)),
        "reason": "+".join(parts),
        "error_code": err_info.get("error_code"),
        "error_category": err_info.get("error_category") or "unknown_audit",
        "human_message": err_info.get("human_message") or "操作回执未确认，请先只读核查远端状态后再决定是否补发",
        "retryable": False,
        "toast_text": toast_text,
    }


# ---------------------------------------------------------------------------
# Passive XHR Collectors (Single & Multi-Pattern)
# ---------------------------------------------------------------------------


class ListNetworkCapture:
    def __init__(self, url_re: re.Pattern) -> None:
        self.url_re = url_re
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.payloads: List[Dict[str, Any]] = []

    def drain(self, cdp: cdpmod.CDPClient) -> None:
        batch, cdp.events = cdp.events, []
        for ev in batch:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                if rid and status == 200 and self.url_re.search(url):
                    self.pending[rid] = {"url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending:
                    self.finished.add(rid)

    def collect(self, cdp: cdpmod.CDPClient) -> None:
        self.drain(cdp)
        for rid in list(self.finished):
            if rid in self.fetched:
                continue
            self.fetched.add(rid)
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                for pl in parse_json_or_chunked_stream(raw):
                    self.payloads.append(pl)
            except Exception:
                pass


class MultiNetworkCapture:
    """Passively capture multiple labeled XHR endpoints (including non-200 submit responses & failures)."""

    def __init__(
        self,
        patterns: Dict[str, re.Pattern],
        submit_keys: Optional[set] = None,
    ) -> None:
        self.patterns = patterns
        self.submit_keys = submit_keys or set()
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.finished: set = set()
        self.fetched: set = set()
        self.payloads: Dict[str, List[Dict[str, Any]]] = {k: [] for k in patterns}
        self.raw_records: Dict[str, List[Dict[str, Any]]] = {k: [] for k in patterns}
        self.submit_requests: List[Dict[str, Any]] = []
        self.submit_failures: List[Dict[str, Any]] = []

    def reset_key(self, key: str) -> None:
        self.payloads[key] = []
        self.raw_records[key] = []
        if key in self.submit_keys:
            self.submit_requests.clear()
            self.submit_failures.clear()
        for rid in [r for r, meta in self.pending.items() if meta.get("key") == key]:
            self.pending.pop(rid, None)
            self.finished.discard(rid)
            self.fetched.discard(rid)

    def _match_key(self, url: str) -> Optional[str]:
        for k, pat in self.patterns.items():
            if pat.search(url):
                return k
        return None

    def drain(self, cdp: cdpmod.CDPClient) -> None:
        batch, cdp.events = cdp.events, []
        for ev in batch:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = req.get("url") or ""
                rid = params.get("requestId")
                k = self._match_key(url) if rid else None
                if rid and k and k in self.submit_keys:
                    self.submit_requests.append({
                        "request_id": rid,
                        "method": req.get("method") or "",
                        "url": url.split("?")[0],
                    })
                    self.pending[rid] = {"key": k, "url": url, "status": 0}
            elif m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                k = self._match_key(url) if rid else None
                if not rid or not k:
                    continue
                if k in self.submit_keys or status == 200:
                    self.pending[rid] = {"key": k, "url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending:
                    self.finished.add(rid)
            elif m == "Network.loadingFailed":
                rid = params.get("requestId")
                if rid and rid in self.pending and self.pending[rid]["key"] in self.submit_keys:
                    self.submit_failures.append({
                        "request_id": rid,
                        "error_text": params.get("errorText") or "",
                        "canceled": bool(params.get("canceled")),
                    })

    def collect(self, cdp: cdpmod.CDPClient, include_unfinished_submit: bool = False) -> None:
        self.drain(cdp)
        rids = list(self.finished)
        if include_unfinished_submit:
            for rid, meta in self.pending.items():
                if meta.get("key") in self.submit_keys and meta.get("status", 0) > 0 and rid not in rids:
                    rids.append(rid)

        for rid in rids:
            if rid in self.fetched:
                continue
            meta = self.pending.get(rid)
            if not meta:
                continue
            k = meta["key"]
            http_status = int(meta.get("status") or 0)
            try:
                res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
                raw = res.get("body") or ""
                if res.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", errors="replace")
                self.fetched.add(rid)
                parsed_objs = parse_json_or_chunked_stream(raw)
                self.raw_records[k].append({
                    "url": meta["url"].split("?")[0],
                    "http_status": http_status,
                    "payload": parsed_objs[-1] if parsed_objs else None,
                })
                for pl in parsed_objs:
                    self.payloads[k].append(pl)
            except Exception:
                if k in self.submit_keys and rid in self.finished:
                    self.fetched.add(rid)
                    self.raw_records[k].append({
                        "url": meta["url"].split("?")[0],
                        "http_status": http_status,
                        "payload": None,
                    })

    def get(self, key: str) -> List[Dict[str, Any]]:
        return self.payloads.get(key, [])

    def get_records(self, key: str) -> List[Dict[str, Any]]:
        return self.raw_records.get(key, [])


class HotboardNetworkCapture:
    """
    Immediate-fetch passive XHR collector for `/aweme/v1/web/hot/search/list/`.
    CRITICAL: On `/hot`, Douyin auto-plays a feed video stream that rapidly evicts early
    XHR response bodies from the 8MB CDP buffer. This collector invokes
    `Network.getResponseBody` IMMEDIATELY upon `Network.loadingFinished` inside the poll
    loop before subsequent media segments can evict it.
    """

    def __init__(self, url_re: re.Pattern = HOT_SEARCH_LIST_URL_RE) -> None:
        self.url_re = url_re
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.fetched: set = set()
        self.records: List[Dict[str, Any]] = []
        self.payloads: List[Dict[str, Any]] = []

    def _fetch_body_now(self, cdp: cdpmod.CDPClient, rid: str, url: str, status: int) -> int:
        captured = 0
        try:
            res = cdp.call("Network.getResponseBody", {"requestId": rid}, timeout=4.0)
            raw = (res or {}).get("body") or ""
            if (res or {}).get("base64Encoded"):
                raw = base64.b64decode(raw).decode("utf-8", errors="replace")
            for pl in parse_json_or_chunked_stream(raw):
                data = pl.get("data") if isinstance(pl.get("data"), dict) else pl
                wlist = data.get("word_list") if isinstance(data.get("word_list"), list) else []
                is_detail = "detail_list=1" in url
                is_secondary = ("main_billboard_count=" in url) and not is_detail
                self.payloads.append(pl)
                self.records.append({
                    "request_id": rid,
                    "url": url,
                    "status": status,
                    "word_count": len(wlist),
                    "is_detail": is_detail,
                    "is_secondary": is_secondary,
                    "payload": pl,
                })
                captured += 1
        except Exception:
            pass
        return captured

    def drain_and_fetch(self, cdp: cdpmod.CDPClient) -> int:
        batch, cdp.events = cdp.events, []
        newly_captured = 0
        for ev in batch:
            m = ev.get("method")
            params = ev.get("params") or {}
            if m == "Network.responseReceived":
                rid = params.get("requestId")
                resp = params.get("response") or {}
                url = resp.get("url") or ""
                status = int(resp.get("status") or 0)
                if rid and status == 200 and self.url_re.search(url):
                    self.pending[rid] = {"url": url, "status": status}
            elif m == "Network.loadingFinished":
                rid = params.get("requestId")
                if rid and rid in self.pending and rid not in self.fetched:
                    self.fetched.add(rid)
                    meta = self.pending[rid]
                    newly_captured += self._fetch_body_now(
                        cdp,
                        rid,
                        meta["url"],
                        int(meta.get("status") or 200),
                    )
        return newly_captured

    def has_full_payload(self, min_items: int = 10) -> bool:
        for rec in self.records:
            wc = int(rec.get("word_count") or 0)
            if rec.get("is_detail") and wc > 0:
                return True
            if not rec.get("is_secondary") and wc >= min_items:
                return True
        if not self.records:
            for pl in self.payloads:
                data = pl.get("data") if isinstance(pl.get("data"), dict) else pl
                wlist = data.get("word_list") if isinstance(data.get("word_list"), list) else []
                if len(wlist) >= min_items:
                    return True
        return False

    def has_any_payload(self) -> bool:
        if any(int(r.get("word_count") or 0) > 0 for r in self.records):
            return True
        for pl in self.payloads:
            data = pl.get("data") if isinstance(pl.get("data"), dict) else pl
            wlist = data.get("word_list") if isinstance(data.get("word_list"), list) else []
            if wlist:
                return True
        return False


# ---------------------------------------------------------------------------
# 1. Feed Browsing (`douyin-ctl.py feed`)
# ---------------------------------------------------------------------------


def _coerce_bool_flag(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    try:
        return int(val) == 1
    except (TypeError, ValueError):
        return None


def _normalize_duration_sec(
    dom_duration: Any = None,
    fiber: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Normalize feed video duration into seconds (float rounded to 2 decimals) or None."""
    if dom_duration is not None and not isinstance(dom_duration, bool):
        try:
            d = float(dom_duration)
            if math.isfinite(d) and d > 0.0:
                return round(d, 2)
        except (TypeError, ValueError):
            pass
    f = fiber if isinstance(fiber, dict) else {}
    raw_f_dur = f.get("duration")
    if raw_f_dur is not None and not isinstance(raw_f_dur, bool):
        try:
            d = float(raw_f_dur)
            if math.isfinite(d) and d > 0.0:
                if isinstance(raw_f_dur, int) and d > 3600.0:
                    return round(d / 1000.0, 2)
                return round(d, 2)
        except (TypeError, ValueError):
            pass
    raw_f_ms = f.get("duration_ms")
    if raw_f_ms is not None and not isinstance(raw_f_ms, bool):
        try:
            dms = float(raw_f_ms)
            if math.isfinite(dms) and dms > 0.0:
                return round(dms / 1000.0, 2)
        except (TypeError, ValueError):
            pass
    return None


def parse_feed_item_snapshot(raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    Combine React Fiber memoizedProps.item (PRIMARY — instant from tick 1, exact integer stats)
    with DOM selectors (fallback) into a normalized feed item dict.
    """
    if not isinstance(raw, dict) or not raw.get("found"):
        return {"found": False, "url": (raw or {}).get("url") or "" if isinstance(raw, dict) else ""}

    fiber = raw.get("fiber") if isinstance(raw.get("fiber"), dict) else {}
    is_live = is_feed_item_live(raw) or bool(fiber.get("is_live"))

    aid = str(
        fiber.get("aweme_id")
        or raw.get("aweme_id")
        or cdpmod.extract_aweme_id(raw.get("url") or "")
        or ""
    ).strip()

    aweme_type = fiber.get("aweme_type")
    if is_live:
        kind = "live"
    elif aweme_type == 163:
        kind = "article"
    elif aweme_type == 68 or raw.get("is_note"):
        kind = "note"
    else:
        kind = "video"

    work_url = (
        f"https://www.douyin.com/{kind}/{aid}"
        if aid and not is_live
        else (raw.get("url") or "")
    )

    author = str(fiber.get("author") or raw.get("author") or "").strip()[:60]
    author_sec_uid = str(fiber.get("author_sec_uid") or raw.get("author_sec_uid") or "").strip()
    title = str(fiber.get("title") or raw.get("title") or "").strip()[:200]
    duration = _normalize_duration_sec(raw.get("duration"), fiber=fiber)

    digg_count = (
        fiber["digg_count"]
        if fiber.get("digg_count") is not None
        else (raw.get("digg_count") or "")
    )
    comment_count = (
        fiber["comment_count"]
        if fiber.get("comment_count") is not None
        else (raw.get("comment_count") or "")
    )
    collect_count = (
        fiber["collect_count"]
        if fiber.get("collect_count") is not None
        else (raw.get("collect_count") or "")
    )
    share_count = (
        fiber["share_count"]
        if fiber.get("share_count") is not None
        else (raw.get("share_count") or "")
    )

    is_liked = (
        _coerce_bool_flag(fiber.get("user_digged"))
        if fiber.get("user_digged") is not None
        else ((raw.get("digg_state") == "video-player-is-digged") if raw.get("digg_state") else None)
    )
    is_collected = (
        _coerce_bool_flag(fiber.get("user_collected"))
        if fiber.get("user_collected") is not None
        else ((raw.get("collect_state") == "video-player-is-collected") if raw.get("collect_state") else None)
    )

    follow_status = normalize_follow_status_int(
        fiber.get("follow_status"),
        fiber.get("follower_status"),
    )
    has_fiber = bool(fiber.get("aweme_id") or fiber.get("digg_count") is not None or fiber.get("author"))

    return {
        "found": True,
        "source": "fiber" if has_fiber else "dom",
        "aweme_id": aid,
        "type": kind,
        "is_live": is_live,
        "url": work_url,
        "author": author,
        "author_sec_uid": author_sec_uid,
        "title": title,
        "duration": duration,
        "is_liked": is_liked,
        "digg_count": digg_count,
        "is_collected": is_collected,
        "collect_count": collect_count,
        "comment_count": comment_count,
        "share_count": share_count,
        "follow_status": follow_status,
    }


def _feed_item_needs_hydration(item: Dict[str, Any]) -> bool:
    if not item.get("found") or item.get("is_live"):
        return False
    missing_author = not str(item.get("author") or "").strip()
    missing_counts = (
        item.get("digg_count") in ("", None)
        and item.get("comment_count") in ("", None)
    )
    return missing_author or missing_counts


def read_active_feed_item(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    raw = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const vw = window.innerWidth || 1280, vh = window.innerHeight || 720;
        const pickVisible = (sel) => {
            const nodes = [...document.querySelectorAll(sel)];
            if (!nodes.length) return null;
            let best = null, bestArea = -1;
            for (const el of nodes) {
                const cs = getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 100 || r.height < 100) continue;
                const ow = Math.max(0, Math.min(vw, r.right) - Math.max(0, r.left));
                const oh = Math.max(0, Math.min(vh, r.bottom) - Math.max(0, r.top));
                const area = ow * oh;
                if (area > bestArea) { bestArea = area; best = el; }
            }
            return bestArea > 0 ? best : null;
        };
        const active = pickVisible('[data-e2e="feed-active-video"]')
            || pickVisible('[data-e2e="feed-live"]')
            || pickVisible('.swiper-slide-active')
            || document.querySelector('[data-e2e="feed-active-video"]')
            || document.querySelector('[data-e2e="feed-live"]')
            || document.querySelector('.swiper-slide-active');
        if (!active) return {found: false, url: location.href};

        // Primary source: React Fiber memoizedProps.item (populated from tick 1 with exact integer stats!)
        const extractFiberItem = (startEl) => {
            if (!startEl) return null;
            const fk = Object.keys(startEl).find(k => k.startsWith('__reactFiber$'));
            if (!fk) return null;
            let cur = startEl[fk];
            for (let d = 0; cur && d < 20; d++, cur = cur.return) {
                const p = cur.memoizedProps;
                if (!p || typeof p !== 'object') continue;
                const it = p.item || p.awemeInfo || p.aweme || null;
                if (it && typeof it === 'object' && (it.awemeId || it.aweme_id || it.stats || it.authorInfo)) {
                    const stats = it.stats || it.statistics || {};
                    const auth = it.authorInfo || it.author || {};
                    const vidObj = it.video || {};
                    const rawDur = it.duration !== undefined
                        ? it.duration
                        : (vidObj.duration !== undefined ? vidObj.duration : null);
                    return {
                        aweme_id: String(it.awemeId || it.aweme_id || '').trim(),
                        aweme_type: it.awemeType !== undefined ? it.awemeType : it.aweme_type,
                        is_live: Boolean(it.isLive || it.cellRoom || it.roomId),
                        title: safe(String(it.desc || '').trim(), 200),
                        author: safe(String(auth.nickname || '').trim(), 60),
                        author_sec_uid: String(auth.secUid || auth.sec_uid || '').trim(),
                        duration_ms: rawDur,
                        follow_status: auth.followStatus !== undefined ? auth.followStatus : auth.follow_status,
                        follower_status: auth.followerStatus !== undefined ? auth.followerStatus : auth.follower_status,
                        digg_count: stats.diggCount !== undefined ? stats.diggCount : stats.digg_count,
                        comment_count: stats.commentCount !== undefined ? stats.commentCount : stats.comment_count,
                        collect_count: stats.collectCount !== undefined ? stats.collectCount : stats.collect_count,
                        share_count: stats.shareCount !== undefined ? stats.shareCount : stats.share_count,
                        user_digged: it.userDigged !== undefined ? it.userDigged : it.user_digged,
                        user_collected: it.userCollected !== undefined ? it.userCollected : it.collect_stat,
                    };
                }
            }
            return null;
        };
        const fiber = extractFiberItem(active) || extractFiberItem(active.firstElementChild);

        const vid = (active.getAttribute('data-e2e-vid') || '').trim();
        const isLiveEl = Boolean(
            active.getAttribute('data-e2e') === 'feed-live'
            || active.querySelector('[data-e2e="feed-live"], [data-e2e="live-room-entry"], [class*="live-card"], [class*="living"]')
        );
        const authorEl = active.querySelector('[data-e2e="feed-video-nickname"], [data-e2e="video-author-name"], a[href*="/user/"]');
        const authorHref = authorEl ? (authorEl.getAttribute('href') || (authorEl.closest('a[href*="/user/"]') ? authorEl.closest('a[href*="/user/"]').getAttribute('href') : '') || '') : '';
        const secM = authorHref.match(/\\/user\\/([^/?#]+)/);
        const descEl = active.querySelector('[data-e2e="video-desc"]');
        const diggEl = active.querySelector('[data-e2e="video-player-digg"]');
        const collectEl = active.querySelector('[data-e2e="video-player-collect"]');
        const commentEl = active.querySelector('[data-e2e="feed-comment-icon"]');
        const shareEl = active.querySelector('[data-e2e="video-player-share"]');
        const vidEl = active.querySelector('video');
        const domDur = (vidEl && Number.isFinite(vidEl.duration) && vidEl.duration > 0)
            ? +vidEl.duration.toFixed(2)
            : null;
        const hasCarousel = Boolean(active.querySelector('.dySwiperSlide, [data-e2e="note-detail"]'));
        const bodyTxt = safe((active.innerText || '').trim(), 240);
        return {
            found: true,
            url: location.href,
            fiber,
            aweme_id: vid,
            duration: domDur,
            has_live_el: isLiveEl,
            live_hint_text: bodyTxt,
            author: authorEl ? safe((authorEl.innerText || '').trim().replace(/^@/, ''), 60) : '',
            author_sec_uid: (secM && secM[1] !== 'self') ? decodeURIComponent(secM[1]) : '',
            title: descEl ? safe((descEl.innerText || '').trim(), 200) : '',
            is_note: hasCarousel,
            digg_state: diggEl ? (diggEl.getAttribute('data-e2e-state') || '') : '',
            digg_count: diggEl ? safe((diggEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            collect_state: collectEl ? (collectEl.getAttribute('data-e2e-state') || '') : '',
            collect_count: collectEl ? safe((collectEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            comment_count: commentEl ? safe((commentEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
            share_count: shareEl ? safe((shareEl.innerText || '').trim().replace(/\\s+/g, ' '), 30) : '',
        };
    })()""") or {"found": False}

    return parse_feed_item_snapshot(raw)


def _feed_item_signature(item: Dict[str, Any]) -> str:
    return f"{item.get('aweme_id') or ''}|{item.get('author') or ''}|{(item.get('title') or '')[:30]}"


def _settle_feed_item_hydration(cdp: cdpmod.CDPClient, cur: Dict[str, Any], max_wait_s: float = 1.2) -> Dict[str, Any]:
    """Wait briefly when an active feed slide has flipped aweme_id but author/counts are still hydrating."""
    if not _feed_item_needs_hydration(cur):
        return cur
    dl = time.time() + max_wait_s
    best = cur
    while time.time() < dl:
        time.sleep(0.18)
        nxt = read_active_feed_item(cdp)
        if nxt.get("found"):
            best = nxt
            if not _feed_item_needs_hydration(best):
                return best
    return best


def _advance_one_feed_item(cdp: cdpmod.CDPClient, direction: str = "next") -> Tuple[bool, str, Dict[str, Any]]:
    before = read_active_feed_item(cdp)
    sig_before = _feed_item_signature(before)

    try:
        cdp.eval_js("if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); true;")
    except Exception:
        pass

    key = "ArrowDown" if direction == "next" else "ArrowUp"
    cdp.dispatch_key(key)

    def _poll_changed(timeout_s: float = 2.0) -> Tuple[bool, Dict[str, Any]]:
        dl = time.time() + timeout_s
        cur = before
        while time.time() < dl:
            time.sleep(0.18)
            cur = read_active_feed_item(cdp)
            if cur.get("found") and _feed_item_signature(cur) != sig_before:
                cur = _settle_feed_item_hydration(cdp, cur, max_wait_s=1.2)
                return True, cur
        return False, cur

    ok, cur = _poll_changed(2.0)
    if ok:
        return True, f"key_{key}", cur

    arrow_e2e = "video-switch-next-arrow" if direction == "next" else "video-switch-prev-arrow"
    arrow_pt = cdp.eval_js(f"""(() => {{
        const el = document.querySelector('[data-e2e="{arrow_e2e}"]');
        if (!el) return null;
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return null;
        return {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}};
    }})()""")
    if arrow_pt:
        cdp.human_click(arrow_pt["x"], arrow_pt["y"])
        ok_a, cur_a = _poll_changed(2.0)
        if ok_a:
            return True, f"arrow_click_{direction}", cur_a

    delta = 460 if direction == "next" else -460
    cdpmod.human_scroll(cdp, delta_y=delta, x=640, y=360)
    ok2, cur2 = _poll_changed(2.0)
    if ok2:
        return True, f"wheel_{direction}", cur2

    return False, f"stuck_{direction}", cur2


def _format_browse_feed_item(item: Dict[str, Any], dwell_sec: float) -> Dict[str, Any]:
    """Project a hydrated feed item snapshot into the compact browse item schema."""
    return {
        "aweme_id": str(item.get("aweme_id") or "").strip(),
        "type": str(item.get("type") or ("live" if item.get("is_live") else "video")),
        "url": str(item.get("url") or ""),
        "title": str(item.get("title") or ""),
        "author": str(item.get("author") or ""),
        "author_sec_uid": str(item.get("author_sec_uid") or ""),
        "duration": item.get("duration"),
        "digg_count": item.get("digg_count"),
        "comment_count": item.get("comment_count"),
        "collect_count": item.get("collect_count"),
        "is_live": bool(item.get("is_live", False)),
        "dwell_sec": round(max(0.0, float(dwell_sec)), 2),
    }


def _dwell_with_budget(
    target_sec: float,
    budget: cdpmod.TaskBudget,
    stage: str = "feed_browse",
    detail: str = "",
) -> float:
    """Sleep naturally up to target_sec while honoring TaskBudget timeout and stderr heartbeats."""
    if target_sec <= 0.0 or budget.expired():
        return 0.0
    eff = budget.cap_timeout(target_sec)
    if eff <= 0.0:
        return 0.0
    slept = 0.0
    hb = budget.heartbeat_s
    if hb > 0.0 and eff > hb:
        rem = eff
        while rem > 0.0:
            if budget.expired():
                break
            chunk = min(rem, hb, budget.cap_timeout(rem))
            if chunk <= 0.0:
                break
            time.sleep(chunk)
            slept += chunk
            rem -= chunk
            if rem > 0.0:
                budget.beat(stage, detail)
    else:
        time.sleep(eff)
        slept = eff
    return round(slept, 2)


def run_feed(
    args: argparse.Namespace,
    budget: Optional[cdpmod.TaskBudget] = None,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    source = getattr(args, "source", "recommend")
    url_map = {
        "recommend": "https://www.douyin.com/?recommend=1&from_nav=1",
        "follow": "https://www.douyin.com/follow?from_nav=1",
        "friend": "https://www.douyin.com/friend?from_nav=1",
    }
    feed_url = url_map.get(source, url_map["recommend"])
    steps_next = int(getattr(args, "next", 0) or 0)
    steps_prev = int(getattr(args, "prev", 0) or 0)
    skip_live = bool(getattr(args, "skip_live", True))
    do_park = bool(getattr(args, "park", False))

    raw_browse = int(getattr(args, "browse", 0) or 0)
    if raw_browse < 0:
        return {"ok": False, "error": f"invalid_browse_count:{raw_browse}"}, cdpmod.EXIT_INVALID_ARG
    browse_mode = raw_browse >= 1
    requested_n = max(1, min(BROWSE_MAX_ITEMS, raw_browse)) if browse_mode else 0

    min_dwell, max_dwell = (1.8, 4.0)
    eff_budget: Optional[cdpmod.TaskBudget] = budget
    if browse_mode:
        try:
            min_dwell, max_dwell = parse_dwell_range(
                getattr(args, "dwell", DEFAULT_BROWSE_DWELL)
            )
        except ValueError as e:
            return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG
        if eff_budget is None:
            raw_timeout = getattr(args, "timeout", None)
            timeout_s = DEFAULT_BROWSE_TIMEOUT if raw_timeout is None else max(0.0, float(raw_timeout))
            raw_hb = getattr(args, "heartbeat", None)
            heartbeat_s = DEFAULT_BROWSE_HEARTBEAT if raw_hb is None else max(0.0, float(raw_hb))
            eff_budget = cdpmod.TaskBudget(timeout_s=timeout_s, heartbeat_s=heartbeat_s)

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    try:
        cdp.bring_to_front()
        cur_url = str(cdp.eval_js("location.href", timeout=5.0) or "")
        already_on_feed = False
        if source == "follow" and "/follow" in cur_url:
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))
        elif source == "friend" and "/friend" in cur_url:
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))
        elif source == "recommend" and "douyin.com" in cur_url and "/jingxuan" not in cur_url and not any(
            seg in cur_url for seg in ("/video/", "/note/", "/user/", "/search/", "/chat", "/follow", "/friend", "/hot")
        ):
            already_on_feed = bool(read_active_feed_item(cdp).get("found"))

        if not already_on_feed:
            cdp.pause_media()
            cdp.call("Page.navigate", {"url": feed_url}, timeout=20.0)
            clicked_nav = False
            nav_wait = eff_budget.cap_timeout(15.0) if (browse_mode and eff_budget is not None) else 15.0
            dl = time.time() + nav_wait
            while time.time() < dl:
                if browse_mode and eff_budget is not None:
                    if eff_budget.expired():
                        break
                    eff_budget.beat("feed_browse", "navigating")
                time.sleep(0.30)
                try:
                    if read_active_feed_item(cdp).get("found"):
                        break
                    if source == "recommend" and not clicked_nav:
                        u_now = str(cdp.eval_js("location.href") or "")
                        if "/jingxuan" in u_now:
                            nav_pt = cdp.eval_js("""(() => {
                                const a = [...document.querySelectorAll('a[href]')].find(e => (e.innerText || '').trim() === '推荐' && e.getBoundingClientRect().left < 200);
                                if (!a) return null;
                                const r = a.getBoundingClientRect();
                                return {x: r.x + r.width/2, y: r.y + r.height/2};
                            })()""")
                            if nav_pt:
                                cdp.human_click(nav_pt["x"], nav_pt["y"])
                                clicked_nav = True
                except Exception:
                    pass
            if not (browse_mode and eff_budget is not None and eff_budget.expired()):
                time.sleep(0.6)

        if browse_mode:
            assert eff_budget is not None

            def _maybe_park() -> Optional[Dict[str, Any]]:
                if not do_park:
                    return None
                try:
                    return cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
                except Exception as pe:
                    return {"parked": False, "error": repr(pe)[:160]}

            def _safety_abort_if_needed(collected: List[Dict[str, Any]], skipped: int) -> Optional[Tuple[Dict[str, Any], int]]:
                s = cdpmod.check_safety(cdp)
                if not (s.get("captcha_detected") or s.get("login_expired")):
                    return None
                reason = "captcha_detected" if s.get("captcha_detected") else "login_expired"
                cdpmod.log_safety_pause(f"feed_{reason}", f"url={s.get('url', '')}")
                cdp.pause_media()
                park_info = _maybe_park()
                return {
                    "ok": False,
                    "mode": "browse",
                    "source": source,
                    "reused_feed_page": already_on_feed,
                    "error": reason,
                    "safety": s,
                    "requested": requested_n,
                    "returned": len(collected),
                    "items": collected,
                    "item": collected[-1] if collected else None,
                    "skipped_lives": skipped,
                    "timed_out": eff_budget.timed_out,
                    "park": park_info,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_CAPTCHA_OR_AUTH

            items: List[Dict[str, Any]] = []
            seen_ids: set = set()
            seen_sigs: set = set()
            skipped_lives = 0

            aborted = _safety_abort_if_needed(items, skipped_lives)
            if aborted is not None:
                return aborted

            cdp.pause_media()

            def _is_duplicate(cand: Dict[str, Any]) -> bool:
                aid = str(cand.get("aweme_id") or "").strip()
                if aid:
                    return aid in seen_ids
                sig = _feed_item_signature(cand)
                return bool(sig and sig in seen_sigs)

            def _mark_seen(cand: Dict[str, Any]) -> None:
                aid = str(cand.get("aweme_id") or "").strip()
                if aid:
                    seen_ids.add(aid)
                sig = _feed_item_signature(cand)
                if sig:
                    seen_sigs.add(sig)

            def _skip_live_rooms(cur: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Tuple[Dict[str, Any], int]]]:
                nonlocal skipped_lives
                live_skips = 0
                while skip_live and cur.get("found") and cur.get("is_live") and live_skips < 4:
                    if eff_budget.expired():
                        break
                    live_skips += 1
                    skipped_lives += 1
                    _dwell_with_budget(
                        random.uniform(0.35, 0.75),
                        eff_budget,
                        "feed_browse",
                        f"skip_live={skipped_lives}",
                    )
                    if eff_budget.expired():
                        break
                    moved_l, _, cur = _advance_one_feed_item(cdp, direction="next")
                    cdp.pause_media()
                    abort_l = _safety_abort_if_needed(items, skipped_lives)
                    if abort_l is not None:
                        return cur, abort_l
                    if cur.get("found"):
                        cur = _settle_feed_item_hydration(cdp, cur, max_wait_s=1.2)
                    if not moved_l:
                        break
                return cur, None

            # Item 1 (genuinely displayed on active feed UI)
            current = _settle_feed_item_hydration(cdp, read_active_feed_item(cdp), max_wait_s=1.2)
            current, abort_res = _skip_live_rooms(current)
            if abort_res is not None:
                return abort_res

            if current.get("found") and not (skip_live and current.get("is_live")):
                dwell_s = _dwell_with_budget(
                    random.uniform(min_dwell, max_dwell),
                    eff_budget,
                    "feed_browse",
                    f"item=1/{requested_n}",
                )
                entry = _format_browse_feed_item(current, dwell_sec=dwell_s)
                items.append(entry)
                _mark_seen(current)
                eff_budget.beat(
                    "feed_browse",
                    f"item={len(items)}/{requested_n} aweme_id={entry['aweme_id'] or 'unknown'}",
                    force=True,
                )

            # Items 2..N: genuinely advance one item at a time in the live UI
            consecutive_dups = 0
            while len(items) < requested_n:
                if eff_budget.expired():
                    break
                moved, _, current = _advance_one_feed_item(cdp, direction="next")
                cdp.pause_media()

                abort_step = _safety_abort_if_needed(items, skipped_lives)
                if abort_step is not None:
                    return abort_step

                if not moved or not current.get("found"):
                    break

                current = _settle_feed_item_hydration(cdp, current, max_wait_s=1.2)
                current, abort_live = _skip_live_rooms(current)
                if abort_live is not None:
                    return abort_live

                if not current.get("found") or (skip_live and current.get("is_live")):
                    break

                if _is_duplicate(current):
                    consecutive_dups += 1
                    if consecutive_dups >= 3 or eff_budget.expired():
                        break
                    _dwell_with_budget(
                        random.uniform(0.35, 0.70),
                        eff_budget,
                        "feed_browse",
                        "dedupe_advance",
                    )
                    continue

                consecutive_dups = 0
                dwell_s = _dwell_with_budget(
                    random.uniform(min_dwell, max_dwell),
                    eff_budget,
                    "feed_browse",
                    f"item={len(items) + 1}/{requested_n}",
                )
                entry = _format_browse_feed_item(current, dwell_sec=dwell_s)
                items.append(entry)
                _mark_seen(current)
                eff_budget.beat(
                    "feed_browse",
                    f"item={len(items)}/{requested_n} aweme_id={entry['aweme_id'] or 'unknown'}",
                    force=True,
                )

            cdp.pause_media()
            diag: Dict[str, Any] = {}
            if not items:
                diag = cdpmod.capture_failure_diag(
                    cdp,
                    "feed_browse_empty",
                    hint={"source": source, "requested": requested_n, "timed_out": eff_budget.timed_out},
                )
            park_info = _maybe_park()
            return {
                "ok": bool(items),
                "mode": "browse",
                "source": source,
                "reused_feed_page": already_on_feed,
                "requested": requested_n,
                "returned": len(items),
                "items": items,
                "item": items[-1] if items else None,
                "skipped_lives": skipped_lives,
                "timed_out": eff_budget.timed_out,
                "park": park_info,
                "ms": round((time.time() - t0) * 1000, 1),
                **diag,
            }, (cdpmod.EXIT_OK if items else cdpmod.EXIT_FAILED_DEFINITE)

        # Legacy single-item / --next / --prev mode (100% backward compatible)
        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"feed_{reason}", f"url={safety['url']}")
            return {"ok": False, "error": reason, "safety": safety, "ms": round((time.time() - t0) * 1000, 1)}, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cdp.pause_media()
        history: List[Dict[str, Any]] = []
        skipped_lives = 0
        current = _settle_feed_item_hydration(cdp, read_active_feed_item(cdp), max_wait_s=1.2)

        total_moves = steps_next if steps_next > 0 else steps_prev
        direction = "next" if steps_next > 0 else "prev"

        for _ in range(total_moves):
            cdpmod.human_pause(0.45, 1.05)
            moved, method, current = _advance_one_feed_item(cdp, direction=direction)
            cdp.pause_media()
            history.append({"moved": moved, "method": method, "aweme_id": current.get("aweme_id"), "is_live": current.get("is_live")})
            if not moved:
                break

        if skip_live and current.get("is_live"):
            for _ in range(3):
                skipped_lives += 1
                cdpmod.human_pause(0.35, 0.75)
                moved, method, current = _advance_one_feed_item(cdp, direction="next")
                cdp.pause_media()
                history.append({"moved": moved, "method": f"skip_live:{method}", "aweme_id": current.get("aweme_id"), "is_live": current.get("is_live")})
                if not moved or not current.get("is_live"):
                    break

        cdp.pause_media()
        park_info = None
        if do_park:
            park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)

        return {
            "ok": bool(current.get("found")),
            "source": source,
            "reused_feed_page": already_on_feed,
            "item": current,
            "skipped_lives": skipped_lives,
            "moves": history,
            "park": park_info,
            "ms": round((time.time() - t0) * 1000, 1),
        }, (cdpmod.EXIT_OK if current.get("found") else cdpmod.EXIT_FAILED_DEFINITE)
    finally:
        cdp.close()


# ---------------------------------------------------------------------------
# 1B. Read-Only Hotboard (`douyin-ctl.py hotboard`)
# ---------------------------------------------------------------------------


def _read_hotboard_dom_fallback(
    cdp: cdpmod.CDPClient,
    limit: int = DEFAULT_HOTBOARD_LIMIT,
) -> List[Dict[str, Any]]:
    raw_links = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const container = document.querySelector('[data-e2e="feed-right-list-container"]');
        const links = container
            ? [...container.querySelectorAll('li a[href*="/hot/"]')]
            : [...document.querySelectorAll('a[href*="/hot/"]')].filter(
                a => !a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')
              );
        const out = [];
        for (let i = 0; i < links.length; i++) {
            const a = links[i];
            const href = a.getAttribute('href') || '';
            const li = a.closest('li') || a;
            const text = safe((a.innerText || '').trim().replace(/\\s+/g, ' '), 160);
            const rowText = safe((li.innerText || '').trim().replace(/\\s+/g, ' '), 220);
            out.push({
                dom_index: i,
                href,
                text,
                row_text: rowText,
            });
        }
        return out;
    })()""")
    if not isinstance(raw_links, list):
        return []
    return parse_hotboard_dom_links(raw_links, limit=limit)


def run_hotboard(
    args: argparse.Namespace,
    budget: Optional[cdpmod.TaskBudget] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Read-only Douyin hotboard (/hot) fetcher on work Tab.
    Immediately calls Network.getResponseBody upon Network.loadingFinished inside the poll loop
    so /hot's auto-playing feed video stream cannot evict XHR bodies from the 8MB CDP buffer.
    Falls back to `[data-e2e="feed-right-list-container"] li a[href*="/hot/"]` DOM links if XHR unavailable.
    """
    t0 = time.time()
    limit = max(1, min(HOTBOARD_MAX_LIMIT, int(getattr(args, "limit", DEFAULT_HOTBOARD_LIMIT) or DEFAULT_HOTBOARD_LIMIT)))
    include_trending = bool(getattr(args, "include_trending", False))
    no_park = bool(getattr(args, "no_park", False))

    eff_budget = budget
    if eff_budget is None:
        raw_timeout = getattr(args, "timeout", None)
        timeout_s = DEFAULT_HOTBOARD_TIMEOUT if raw_timeout is None else max(0.0, float(raw_timeout))
        raw_hb = getattr(args, "heartbeat", None)
        heartbeat_s = DEFAULT_HOTBOARD_HEARTBEAT if raw_hb is None else max(0.0, float(raw_hb))
        eff_budget = cdpmod.TaskBudget(timeout_s=timeout_s, heartbeat_s=heartbeat_s)

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    hot_net = HotboardNetworkCapture(HOT_SEARCH_LIST_URL_RE)
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    result_payload: Dict[str, Any] = {}

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()

        eff_budget.beat("hotboard", "navigating")
        nav_timeout = eff_budget.cap_timeout(20.0, floor_s=5.0) if eff_budget.deadline is not None else 20.0
        cdp.call("Page.navigate", {"url": HOTBOARD_URL}, timeout=max(5.0, nav_timeout))

        min_full_items = 10
        wait_cap = eff_budget.cap_timeout(14.0) if eff_budget.deadline is not None else 14.0
        poll_start = eff_budget.elapsed()
        first_partial_el: Optional[float] = None
        first_dom_el: Optional[float] = None
        tick_idx = 0

        while (eff_budget.elapsed() - poll_start) < wait_cap and not eff_budget.expired():
            tick_idx += 1
            cdp.pump_events(0.15)
            hot_net.drain_and_fetch(cdp)
            cdp.pause_media()
            eff_budget.beat("hotboard", f"waiting_xhr payloads={len(hot_net.payloads)}")

            if hot_net.has_full_payload(min_items=min_full_items):
                cdp.pump_events(0.15)
                hot_net.drain_and_fetch(cdp)
                cdp.pause_media()
                break

            now_el = eff_budget.elapsed()
            if hot_net.has_any_payload():
                if first_partial_el is None:
                    first_partial_el = now_el
                elif (now_el - first_partial_el) >= 2.5:
                    break
            elif tick_idx % 4 == 0:
                try:
                    dom_count = int(cdp.eval_js(
                        'document.querySelectorAll(\'[data-e2e="feed-right-list-container"] li a[href*="/hot/"]\').length',
                        timeout=3.0,
                    ) or 0)
                    if dom_count > 0:
                        if first_dom_el is None:
                            first_dom_el = now_el
                        elif (now_el - first_dom_el) >= 1.5:
                            break
                except Exception:
                    pass

        cdp.pause_media()
        hot_net.drain_and_fetch(cdp)

        safety = cdpmod.check_safety(cdp)
        if safety.get("login_expired") and not safety.get("captcha_detected"):
            cdp.pump_events(0.60)
            hot_net.drain_and_fetch(cdp)
            cdp.pause_media()
            safety = cdpmod.check_safety(cdp)

        if safety.get("captcha_detected") or safety.get("login_expired"):
            reason = "captcha_detected" if safety.get("captcha_detected") else "login_expired"
            cdpmod.log_safety_pause(f"hotboard_{reason}", f"url={safety.get('url', '')}")
            result_payload = {
                "ok": False,
                "error": reason,
                "safety": safety,
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cur_url = str(cdp.eval_js("location.href", timeout=5.0) or HOTBOARD_URL)
        xhr_source = hot_net.records if hot_net.records else hot_net.payloads
        parsed = parse_hotboard_payloads(
            xhr_source,
            limit=limit,
            include_trending=include_trending,
        )

        if parsed["items"]:
            result_payload = {
                "ok": True,
                "url": cur_url,
                "source": "xhr",
                "active_time": parsed["active_time"],
                "count": len(parsed["items"]),
                "total_available": parsed["total_available"],
                "items": parsed["items"],
                "trending": parsed["trending"],
                "trending_desc": parsed["trending_desc"],
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_OK

        dom_items = _read_hotboard_dom_fallback(cdp, limit=limit)
        if dom_items:
            result_payload = {
                "ok": True,
                "url": cur_url,
                "source": "dom",
                "active_time": parsed["active_time"],
                "count": len(dom_items),
                "total_available": len(dom_items),
                "items": dom_items,
                "trending": parsed["trending"],
                "trending_desc": parsed["trending_desc"],
                "timed_out": eff_budget.timed_out,
                "ms": round((time.time() - t0) * 1000, 1),
            }
            return result_payload, cdpmod.EXIT_OK

        diag = cdpmod.capture_failure_diag(
            cdp,
            "hotboard_empty",
            hint={
                "url": cur_url,
                "xhr_payloads": len(hot_net.payloads),
                "timed_out": eff_budget.timed_out,
            },
        )
        result_payload = {
            "ok": False,
            "error": "hotboard_items_empty",
            "url": cur_url,
            "source": "none",
            "active_time": "",
            "count": 0,
            "total_available": 0,
            "items": [],
            "trending": [],
            "trending_desc": "",
            "timed_out": eff_budget.timed_out,
            "ms": round((time.time() - t0) * 1000, 1),
            **diag,
        }
        return result_payload, cdpmod.EXIT_FAILED_DEFINITE
    finally:
        if not no_park:
            try:
                park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


# ---------------------------------------------------------------------------
# 2. Rich Profile + Multi-Tab (`douyin-ctl.py profile [--tab posts|likes|favorites]`)
# ---------------------------------------------------------------------------


def _read_profile_dom_info(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    raw = cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        // Strictly scope to profile header ([data-e2e="user-info"]) and exclude global header/sidebar
        const info = document.querySelector('[data-e2e="user-info"]');
        const pickHeading = () => {
            if (info) {
                const h = info.querySelector('h1');
                if (h) return h;
            }
            const h1s = [...document.querySelectorAll('h1')].filter(
                el => !el.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')
            );
            return h1s[0] || null;
        };
        const nameEl = pickHeading();
        const infoText = safe((info ? info.innerText : '') || '', 1200);
        const uidMatch = infoText.match(/抖音号[：:]\\s*([A-Za-z0-9._-]+)/);
        const extractIpFromText = (txt) => {
            const m = String(txt || '').match(/IP属地[：:]\\s*([^\\n|·•]{1,32})/);
            if (!m) return '';
            return m[1].split(/\\s{2,}|\\s+(?:抖音号|关注|粉丝|获赞)/)[0].trim();
        };
        let ipLocation = extractIpFromText(infoText);
        if (!ipLocation) {
            const mainRoot = document.querySelector('main, [data-e2e="user-detail"], [class*="user-detail"], [class*="UserDetail"]') || document.body;
            if (mainRoot) {
                const ipNodes = [...mainRoot.querySelectorAll('span, div, p')].filter(el => {
                    if (el.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')) return false;
                    if (el.children.length > 1) return false;
                    const t = (el.innerText || '').trim();
                    return t.length > 0 && t.length <= 48 && /IP属地[：:]/.test(t);
                });
                for (const n of ipNodes) {
                    const got = extractIpFromText(n.innerText || '');
                    if (got) { ipLocation = got; break; }
                }
            }
        }
        const sigEl = info
            ? info.querySelector('[data-e2e="user-signature"], [class*="signature"]')
            : null;
        const followBtn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        const followText = followBtn ? safe((followBtn.innerText || '').trim(), 20) : '';
        const secM = (location.pathname || '').match(/\\/user\\/([^/?#]+)/);
        const secUid = (secM && secM[1] !== 'self') ? decodeURIComponent(secM[1]) : '';
        const titleClean = safe((document.title || '').replace(/的抖音.*$/, '').trim(), 60);
        // Extract exact public works count from top profile tab ("作品 2") on /user/self
        let publicAwemeCount = null;
        const tabEls = [...document.querySelectorAll('[role="tab"].semi-tabs-tab-line, [role="tab"].semi-tabs-tab, [role="tab"]')];
        for (const t of tabEls) {
            if (t.closest('#douyin-header, header')) continue;
            const r = t.getBoundingClientRect();
            if (r.width < 16 || r.height < 16) continue;
            const txt = (t.innerText || '').trim().replace(/\\s+/g, '');
            const wm = txt.match(/^作品(\\d+)$/);
            if (wm) { publicAwemeCount = parseInt(wm[1], 10); break; }
        }
        return {
            nickname: nameEl ? safe((nameEl.innerText || '').trim(), 60) : titleClean,
            sec_uid: secUid,
            unique_id: uidMatch ? uidMatch[1] : '',
            ip_location: ipLocation,
            signature: sigEl ? safe((sigEl.innerText || '').trim(), 200) : '',
            follow_btn_text: followText,
            public_aweme_count: publicAwemeCount,
            url: location.href,
        };
    })()""")
    return raw if isinstance(raw, dict) else {"nickname": "", "url": ""}


def _click_profile_tab(cdp: cdpmod.CDPClient, tab: str) -> Dict[str, Any]:
    """
    Locate and click a clickable profile tab header ([role="tab"].semi-tabs-tab) matching 作品/喜欢/收藏.
    NOTE: [data-e2e="user-work-tab|user-like-tab|user-favorite-tab"] are role="tabpanel" panes (0x0 when inactive) — NEVER click them!
    Also inspects [data-e2e="user-tab-icon"] (lock SVG) on the tab header to detect private likes immediately.
    """
    label = {"posts": "作品", "likes": "喜欢", "favorites": "收藏"}.get(tab, tab)
    label_js = json.dumps(label)
    pt = cdp.eval_js(f"""(() => {{
        const label = {label_js};
        const matchTab = (el) => {{
            if (el.getAttribute('role') === 'tabpanel') return false;
            if (el.closest('#douyin-header, header')) return false;
            const r = el.getBoundingClientRect();
            if (r.width < 20 || r.height < 16 || r.width > 260 || r.height > 80) return false;
            if (r.top < 50 || r.top > window.innerHeight) return false;
            const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
            return txt === label || new RegExp('^' + label + '[0-9.万wWkK]*$').test(txt);
        }};
        // Priority 1: Semi UI tab headers ([role="tab"].semi-tabs-tab / [role="tab"])
        let cands = [...document.querySelectorAll('[role="tab"].semi-tabs-tab, [role="tab"]')].filter(matchTab);
        // Priority 2: Fallback text match inside tablist (excluding tabpanels)
        if (!cands.length) {{
            const tabRoot = document.querySelector('[role="tablist"], [class*="semi-tabs-bar"]') || document;
            cands = [...tabRoot.querySelectorAll('div, span, a, button')].filter(matchTab);
            cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
        }}
        const target = cands[0] || null;
        if (!target) return {{found: false, has_lock_icon: false}};
        target.scrollIntoView({{block: 'center', inline: 'nearest'}});
        const r = target.getBoundingClientRect();
        const hasLockIcon = Boolean(target.querySelector('[data-e2e="user-tab-icon"]'));
        return {{
            found: true,
            has_lock_icon: hasLockIcon,
            text: (target.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 40),
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        }};
    }})()""") or {"found": False, "has_lock_icon": False}

    if not pt.get("found"):
        return pt
    cdp.human_click(pt["x"], pt["y"])
    time.sleep(0.45)
    return pt


def _read_profile_tab_dom_works(cdp: cdpmod.CDPClient, tab: str, limit: int) -> Dict[str, Any]:
    list_sel = {
        "posts": '[data-e2e="user-post-list"], [data-e2e="user-work-tab"]',
        "likes": '[data-e2e="user-like-list"], [data-e2e="user-like-tab"]',
        "favorites": '[data-e2e="user-collect-list"], [data-e2e="user-favorite-tab"]',
    }.get(tab, '[data-e2e="user-post-list"], [data-e2e="user-work-tab"]')
    sel_js = json.dumps(list_sel)
    return cdp.eval_js(f"""(() => {{
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const container = document.querySelector({sel_js})
            || document.querySelector('[data-e2e="user-post-list"]')
            || document.querySelector('[data-e2e="user-like-tab"]')
            || document.querySelector('[data-e2e="user-favorite-tab"]')
            || document;
        const containerText = safe((container && container !== document ? container.innerText : '') || '', 400);
        const links = [...container.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]')];
        const out = [];
        const seen = new Set();
        for (const a of links) {{
            const href = a.getAttribute('href') || '';
            const m = href.match(/\\/(video|note|article)\\/(\\d{{15,22}})/);
            if (!m) continue;
            const aid = m[2];
            if (seen.has(aid)) continue;
            seen.add(aid);
            const card = a.closest('li') || a;
            const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
            const isTop = /置顶/.test(txt);
            out.push({{
                aweme_id: aid,
                type: m[1],
                url: `https://www.douyin.com/${{m[1]}}/${{aid}}`,
                title: txt,
                is_top: isTop,
            }});
            if (out.length >= {limit}) break;
        }}
        return {{
            items: out,
            notice_text: out.length === 0 ? containerText : '',
            url: location.href,
        }};
    }})()""") or {"items": [], "notice_text": "", "url": ""}


def run_profile(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    raw_target = getattr(args, "target", "self") or "self"
    try:
        profile_url = normalize_profile_url(raw_target)
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    tab = str(getattr(args, "tab", "posts") or "posts").strip().lower()
    if tab not in ("posts", "likes", "favorites"):
        return {"ok": False, "error": f"invalid_profile_tab:{tab}"}, cdpmod.EXIT_INVALID_ARG

    limit = max(1, min(30, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))
    is_self = raw_target.strip().lower() == "self" or profile_url.rstrip("/").endswith("/user/self")
    expected_sec_uid = "" if is_self else (extract_sec_uid_from_url(profile_url) or "")
    target_profile_key = "profile_self" if is_self else "profile_other"

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({
        "profile_self": USER_PROFILE_SELF_URL_RE,
        "profile_other": USER_PROFILE_OTHER_URL_RE,
        "posts": POST_LIST_URL_RE,
        "likes": FAVORITE_LIST_URL_RE,
        "favorites": COLLECTION_LIST_URL_RE,
    })
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": profile_url}, timeout=20.0)

        # Wait for profile hydration (strictly require target_profile_key; for tab=="posts",
        # do NOT break on user-info/profile XHR alone while posts XHR & post-list DOM are still loading!)
        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            has_profile_xhr = bool(net.get(target_profile_key))
            has_posts_xhr = bool(net.get("posts"))
            if has_posts_xhr and has_profile_xhr:
                time.sleep(0.35)
                net.collect(cdp)
                break
            try:
                raw_dom = cdp.eval_js("""(() => {
                    const info = document.querySelector('[data-e2e="user-info"]');
                    const list = document.querySelector('[data-e2e="user-post-list"], [data-e2e="user-work-tab"]');
                    const listText = list ? String(list.innerText || '').slice(0, 300) : '';
                    return {
                        has_info_dom: Boolean(info && (info.innerText || '').trim().length > 10),
                        has_posts_dom: Boolean(list && list.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]').length > 0),
                        has_empty_or_private_dom: /暂无作品|还没有发布作品|私密账号|该账号已设为私密|不可见/.test(listText),
                    };
                })()""")
                dom_flags = raw_dom if isinstance(raw_dom, dict) else {}
                has_info_dom = bool(dom_flags.get("has_info_dom"))
                has_posts_dom = bool(dom_flags.get("has_posts_dom"))
                has_empty_dom = bool(dom_flags.get("has_empty_or_private_dom"))

                if tab != "posts":
                    # Switching to likes/favorites only needs profile header + profile XHR ready
                    if (has_profile_xhr and has_info_dom) or (has_info_dom and time.time() > dl - 6.0):
                        time.sleep(0.35)
                        net.collect(cdp)
                        break
                else:
                    if has_posts_xhr and has_info_dom:
                        time.sleep(0.35)
                        net.collect(cdp)
                        break
                    if has_posts_dom:
                        # Post cards rendered in DOM; give /aweme/v1/web/aweme/post/ a brief window to finish
                        for _ in range(2):
                            cdp.pump_events(0.25)
                            net.collect(cdp)
                            if net.get("posts"):
                                break
                        break
                    if has_profile_xhr:
                        cur_u = extract_raw_profile_user(net.get(target_profile_key), expected_sec_uid=expected_sec_uid)
                        known_empty = bool(
                            isinstance(cur_u, dict)
                            and (cur_u.get("aweme_count") == 0 or cur_u.get("secret") == 1)
                        )
                        if known_empty or has_empty_dom:
                            time.sleep(0.35)
                            net.collect(cdp)
                            break
                    if has_info_dom and time.time() > dl - 2.0:
                        net.collect(cdp)
                        break
            except Exception:
                pass

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            # Retry once after brief settle in case navigation was mid-hydration
            cdp.pump_events(0.80)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"profile_{reason}", f"url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        dom_profile = _read_profile_dom_info(cdp)
        # Only infer is_self when caller passed their own sec_uid explicitly AND it literally matches self_user.sec_uid
        if not is_self and expected_sec_uid and not net.get("profile_other"):
            self_user = extract_raw_profile_user(net.get("profile_self"))
            if isinstance(self_user, dict) and str(self_user.get("sec_uid") or "").strip() == expected_sec_uid:
                is_self = True
                target_profile_key = "profile_self"

        target_profile_payloads = net.get(target_profile_key)
        raw_user = extract_raw_profile_user(target_profile_payloads, expected_sec_uid=expected_sec_uid)
        profile = parse_profile_detail(
            target_profile_payloads,
            dom_profile=dom_profile,
            is_self=is_self,
            expected_sec_uid=expected_sec_uid,
        )

        # Switch tab if likes or favorites requested
        tab_private = False
        tab_message = ""
        tab_has_lock = False
        if tab in ("likes", "favorites"):
            # Fast check from profile XHR (only for OTHER users; /user/self owner can always view own likes)
            early_priv, early_msg = (
                (False, "")
                if is_self
                else detect_private_tab(tab=tab, tab_payloads=[], profile_xhr_user=raw_user, is_self=False)
            )
            if early_priv:
                tab_private = True
                tab_message = early_msg
            else:
                net.reset_key(tab)
                click_info = _click_profile_tab(cdp, tab)
                tab_has_lock = bool(click_info.get("has_lock_icon"))
                if not click_info.get("found"):
                    tab_private = True
                    tab_message = f"未找到“{'喜欢' if tab == 'likes' else '收藏'}”标签页（可能未公开或仅自己可见）"
                elif tab == "likes" and tab_has_lock and not is_self:
                    tab_private = True
                    tab_message = "该用户喜欢列表已设为私密（标签带锁）"
                else:
                    tab_dl = time.time() + 8.0
                    while time.time() < tab_dl:
                        cdp.pump_events(0.30)
                        net.collect(cdp)
                        if net.get(tab):
                            time.sleep(0.35)
                            net.collect(cdp)
                            break
                        try:
                            snap = _read_profile_tab_dom_works(cdp, tab, limit=limit)
                            if snap.get("items") or (not is_self and PRIVATE_TAB_MSG_RE.search(snap.get("notice_text") or "")):
                                time.sleep(0.35)
                                net.collect(cdp)
                                break
                        except Exception:
                            pass

        # Detect private / hidden likes or favorites gracefully
        dom_snap = _read_profile_tab_dom_works(cdp, tab, limit=limit)
        if not tab_private:
            tab_private, tab_message = detect_private_tab(
                tab=tab,
                tab_payloads=net.get(tab),
                profile_xhr_user=raw_user,
                dom_notice=dom_snap.get("notice_text") or "",
                has_lock_icon=tab_has_lock,
                is_self=is_self,
            )

        if tab_private:
            return {
                "ok": True,
                "profile_name": profile.get("nickname") or dom_profile.get("nickname") or "",
                "profile": profile,
                "tab": tab,
                "tab_private": True,
                "tab_message": tab_message,
                "url": dom_snap.get("url") or dom_profile.get("url") or profile_url,
                "source": "xhr" if net.get(tab) else "dom",
                "count": 0,
                "aweme_count": profile.get("aweme_count"),
                "public_aweme_count": profile.get("public_aweme_count"),
                "private_aweme_count": profile.get("private_aweme_count"),
                "works": [],
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_OK

        # Collect works; perform inertial scrolling if needed to reach --limit
        xhr_works = extract_works_from_post_payloads(net.get(tab), limit=limit)
        dom_works = dom_snap.get("items") or []
        cur_count = len(xhr_works) if xhr_works else len(dom_works)

        scroll_rounds = 0
        no_growth = 0
        while cur_count < limit and scroll_rounds < 4:
            hm = _payloads_have_more(net.get(tab))
            if hm is False:
                break
            scroll_rounds += 1
            sc_res = cdpmod.human_scroll(cdp, delta_y=680)
            cdp.pump_events(0.55)
            net.collect(cdp)
            time.sleep(0.35)
            net.collect(cdp)

            new_xhr = extract_works_from_post_payloads(net.get(tab), limit=limit)
            new_dom = _read_profile_tab_dom_works(cdp, tab, limit=limit).get("items") or []
            new_count = len(new_xhr) if new_xhr else len(new_dom)
            xhr_works = new_xhr
            dom_works = new_dom

            if new_count > cur_count:
                cur_count = new_count
                no_growth = 0
            else:
                no_growth += 1
                if sc_res.get("reached_edge") or no_growth >= 2:
                    break

        works = xhr_works if xhr_works else dom_works
        source_used = "xhr" if xhr_works else "dom"
        works = backfill_profile_works_author_unique_id(works, profile, tab=tab)
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        has_more_val = _payloads_have_more(net.get(tab))
        aweme_count_total = profile.get("aweme_count")
        return {
            "ok": True,
            "profile_name": profile.get("nickname") or dom_profile.get("nickname") or "",
            "profile": profile,
            "tab": tab,
            "tab_private": False,
            "tab_message": "",
            "url": dom_snap.get("url") or dom_profile.get("url") or profile_url,
            "source": source_used,
            "count": len(works),
            "aweme_count": aweme_count_total,
            "public_aweme_count": profile.get("public_aweme_count"),
            "private_aweme_count": profile.get("private_aweme_count"),
            "has_more": bool(has_more_val) if has_more_val is not None else False,
            "works": works,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


# ---------------------------------------------------------------------------
# 3. Search Works & Users (`douyin-ctl.py search [--type general|video|user]`)
# ---------------------------------------------------------------------------


def _read_search_dom_users(cdp: cdpmod.CDPClient, keyword: str, limit: int) -> List[Dict[str, Any]]:
    raw_cards = cdp.eval_js(f"""(() => {{
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const cards = [...document.querySelectorAll('.search-result-card')];
        const links = cards.length
            ? cards.map(c => ({{card: c, a: c.querySelector('a[href*="/user/"]')}})).filter(x => x.a)
            : [...document.querySelectorAll('a[href*="/user/"]')]
                .filter(a => !a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]') && !/\\/user\\/self(?:[/?#]|$)/.test(a.getAttribute('href') || ''))
                .map(a => ({{card: a.closest('.search-result-card, li, [class*="user-card"]') || a.parentElement || a, a}}));
        const out = [];
        const seen = new Set();
        for (const {{card, a}} of links) {{
            const href = a.getAttribute('href') || '';
            const m = href.match(/\\/user\\/([^/?#]+)/);
            if (!m || m[1] === 'self') continue;
            const secUid = decodeURIComponent(m[1]);
            if (seen.has(secUid)) continue;
            const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 260);
            if (!txt) continue;
            seen.add(secUid);
            const uidM = txt.match(/抖音号[：:]\\s*([A-Za-z0-9._-]+)/);
            const nameEl = card.querySelector('p, span, div');
            const nick = safe(((a.innerText || (nameEl ? nameEl.innerText : '') || '').split('\\n')[0] || '').trim(), 60);
            const btn = card.querySelector('button');
            const btnTxt = btn ? safe((btn.innerText || '').trim(), 16) : '';
            const favM = txt.match(/获赞\\s*(\\d+)(?!\\s*[万wW])/);
            out.push({{
                nickname: nick,
                sec_uid: secUid,
                unique_id: uidM ? uidM[1] : '',
                short_id: '',
                uid: '',
                total_favorited: favM ? parseInt(favM[1], 10) : null,
                is_private: /私密账号/.test(txt),
                signature: txt,
                follow_btn_text: btnTxt,
            }});
            if (out.length >= {limit}) break;
        }}
        return out;
    }})()""") or []

    users: List[Dict[str, Any]] = []
    for c in raw_cards:
        btn_st = parse_follow_button_state_text(c.get("follow_btn_text") or "")
        fs = {"not_following": 0, "following": 1, "mutual": 2}.get(btn_st)
        item = parse_user_item_dict(
            {
                "nickname": c.get("nickname") or "",
                "sec_uid": c.get("sec_uid") or "",
                "unique_id": c.get("unique_id") or "",
                "short_id": c.get("short_id") or "",
                "uid": c.get("uid") or "",
                "follower_count": None,
                "total_favorited": c.get("total_favorited"),
                "is_private": bool(c.get("is_private")),
                "signature": c.get("signature") or "",
                "verified": "",
                "follow_status": fs,
            },
            query=keyword,
        )
        if item:
            users.append(item)
    return users


def run_search(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    keyword = (args.keyword or "").strip()
    if not keyword:
        return {"ok": False, "error": "empty_keyword"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(20, int(getattr(args, "limit", 10) or 10)))
    no_park = bool(getattr(args, "no_park", False))
    search_type = getattr(args, "search_type", "general") or "general"
    q_enc = urllib.parse.quote(keyword)
    search_url = f"https://www.douyin.com/search/{q_enc}?type={search_type}"

    work_tab = cdpmod.get_work_tab()
    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({
        "search": SEARCH_URL_RE,
        "user_search": USER_SEARCH_URL_RE,
    })
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        cdp.call("Page.navigate", {"url": search_url}, timeout=20.0)

        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            if search_type == "user":
                if net.get("user_search"):
                    time.sleep(0.40)
                    net.collect(cdp)
                    break
                try:
                    has_user_cards = cdp.eval_js("""(() => {
                        if (document.querySelector('.search-result-card a[href*="/user/"]')) return true;
                        return [...document.querySelectorAll('a[href*="/user/"]')]
                            .filter(a => {
                                if (a.closest('#douyin-header, header, nav, [data-e2e="douyin-navigation"]')) return false;
                                const href = a.getAttribute('href') || '';
                                return !/\\/user\\/self(?:[/?#]|$)/.test(href);
                            }).length >= 1;
                    })()""")
                    if has_user_cards:
                        # Give /aweme/v1/web/discover/search/ a brief window to complete loadingFinished
                        for _ in range(3):
                            cdp.pump_events(0.28)
                            net.collect(cdp)
                            if net.get("user_search"):
                                break
                        break
                except Exception:
                    pass
            else:
                if net.get("search") and extract_works_from_search_payloads(net.get("search"), limit=1):
                    time.sleep(0.40)
                    net.collect(cdp)
                    break
                try:
                    has_cards = cdp.eval_js("""(() => {
                        const wf = document.querySelectorAll('[id^="waterfall_item_"]');
                        if (wf.length >= 2) return true;
                        return document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]').length >= 2;
                    })()""")
                    if has_cards:
                        for _ in range(3):
                            cdp.pump_events(0.30)
                            net.collect(cdp)
                            if net.get("search") and extract_works_from_search_payloads(net.get("search"), limit=1):
                                break
                        break
                except Exception:
                    pass

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            # Wait briefly & re-verify once so transient unhydrated search loads never poison fsm_state
            cdp.pump_events(0.90)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"search_{reason}", f"keyword={keyword} url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        cur_url = str(cdp.eval_js("location.href") or search_url)

        if search_type == "user":
            xhr_users = extract_users_from_search_payloads(
                net.get("user_search") + net.get("search"),
                query=keyword,
                limit=limit,
            )
            users = xhr_users if xhr_users else _read_search_dom_users(cdp, keyword, limit=limit)
            for idx, u in enumerate(users, 1):
                u["index"] = idx
            return {
                "ok": True,
                "keyword": keyword,
                "search_type": "user",
                "url": cur_url,
                "source": "xhr" if xhr_users else "dom",
                "count": len(users),
                "exact_match_count": sum(1 for u in users if u.get("exact_match")),
                "users": users,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_OK

        xhr_works = extract_works_from_search_payloads(net.get("search"), limit=limit)
        matched_users = extract_users_from_search_payloads(
            net.get("search") + net.get("user_search"),
            query=keyword,
            limit=limit,
        )
        for idx, u in enumerate(matched_users, 1):
            u["index"] = idx

        dom_works = cdp.eval_js(f"""(() => {{
            const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
            const out = [];
            const seen = new Set();
            const wfCards = [...document.querySelectorAll('[id^="waterfall_item_"]')];
            for (const el of wfCards) {{
                const m = (el.id || '').match(/^waterfall_item_(\\d{{15,22}})$/);
                if (!m) continue;
                const aid = m[1];
                if (seen.has(aid)) continue;
                seen.add(aid);
                const txt = safe((el.innerText || '').trim().replace(/\\s+/g, ' '), 180);
                const authorM = txt.match(/@([^\\s·]+)/);
                const userLink = el.querySelector('a[href*="/user/"]');
                const secM = userLink ? (userLink.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
                const isNote = /图文/.test(txt);
                const kind = isNote ? 'note' : 'video';
                out.push({{
                    aweme_id: aid,
                    type: kind,
                    url: `https://www.douyin.com/${{kind}}/${{aid}}`,
                    author: authorM ? authorM[1] : '',
                    author_sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                    author_unique_id: '',
                    title: txt,
                }});
                if (out.length >= {limit}) break;
            }}
            if (!out.length) {{
                const links = [...document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]')];
                for (const a of links) {{
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/(video|note)\\/(\\d{{15,22}})/);
                    if (!m) continue;
                    const aid = m[2];
                    if (seen.has(aid)) continue;
                    seen.add(aid);
                    const card = a.closest('li') || a.parentElement || a;
                    const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 160);
                    out.push({{
                        aweme_id: aid,
                        type: m[1],
                        url: `https://www.douyin.com/${{m[1]}}/${{aid}}`,
                        author_sec_uid: '',
                        author_unique_id: '',
                        title: txt,
                    }});
                    if (out.length >= {limit}) break;
                }}
            }}
            return out;
        }})()""") or []

        works = xhr_works if xhr_works else dom_works
        for idx, w in enumerate(works, 1):
            w["index"] = idx

        return {
            "ok": True,
            "keyword": keyword,
            "search_type": search_type,
            "url": cur_url,
            "source": "xhr" if xhr_works else "dom",
            "count": len(works),
            "works": works,
            "matched_users": matched_users,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


# ---------------------------------------------------------------------------
# 4. Interactive Notifications (`douyin-ctl.py notifications`)
# ---------------------------------------------------------------------------


NOTICE_CATEGORY_FILTER_LABELS: Dict[str, str] = {
    "all": "全部消息",
    "like": "赞",
    "comment": "评论",
    "at": "@我的",
    "follow": "粉丝",
}


def _trigger_notifications_panel(
    cdp: cdpmod.CDPClient,
    net: Optional[MultiNetworkCapture] = None,
) -> Dict[str, Any]:
    """
    Hover #douyin-header [data-e2e="something-button"] ("通知") to open the notifications popover
    containing [data-e2e="cur-filter"]. Polls up to ~2.5s after hover before falling back to click.
    """
    def _probe_notice_btn() -> Dict[str, Any]:
        raw_pt = cdp.eval_js("""(() => {
            const hdr = document.querySelector('#douyin-header, header') || document;
            const matchNotice = (el) => {
                const r = el.getBoundingClientRect();
                if (r.width < 16 || r.height < 16 || r.width > 140 || r.height > 80 || r.bottom > 110) return false;
                const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                return txt === '通知' || /^通知\\d*\\+?$/.test(txt);
            };
            // Verified live selector: #douyin-header [data-e2e="something-button"] with text "通知"
            let target = [...hdr.querySelectorAll('[data-e2e="something-button"]')].find(matchNotice) || null;
            if (!target) {
                for (const sel of ['[data-e2e="douyin-header-notice"]', '[data-e2e="header-notice"]', '[aria-label*="通知"]']) {
                    const cands = [...hdr.querySelectorAll(sel)].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width >= 16 && r.height >= 16 && r.top >= 0 && r.bottom <= 110;
                    });
                    if (cands.length) { target = cands[0]; break; }
                }
            }
            if (!target) {
                const cands = [...hdr.querySelectorAll('div, span, button, a')].filter(matchNotice);
                cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
                target = cands[0] || null;
            }
            if (!target) return {found: false};
            const r = target.getBoundingClientRect();
            return {
                found: true,
                e2e: target.getAttribute('data-e2e') || '',
                x: +(r.x + r.width / 2).toFixed(1),
                y: +(r.y + r.height / 2).toFixed(1),
                text: (target.innerText || '').trim().slice(0, 30),
            };
        })()""")
        return raw_pt if isinstance(raw_pt, dict) else {"found": False}

    pt = _probe_notice_btn()
    if not pt.get("found"):
        return {"found": False, "panel_opened": False}

    def _is_panel_open() -> bool:
        try:
            return bool(cdp.eval_js("""(() => {
                const cf = document.querySelector('[data-e2e="cur-filter"]');
                if (!cf) return false;
                const r = cf.getBoundingClientRect();
                return r.width > 4 && r.height > 4;
            })()"""))
        except Exception:
            return False

    opened = False
    attempts = 0
    for attempt in range(3):
        attempts = attempt + 1
        if attempt > 0:
            # Cold wake-up retry: park cursor in body, wait for React header re-hydration, re-measure coords
            cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 120.0, "y": 320.0})
            time.sleep(0.55)
            re_pt = _probe_notice_btn()
            if re_pt.get("found"):
                pt = re_pt

        # Move from below header -> hover target center so pointerenter/mouseenter triggers cleanly
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": max(0.0, pt["x"] - 20.0), "y": pt["y"] + 90.0})
        time.sleep(0.08)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt["x"], "y": pt["y"]})

        hover_dl = time.time() + 2.5
        while time.time() < hover_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

        cdp.human_click(pt["x"], pt["y"])
        click_dl = time.time() + 1.6
        while time.time() < click_dl:
            cdp.pump_events(0.25)
            if net is not None:
                net.collect(cdp)
            opened = _is_panel_open()
            if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
                break

        if opened or (net is not None and _has_notice_list_payload(net.get("notice"))):
            break

    pt["panel_opened"] = opened
    pt["attempts"] = attempts
    return pt


def _select_notifications_filter(cdp: cdpmod.CDPClient, category: str) -> Dict[str, Any]:
    """
    Switch the open notifications panel filter ([data-e2e="cur-filter"]) to match category
    (赞 / 评论 / @我的 / 粉丝) so Douyin fires /aweme/v1/web/notice/?notice_group=<G>.
    """
    label = NOTICE_CATEGORY_FILTER_LABELS.get(category)
    if not label or category == "all":
        return {"switched": False, "reason": "all_default"}

    raw_cur = cdp.eval_js("""(() => {
        const el = document.querySelector('[data-e2e="cur-filter"]');
        if (!el) return {found: false};
        const r = el.getBoundingClientRect();
        if (r.width <= 4 || r.height <= 4) return {found: false};
        return {
            found: true,
            text: (el.innerText || '').trim(),
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        };
    })()""")
    cur_pt = raw_cur if isinstance(raw_cur, dict) else {"found": False}
    if not cur_pt.get("found"):
        return {"switched": False, "reason": "cur_filter_not_found"}
    if cur_pt.get("text") == label:
        return {"switched": True, "reason": "already_selected", "label": label}

    cdp.human_click(cur_pt["x"], cur_pt["y"])
    time.sleep(0.35)

    label_js = json.dumps(label)
    raw_opt = cdp.eval_js(f"""(() => {{
        const label = {label_js};
        const isVis = (el) => {{
            const r = el.getBoundingClientRect();
            return r.width > 10 && r.height > 10 && r.top >= 0 && r.bottom <= window.innerHeight;
        }};
        const matchOpt = (el) => isVis(el) && (el.innerText || '').trim().replace(/\\s+/g, '') === label;
        // Prefer verified dropdown option selector .zO7imT_G, fallback to generic option/menuitem/div near cur-filter
        let opt = [...document.querySelectorAll('.zO7imT_G, [role="option"], [role="menuitem"], li')].find(matchOpt) || null;
        if (!opt) {{
            const cf = document.querySelector('[data-e2e="cur-filter"]');
            const root = (cf && (cf.closest('[class*="popover"], [role="dialog"]') || cf.parentElement)) || document;
            const cands = [...root.querySelectorAll('div, span, li')].filter(el => el !== cf && matchOpt(el));
            cands.sort((a, b) => (a.getBoundingClientRect().width * a.getBoundingClientRect().height) - (b.getBoundingClientRect().width * b.getBoundingClientRect().height));
            opt = cands[0] || null;
        }}
        if (!opt) return {{found: false}};
        const r = opt.getBoundingClientRect();
        return {{
            found: true,
            x: +(r.x + r.width / 2).toFixed(1),
            y: +(r.y + r.height / 2).toFixed(1),
        }};
    }})()""")
    opt_pt = raw_opt if isinstance(raw_opt, dict) else {"found": False}
    if not opt_pt.get("found"):
        return {"switched": False, "reason": f"filter_option_not_found:{label}"}

    cdp.human_click(opt_pt["x"], opt_pt["y"])
    time.sleep(0.35)
    return {"switched": True, "label": label}


def _read_notifications_dom_fallback(
    cdp: cdpmod.CDPClient,
    category: str = "all",
    limit: int = 20,
    unread_only: bool = False,
) -> Dict[str, Any]:
    raw_items = cdp.eval_js(f"""(() => {{
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const nameCards = [...document.querySelectorAll('[data-e2e="user-name-card"]')];
        const out = [];
        const seenCards = new Set();
        if (nameCards.length) {{
            for (let i = 0; i < nameCards.length && out.length < {limit * 2}; i++) {{
                const nc = nameCards[i];
                const card = nc.closest('li') || (nc.parentElement && nc.parentElement.parentElement) || nc.parentElement || nc;
                if (seenCards.has(card)) continue;
                seenCards.add(card);
                const txt = safe((card.innerText || '').trim().replace(/\\s+/g, ' '), 240);
                if (!txt) continue;
                const userA = card.querySelector('a[href*="/user/"]');
                const workA = card.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
                const secM = userA ? (userA.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
                const workM = workA ? (workA.getAttribute('href') || '').match(/\\/(video|note|article)\\/(\\d{{15,22}})/) : null;
                const unreadDot = Boolean(card.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
                const hasFollowBtn = Boolean(card.querySelector('[data-e2e="notice-follow-button"]'));
                out.push({{
                    notice_id: card.getAttribute('data-notice-id') || `dom_${{i + 1}}`,
                    type: hasFollowBtn && /关注/.test(txt) ? 'follow' : undefined,
                    from_user: {{
                        nickname: safe((nc.innerText || '').trim(), 60),
                        sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                        unique_id: '',
                    }},
                    content: txt,
                    aweme_id: workM ? workM[2] : '',
                    work_url: workM ? `https://www.douyin.com/${{workM[1]}}/${{workM[2]}}` : '',
                    cid: '',
                    time: '',
                    is_unread: unreadDot,
                }});
            }}
            return out;
        }}
        const pop = document.querySelector('[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"], [class*="notification"]')
            || document.querySelector('[role="dialog"], [class*="popover"]');
        if (!pop) return [];
        const rows = [...pop.querySelectorAll('li, [class*="notice-item"], [class*="NoticeItem"]')];
        for (let i = 0; i < rows.length && out.length < {limit * 2}; i++) {{
            const row = rows[i];
            const txt = safe((row.innerText || '').trim().replace(/\\s+/g, ' '), 240);
            if (!txt) continue;
            const userA = row.querySelector('a[href*="/user/"]');
            const workA = row.querySelector('a[href*="/video/"], a[href*="/note/"], a[href*="/article/"]');
            const secM = userA ? (userA.getAttribute('href') || '').match(/\\/user\\/([^/?#]+)/) : null;
            const workM = workA ? (workA.getAttribute('href') || '').match(/\\/(video|note|article)\\/(\\d{{15,22}})/) : null;
            const unreadDot = Boolean(row.querySelector('[class*="unread"], [class*="badge"], [class*="dot"]'));
            out.push({{
                notice_id: row.getAttribute('data-notice-id') || `dom_${{i + 1}}`,
                from_user: {{
                    nickname: userA ? safe((userA.innerText || '').trim(), 60) : '',
                    sec_uid: secM ? decodeURIComponent(secM[1]) : '',
                    unique_id: '',
                }},
                content: txt,
                aweme_id: workM ? workM[2] : '',
                work_url: workM ? `https://www.douyin.com/${{workM[1]}}/${{workM[2]}}` : '',
                cid: '',
                time: '',
                is_unread: unreadDot,
            }});
        }}
        return out;
    }})()""") or []

    parsed: List[Dict[str, Any]] = []
    for raw in raw_items:
        item = parse_notice_item(raw)
        if item:
            parsed.append(item)

    unread_count = sum(1 for it in parsed if it.get("is_unread"))
    filtered = parsed
    if category and category != "all":
        filtered = [it for it in filtered if it.get("type") == category]
    if unread_only:
        filtered = [it for it in filtered if it.get("is_unread")]
    return {
        "unread_count": unread_count,
        "items": filtered[:limit],
    }


def _read_notifications_dom_online_map(cdp: cdpmod.CDPClient) -> Dict[str, str]:
    """
    Best-effort, non-throwing scan of leaf nodes inside the visible notifications panel for
    async DOM-only online tags (e.g. <div class="dGX2pCQi">1小时前在线</div>, '5分钟前活跃', '刚刚在线').
    Walks up from each matched badge to its enclosing notification card and extracts the clean sibling nickname.
    """
    try:
        res = cdp.eval_js("""(() => {
            const out = {};
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };
            const findPanelRoot = () => {
                const anchor =
                    [...document.querySelectorAll('[data-e2e="cur-filter"]')].find(isVis)
                    || [...document.querySelectorAll('[data-e2e="user-name-card"]')].find(isVis)
                    || [...document.querySelectorAll('[data-e2e="notice-list"], [class*="notice-list"], [class*="NoticeList"]')].find(isVis);
                if (!anchor) return null;
                let best = anchor.closest('[data-e2e="notice-list"], [class*="popover"], [role="dialog"]');
                if (best && isVis(best)) {
                    const br = best.getBoundingClientRect();
                    if (br.width <= 820) return best;
                }
                let cur = anchor.parentElement;
                let chosen = anchor.parentElement || anchor;
                for (let i = 0; i < 8 && cur && cur !== document.body && cur !== document.documentElement; i++) {
                    const r = cur.getBoundingClientRect();
                    if (r.width >= 220 && r.width <= 760 && r.height >= 120 && r.height <= window.innerHeight) {
                        chosen = cur;
                    }
                    if (r.width > 820) break;
                    cur = cur.parentElement;
                }
                return chosen;
            };

            const panelRoot = findPanelRoot();
            if (!panelRoot) return out;

            const ONLINE_EXACT_RE = /^(?:刚刚在线|刚刚活跃|\\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线)$/;
            const ONLINE_STRIP_RE = /(?:刚刚在线|刚刚活跃|\\d+\\s*(?:分钟|小时|天)前(?:在线|活跃)|当前在线)/g;
            const BADGE_ONLY_RE = /^(?:朋友|互相关注|相互关注|粉丝|作者|刚刚在线|刚刚活跃|\\d+(?:分钟|小时|天)前(?:在线|活跃)|当前在线|在线|回关|已关注|关注)$/;

            const cleanNick = (raw) => {
                if (!raw) return '';
                const lines = String(raw).split(/[\\r\\n]+/).map(s => s.trim()).filter(Boolean);
                for (const ln of lines) {
                    let s = ln
                        .replace(ONLINE_STRIP_RE, '')
                        .replace(/(?:\\s+(?:朋友|互相关注|相互关注|粉丝|作者))+$/g, '')
                        .trim();
                    if (s && !BADGE_ONLY_RE.test(s)) return s.slice(0, 60);
                }
                return '';
            };

            const extractCleanText = (rootEl, skipEl) => {
                const parts = [];
                const walk = (node) => {
                    if (!node || node === skipEl) return;
                    if (node.nodeType === 3) {
                        const t = (node.nodeValue || '').trim();
                        if (t) parts.push(t);
                        return;
                    }
                    if (node.nodeType === 1) {
                        if (node.classList && node.classList.contains('dGX2pCQi')) return;
                        for (const ch of node.childNodes) walk(ch);
                    }
                };
                walk(rootEl);
                return cleanNick(parts.join('\\n'));
            };

            const seenEls = new Set();
            const cands = [...panelRoot.querySelectorAll('div.dGX2pCQi, div, span, p, em, i')].filter(el => {
                if (seenEls.has(el)) return false;
                seenEls.add(el);
                if (!isVis(el)) return false;
                const hasTextChild = [...el.children].some(ch => (ch.innerText || '').trim().length > 0);
                if (hasTextChild) return false;
                const rawT = (el.innerText || '').trim().replace(/^[\\s·•・]+|[\\s·•・]+$/g, '').replace(/\\s+/g, '');
                if (!rawT || rawT.length > 24) return false;
                return ONLINE_EXACT_RE.test(rawT);
            });

            for (const badge of cands) {
                const rawT = (badge.innerText || '').trim().replace(/^[\\s·•・]+|[\\s·•・]+$/g, '').replace(/\\s+/g, '');
                const m = rawT.match(ONLINE_EXACT_RE);
                if (!m) continue;
                const status = m[0];

                let child = badge;
                let cur = badge.parentElement;
                let nick = '';
                for (let depth = 0; depth < 7 && cur && cur !== panelRoot && cur !== document.body; depth++) {
                    const cr = cur.getBoundingClientRect();
                    if (cr.height > 220) break;

                    const ncs = [...cur.querySelectorAll('[data-e2e="user-name-card"]')];
                    if (ncs.length === 1) {
                        nick = extractCleanText(ncs[0], badge);
                        if (nick) break;
                    } else if (ncs.length > 1) {
                        break;
                    }

                    const userLinks = [...cur.querySelectorAll('a[href*="/user/"]')].filter(a => !a.contains(badge));
                    if (userLinks.length >= 1) {
                        for (const a of userLinks) {
                            const cand = extractCleanText(a, badge);
                            if (cand) { nick = cand; break; }
                        }
                        if (nick) break;
                    }

                    let prev = child.previousElementSibling;
                    while (prev && !nick) {
                        const cand = extractCleanText(prev, badge);
                        if (cand) { nick = cand; break; }
                        prev = prev.previousElementSibling;
                    }
                    if (nick) break;

                    child = cur;
                    cur = cur.parentElement;
                }
                if (nick && !out[nick]) out[nick] = status;
            }
            return out;
        })()""", timeout=3.0)
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}


def run_notifications(args: argparse.Namespace) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    category = str(getattr(args, "category", "all") or "all").strip().lower()
    if category not in ("all", "like", "comment", "at", "follow"):
        return {"ok": False, "error": f"invalid_notifications_category:{category}"}, cdpmod.EXIT_INVALID_ARG
    limit = max(1, min(50, int(getattr(args, "limit", 20) or 20)))
    unread_only = bool(getattr(args, "unread_only", False))
    no_park = bool(getattr(args, "no_park", False))

    work_tab = cdpmod.get_work_tab()
    if cdpmod.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()
        cdp.events.clear()
        # Use lightweight /user/self page on work Tab (zero autoplay video, has header notification trigger)
        cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=20.0)

        # Wait for stable React header hydration (per live Pi probe: [data-e2e="user-info"] can flicker
        # at ~3s during re-hydration and [data-e2e="something-button"] "通知" stabilizes by ~4.5s).
        hdr_dl = time.time() + 12.0
        stable_ticks = 0
        while time.time() < hdr_dl:
            cdp.pump_events(0.30)
            net.collect(cdp)
            try:
                ready = cdp.eval_js("""(() => {
                    if (document.readyState !== 'complete') return false;
                    const hdr = document.querySelector('#douyin-header, header');
                    if (!hdr) return false;
                    const matchNotice = (el) => {
                        const r = el.getBoundingClientRect();
                        if (r.width < 16 || r.height < 16 || r.width > 140 || r.bottom > 110) return false;
                        const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                        return txt === '通知' || /^通知\\d*\\+?$/.test(txt);
                    };
                    const hasE2eBell = [...hdr.querySelectorAll('[data-e2e="something-button"]')].some(matchNotice);
                    const hasProfile = Boolean(document.querySelector('[data-e2e="user-info"]'));
                    return hasE2eBell && hasProfile;
                })()""")
                if ready:
                    stable_ticks += 1
                    if stable_ticks >= 2:
                        time.sleep(0.60)
                        break
                else:
                    stable_ticks = 0
            except Exception:
                stable_ticks = 0

        safety = cdpmod.check_safety(cdp)
        if safety["login_expired"] and not safety["captcha_detected"]:
            cdp.pump_events(0.80)
            net.collect(cdp)
            safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"notifications_{reason}", f"url={safety['url']}")
            return {
                "ok": False,
                "error": reason,
                "safety": safety,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH

        # Clear any pre-hover background notice requests before hovering "通知"
        net.reset_key("notice")
        cdp.events.clear()

        trigger = _trigger_notifications_panel(cdp, net=net)

        # Wait for initial notice_list_v2 XHR (全部消息)
        dl = time.time() + 6.0
        while time.time() < dl:
            if _has_notice_list_payload(net.get("notice")):
                time.sleep(0.35)
                net.collect(cdp)
                break
            cdp.pump_events(0.30)
            net.collect(cdp)

        # If a specific category was requested, switch [data-e2e="cur-filter"] so Douyin fetches that notice_group!
        filter_info = {"switched": False, "reason": "all_default"}
        if category != "all" and trigger.get("found"):
            before_n = sum(
                1 for p in net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            filter_info = _select_notifications_filter(cdp, category)
            if not filter_info.get("switched") and filter_info.get("reason") == "cur_filter_not_found":
                # Re-trigger panel once in case hover popover closed or hydrated late
                trigger = _trigger_notifications_panel(cdp, net=net)
                filter_info = _select_notifications_filter(cdp, category)
            if filter_info.get("switched"):
                f_dl = time.time() + 5.0
                while time.time() < f_dl:
                    cdp.pump_events(0.30)
                    net.collect(cdp)
                    cur_n = sum(
                        1 for p in net.get("notice")
                        if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                    )
                    if cur_n > before_n:
                        time.sleep(0.35)
                        net.collect(cdp)
                        break

        notice_payloads = [
            p for p in net.get("notice")
            if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
        ]
        if notice_payloads:
            extracted = extract_notifications_from_payloads(
                notice_payloads,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "xhr"
            if (trigger.get("panel_opened") or trigger.get("found")) and extracted.get("items"):
                # Wait briefly for async DOM online-status tags ('1小时前在线' etc.) to finish hydrating
                cdp.pump_events(0.60)
                online_map = _read_notifications_dom_online_map(cdp)
                enrich_notifications_with_online_status(extracted["items"], online_map)
        else:
            if not trigger.get("panel_opened"):
                return {
                    "ok": False,
                    "error": "notifications_panel_not_opened",
                    "unread_count": 0,
                    "category": category,
                    "unread_only": unread_only,
                    "source": "none",
                    "trigger": trigger,
                    "filter": filter_info,
                    "count": 0,
                    "items": [],
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_FAILED_DEFINITE
            extracted = _read_notifications_dom_fallback(
                cdp,
                category=category,
                limit=limit,
                unread_only=unread_only,
            )
            source_used = "dom"

        items = extracted.get("items") or []
        return {
            "ok": True,
            "unread_count": int(extracted.get("unread_count") or 0),
            "category": category,
            "unread_only": unread_only,
            "source": source_used,
            "trigger": trigger,
            "filter": filter_info,
            "count": len(items),
            "items": items,
            "ms": round((time.time() - t0) * 1000, 1),
        }, cdpmod.EXIT_OK
    finally:
        if not no_park:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception:
                pass
        cdp.close()


def _match_notice_card_for_comment(
    cards: List[Dict[str, Any]],
    *,
    aweme_id: str = "",
    target_cid: str = "",
    author_hint: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Pure selector matching a notification popover card (extracted via React Fiber)
    against a target comment cid (exact priority) or (aweme_id, author_hint) fallback.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip().lower()

    if want_cid:
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if want_cid not in card_cids:
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if want_aid and card_aid and card_aid != want_aid:
                continue
            return card
        return None

    if want_author and want_aid:
        # Handle "author:snippet" format by taking the author prefix
        author_part = want_author.split(":", 1)[0].strip() if ":" in want_author else want_author
        if not author_part:
            return None
        matches: List[Dict[str, Any]] = []
        seen_nids = set()
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            card_aid = str(card.get("aweme_id") or "").strip()
            if card_aid != want_aid:
                continue
            # Only consider comment/at/like-comment notices that actually carry a cid
            card_cids = [str(c).strip() for c in (card.get("cids") or []) if str(c).strip()]
            if not card_cids:
                continue
            card_author = str(card.get("author") or "").strip().lower()
            if not card_author:
                continue
            if card_author == author_part or author_part in card_author:
                nid = str(card.get("nid") or "")
                if nid and nid in seen_nids:
                    continue
                if nid:
                    seen_nids.add(nid)
                matches.append(card)
        if matches:
            return matches[0]
    return None


def _scan_notification_popover_cards(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Read visible notification cards and their React Fiber notice metadata inside the open popover."""
    res = cdp.eval_js("""(() => {
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return {found_panel: false, reached_end: false, cards: []};
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }
        const br = box.getBoundingClientRect();
        const reachedEnd = /暂时没有更多了|没有更多/.test(box.innerText || '');

        const extractNoticeMeta = (cand) => {
            if (!cand || typeof cand !== 'object') return null;
            if (!cand.nid && !cand.nid_str && !cand.at && !cand.comment && !cand.digg && !cand.general_notice) {
                return null;
            }
            const sub = cand.comment || cand.at || cand.digg || cand.interactive_notice || {};
            const gn = (cand.general_notice && typeof cand.general_notice === 'object') ? cand.general_notice : {};
            const cids = [];
            const addCid = (v) => {
                const s = String(v || '').trim();
                if (s && s !== '0' && /^\\d{10,25}$/.test(s) && !cids.includes(s)) cids.push(s);
            };
            const parseSchema = (u) => {
                const s = String(u || '').trim();
                if (!s) return {cid: '', aid: ''};
                let cid = '', aid = '';
                const cm = s.match(/[?&](?:cid|comment_id|real_cid)=(\\d{10,25})/);
                if (cm) cid = cm[1];
                const am = s.match(/aweme\\/detail\\/(\\d{15,22})/) || s.match(/[?&](?:aweme_id|item_id|gid)=(\\d{15,22})/);
                if (am) aid = am[1];
                return {cid, aid};
            };
            if (sub.comment && typeof sub.comment === 'object') addCid(sub.comment.cid);
            addCid(sub.real_cid);
            addCid(sub.cid);
            addCid(sub.comment_id);
            addCid(cand.cid);
            if (cand.at && typeof cand.at === 'object') {
                if (cand.at.reply_comment && typeof cand.at.reply_comment === 'object') addCid(cand.at.reply_comment.cid);
                if (cand.at.level1_comment && typeof cand.at.level1_comment === 'object') addCid(cand.at.level1_comment.cid);
            }
            let aid = String(
                (sub.aweme && sub.aweme.aweme_id)
                || sub.aweme_id
                || (sub.comment && sub.comment.aweme_id)
                || cand.aweme_id
                || ''
            ).trim();
            for (const su of [sub.schema_url, gn.schema_url, cand.schema_url]) {
                const ps = parseSchema(su);
                if (ps.cid) addCid(ps.cid);
                if (!aid && ps.aid) aid = ps.aid;
            }
            let uObj = sub.from_user || sub.user_info || sub.user || (sub.comment && sub.comment.user) || cand.from_user || cand.user_info || cand.user;
            if (Array.isArray(uObj)) uObj = uObj[0];
            const author = (uObj && typeof uObj === 'object') ? String(uObj.nickname || '').trim().slice(0, 60) : '';
            return {
                nid: String(cand.nid_str || cand.nid || ''),
                aweme_id: aid,
                cids,
                author,
            };
        };

        const cards = [];
        const seenKey = new Set();
        const divs = [...box.querySelectorAll('div, li')];
        for (let idx = 0; idx < divs.length; idx++) {
            const el = divs[idx];
            const r = el.getBoundingClientRect();
            if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
            const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
            if (!fk) continue;
            let cur = el[fk];
            let meta = null;
            for (let d = 0; d < 12 && cur; d++) {
                const p = cur.memoizedProps || cur.pendingProps || {};
                const cand = p.notice || p.noticeInfo || p.data || p.item;
                meta = extractNoticeMeta(cand);
                if (meta) break;
                cur = cur.return;
            }
            if (!meta) continue;
            const key = meta.nid || (meta.aweme_id + ':' + (meta.cids[0] || '') + ':' + Math.round(r.top));
            if (seenKey.has(key)) continue;
            seenKey.add(key);
            cards.push({
                ...meta,
                dom_idx: idx,
                txt: String(el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120),
                x: Math.round((r.left + r.width / 2) * 10) / 10,
                y: Math.round((r.top + r.height / 2) * 10) / 10,
                in_view: (r.top >= br.top + 30 && r.bottom <= br.bottom + 4),
            });
        }
        return {found_panel: true, reached_end: reachedEnd, cards};
    })()""")
    return res if isinstance(res, dict) else {"found_panel": False, "reached_end": False, "cards": []}


def _prepare_notification_card_click(cdp: cdpmod.CDPClient, nid: str = "", target_cid: str = "") -> Optional[Dict[str, float]]:
    """Scroll the matched notification card into the visible popover viewport and return fresh click coordinates."""
    res = cdp.eval_js(f"""(() => {{
        const wantNid = {json.dumps(str(nid or ""))};
        const wantCid = {json.dumps(str(target_cid or ""))};
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return null;
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {{
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }}
        for (const el of box.querySelectorAll('div, li')) {{
            const r = el.getBoundingClientRect();
            if (r.width < 220 || r.width > 420 || r.height < 48 || r.height > 150) continue;
            const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$'));
            if (!fk) continue;
            let cur = el[fk];
            let matched = false;
            for (let d = 0; d < 12 && cur; d++) {{
                const p = cur.memoizedProps || cur.pendingProps || {{}};
                const cand = p.notice || p.noticeInfo || p.data || p.item;
                if (cand && typeof cand === 'object') {{
                    const cnid = String(cand.nid_str || cand.nid || '');
                    if (wantNid && cnid === wantNid) {{ matched = true; break; }}
                    if (wantCid) {{
                        const sub = cand.comment || cand.at || cand.digg || {{}};
                        const gn = cand.general_notice || {{}};
                        const blob = JSON.stringify([
                            sub.cid, sub.real_cid, sub.comment_id, sub.schema_url,
                            sub.comment && sub.comment.cid, gn.schema_url, cand.cid, cand.schema_url,
                        ]);
                        if (blob.includes(wantCid)) {{ matched = true; break; }}
                    }}
                }}
                cur = cur.return;
            }}
            if (!matched) continue;
            el.scrollIntoView({{block: 'center', inline: 'nearest', behavior: 'instant'}});
            const r2 = el.getBoundingClientRect();
            const br = box.getBoundingClientRect();
            const cy = Math.max(br.top + 40, Math.min(br.bottom - 12, r2.top + r2.height / 2));
            const cx = Math.max(br.left + 20, Math.min(br.right - 20, r2.left + r2.width / 2));
            return {{x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10}};
        }}
        return null;
    }})()""")
    return res if isinstance(res, dict) and "x" in res and "y" in res else None


def _scroll_notifications_popover(cdp: cdpmod.CDPClient, delta_y: int = 360) -> Dict[str, Any]:
    """Scroll the inner scrollable list inside the open notifications popover."""
    res = cdp.eval_js(f"""(() => {{
        const cf = document.querySelector('[data-e2e="cur-filter"]');
        if (!cf) return {{moved: false, reached_end: true}};
        let box = cf;
        for (let i = 0; i < 8 && box.parentElement; i++) {{
            const r = box.getBoundingClientRect();
            if (r.width >= 260 && r.height >= 200 && r.width < 650) break;
            box = box.parentElement;
        }}
        const sc = [...box.querySelectorAll('div')].find(el => {{
            const cs = getComputedStyle(el);
            return /(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 8;
        }}) || box;
        const before = sc.scrollTop || 0;
        const maxT = Math.max(0, (sc.scrollHeight || 0) - (sc.clientHeight || 0));
        if (maxT <= before + 2) return {{moved: false, reached_end: true, top: Math.round(before), max_top: Math.round(maxT)}};
        sc.scrollTop = Math.min(maxT, before + {int(delta_y)});
        sc.dispatchEvent(new Event('scroll', {{bubbles: true}}));
        const after = sc.scrollTop || 0;
        return {{
            moved: after !== before,
            reached_end: after >= maxT - 4 || /暂时没有更多了/.test(box.innerText || ''),
            top: Math.round(after),
            max_top: Math.round(maxT),
        }};
    }})()""")
    return res if isinstance(res, dict) else {"moved": False, "reached_end": True}


def jump_to_comment_via_notification(
    cdp: cdpmod.CDPClient,
    net: Any,
    *,
    aweme_id: str,
    target_cid: str = "",
    author_hint: str = "",
    budget: Any = None,
) -> Dict[str, Any]:
    """
    Pin a buried comment (e.g. a fresh @mention or reply on a 700+ comment hot post) to comment #1
    by using Douyin Web's native notification popover click flow.
    Clicking the matching notification card opens `?modal_id=<aweme_id>` and lets Douyin's own
    frontend request `/aweme/v1/web/comment/list/?...&insert_ids=<target_cid>`, pinning the exact
    target comment at index 0 with zero scrolling and zero forged requests.
    """
    want_aid = str(aweme_id or "").strip()
    want_cid = str(target_cid or "").strip()
    want_author = str(author_hint or "").strip()
    if not want_aid or (not want_cid and not want_author):
        return {"jumped": False, "reason": "missing_target_hint"}

    def _expired() -> bool:
        return bool(budget is not None and hasattr(budget, "expired") and budget.expired())

    def _cap(sec: float) -> float:
        if budget is not None and hasattr(budget, "cap_timeout"):
            return float(budget.cap_timeout(sec, floor_s=0.5))
        return float(sec)

    if _expired():
        return {"jumped": False, "reason": "budget_expired_before_jump"}

    notice_net = MultiNetworkCapture({"notice": NOTIFICATIONS_URL_RE})
    cdp.bring_to_front()
    cdp.pause_media()
    cdp.events.clear()
    cdp.call("Page.navigate", {"url": "https://www.douyin.com/user/self"}, timeout=_cap(15.0))

    # Wait for stable header hydration on /user/self
    hdr_dl = time.time() + _cap(10.0)
    stable_ticks = 0
    while time.time() < hdr_dl and not _expired():
        cdp.pump_events(0.25)
        notice_net.collect(cdp)
        try:
            ready = cdp.eval_js("""(() => {
                if (document.readyState !== 'complete') return false;
                const hdr = document.querySelector('#douyin-header, header');
                if (!hdr) return false;
                const okBell = [...hdr.querySelectorAll('[data-e2e="something-button"]')].some(el => {
                    const r = el.getBoundingClientRect();
                    const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                    return r.width >= 16 && r.height >= 16 && r.bottom <= 110 && (txt === '通知' || /^通知\\d*\\+?$/.test(txt));
                });
                return okBell && Boolean(document.querySelector('[data-e2e="user-info"]'));
            })()""")
            if ready:
                stable_ticks += 1
                if stable_ticks >= 2:
                    time.sleep(0.45)
                    break
            else:
                stable_ticks = 0
        except Exception:
            stable_ticks = 0

    safety = cdpmod.check_safety(cdp)
    if safety.get("captcha_detected") or safety.get("login_expired"):
        return {
            "jumped": False,
            "reason": "captcha_detected" if safety.get("captcha_detected") else "login_expired",
            "safety": safety,
        }

    notice_net.reset_key("notice")
    cdp.events.clear()
    trigger = _trigger_notifications_panel(cdp, net=notice_net)
    if not trigger.get("found"):
        return {"jumped": False, "reason": "notifications_trigger_not_found"}

    # Wait briefly for initial notice list render
    init_dl = time.time() + _cap(4.5)
    while time.time() < init_dl and not _expired():
        if _has_notice_list_payload(notice_net.get("notice")):
            time.sleep(0.30)
            notice_net.collect(cdp)
            break
        cdp.pump_events(0.25)
        notice_net.collect(cdp)

    # Scan 'all' first (already open -> 0 clicks), then 'at' and 'comment'
    checked_cats: List[str] = []
    matched_card: Optional[Dict[str, Any]] = None
    matched_cat = ""
    for cat in ("all", "at", "comment"):
        if _expired():
            break
        if cat != "all":
            before_n = sum(
                1 for p in notice_net.get("notice")
                if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
            )
            fres = _select_notifications_filter(cdp, cat)
            if not fres.get("switched"):
                continue
            f_dl = time.time() + _cap(3.5)
            while time.time() < f_dl and not _expired():
                cdp.pump_events(0.25)
                notice_net.collect(cdp)
                cur_n = sum(
                    1 for p in notice_net.get("notice")
                    if isinstance(p, dict) and any(k in p for k in ("notice_list_v2", "notice_list", "notices"))
                )
                if cur_n > before_n:
                    time.sleep(0.30)
                    break
        checked_cats.append(cat)

        max_popover_scrolls = 1 if cat == "all" else 3
        for s_idx in range(max_popover_scrolls + 1):
            if _expired():
                break
            snap = _scan_notification_popover_cards(cdp)
            if not snap.get("found_panel"):
                break
            hit = _match_notice_card_for_comment(
                snap.get("cards") or [],
                aweme_id=want_aid,
                target_cid=want_cid,
                author_hint=want_author,
            )
            if hit:
                matched_card = hit
                matched_cat = cat
                break
            if snap.get("reached_end") or s_idx >= max_popover_scrolls:
                break
            sc = _scroll_notifications_popover(cdp, delta_y=360)
            if not sc.get("moved"):
                break
            time.sleep(0.35)
            cdp.pump_events(0.25)
            notice_net.collect(cdp)
        if matched_card:
            break

    if not matched_card:
        return {
            "jumped": False,
            "reason": "notice_card_not_found",
            "checked_categories": checked_cats,
        }

    pt = _prepare_notification_card_click(
        cdp,
        nid=str(matched_card.get("nid") or ""),
        target_cid=want_cid or (matched_card.get("cids") or [""])[0],
    )
    if not pt:
        pt = {"x": float(matched_card["x"]), "y": float(matched_card["y"])}

    # Reset stale comment list payloads before clicking so the pinned insert_ids payload is clean
    if hasattr(net, "comment_lists") and isinstance(net.comment_lists, list):
        net.comment_lists.clear()
    if hasattr(net, "comment_list_meta") and isinstance(net.comment_list_meta, list):
        net.comment_list_meta.clear()

    cdp.events.clear()
    cdp.click_point(float(pt["x"]), float(pt["y"]))

    # Wait for modal/work page to open with visible comment list & matching aweme_id
    open_dl = time.time() + _cap(7.0)
    cur_url = ""
    comment_list_ready = False
    while time.time() < open_dl and not _expired():
        cdp.pump_events(0.30)
        if hasattr(net, "collect"):
            try:
                net.collect(cdp)
            except Exception:
                pass
        try:
            st = cdp.eval_js("""(() => {
                const list = [...document.querySelectorAll('[data-e2e="comment-list"]')].find(el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 100 && r.height > 100 && cs.display !== 'none' && cs.visibility !== 'hidden';
                });
                const items = list ? list.querySelectorAll('[data-e2e="comment-item"]').length : 0;
                return {href: location.href, has_list: Boolean(list), items};
            })()""") or {}
        except Exception:
            st = {}
        cur_url = str(st.get("href") or "")
        if cdpmod.extract_aweme_id(cur_url) == want_aid and st.get("has_list") and int(st.get("items") or 0) > 0:
            comment_list_ready = True
            time.sleep(0.35)
            cdp.pump_events(0.25)
            if hasattr(net, "collect"):
                try:
                    net.collect(cdp)
                except Exception:
                    pass
            break

    cdp.pause_media()
    actual_aid = cdpmod.extract_aweme_id(cur_url)
    if actual_aid != want_aid or not comment_list_ready:
        return {
            "jumped": False,
            "reason": "modal_comment_list_not_ready" if actual_aid == want_aid else "notification_jump_aweme_mismatch",
            "url": cur_url,
            "actual_aweme_id": actual_aid,
            "checked_categories": checked_cats,
            "matched_category": matched_cat,
            "matched_notice_id": matched_card.get("nid") or "",
        }

    return {
        "jumped": True,
        "url": cur_url,
        "page_type": "modal" if "modal_id=" in cur_url else "work",
        "category": matched_cat,
        "checked_categories": checked_cats,
        "matched_notice_id": matched_card.get("nid") or "",
        "matched_cids": matched_card.get("cids") or [],
        "matched_author": matched_card.get("author") or "",
    }


# ---------------------------------------------------------------------------
# 5. Follow / Unfollow Creator (`douyin-ctl.py follow <target>`)
# ---------------------------------------------------------------------------


def _locate_follow_button_dom(cdp: cdpmod.CDPClient) -> Dict[str, Any]:
    """Locate the creator profile primary follow button via semantic selectors."""
    return cdp.eval_js("""(() => {
        const safe = (s, n) => Array.from(String(s || '')).slice(0, n).join('');
        const rectObj = (el) => {
            const r = el.getBoundingClientRect();
            return {
                x: r.x, y: r.y, width: r.width, height: r.height,
                top: r.top, bottom: r.bottom, left: r.left, right: r.right,
            };
        };
        const isVis = (el) => {
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return r.width >= 24 && r.height >= 20
                && cs.display !== 'none' && cs.visibility !== 'hidden'
                && parseFloat(cs.opacity || '1') > 0;
        };

        let btn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        let source = 'e2e-user-info-follow-btn';
        if (!btn || !isVis(btn)) {
            const root = document.querySelector('[data-e2e="user-info"]') || document;
            const cands = [...root.querySelectorAll('button, [role="button"]')].filter(el => {
                if (!isVis(el)) return false;
                if (el.closest('#douyin-header, header')) return false;
                const t = (el.innerText || '').trim().replace(/\\s+/g, '');
                return /^(?:\\+?关注|\\+?回关|已关注|互相关注|相互关注)$/.test(t);
            });
            btn = cands[0] || null;
            source = 'user-info-button-text';
        }
        if (!btn) return {found: false, reason: 'follow_button_not_found'};
        const r = rectObj(btn);
        return {
            found: true,
            source,
            text: safe((btn.innerText || '').trim().replace(/\\s+/g, ' '), 30),
            e2e: btn.getAttribute('data-e2e') || '',
            rect: r,
            click_point: {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)},
            viewport: {width: window.innerWidth, height: window.innerHeight},
        };
    })()""") or {"found": False, "reason": "follow_button_eval_failed"}


def _prepare_follow_button_with_occlusion(
    cdp: cdpmod.CDPClient,
    allow_scroll: bool = True,
) -> Dict[str, Any]:
    loc = _locate_follow_button_dom(cdp)
    if not loc.get("found"):
        return loc

    find_js = """(() => {
        const isVis = (el) => {
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return r.width >= 24 && r.height >= 20
                && cs.display !== 'none' && cs.visibility !== 'hidden'
                && parseFloat(cs.opacity || '1') > 0;
        };
        const e2eBtn = document.querySelector('[data-e2e="user-info-follow-btn"]');
        if (e2eBtn && isVis(e2eBtn)) return e2eBtn;
        const root = document.querySelector('[data-e2e="user-info"]') || document;
        return [...root.querySelectorAll('button, [role="button"]')].find(el => {
            if (!isVis(el) || el.closest('#douyin-header, header')) return false;
            const t = (el.innerText || '').trim().replace(/\\s+/g, '');
            return /^(?:\\+?关注|\\+?回关|已关注|互相关注|相互关注)$/.test(t);
        }) || null;
    })()"""

    nonce = cdpmod.tag_element_by_js(cdp, find_js)
    if not nonce:
        return {"found": False, "reason": "follow_button_tag_failed"}

    try:
        if allow_scroll:
            vp = loc.get("viewport") or {"width": 1280.0, "height": 720.0}
            if dc.needs_scroll_into_view(loc["rect"], vp):
                cdp.eval_js(f"""(() => {{
                    const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
                    if (el) el.scrollIntoView({{block: 'center', inline: 'nearest'}});
                    return Boolean(el);
                }})()""")
                time.sleep(0.28)

        def _measure() -> Optional[Dict[str, Any]]:
            return cdp.eval_js(f"""(() => {{
                const el = document.querySelector('[{cdpmod.TARGET_TAG_ATTR}="{nonce}"]');
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {{
                    rect: {{x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, bottom: r.bottom}},
                    click_point: {{x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)}},
                }};
            }})()""")

        m = _measure()
        if not m:
            return {"found": False, "reason": "follow_button_disappeared"}

        pt = m["click_point"]
        occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=nonce)
        if allow_scroll and not occ.get("ok") and occ.get("in_header"):
            cdpmod.compensate_header_occlusion(cdp, nonce=nonce)
            m2 = _measure()
            if m2:
                m = m2
                pt = m["click_point"]
                occ = cdpmod.check_strict_occlusion_at_point(cdp, pt["x"], pt["y"], nonce=nonce)

        out = dict(loc)
        out["rect"] = m["rect"]
        out["click_point"] = pt
        out["occlusion"] = occ
        return out
    finally:
        cdpmod.clear_element_tag(cdp, nonce)


def _maybe_confirm_unfollow_dialog(cdp: cdpmod.CDPClient) -> bool:
    """If clicking 已关注/互相关注 opens a confirmation dialog, click its 取消关注/确认 button."""
    btn_pt = cdp.eval_js("""(() => {
        const dialogs = [...document.querySelectorAll('[role="dialog"], [class*="modal"], [class*="Modal"], [class*="popover"], [class*="Popover"]')];
        for (const dlg of dialogs) {
            const dr = dlg.getBoundingClientRect();
            if (dr.width < 60 || dr.height < 40) continue;
            const btns = [...dlg.querySelectorAll('button, [role="button"], div, span')].filter(el => {
                const r = el.getBoundingClientRect();
                if (r.width < 32 || r.height < 20 || r.width > 240 || r.height > 72) return false;
                const txt = (el.innerText || '').trim().replace(/\\s+/g, '');
                return /^(?:取消关注|确认取消|确定|确认)$/.test(txt);
            });
            if (btns.length) {
                const b = btns[0];
                const r = b.getBoundingClientRect();
                return {x: +(r.x + r.width / 2).toFixed(1), y: +(r.y + r.height / 2).toFixed(1)};
            }
        }
        return null;
    })()""")
    if btn_pt:
        cdp.human_click(btn_pt["x"], btn_pt["y"])
        return True
    return False


def run_follow(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    unfollow = bool(getattr(args, "unfollow", False))
    action_type = "unfollow" if unfollow else "follow"

    # 1. Static argument & safety validation (before lock / browser)
    try:
        profile_url, sec_uid = normalize_follow_target(getattr(args, "target", ""))
    except ValueError as e:
        return {
            "ok": False,
            "action": action_type,
            "error": str(e),
            "clicked": False,
            "sent": False,
        }, cdpmod.EXIT_INVALID_ARG

    max_attempts = int(getattr(args, "max_attempts", 2) or 2)
    if max_attempts < 1 or max_attempts > 5:
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_max_attempts:{max_attempts}",
            "clicked": False,
            "sent": False,
        }, cdpmod.EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", "") or "").strip()

    if want_send and not task_id:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--task-id_required_for_--send",
            "clicked": False,
            "sent": False,
        }, cdpmod.EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = cdpmod.load_send_env(send_env_file)
    allow_send_env = env.get("SEESTARS_ALLOW_SEND", "0") == "1"
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "action": action_type,
            "dry_run": True,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "sec_uid": sec_uid,
            "task_id": task_id,
        }, cdpmod.EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)

    fsm_state = cdpmod.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": action_type,
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "sec_uid": sec_uid,
            "task_id": task_id,
        }, cdpmod.EXIT_CAPTCHA_OR_AUTH

    if real_send:
        early_guard = cdpmod.evaluate_write_safety_guards(
            action_type,
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "action": action_type,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "sec_uid": sec_uid,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, cdpmod.EXIT_BLOCKED_GATE

    # 2. Early ledger pre-check
    ledger_precheck: Optional[Dict[str, Any]] = None
    audit_retry = bool(getattr(args, "audit_retry", False))
    if task_id:
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, sec_uid, action_type, db_path=db_path) if db_path.exists() else None
        ledger_precheck = dc.evaluate_ledger_precheck(
            existing_row, max_attempts=max_attempts, audit_retry=audit_retry
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "action": action_type,
                    "dry_run": False,
                    "status": "already",
                    "already": True,
                    "already_confirmed": True,
                    "clicked": False,
                    "sent": False,
                    "sec_uid": sec_uid,
                    "task_id": task_id,
                    "ledger_status": da.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": action_type,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "sec_uid": sec_uid,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_BLOCKED_GATE

    # 3. Connect to work Tab and navigate to creator profile
    work_tab = cdpmod.get_work_tab()
    if cdpmod.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = cdpmod.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = MultiNetworkCapture(
        {"profile_other": USER_PROFILE_OTHER_URL_RE, "submit": FOLLOW_COMMIT_URL_RE},
        submit_keys={"submit"},
    )
    no_park = bool(getattr(args, "no_park", False))
    park_info: Dict[str, Any] = {"parked": False, "skipped": no_park}
    claimed_row = False
    click_dispatched = False
    result_payload: Dict[str, Any] = {"ok": False, "action": action_type, "error": "uninitialized"}
    result_code: int = cdpmod.EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = action_type
        payload["sec_uid"] = sec_uid
        payload["task_id"] = task_id
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        cdp.pause_media()

        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False):
            try:
                cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
                if extract_sec_uid_from_url(cur_tab_url) == sec_uid:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False

        cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": profile_url}, timeout=20.0)

        # Wait for follow button hydration
        dl = time.time() + 14.0
        while time.time() < dl:
            cdp.pump_events(0.25)
            net.collect(cdp)
            try:
                btn_probe = _locate_follow_button_dom(cdp)
                if btn_probe.get("found"):
                    time.sleep(0.35)
                    net.collect(cdp)
                    break
            except Exception:
                pass
            if time.time() - t0 > 3.0:
                try:
                    early = cdpmod.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except Exception:
                    pass

        safety = cdpmod.check_safety(cdp)
        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "safety": safety,
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if safety["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "profile_unavailable",
                "url": safety["url"],
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if cdpmod.is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_sec_uid = extract_sec_uid_from_url(cur_url)
        if actual_sec_uid != sec_uid:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "url_sec_uid_drifted",
                "drifted": True,
                "expected_sec_uid": sec_uid,
                "actual_sec_uid": actual_sec_uid,
                "url": cur_url,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Phase 2 write safety guards BEFORE any DOM clicks (account lock + cooldown + emergency fuse)
        if real_send:
            write_guard = cdpmod.evaluate_write_safety_guards(
                action_type,
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not write_guard["ok"]:
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": write_guard["error"],
                    "blocked_by": write_guard["blocked_by"],
                    "safety_guards": write_guard,
                    "url": cur_url,
                }, cdpmod.EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 4. State-first check BEFORE clicking (never blindly toggle!)
        raw_user = extract_raw_profile_user(net.get("profile_other"), expected_sec_uid=sec_uid)
        dom_btn = _locate_follow_button_dom(cdp)
        state_before = evaluate_follow_state(
            dom_btn=dom_btn,
            profile_xhr=raw_user,
            check_xhr=not reuse_loaded,
        )
        satisfied = is_follow_state_satisfied(state_before["state"], unfollow=unfollow)

        if satisfied is None:
            if real_send and ledger_precheck and ledger_precheck["action"] == "audit_then_release":
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "status": "unclear",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "url": cur_url,
                    "state_before": state_before,
                    "ledger_precheck": ledger_precheck,
                }, cdpmod.EXIT_BLOCKED_GATE)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear",
                hint={"sec_uid": sec_uid},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "unclear",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "follow_state_unclear_refuse_click",
                "url": cur_url,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                **diag,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 4B. Already in desired state -> ZERO clicks, return status="already"!
        if satisfied:
            ledger_row = None
            if real_send and task_id:
                detail_msg = (
                    "audit_confirmed_desired_state_remote"
                    if (ledger_precheck and ledger_precheck["action"] == "audit_then_release")
                    else "already_in_desired_state_remote"
                )
                ledger_row = da.mark(
                    task_id,
                    sec_uid,
                    action_type,
                    da.STATUS_CONFIRMED,
                    detail=detail_msg,
                    upsert=True,
                    db_path=db_path,
                )
                cdpmod.log_info_event(
                    f"{action_type}_already_confirmed",
                    f"task={task_id} sec_uid={sec_uid} state={state_before['state']}",
                    db_path=db_path,
                )
            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "status": "already",
                "already": True,
                "would_click": False,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by if not real_send else [],
                "url": cur_url,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                "ledger_status": da.STATUS_CONFIRMED if ledger_row else None,
            }, cdpmod.EXIT_OK)
            return result_payload, result_code

        # 5. Strict occlusion check on follow button
        loc = _prepare_follow_button_with_occlusion(cdp, allow_scroll=True)
        if not loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_not_found",
                hint={"sec_uid": sec_uid},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "follow_button_not_found",
                "url": cur_url,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_safety = cdpmod.check_safety(cdp)
            if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "button_locate": loc,
                    "safety": occ_safety,
                }, cdpmod.EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_occluded",
                hint={"sec_uid": sec_uid, "hit_tag": occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "follow_button_occluded",
                "url": cur_url,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 6. DRY-RUN EXIT BOUNDARY (ZERO clicks, ZERO XHR, ZERO ledger writes)
        if not real_send:
            _set_result({
                "ok": True,
                "dry_run": True,
                "status": "would_click",
                "already": False,
                "would_click": True,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by,
                "url": cur_url,
                "state_before": state_before,
                "button_locate": loc,
                "ledger_precheck": ledger_precheck,
            }, cdpmod.EXIT_OK)
            return result_payload, result_code

        # 7. REAL SEND PATH: audit-retry release -> claim -> pre-click guard -> click -> dual verify
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                sec_uid,
                action_type,
                audit_detail="audit_confirmed_action_needed",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            sec_uid,
            action_type,
            detail=f"clicking:{loc.get('source', '')}",
            allow_retry_failed=True,
            max_attempts=max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "claim": claim_res,
            }, cdpmod.EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        cdpmod.human_pause(0.30, 0.65)

        pre_safety = cdpmod.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, sec_uid, action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            cdpmod.log_safety_pause(f"{action_type}_{reason}", f"sec_uid={sec_uid}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "claim": claim_res,
                "safety": pre_safety,
            }, cdpmod.EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        recheck = evaluate_follow_state(_locate_follow_button_dom(cdp), check_xhr=False)
        recheck_sat = is_follow_state_satisfied(recheck["state"], unfollow=unfollow)
        if recheck_sat is True:
            da.mark(task_id, sec_uid, action_type, da.STATUS_CONFIRMED, detail="already_satisfied_before_click", db_path=db_path)
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "ledger_status": da.STATUS_CONFIRMED,
                "state_before": recheck,
                "claim": claim_res,
            }, cdpmod.EXIT_OK)
            return result_payload, result_code
        if recheck_sat is None:
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear_before_click",
                hint={"sec_uid": sec_uid},
            )
            da.mark(task_id, sec_uid, action_type, da.STATUS_FAILED_DEFINITE, detail="state_unclear_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "status": "unclear",
                "clicked": False,
                "sent": False,
                "error": "state_unclear_before_click",
                "state_before": recheck,
                "claim": claim_res,
                **diag,
            }, cdpmod.EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Arm network listener & perform single click
        cdp.events.clear()
        net.reset_key("submit")
        cdp.bring_to_front()
        time.sleep(0.06)
        click_dispatched = True
        pt = loc["click_point"]
        cdp.human_click(pt["x"], pt["y"])

        confirmed_dialog = False
        if unfollow:
            time.sleep(0.35)
            confirmed_dialog = _maybe_confirm_unfollow_dialog(cdp)

        submit_res: Optional[Dict[str, Any]] = None
        state_after: Dict[str, Any] = state_before
        toast_text = ""
        wait_dl = time.time() + 5.0
        got_xhr_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.25)
            net.collect(cdp, include_unfinished_submit=(time.time() > wait_dl - 1.0))
            recs = net.get_records("submit")
            if recs and submit_res is None:
                rec = recs[-1]
                submit_res = parse_follow_submit_payload(
                    rec.get("payload"),
                    http_status=int(rec.get("http_status") or 0),
                    action_type=action_type,
                )
                got_xhr_ts = time.time()
                if submit_res.get("status_code") not in (None, 0):
                    toast_text = cdpmod.capture_visible_toast(cdp)
                    time.sleep(0.5)
                    break

            state_after = evaluate_follow_state(_locate_follow_button_dom(cdp), check_xhr=False)
            if submit_res and is_follow_state_satisfied(state_after["state"], unfollow=unfollow) is True:
                break
            if submit_res and submit_res.get("status_code") == 0 and got_xhr_ts and (time.time() - got_xhr_ts >= 1.5):
                break

        net.collect(cdp, include_unfinished_submit=True)
        recs = net.get_records("submit")
        if recs:
            rec = recs[-1]
            if not toast_text:
                toast_text = cdpmod.capture_visible_toast(cdp)
            submit_res = parse_follow_submit_payload(
                rec.get("payload"),
                http_status=int(rec.get("http_status") or 0),
                action_type=action_type,
                toast_text=toast_text,
            )
        elif not toast_text:
            toast_text = cdpmod.capture_visible_toast(cdp)

        state_after = evaluate_follow_state(_locate_follow_button_dom(cdp), check_xhr=False)
        post_safety = cdpmod.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (extract_sec_uid_from_url(post_url) != sec_uid)

        outcome = classify_follow_outcome(
            action_type=action_type,
            unfollow=unfollow,
            submit_res=submit_res,
            submit_failures=net.submit_failures,
            state_after=state_after,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
        )

        da.mark(
            task_id,
            sec_uid,
            action_type,
            outcome["ledger_status"],
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            cdpmod.record_write_fuse_event(action_type, target_key=sec_uid, db_path=db_path)
        except Exception:
            pass
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = cdpmod.record_rate_limit_cooldown(
                    f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        elif outcome.get("ok") and outcome.get("ledger_status") == da.STATUS_CONFIRMED:
            cdpmod.reset_cooldown_streak_on_success(db_path=db_path)
        if outcome["pause_for_human"]:
            cdpmod.log_safety_pause(
                f"{action_type}_submit_{outcome['reason']}",
                f"sec_uid={sec_uid} task={task_id}",
                db_path=db_path,
            )
        else:
            cdpmod.log_info_event(
                f"{action_type}_{outcome['ledger_status'].lower()}",
                f"task={task_id} sec_uid={sec_uid} reason={outcome['reason']}",
                db_path=db_path,
            )

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "already": False,
            "clicked": True,
            "sent": True,
            "confirmed_dialog": confirmed_dialog,
            "url": post_url,
            "drifted": post_drifted,
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message") or "",
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text") or "",
            "claim": claim_res,
            "submit_xhr": submit_res,
            "submit_requests": net.submit_requests,
            "submit_failures": net.submit_failures,
            "button_locate": loc,
            "state_before": state_before,
            "state_after": state_after,
            "safety_after": post_safety,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and sec_uid:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    sec_uid,
                    action_type,
                    fallback_status,
                    detail=f"exception:{repr(e)[:200]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        _set_result({
            "ok": False,
            "dry_run": not real_send,
            "clicked": click_dispatched,
            "sent": click_dispatched,
            "error": repr(e)[:300],
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, cdpmod.EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else cdpmod.EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if not no_park:
            try:
                park_info = cdpmod.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


# ---------------------------------------------------------------------------
# 6. Single-Load Natural Engagement Combo (`douyin-ctl.py engage`)
# ---------------------------------------------------------------------------


def _extract_step_error_summary(step: str, code: int, res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "step": step,
        "exit_code": code,
        "error": res.get("error") or res.get("reason") or "",
        "error_code": res.get("error_code"),
        "error_category": res.get("error_category"),
        "human_message": res.get("human_message") or "",
        "retryable": bool(res.get("retryable", False)),
        "toast_text": res.get("toast_text") or "",
    }


def run_engage(
    args: argparse.Namespace,
    db_path: Optional[Path] = None,
    send_env_file: Optional[Path] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Execute like / favorite / comment on the SAME work in a single page load with natural pauses.
    Avoids 3-4x cold reloads of the same URL (faster + much more natural human flow).
    Surfaces error_code / error_category / human_message / retryable cleanly from sub-steps.
    """
    t0 = time.time()
    eff_db = db_path if db_path is not None else STATE_DB
    eff_env = send_env_file if send_env_file is not None else SEND_ENV_FILE
    do_like = bool(getattr(args, "like", False))
    do_fav = bool(getattr(args, "favorite", False))
    comment_text = (getattr(args, "comment", None) or "").strip()
    do_comment = bool(comment_text)

    if not (do_like or do_fav or do_comment):
        return {"ok": False, "error": "must_specify_at_least_one_of_--like_--favorite_--comment"}, cdpmod.EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", "") or "").strip()
    if want_send and not task_id:
        return {"ok": False, "error": "missing_--task-id_required_for_--send"}, cdpmod.EXIT_INVALID_ARG

    try:
        dc.parse_target(args.target, getattr(args, "type", "auto"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}, cdpmod.EXIT_INVALID_ARG

    if do_comment:
        ok_txt, err_txt = dc.validate_comment_text(comment_text, send_env_file=eff_env)
        if not ok_txt:
            return {"ok": False, "error": err_txt}, cdpmod.EXIT_INVALID_ARG

    steps_plan: List[str] = []
    if do_like:
        steps_plan.append("like")
    if do_fav:
        steps_plan.append("favorite")
    if do_comment:
        steps_plan.append("comment")

    # Phase 2 early check on real --send (never blocks dry-run!)
    if want_send:
        for planned_step in steps_plan:
            early_guard = cdpmod.evaluate_write_safety_guards(
                planned_step,
                cdp=None,
                check_account=False,
                db_path=eff_db,
                send_env_file=eff_env,
            )
            if not early_guard["ok"]:
                return {
                    "ok": False,
                    "dry_run": False,
                    "target": args.target,
                    "task_id": task_id,
                    "error": early_guard["error"],
                    "blocked_by": early_guard["blocked_by"],
                    "blocked_step": planned_step,
                    "safety_guards": early_guard,
                    "steps_executed": [],
                    "aborted_reason": f"{planned_step}_{early_guard['error']}",
                    "errors": [],
                    "results": {},
                    "ms": round((time.time() - t0) * 1000, 1),
                }, cdpmod.EXIT_BLOCKED_GATE

    results: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []
    aborted_reason: Optional[str] = None
    worst_code = cdpmod.EXIT_OK
    no_park = bool(getattr(args, "no_park", False))

    for i, step in enumerate(steps_plan):
        if i > 0:
            cdpmod.human_pause(0.85, 2.10)

        reuse = True if (i > 0 or getattr(args, "reuse_if_loaded", False)) else False
        step_no_park = True if (i < len(steps_plan) - 1 or no_park) else False

        if step in ("like", "favorite"):
            sub_args = argparse.Namespace(
                target_pos=args.target,
                target_opt=None,
                task_id=task_id,
                type=getattr(args, "type", "auto"),
                send=want_send,
                dry_run=not want_send,
                audit_retry=bool(getattr(args, "audit_retry", False)),
                max_attempts=int(getattr(args, "max_attempts", 2)),
                screenshot="none",
                no_park=step_no_park,
                reuse_if_loaded=reuse,
                no_lock=True,
                lock_wait=60.0,
                lock_timeout=180.0,
            )
            if db_path is not None or send_env_file is not None:
                res, code = dr.run_react(step, sub_args, db_path=eff_db, send_env_file=eff_env)
            else:
                res, code = dr.run_react(step, sub_args)
        else:
            sub_args = argparse.Namespace(
                target_pos=args.target,
                target_opt=None,
                text_pos=comment_text,
                text_opt=None,
                task_id=task_id,
                type=getattr(args, "type", "auto"),
                send=want_send,
                dry_run=not want_send,
                dedupe=getattr(args, "dedupe", "any"),
                author=getattr(args, "author", cdpmod.get_default_self_author(eff_env)),
                audit_retry=bool(getattr(args, "audit_retry", False)),
                max_attempts=int(getattr(args, "max_attempts", 2)),
                screenshot=getattr(args, "screenshot", "none"),
                keep_draft=False,
                no_park=step_no_park,
                reuse_if_loaded=reuse,
                no_lock=True,
                lock_wait=60.0,
                lock_timeout=180.0,
            )
            if db_path is not None or send_env_file is not None:
                res, code = dc.run_comment(sub_args, db_path=eff_db, send_env_file=eff_env)
            else:
                res, code = dc.run_comment(sub_args)

        results[step] = {"exit_code": code, **res}
        if code != cdpmod.EXIT_OK or not res.get("ok"):
            errors.append(_extract_step_error_summary(step, code, res))
            worst_code = code if (worst_code == cdpmod.EXIT_OK and code != cdpmod.EXIT_OK) else worst_code
            if code == cdpmod.EXIT_CAPTCHA_OR_AUTH:
                aborted_reason = f"{step}_captcha_or_auth"
                worst_code = cdpmod.EXIT_CAPTCHA_OR_AUTH
                if not no_park:
                    try:
                        wt = cdpmod.get_work_tab(create_if_missing=False)
                        c = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))
                        try:
                            cdpmod.park_work_and_refocus_chat(c, c.target_id)
                        finally:
                            c.close()
                    except Exception:
                        pass
                break
            if code == cdpmod.EXIT_BLOCKED_GATE and res.get("error") in (
                "account_mismatch",
                "rate_limit_cooldown_active",
                "write_fuse_tripped",
            ):
                aborted_reason = f"{step}_{res['error']}"
                worst_code = cdpmod.EXIT_BLOCKED_GATE
                if not no_park:
                    try:
                        wt = cdpmod.get_work_tab(create_if_missing=False)
                        c = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))
                        try:
                            cdpmod.park_work_and_refocus_chat(c, c.target_id)
                        finally:
                            c.close()
                    except Exception:
                        pass
                break
            if res.get("rate_limited") or res.get("error_category") == "rate_limited":
                aborted_reason = f"{step}_rate_limited"
                if not no_park:
                    try:
                        wt = cdpmod.get_work_tab(create_if_missing=False)
                        c = cdpmod.CDPClient(wt["webSocketDebuggerUrl"], role="work", target_id=wt.get("id", ""))
                        try:
                            cdpmod.park_work_and_refocus_chat(c, c.target_id)
                        finally:
                            c.close()
                    except Exception:
                        pass
                break

    all_ok = (aborted_reason is None) and all(v.get("ok") for v in results.values())
    primary_err = errors[0] if errors else None
    detected_page_type = next(
        (str(v.get("page_type")) for v in results.values() if v.get("page_type")),
        (getattr(args, "type", "auto") if getattr(args, "type", "auto") != "auto" else None),
    )
    payload: Dict[str, Any] = {
        "ok": all_ok,
        "dry_run": not want_send,
        "target": args.target,
        "page_type": detected_page_type,
        "task_id": task_id,
        "steps_executed": list(results.keys()),
        "aborted_reason": aborted_reason,
        "errors": errors,
        "error_code": primary_err["error_code"] if primary_err else None,
        "error_category": primary_err["error_category"] if primary_err else None,
        "human_message": primary_err["human_message"] if primary_err else "",
        "retryable": bool(primary_err["retryable"]) if primary_err else False,
        "results": results,
        "ms": round((time.time() - t0) * 1000, 1),
    }
    return payload, (cdpmod.EXIT_OK if all_ok else (worst_code or cdpmod.EXIT_FAILED_DEFINITE))


# ---------------------------------------------------------------------------
# Subparser Registration for douyin-ctl.py
# ---------------------------------------------------------------------------


def _wrap_handler(owner: str, fn):
    def _h(args: argparse.Namespace) -> None:
        try:
            if not getattr(args, "no_lock", False):
                cdpmod.ensure_locked(owner=owner, lock_wait=60.0, lock_timeout=240.0)
            res, code = fn(args)
        except Exception as e:
            cdpmod.out_json(
                {
                    "ok": False,
                    "error": "runtime_error",
                    "detail": str(e)[:240],
                },
                cdpmod.EXIT_RUNTIME_ERR,
            )
            return
        cdpmod.out_json(res, code)
    return _h


def _follow_handler(args: argparse.Namespace) -> None:
    action_type = "unfollow" if getattr(args, "unfollow", False) else "follow"
    try:
        normalize_follow_target(getattr(args, "target", ""))
    except ValueError as e:
        cdpmod.out_json({
            "ok": False,
            "action": action_type,
            "error": str(e),
            "clicked": False,
            "sent": False,
        }, cdpmod.EXIT_INVALID_ARG)
        return
    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        cdpmod.out_json({
            "ok": False,
            "action": action_type,
            "error": "missing_--task-id_required_for_--send",
            "clicked": False,
            "sent": False,
        }, cdpmod.EXIT_INVALID_ARG)
        return
    try:
        if not getattr(args, "no_lock", False):
            cdpmod.ensure_locked(owner=action_type, lock_wait=60.0, lock_timeout=180.0)
        res, code = run_follow(args)
    except Exception as e:
        cdpmod.out_json(
            {
                "ok": False,
                "action": action_type,
                "error": "runtime_error",
                "detail": str(e)[:240],
            },
            cdpmod.EXIT_RUNTIME_ERR,
        )
        return
    cdpmod.out_json(res, code)


def register_browse_subparsers(subparsers: Any) -> None:
    p_feed = subparsers.add_parser(
        "feed",
        help="刷推荐流/关注流（work Tab，支持单条与 --browse N 拟人连续浏览 + 自动跳过直播）",
    )
    p_feed.add_argument("--source", choices=["recommend", "follow", "friend"], default="recommend", help="信息流来源（recommend / follow / friend，默认 recommend）")
    p_feed.add_argument("--next", type=int, default=0, help="向下刷 N 条（校验 vid 切换）")
    p_feed.add_argument("--prev", type=int, default=0, help="向上回刷 N 条")
    p_feed.add_argument("--browse", type=int, default=0, help="拟人顺序连续浏览 N 条（1..12，逐条真实翻页并随机停留；默认 0 保持单条行为）")
    p_feed.add_argument("--dwell", default=DEFAULT_BROWSE_DWELL, help="连续浏览每条随机停留秒数范围 min,max（默认 1.8,4.0）")
    p_feed.add_argument("--timeout", type=float, default=DEFAULT_BROWSE_TIMEOUT, help="连续浏览总超时秒数（默认 90.0，0=不限）")
    p_feed.add_argument("--heartbeat", type=float, default=DEFAULT_BROWSE_HEARTBEAT, help="stderr 进度心跳间隔秒数（默认 5.0，0=关闭，stdout 保持纯 JSON）")
    p_feed.add_argument("--skip-live", action="store_true", default=True, help="遇直播间自动跳过（默认开启）")
    p_feed.add_argument("--no-skip-live", dest="skip_live", action="store_false", help="不跳过直播间")
    p_feed.add_argument("--park", action="store_true", default=False, help="刷完后立即停泊回 about:blank")
    p_feed.add_argument("--no-lock", action="store_true", default=False)
    p_feed.set_defaults(fn=_wrap_handler("feed", run_feed))

    p_hot = subparsers.add_parser(
        "hotboard",
        help="只读拉取抖音实时热榜（/hot 路由，即时 XHR 抓取 + DOM 兜底，work Tab）",
    )
    p_hot.add_argument("--limit", type=int, default=DEFAULT_HOTBOARD_LIMIT, help="返回热榜条数（默认 20，上限 60）")
    p_hot.add_argument("--include-trending", action="store_true", default=False, help="附带实时上升热点（trending_list）")
    p_hot.add_argument("--no-park", action="store_true", default=False)
    p_hot.add_argument("--timeout", type=float, default=DEFAULT_HOTBOARD_TIMEOUT, help="总超时秒数（默认 25.0，0=不限）")
    p_hot.add_argument("--heartbeat", type=float, default=DEFAULT_HOTBOARD_HEARTBEAT, help="stderr 进度心跳间隔秒数（默认 5.0，0=关闭）")
    p_hot.add_argument("--no-lock", action="store_true", default=False)
    p_hot.set_defaults(fn=_wrap_handler("hotboard", run_hotboard))

    p_prof = subparsers.add_parser(
        "profile",
        help="只读获取自己或指定博主主页详情及作品/喜欢/收藏列表（结构化 JSON）",
    )
    p_prof.add_argument("target", nargs="?", default="self", help="self / sec_uid / 博主主页 URL（默认 self）")
    p_prof.add_argument("--tab", choices=["posts", "likes", "favorites"], default="posts", help="标签页（posts=作品 / likes=喜欢 / favorites=收藏，默认 posts）")
    p_prof.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 30）")
    p_prof.add_argument("--no-park", action="store_true", default=False)
    p_prof.add_argument("--no-lock", action="store_true", default=False)
    p_prof.set_defaults(fn=_wrap_handler("profile", run_profile))

    p_srch = subparsers.add_parser(
        "search",
        help="只读搜索抖音关键词（综合/视频/用户，支持精确匹配校验，work Tab）",
    )
    p_srch.add_argument("keyword", help="搜索关键词（支持抖音号/昵称/主题）")
    p_srch.add_argument("--limit", type=int, default=10, help="返回条数（默认 10，上限 20）")
    p_srch.add_argument(
        "--type",
        "--search-type",
        dest="search_type",
        choices=["general", "video", "user"],
        default="general",
        help="搜索类型（general=综合 / video=视频 / user=用户，默认 general）",
    )
    p_srch.add_argument("--no-park", action="store_true", default=False)
    p_srch.add_argument("--no-lock", action="store_true", default=False)
    p_srch.set_defaults(fn=_wrap_handler("search", run_search))

    p_notif = subparsers.add_parser(
        "notifications",
        help="只读拉取抖音互动通知（赞/评论/@我/粉丝，走 work Tab 绝不动 chat Tab）",
    )
    p_notif.add_argument(
        "--category",
        choices=["all", "like", "comment", "at", "follow"],
        default="all",
        help="通知分类过滤（all / like / comment / at / follow，默认 all）",
    )
    p_notif.add_argument("--limit", type=int, default=20, help="返回条数（默认 20，上限 50）")
    p_notif.add_argument("--unread-only", action="store_true", default=False, help="仅返回未读通知")
    p_notif.add_argument("--no-park", action="store_true", default=False)
    p_notif.add_argument("--no-lock", action="store_true", default=False)
    p_notif.set_defaults(fn=_wrap_handler("notifications", run_notifications))

    p_follow = subparsers.add_parser(
        "follow",
        help="关注或取消关注指定博主（先读态防误切 + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    p_follow.add_argument("target", help="目标博主 sec_uid 或 /user/... 主页 URL")
    p_follow.add_argument("--unfollow", action="store_true", default=False, help="取消关注（默认 False 即关注）")
    p_follow.add_argument("--task-id", default="", help="幂等账本 task_id（--send 必填）")
    f_mode = p_follow.add_mutually_exclusive_group()
    f_mode.add_argument("--send", action="store_true", default=False, help="显式真执行（须 send.env 放行）")
    f_mode.add_argument("--dry-run", action="store_true", default=False, help="演练模式（默认）")
    p_follow.add_argument("--audit-retry", action="store_true", default=False, help="仅在只读审计确认需执行时释放 SENDING/UNKNOWN_NEED_AUDIT 补发")
    p_follow.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    p_follow.add_argument("--no-park", action="store_true", default=False)
    p_follow.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标主页则跳过重新导航")
    p_follow.add_argument("--no-lock", action="store_true", default=False)
    p_follow.set_defaults(fn=_follow_handler)

    p_eng = subparsers.add_parser(
        "engage",
        help="同作品一次加载串行完成赞/藏/评（自然停顿、幂等账本、零重复刷新，默认 dry-run）",
    )
    p_eng.add_argument("target", help="目标作品 aweme_id 或 URL")
    p_eng.add_argument("--like", action="store_true", default=False, help="执行点赞")
    p_eng.add_argument("--favorite", action="store_true", default=False, help="执行收藏")
    p_eng.add_argument("--comment", default="", help="发表评论文本")
    p_eng.add_argument("--task-id", default="", help="幂等账本 task_id（--send 必填）")
    p_eng.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto")
    p_eng.add_argument("--dedupe", choices=["any", "same-text", "off"], default="any")
    p_eng.add_argument("--author", default=cdpmod.get_default_self_author(), help="查重匹配的己方昵称子串（默认读取 DOUYIN_SELF_NICKNAME）")
    p_eng.add_argument("--audit-retry", action="store_true", default=False)
    p_eng.add_argument("--max-attempts", type=int, default=2)
    p_eng.add_argument("--screenshot", default="none")
    p_eng.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若紧接在 read --keep-page 之后，复用已打开作品页")
    p_eng.add_argument("--no-park", action="store_true", default=False)
    p_eng.add_argument("--no-lock", action="store_true", default=False)
    mode = p_eng.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", default=False, help="显式真执行")
    mode.add_argument("--dry-run", action="store_true", default=False, help="演练模式（默认）")
    p_eng.set_defaults(fn=_wrap_handler("engage", run_engage))
