#!/usr/bin/env python3
"""douyin_bot.features.react.common — Specs, counts, outcome classifiers & ReactNetworkCapture (CDPNetworkTap)."""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import douyin_actions as da  # noqa: E402
import douyin_cdp as cdpmod  # noqa: E402
import douyin_comment as dc  # noqa: E402
from douyin_bot.adapters.douyin import endpoints as dy_endpoints
from douyin_bot.adapters.douyin import evidence as dy_evidence
from douyin_bot.runtime import network as rt_network

STATE_DB = cdpmod.STATE_DB
SEND_ENV_FILE = cdpmod.SEND_ENV_FILE
LOCK_WRAPPER = cdpmod.LOCK_WRAPPER
DEFAULT_LOCKFILE = cdpmod.DEFAULT_LOCKFILE

EXIT_OK = dc.EXIT_OK
EXIT_RUNTIME_ERR = dc.EXIT_RUNTIME_ERR
EXIT_INVALID_ARG = dc.EXIT_INVALID_ARG
EXIT_CAPTCHA_OR_AUTH = dc.EXIT_CAPTCHA_OR_AUTH
EXIT_FAILED_DEFINITE = dc.EXIT_FAILED_DEFINITE
EXIT_BLOCKED_GATE = dc.EXIT_BLOCKED_GATE
EXIT_UNKNOWN_AUDIT = dc.EXIT_UNKNOWN_AUDIT

HEADER_SAFE_TOP = dc.HEADER_SAFE_TOP
BUTTON_MIN_SIZE = 16.0
DEFAULT_REACT_TIMEOUT = 35.0
DEFAULT_COMMENT_LIKE_TIMEOUT = 50.0
DEFAULT_HEARTBEAT_INTERVAL = dc.DEFAULT_HEARTBEAT_INTERVAL

DIGG_SUBMIT_URL_RE = dy_endpoints.DIGG_SUBMIT_RE
COLLECT_SUBMIT_URL_RE = dy_endpoints.COLLECT_SUBMIT_RE
COMMENT_DIGG_SUBMIT_URL_RE = dy_endpoints.COMMENT_DIGG_RE
COMMENT_LIST_URL_RE = dc.COMMENT_LIST_URL_RE
COMMENT_REPLY_LIST_URL_RE = dc.COMMENT_REPLY_LIST_URL_RE
AWEME_DETAIL_URL_RE = dc.AWEME_DETAIL_URL_RE

RATE_LIMIT_MSG_RE = re.compile(r"太快|频繁|封禁|受限|稍后再试")
AUTH_ERROR_CODES = frozenset({8}) | frozenset(cdpmod.AUTH_ERROR_CODES)
RATE_LIMIT_ERROR_CODES = frozenset({3009007, 3009008}) | frozenset(cdpmod.RATE_LIMIT_ERROR_CODES)
RGB_RE = dy_evidence.RGB_RE


def _default_dryrun_shot_path(filename: str) -> str:
    if (cdpmod._read_env("DOUYIN_BOT_TMP_DIR", legacy="SEESTARS_TMP_DIR", default="") or "").strip():
        return str(cdpmod.TMP_DIR / filename)
    return f"/tmp/{filename}"


def parse_rgb(css_color: str) -> Optional[Tuple[int, int, int, float]]:
    if not css_color:
        return None
    m = RGB_RE.search(str(css_color).strip())
    if not m:
        return None
    r = int(round(float(m.group(1))))
    g = int(round(float(m.group(2))))
    b = int(round(float(m.group(3))))
    a = float(m.group(4)) if m.group(4) is not None else 1.0
    return (r, g, b, a)


def is_white_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    return r >= 220 and g >= 220 and b >= 220 and a >= 0.4


def is_like_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    # Verified: #ff2c55 -> rgb(255, 44, 85), also covers #fe2c55
    return r >= 220 and g <= 80 and b <= 110 and a >= 0.6


def is_favorite_active_rgb(r: int, g: int, b: int, a: float) -> bool:
    # Verified: #ffb802 -> rgb(255, 184, 2) in client-entry~399aacbc CSS, Lottie gold #face15 -> rgb(250, 206, 21)
    return r >= 220 and 140 <= g <= 230 and b <= 80 and a >= 0.6


ACTION_SPECS: Dict[str, Dict[str, Any]] = {
    "like": {
        "action_type": "like",
        "label_zh": "点赞",
        "e2e_attr": "video-player-digg",
        "e2e_selector": '[data-e2e="video-player-digg"]',
        "state_active": "video-player-is-digged",
        "state_inactive": "video-player-no-digged",
        "detail_xhr_field": "user_digged",
        "detail_count_field": "digg_count",
        "zero_label": "赞",
        "submit_url_re": DIGG_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/commit/item/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
    "favorite": {
        "action_type": "favorite",
        "label_zh": "收藏",
        "e2e_attr": "video-player-collect",
        "e2e_selector": '[data-e2e="video-player-collect"]',
        "state_active": "video-player-is-collected",
        "state_inactive": "video-player-no-collect",
        "detail_xhr_field": "collect_stat",
        "detail_count_field": "collect_count",
        "zero_label": "收藏",
        "submit_url_re": COLLECT_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/aweme/collect/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-favorite-dryrun.jpg"),
        "active_color_fn": is_favorite_active_rgb,
    },
    "comment_like": {
        "action_type": "comment_like",
        "label_zh": "评论点赞",
        "e2e_attr": None,
        "e2e_selector": None,
        "state_active": "active",
        "state_inactive": "inactive",
        "detail_xhr_field": "user_digged",
        "detail_count_field": "digg_count",
        "zero_label": "赞",
        "submit_url_re": COMMENT_DIGG_SUBMIT_URL_RE,
        "submit_path_hint": "/aweme/v1/web/comment/digg/",
        "default_dryrun_shot": _default_dryrun_shot_path("douyin-comment-like-dryrun.jpg"),
        "active_color_fn": is_like_active_rgb,
    },
}


def resolve_react_ledger_key(
    action_type: str,
    aweme_id: str,
    cid: str = "",
    match_query: str = "",
) -> str:
    """
    Compute douyin_actions target key:
      - like / favorite: aweme_id
      - comment_like: f"{aweme_id}:{cid}" (or f"{aweme_id}:m:<match>" if cid absent)
    """
    if action_type != "comment_like":
        return aweme_id
    c = (cid or "").strip()
    if c:
        return f"{aweme_id}:{c}"
    mq = dc.normalize_comment_text(match_query or "")
    if mq:
        return f"{aweme_id}:m:{mq[:48]}"
    return aweme_id


def get_action_spec(action_type: str) -> Dict[str, Any]:
    if action_type not in ACTION_SPECS:
        raise ValueError(f"unsupported_action_type:{action_type}")
    return ACTION_SPECS[action_type]


def _already_under_lock(
    lockfile: Optional[str] = None,
    ancestor_pids: Optional[set] = None,
) -> bool:
    if os.environ.get("DOUYIN_REACT_LOCKED") == "1" or os.environ.get("DOUYIN_COMMENT_LOCKED") == "1":
        return True
    return dc._already_under_lock(lockfile=lockfile, ancestor_pids=ancestor_pids)


def _maybe_reexec_with_lock(
    lock_wait: float,
    lock_timeout: float,
    owner: str,
) -> None:
    if _already_under_lock():
        return
    cdpmod.ensure_locked(
        owner=owner,
        lock_wait=lock_wait,
        lock_timeout=lock_timeout,
        env_flag="DOUYIN_REACT_LOCKED",
        lockfile=DEFAULT_LOCKFILE,
        lock_wrapper=LOCK_WRAPPER,
    )


def is_comment_like_inactive_rgb(r: int, g: int, b: int, a: float) -> bool:
    """Neutral white/gray/dark icon color used by unliked comment heart icons."""
    spread = max(r, g, b) - min(r, g, b)
    return spread <= 35 and a >= 0.15


def classify_comment_like_color(
    fills: List[str],
    strokes: Optional[List[str]] = None,
    is_lottie: bool = False,
) -> str:
    """Classify comment-like heart icon color into active/inactive/skipped_lottie/no_color/unknown."""
    if is_lottie:
        return "skipped_lottie"
    colors = list(fills or []) + list(strokes or [])
    parsed = [p for c in colors if (p := parse_rgb(c)) is not None and p[3] > 0.05]
    if not parsed:
        return "no_color"
    has_active = any(is_like_active_rgb(*rgb) for rgb in parsed)
    has_inactive = any(is_comment_like_inactive_rgb(*rgb) for rgb in parsed)
    if has_active:
        return "active"
    if has_inactive:
        return "inactive"
    return "unknown"


def classify_svg_color(
    action_type: str,
    fills: List[str],
    is_lottie: bool = False,
) -> str:
    """
    Cross-check static SVG path computed fill color.
    Skips multi-path Lottie animations (which keep both white and colored paths in DOM).
    Returns one of {'active', 'inactive', 'skipped_lottie', 'no_color', 'unknown'}.
    """
    spec = get_action_spec(action_type)
    if is_lottie:
        return "skipped_lottie"
    parsed = [p for f in (fills or []) if (p := parse_rgb(f)) is not None]
    if not parsed:
        return "no_color"
    active_fn: Callable[[int, int, int, float], bool] = spec["active_color_fn"]
    has_active = any(active_fn(*rgb) for rgb in parsed)
    has_inactive = any(is_white_inactive_rgb(*rgb) for rgb in parsed)
    if has_active and not has_inactive:
        return "active"
    if has_inactive and not has_active:
        return "inactive"
    return "unknown"


def parse_count_text(text: str, zero_label: str = "") -> Dict[str, Any]:
    raw = (text or "").strip().replace(",", "").replace(" ", "")
    if not raw:
        return {"raw": "", "value": None, "exact": False, "abbreviated": False}
    if zero_label and raw == zero_label:
        return {"raw": raw, "value": 0, "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+", raw):
        return {"raw": raw, "value": int(raw), "exact": True, "abbreviated": False}
    if re.fullmatch(r"\d+(?:\.\d+)?[万wWkK亿]", raw):
        return {"raw": raw, "value": None, "exact": False, "abbreviated": True}
    return {"raw": raw, "value": None, "exact": False, "abbreviated": False}


def compare_counts(before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    b = before or {}
    a = after or {}
    b_raw = b.get("raw", "")
    a_raw = a.get("raw", "")
    if b.get("exact") and a.get("exact") and isinstance(b.get("value"), int) and isinstance(a.get("value"), int):
        delta = a["value"] - b["value"]
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": b["value"],
            "after_value": a["value"],
            "delta": delta,
            "increased": delta > 0,
            "exact": True,
            "note": "exact_integer_diff",
        }
    if b.get("abbreviated") or a.get("abbreviated"):
        return {
            "before_raw": b_raw,
            "after_raw": a_raw,
            "before_value": None,
            "after_value": None,
            "delta": None,
            "increased": None,
            "exact": False,
            "note": "abbreviated_count_cannot_detect_plus_1",
        }
    return {
        "before_raw": b_raw,
        "after_raw": a_raw,
        "before_value": b.get("value"),
        "after_value": a.get("value"),
        "delta": None,
        "increased": None,
        "exact": False,
        "note": "non_numeric_or_missing_count",
    }


def extract_submit_request_params(url: str, post_data: str = "") -> Dict[str, str]:
    """
    Extract safe, compact diagnostic parameters (cid, aweme_id, digg_type, item_type, level,
    action_type) from outgoing submit XHR URL query string and/or POST body.
    """
    keep_keys = ("cid", "aweme_id", "digg_type", "item_type", "level", "action_type")
    out: Dict[str, str] = {}
    if url:
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query, keep_blank_values=False)
            for k in keep_keys:
                vals = q.get(k)
                if vals:
                    out[k] = str(vals[-1]).strip()
        except Exception:
            pass
    if post_data:
        raw_pd = str(post_data).strip()
        if raw_pd.startswith("{"):
            try:
                obj = json.loads(raw_pd)
                if isinstance(obj, dict):
                    for k in keep_keys:
                        if k in obj and obj[k] is not None and str(obj[k]).strip() != "":
                            out[k] = str(obj[k]).strip()
            except Exception:
                pass
        else:
            try:
                pq = urllib.parse.parse_qs(raw_pd, keep_blank_values=False)
                for k in keep_keys:
                    vals = pq.get(k)
                    if vals:
                        out[k] = str(vals[-1]).strip()
            except Exception:
                pass
    return out


def validate_comment_like_submit_request(
    submit_requests: List[Dict[str, Any]],
    target_cid: str = "",
    aweme_id: str = "",
) -> Dict[str, Any]:
    """
    Validate captured outgoing /aweme/v1/web/comment/digg request parameters when present:
    reject explicit unlike (digg_type == '2'), unexpected digg_type, or cid/aweme_id mismatch.
    """
    params: Optional[Dict[str, Any]] = None
    for req in reversed(submit_requests or []):
        if isinstance(req, dict) and isinstance(req.get("params"), dict) and req["params"]:
            params = req["params"]
            break
    if not params:
        return {"ok": True, "checked": False, "reason": "no_request_params_captured"}

    digg_type = str(params.get("digg_type") or "").strip()
    if digg_type == "2":
        return {
            "ok": False,
            "checked": True,
            "reason": "comment_like_request_digg_type_unlike",
            "digg_type": digg_type,
            "params": params,
        }
    if digg_type and digg_type != "1":
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_unexpected_digg_type:{digg_type}",
            "digg_type": digg_type,
            "params": params,
        }

    req_cid = str(params.get("cid") or "").strip()
    if target_cid and req_cid and req_cid != str(target_cid).strip():
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_cid_mismatch:{req_cid}!={target_cid}",
            "params": params,
        }

    req_aweme = str(params.get("aweme_id") or "").strip()
    if aweme_id and req_aweme and req_aweme != str(aweme_id).strip():
        return {
            "ok": False,
            "checked": True,
            "reason": f"comment_like_request_aweme_mismatch:{req_aweme}!={aweme_id}",
            "params": params,
        }

    return {"ok": True, "checked": True, "reason": "ok", "params": params}


def classify_comment_like_persistence(
    xhr_comment: Optional[Dict[str, Any]],
    dom_state: Optional[Dict[str, Any]],
    found_comment: bool = True,
    reload_error: str = "",
) -> Dict[str, Any]:
    """
    Evaluate post-reload persistence verification for comment-like after an initial status_code=0 receipt:
      - Fresh server XHR user_digged == 1 (or reliable post-reload DOM active when XHR absent) -> CONFIRMED (exit 0)
      - Fresh server XHR user_digged == 0 (or reliable post-reload DOM inactive) -> FAILED_DEFINITE risk_shadow_drop (exit 4)
      - Target not found / reload inconclusive -> UNKNOWN_NEED_AUDIT (exit 6)
    """
    xhr_ud: Optional[int] = None
    xhr_digg_count: Any = None
    if isinstance(xhr_comment, dict):
        raw_ud = xhr_comment.get("user_digged")
        if raw_ud in (1, True, "1"):
            xhr_ud = 1
        elif raw_ud in (0, False, "0"):
            xhr_ud = 0
        xhr_digg_count = xhr_comment.get("digg_count")

    dom_st = str((dom_state or {}).get("state") or "unclear")
    dom_rel = bool((dom_state or {}).get("reliable"))

    if xhr_ud == 1:
        return {
            "ok": True,
            "persistence_verified": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "reason": "comment_like_persistence_confirmed_xhr",
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "source": "xhr",
            "post_reload_user_digged": 1,
            "post_reload_digg_count": xhr_digg_count,
        }

    if xhr_ud == 0:
        return {
            "ok": False,
            "persistence_verified": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_FAILED_DEFINITE,
            "reason": "comment_like_shadow_dropped_after_status_0",
            "error_category": "risk_shadow_drop",
            "human_message": "抖音接口虽返回 status_code=0，但刷新回读确认点赞未落盘（疑似网页版评论点赞触发服务端静默丢弃），未记为成功",
            "retryable": False,
            "source": "xhr",
            "post_reload_user_digged": 0,
            "post_reload_digg_count": xhr_digg_count,
        }

    if found_comment and dom_rel and dom_st == "active":
        return {
            "ok": True,
            "persistence_verified": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "reason": "comment_like_persistence_confirmed_dom",
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "source": "dom",
            "post_reload_user_digged": None,
            "post_reload_digg_count": ((dom_state or {}).get("count") or {}).get("value"),
        }

    if found_comment and dom_rel and dom_st == "inactive":
        return {
            "ok": False,
            "persistence_verified": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_FAILED_DEFINITE,
            "reason": "comment_like_shadow_dropped_after_status_0",
            "error_category": "risk_shadow_drop",
            "human_message": "抖音接口虽返回 status_code=0，但刷新回读确认点赞未落盘（疑似网页版评论点赞触发服务端静默丢弃），未记为成功",
            "retryable": False,
            "source": "dom",
            "post_reload_user_digged": None,
            "post_reload_digg_count": ((dom_state or {}).get("count") or {}).get("value"),
        }

    return {
        "ok": False,
        "persistence_verified": None,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "reason": "comment_like_persist_check_inconclusive",
        "error_category": "persist_check_inconclusive",
        "human_message": "评论点赞接口返回 status_code=0，但刷新回读未能定位或确认目标评论状态，已标记待审计（未记为成功）",
        "retryable": False,
        "source": "none",
        "detail": reload_error or ("comment_not_found_after_reload" if not found_comment else f"dom_state_{dom_st}"),
    }


def parse_submit_payload(
    action_type: str,
    payload: Any,
    http_status: int,
    raw_body_len: Optional[int] = None,
    raw_body_preview: str = "",
    method: str = "",
) -> Dict[str, Any]:
    """
    Parse Douyin digg or collect response JSON following exact live frontend checks:
      - like (/aweme/v1/web/commit/item/digg/): status_code === 0 && is_digg !== undefined
      - favorite (/aweme/v1/web/aweme/collect/): status_code === 0
      - comment_like (/aweme/v1/web/comment/digg): status_code === 0 (also records log_pb)
    """
    get_action_spec(action_type)
    extra_meta: Dict[str, Any] = {}
    if method:
        extra_meta["method"] = str(method).upper()
    if raw_body_len is not None:
        extra_meta["raw_body_len"] = int(raw_body_len)
        extra_meta["raw_body_preview"] = str(raw_body_preview or "")[:120]

    if not isinstance(payload, dict):
        return {
            "http_status": http_status,
            "status_code": None,
            "effective_status_code": None,
            "is_digg": None,
            "status_msg": "",
            "is_auth_error": False,
            "is_captcha_error": False,
            "is_rate_limit": False,
            "parse_ok": False,
            **extra_meta,
        }

    status_code = payload.get("status_code")
    if status_code is not None:
        try:
            status_code = int(status_code)
        except Exception:
            pass
    status_msg = str(payload.get("status_msg") or payload.get("message") or "").strip()
    is_digg = payload.get("is_digg") if "is_digg" in payload else None
    raw_log_pb = payload.get("log_pb")
    if isinstance(raw_log_pb, dict):
        extra_meta["log_pb"] = {str(k): str(v)[:80] for k, v in list(raw_log_pb.items())[:4]}

    effective_status_code = status_code
    if action_type == "like" and status_code == 0 and is_digg is None:
        # Mirrors Douyin client-entry~4.31325f04.js: 0===s.status_code&&void 0===s.is_digg&&(c=-1)
        effective_status_code = -1

    is_auth_error = bool(effective_status_code in AUTH_ERROR_CODES)
    is_captcha_error = bool(
        effective_status_code not in (None, 0) and dc.CAPTCHA_MSG_RE.search(status_msg)
    )
    is_rate_limit = bool(
        effective_status_code in RATE_LIMIT_ERROR_CODES
        or (effective_status_code not in (None, 0) and RATE_LIMIT_MSG_RE.search(status_msg))
    )

    return {
        "http_status": http_status,
        "status_code": status_code,
        "effective_status_code": effective_status_code,
        "is_digg": is_digg,
        "status_msg": status_msg[:160],
        "is_auth_error": is_auth_error,
        "is_captcha_error": is_captcha_error,
        "is_rate_limit": is_rate_limit,
        "parse_ok": True,
        **extra_meta,
    }


def classify_react_outcome(
    action_type: str,
    submit_res: Optional[Dict[str, Any]],
    submit_failures: List[Dict[str, Any]],
    state_after: Dict[str, Any],
    count_cmp: Dict[str, Any],
    post_captcha: bool = False,
    post_login_expired: bool = False,
    post_drifted: bool = False,
    toast_text: str = "",
    request_validation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Combine submit XHR receipt + DOM state flip + count comparison + post-click safety/drift
    + visible toast translation into deterministic ledger status, exit code & human_message.
    """
    get_action_spec(action_type)
    http_status = (submit_res or {}).get("http_status")
    eff_code = (submit_res or {}).get("effective_status_code")
    status_msg = (submit_res or {}).get("status_msg") or ""
    is_auth_err = bool((submit_res or {}).get("is_auth_error"))
    is_captcha_err = bool((submit_res or {}).get("is_captcha_error"))
    is_rate_limit = bool((submit_res or {}).get("is_rate_limit"))

    xhr_confirmed = bool(submit_res and http_status == 200 and eff_code == 0)
    xhr_explicit_reject = bool(
        submit_res is not None
        and (
            (eff_code is not None and eff_code != 0)
            or (isinstance(http_status, int) and 400 <= http_status < 500)
        )
    )
    dom_flipped = bool(state_after.get("state") == "active" and not post_drifted)
    count_increased = count_cmp.get("increased")

    # 1. Explicit backend rejection overrides optimistic UI updates
    if xhr_explicit_reject:
        translated = cdpmod.translate_douyin_error(
            eff_code,
            status_msg=status_msg or (f"HTTP {http_status}" if isinstance(http_status, int) else ""),
            toast_text=toast_text,
            action=action_type,
        )
        pause = bool(
            post_captcha
            or post_login_expired
            or is_auth_err
            or is_captcha_err
            or translated.get("pause_for_human")
        )
        rate_limited = bool(
            is_rate_limit
            or translated.get("error_category") == "rate_limited"
        )
        if eff_code is not None and eff_code != 0:
            reason = f"{action_type}_rejected:code={eff_code}:{status_msg[:80]}"
        else:
            reason = f"{action_type}_http_{http_status}"
        return {
            "ok": False,
            "ledger_status": da.STATUS_FAILED_DEFINITE,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": rate_limited,
            "pause_for_human": pause,
            "reason": reason,
            "error_code": translated.get("error_code"),
            "error_category": translated.get("error_category"),
            "human_message": translated.get("human_message", ""),
            "retryable": bool(translated.get("retryable", False)),
            "toast_text": translated.get("toast_text", toast_text or ""),
        }

    # 2. XHR confirmed (status_code == 0, valid receipt)
    if xhr_confirmed:
        # Refuse CONFIRMED if outgoing /comment/digg request params explicitly mismatched (e.g. unlike digg_type=2 or wrong cid)
        if (
            action_type == "comment_like"
            and isinstance(request_validation, dict)
            and request_validation.get("ok") is False
        ):
            return {
                "ok": False,
                "ledger_status": da.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False,
                "dom_flipped": dom_flipped,
                "dual_verified": False,
                "count_increased": count_increased,
                "rate_limited": False,
                "pause_for_human": False,
                "reason": str(request_validation.get("reason") or "comment_like_request_param_mismatch"),
                "error_code": None,
                "error_category": "request_param_mismatch",
                "human_message": "评论点赞请求参数校验异常（疑似取消赞或目标评论不匹配），拒绝记为成功",
                "retryable": False,
                "toast_text": toast_text or "",
            }
        pause = bool(post_captcha or post_login_expired)
        dual = bool(dom_flipped)
        reason = "dual_verified_xhr_and_dom" if dual else "xhr_confirmed_dom_unflipped"
        return {
            "ok": not pause,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_OK,
            "xhr_confirmed": True,
            "dom_flipped": dom_flipped,
            "dual_verified": dual,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": pause,
            "reason": f"{reason}_but_post_captcha" if pause else reason,
            "error_code": None,
            "error_category": ("captcha_required" if post_captcha else "auth_required") if pause else None,
            "human_message": ("操作后触发安全验证，请人工处理" if post_captcha else "操作后登录态失效，请重新登录") if pause else "",
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 3. Post-click captcha / login expiry without XHR confirmation
    if post_captcha or post_login_expired:
        reason = "captcha_after_click" if post_captcha else "login_expired_after_click"
        ledger = da.STATUS_UNKNOWN_NEED_AUDIT if dom_flipped else da.STATUS_FAILED_DEFINITE
        cat = "captcha_required" if post_captcha else "auth_required"
        hmsg = "触发安全验证，请人工处理" if post_captcha else "登录态失效或需要重新登录"
        if toast_text:
            tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type)
            if tr.get("human_message"):
                hmsg = tr["human_message"]
        return {
            "ok": False,
            "ledger_status": ledger,
            "exit_code": EXIT_CAPTCHA_OR_AUTH,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": True,
            "reason": reason,
            "error_code": None,
            "error_category": cat,
            "human_message": hmsg,
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 3B. Silent HTTP 200 empty body (anti-bot / second-verification drop): NEVER confirm optimistic DOM!
    is_empty_200 = bool(
        submit_res is not None
        and http_status == 200
        and not submit_res.get("parse_ok")
        and submit_res.get("raw_body_len") == 0
    )
    if is_empty_200:
        tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
        if not dom_flipped and state_after.get("state") == "inactive":
            pause = bool(tr and tr.get("pause_for_human"))
            action_label = get_action_spec(action_type)["label_zh"]
            default_msg = (
                "接口返回空响应（疑似触发风控或二次校验），点赞未落盘"
                if action_type in ("like", "comment_like")
                else f"接口返回空响应（疑似触发风控或二次校验），{action_label}未落盘"
            )
            return {
                "ok": False,
                "ledger_status": da.STATUS_FAILED_DEFINITE,
                "exit_code": EXIT_CAPTCHA_OR_AUTH if pause else EXIT_FAILED_DEFINITE,
                "xhr_confirmed": False,
                "dom_flipped": False,
                "dual_verified": False,
                "count_increased": count_increased,
                "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
                "pause_for_human": pause,
                "reason": f"{action_type}_rejected_empty_body",
                "error_code": tr.get("error_code") if tr else None,
                "error_category": "risk_or_empty_response",
                "human_message": (
                    tr.get("human_message")
                    if (tr and tr.get("human_message"))
                    else default_msg
                ),
                "retryable": False,
                "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
            }
        return {
            "ok": False,
            "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
            "exit_code": EXIT_UNKNOWN_AUDIT,
            "xhr_confirmed": False,
            "dom_flipped": dom_flipped,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
            "pause_for_human": False,
            "reason": "empty_200_submit_response_unverified",
            "error_code": tr.get("error_code") if tr else None,
            "error_category": "risk_or_empty_response",
            "human_message": (
                tr.get("human_message")
                if (tr and tr.get("human_message"))
                else "接口返回空响应（疑似触发风控或二次校验），页面状态尚未确认回滚，请先只读审计"
            ),
            "retryable": False,
            "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
        }

    # 4. DOM reliably flipped without XHR capture (ONLY if no HTTP error and no network failure!
    # NEVER confirm comment_like on optimistic DOM alone without an XHR receipt!)
    if dom_flipped and submit_res is None and not submit_failures and action_type != "comment_like":
        return {
            "ok": True,
            "ledger_status": da.STATUS_CONFIRMED,
            "exit_code": EXIT_OK,
            "xhr_confirmed": False,
            "dom_flipped": True,
            "dual_verified": False,
            "count_increased": count_increased,
            "rate_limited": False,
            "pause_for_human": False,
            "warning": "xhr_not_captured_verify_recommended",
            "reason": "dom_flipped_without_xhr",
            "error_code": None,
            "error_category": None,
            "human_message": "",
            "retryable": False,
            "toast_text": toast_text or "",
        }

    # 5. Ambiguous outcome -> UNKNOWN_NEED_AUDIT (NEVER auto-retry!)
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

    tr = cdpmod.translate_douyin_error(None, "", toast_text=toast_text, action=action_type) if toast_text else None
    return {
        "ok": False,
        "ledger_status": da.STATUS_UNKNOWN_NEED_AUDIT,
        "exit_code": EXIT_UNKNOWN_AUDIT,
        "xhr_confirmed": False,
        "dom_flipped": dom_flipped,
        "dual_verified": False,
        "count_increased": count_increased,
        "rate_limited": bool(tr and tr.get("error_category") == "rate_limited"),
        "pause_for_human": False,
        "reason": "+".join(parts),
        "error_code": tr.get("error_code") if tr else None,
        "error_category": (tr.get("error_category") if tr else None) or "unknown",
        "human_message": (
            tr.get("human_message")
            if (tr and tr.get("human_message"))
            else "操作结果未知（未捕获明确回执且状态未确认翻转），请先只读审计"
        ),
        "retryable": False,
        "toast_text": (tr.get("toast_text") if tr else "") or (toast_text or ""),
    }


class ReactNetworkCapture(rt_network.CDPNetworkTap):
    """Domain adapter over unified CDPNetworkTap preserving react capture API."""

    def __init__(self, action_type: str) -> None:
        self.action_type = action_type
        self.spec = get_action_spec(action_type)
        self.submit_re = self.spec["submit_url_re"]
        super().__init__(
            routes={
                "submit": self.submit_re,
                "detail": AWEME_DETAIL_URL_RE,
                "reply_list": COMMENT_REPLY_LIST_URL_RE,
                "comment_list": COMMENT_LIST_URL_RE,
            },
            submit_routes={"submit"},
            record_non_200_routes={"submit"},
            immediate_fetch=True,
            ignore_non_api_types=True,
            body_timeout=4.0,
        )
        self.details: List[Dict[str, Any]] = []
        self.comment_lists: List[Dict[str, Any]] = []
        self.reply_lists: List[Dict[str, Any]] = []
        self.submit_requests: List[Dict[str, Any]] = []
        self.submit_responses: List[Dict[str, Any]] = []
        self.submit_failures: List[Dict[str, Any]] = []
        self._synced_submit_req = 0
        self._synced_submit_rec = 0
        self._synced_submit_fail = 0

    def _sync_views(self) -> None:
        if len(self.payloads["detail"]) > len(self.details):
            self.details.extend(self.payloads["detail"][len(self.details):])
        if len(self.payloads["comment_list"]) > len(self.comment_lists):
            self.comment_lists.extend(self.payloads["comment_list"][len(self.comment_lists):])
        if len(self.payloads["reply_list"]) > len(self.reply_lists):
            self.reply_lists.extend(self.payloads["reply_list"][len(self.reply_lists):])
        reqs = self.requests["submit"]
        while self._synced_submit_req < len(reqs):
            r = reqs[self._synced_submit_req]
            self._synced_submit_req += 1
            self.submit_requests.append({
                "request_id": r.get("request_id"),
                "method": r.get("method", ""),
                "url": str(r.get("url") or "").split("?")[0],
                "params": r.get("params") or {},
            })
        recs = self.records["submit"]
        while self._synced_submit_rec < len(recs):
            rec = recs[self._synced_submit_rec]
            self._synced_submit_rec += 1
            payload = rec.get("payload")
            if payload is None:
                pls = rec.get("payloads") or []
                payload = pls[0] if pls else None
            parsed = parse_submit_payload(
                self.action_type,
                payload,
                int(rec.get("http_status") or 0),
                raw_body_len=int(rec.get("raw_body_len") or 0),
                raw_body_preview=str(rec.get("raw_body_preview") or ""),
                method=str(rec.get("method") or ""),
            )
            parsed["url"] = str(rec.get("url") or "").split("?")[0]
            self.submit_responses.append(parsed)
        fails = self.failures["submit"]
        while self._synced_submit_fail < len(fails):
            fl = fails[self._synced_submit_fail]
            self._synced_submit_fail += 1
            self.submit_failures.append({
                "request_id": fl.get("request_id"),
                "error_text": fl.get("error_text") or "",
                "canceled": bool(fl.get("canceled")),
            })

    def reset_submit(self) -> None:
        self.reset_route("submit")
        self.submit_requests.clear()
        self.submit_responses.clear()
        self.submit_failures.clear()
        self._synced_submit_req = 0
        self._synced_submit_rec = 0
        self._synced_submit_fail = 0

    def reset_for_reload(self) -> None:
        """Reset page/comment XHR caches before a persistence reload while preserving original submit diagnostics."""
        for route in ("detail", "comment_list", "reply_list"):
            self.reset_route(route)
        self.details.clear()
        self.comment_lists.clear()
        self.reply_lists.clear()

    def pick_best_submit_response(self) -> Optional[Dict[str, Any]]:
        if not self.submit_responses:
            return None
        for resp in reversed(self.submit_responses):
            http_st = resp.get("http_status")
            if resp.get("parse_ok") or (isinstance(http_st, int) and 400 <= http_st < 500):
                return resp
        return self.submit_responses[-1]

    def _wrap_cdp(self, cdp: Any) -> Any:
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

    def drain(self, cdp: dc.CDPClient) -> int:
        cnt = super().drain(self._wrap_cdp(cdp))
        self._sync_views()
        return cnt

    def collect(self, cdp: dc.CDPClient, include_unfinished_submit: bool = False) -> int:
        cnt = super().collect(self._wrap_cdp(cdp), include_unfinished_submit=include_unfinished_submit)
        self._sync_views()
        return cnt

    def get_detail_for_aweme(self, aweme_id: str) -> Optional[Dict[str, Any]]:
        for d in reversed(self.details):
            if d.get("status_code") != 0:
                continue
            ad = d.get("aweme_detail")
            if not isinstance(ad, dict):
                continue
            if aweme_id and str(ad.get("aweme_id") or "") != str(aweme_id):
                continue
            st = ad.get("statistics") or {}
            return {
                "aweme_id": str(ad.get("aweme_id") or ""),
                "aweme_type": ad.get("aweme_type"),
                "user_digged": ad.get("user_digged"),
                "collect_stat": ad.get("collect_stat"),
                "digg_count": st.get("digg_count"),
                "collect_count": st.get("collect_count"),
            }
        return None

    def get_comments_for_aweme(self, aweme_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for pl in self.comment_lists + self.reply_lists:
            if pl.get("status_code") != 0:
                continue
            for c in pl.get("comments") or []:
                if aweme_id and str(c.get("aweme_id") or "") not in ("", str(aweme_id)):
                    continue
                cid = str(c.get("cid") or "").strip()
                if cid and cid in seen:
                    continue
                if cid:
                    seen.add(cid)
                user = c.get("user") or {}
                out.append({
                    "cid": cid,
                    "author": (user.get("nickname") or "").strip(),
                    "text": (c.get("text") or "").strip()[:300],
                    "user_digged": c.get("user_digged"),
                    "digg_count": c.get("digg_count"),
                    "reply_id": str(c.get("reply_id") or "").strip(),
                    "source": "xhr",
                })
        return out

    def get_comment_by_cid(self, cid: str, aweme_id: str = "") -> Optional[Dict[str, Any]]:
        target = str(cid or "").strip()
        if not target:
            return None
        for c in reversed(self.get_comments_for_aweme(aweme_id)):
            if c.get("cid") == target:
                return c
        return None


__all__ = [
    "da",
    "cdpmod",
    "dc",
    "STATE_DB",
    "SEND_ENV_FILE",
    "LOCK_WRAPPER",
    "DEFAULT_LOCKFILE",
    "EXIT_OK",
    "EXIT_RUNTIME_ERR",
    "EXIT_INVALID_ARG",
    "EXIT_CAPTCHA_OR_AUTH",
    "EXIT_FAILED_DEFINITE",
    "EXIT_BLOCKED_GATE",
    "EXIT_UNKNOWN_AUDIT",
    "HEADER_SAFE_TOP",
    "BUTTON_MIN_SIZE",
    "DEFAULT_REACT_TIMEOUT",
    "DEFAULT_COMMENT_LIKE_TIMEOUT",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "DIGG_SUBMIT_URL_RE",
    "COLLECT_SUBMIT_URL_RE",
    "COMMENT_DIGG_SUBMIT_URL_RE",
    "COMMENT_LIST_URL_RE",
    "COMMENT_REPLY_LIST_URL_RE",
    "AWEME_DETAIL_URL_RE",
    "RATE_LIMIT_MSG_RE",
    "AUTH_ERROR_CODES",
    "RATE_LIMIT_ERROR_CODES",
    "RGB_RE",
    "ACTION_SPECS",
    "_default_dryrun_shot_path",
    "parse_rgb",
    "is_white_inactive_rgb",
    "is_like_active_rgb",
    "is_favorite_active_rgb",
    "resolve_react_ledger_key",
    "get_action_spec",
    "_already_under_lock",
    "_maybe_reexec_with_lock",
    "is_comment_like_inactive_rgb",
    "classify_comment_like_color",
    "classify_svg_color",
    "parse_count_text",
    "compare_counts",
    "extract_submit_request_params",
    "validate_comment_like_submit_request",
    "classify_comment_like_persistence",
    "parse_submit_payload",
    "classify_react_outcome",
    "ReactNetworkCapture",
]
