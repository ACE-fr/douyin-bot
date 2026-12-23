#!/usr/bin/env python3
"""douyin_bot.features.browse.parsers_common — URL/user/aweme/profile/hotboard parsers & NetworkTap adapters."""
from __future__ import annotations

import base64
import json
import math
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402
import douyin_react as dr  # noqa: E402
from douyin_bot.adapters.douyin import endpoints as dy_endpoints
from douyin_bot.runtime import network as rt_network

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE

POST_LIST_URL_RE = dy_endpoints.POST_LIST_RE
FAVORITE_LIST_URL_RE = dy_endpoints.FAVORITE_LIST_RE
COLLECTION_LIST_URL_RE = dy_endpoints.COLLECTION_LIST_RE
USER_PROFILE_SELF_URL_RE = dy_endpoints.USER_PROFILE_SELF_RE
USER_PROFILE_OTHER_URL_RE = dy_endpoints.USER_PROFILE_OTHER_RE
USER_PROFILE_URL_RE = dy_endpoints.USER_PROFILE_RE
SEARCH_URL_RE = dy_endpoints.SEARCH_RE
USER_SEARCH_URL_RE = dy_endpoints.USER_SEARCH_RE
NOTIFICATIONS_URL_RE = dy_endpoints.NOTIFICATIONS_RE
FOLLOW_COMMIT_URL_RE = dy_endpoints.FOLLOW_COMMIT_RE
HOT_SEARCH_LIST_URL_RE = dy_endpoints.HOT_SEARCH_LIST_RE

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
HOTBOARD_LABEL_MAP = dy_endpoints.HOTBOARD_LABEL_MAP

PRIVATE_TAB_MSG_RE = re.compile(
    r"私密|隐藏|不可见|仅自己可见|未公开|没有权限|隐私设置|暂不可见|无法查看",
    re.IGNORECASE,
)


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


def parse_follow_button_state_text(text: str) -> str:
    from .parsers_notice_follow import parse_follow_button_state_text as _fn
    return _fn(text)


def _wrap_mock_cdp_for_tap(cdp: Any) -> Any:
    de = getattr(cdp, "drain_events", None)
    if de is not None and type(de).__name__ in ("MagicMock", "Mock", "AsyncMock"):
        class _Shim:
            def __getattr__(self, k: str) -> Any:
                return getattr(cdp, k)
            def drain_events(self) -> list:
                ev = list(getattr(cdp, "events", None) or [])
                cdp.events = []
                return ev
        return _Shim()
    return cdp


class ListNetworkCapture(rt_network.CDPNetworkTap):
    """Thin adapter over CDPNetworkTap for single-route list XHR collection."""

    def __init__(self, url_re: re.Pattern) -> None:
        super().__init__(routes={"main": url_re}, immediate_fetch=True, ignore_non_api_types=True, body_timeout=4.0)
        self.url_re = url_re

    @property
    def list_payloads(self) -> List[Dict[str, Any]]:
        return self.payloads["main"]

    def drain(self, cdp: Any) -> int:
        return super().drain(_wrap_mock_cdp_for_tap(cdp))

    def collect(self, cdp: Any) -> int:
        return super().collect(_wrap_mock_cdp_for_tap(cdp))

    def reset(self) -> None:
        self.reset_all()


class MultiNetworkCapture(rt_network.CDPNetworkTap):
    """Thin adapter over CDPNetworkTap for multi-route profile/search/follow capture."""

    def __init__(
        self,
        patterns: Dict[str, re.Pattern],
        submit_keys: Optional[set] = None,
    ) -> None:
        super().__init__(
            routes=patterns,
            submit_routes=submit_keys,
            record_non_200_routes=submit_keys,
            immediate_fetch=True,
            ignore_non_api_types=True,
            body_timeout=4.0,
        )
        self.patterns = dict(patterns)
        self.submit_keys = set(submit_keys or ())
        self.submit_records = self.records
        self.raw_records = self.records
        self.submit_requests: Dict[str, List[Dict[str, Any]]] = self.requests
        self._last_submit_list: List[Dict[str, Any]] = []

    @property
    def submit_failures(self) -> List[Dict[str, Any]]:
        return list(self.failures.get("submit") or [])

    def get(self, key: str) -> List[Dict[str, Any]]:
        return list(self.payloads.get(key) or [])

    def drain(self, cdp: Any) -> int:
        return super().drain(_wrap_mock_cdp_for_tap(cdp))

    def collect(self, cdp: Any, include_unfinished_submit: bool = False) -> int:
        return super().collect(_wrap_mock_cdp_for_tap(cdp), include_unfinished_submit=include_unfinished_submit)

    def reset_key(self, key: str) -> None:
        self.reset_route(key)

    def reset(self) -> None:
        self.reset_all()


class HotboardNetworkCapture(rt_network.CDPNetworkTap):
    """Thin adapter over CDPNetworkTap for /hot XHR capture (immediate loadingFinished fetch)."""

    def __init__(self, url_re: re.Pattern = HOT_SEARCH_LIST_URL_RE) -> None:
        super().__init__(routes={"hot": url_re}, immediate_fetch=True, ignore_non_api_types=True, body_timeout=4.0)
        self.url_re = url_re
        self.captured_urls: List[str] = []
        self.hot_records: List[Dict[str, Any]] = []

    @property
    def list_payloads(self) -> List[Dict[str, Any]]:
        return self.payloads["hot"]

    @staticmethod
    def _is_detail_payload(url: str, payload: Dict[str, Any]) -> bool:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        wl = data.get("word_list") if isinstance(data, dict) else None
        return bool(("detail_list" in url) or (isinstance(wl, list) and len(wl) >= 10))

    def _sync_urls(self) -> None:
        recs = self._records_map["hot"]
        while len(recs) > len(self.hot_records):
            r = recs[len(self.hot_records)]
            url = str(r.get("url") or "")
            p = r.get("payload")
            if p is None:
                pls = r.get("payloads") or []
                p = pls[0] if pls else {}
            self.captured_urls.append(url)
            self.hot_records.append({
                "url": url,
                "payload": p,
                "is_detail": self._is_detail_payload(url, p) if isinstance(p, dict) else False,
            })

    @property
    def _records_map(self) -> Dict[str, List[Dict[str, Any]]]:
        return self.__dict__["records"]

    def has_any_payload(self) -> bool:
        return bool(self.payloads.get("hot"))

    def has_full_payload(self, min_items: int = 10) -> bool:
        for p in self.payloads.get("hot") or []:
            data = p.get("data") if isinstance(p.get("data"), dict) else p
            wl = data.get("word_list") if isinstance(data, dict) else None
            if isinstance(wl, list) and len(wl) >= int(min_items):
                return True
        return False

    def drain(self, cdp: Any) -> int:
        cnt = super().drain(_wrap_mock_cdp_for_tap(cdp))
        self._sync_urls()
        return cnt

    def drain_and_fetch(self, cdp: Any) -> int:
        """Backward-compatible alias: CDPNetworkTap already fetches immediately on loadingFinished."""
        return self.collect(cdp)

    def collect(self, cdp: Any) -> int:
        cnt = super().collect(_wrap_mock_cdp_for_tap(cdp))
        self._sync_urls()
        return cnt

    def reset(self) -> None:
        self.reset_all()
        self.captured_urls.clear()
        self.hot_records.clear()


__all__ = [
    "da",
    "cdpmod",
    "dc",
    "dr",
    "STATE_DB",
    "SEND_ENV_FILE",
    "POST_LIST_URL_RE",
    "FAVORITE_LIST_URL_RE",
    "COLLECTION_LIST_URL_RE",
    "USER_PROFILE_SELF_URL_RE",
    "USER_PROFILE_OTHER_URL_RE",
    "USER_PROFILE_URL_RE",
    "SEARCH_URL_RE",
    "USER_SEARCH_URL_RE",
    "NOTIFICATIONS_URL_RE",
    "FOLLOW_COMMIT_URL_RE",
    "HOT_SEARCH_LIST_URL_RE",
    "HOTBOARD_URL",
    "BROWSE_MAX_ITEMS",
    "DWELL_MIN_FLOOR",
    "DWELL_MAX_CEIL",
    "DEFAULT_BROWSE_DWELL",
    "DEFAULT_BROWSE_TIMEOUT",
    "DEFAULT_BROWSE_HEARTBEAT",
    "DEFAULT_HOTBOARD_LIMIT",
    "HOTBOARD_MAX_LIMIT",
    "DEFAULT_HOTBOARD_TIMEOUT",
    "DEFAULT_HOTBOARD_HEARTBEAT",
    "HOTBOARD_LABEL_MAP",
    "PRIVATE_TAB_MSG_RE",
    "ListNetworkCapture",
    "MultiNetworkCapture",
    "HotboardNetworkCapture",
    "normalize_profile_url",
    "extract_sec_uid_from_url",
    "normalize_follow_target",
    "normalize_follow_status_int",
    "follow_status_to_label",
    "compute_user_exact_match",
    "parse_user_item_dict",
    "extract_users_from_search_payloads",
    "parse_aweme_item_dict",
    "extract_works_from_post_payloads",
    "extract_works_from_search_payloads",
    "extract_raw_profile_user",
    "compute_profile_work_counts",
    "_dedupe_location_parts",
    "extract_profile_location_fields",
    "backfill_profile_works_author_unique_id",
    "parse_profile_detail",
    "parse_json_or_chunked_stream",
    "_has_notice_list_payload",
    "detect_private_tab",
    "_payloads_have_more",
    "is_feed_item_live",
    "parse_dwell_range",
    "_safe_int_or_default",
    "_parse_cn_hot_value",
    "_parse_hotboard_entry",
    "parse_hotboard_payloads",
    "parse_hotboard_dom_links",
]
