#!/usr/bin/env python3
"""
douyin_bot.adapters.douyin.errors — Douyin error code catalog and Toast/rejection classifiers.

Single source of truth for:
  - `DOUYIN_ERROR_MAP` (permission, content moderation, blocked/privacy, target missing, rate limit, auth)
  - `translate_douyin_error(status_code, status_msg, toast_text, action)`
  - `classify_toast(toast_text, domain)` covering rate-limit, comment restriction, share success/failure,
    and `/chat` non-mutual / privacy / blocked / failed send rejection toasts.
"""
from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Optional

from douyin_bot.runtime.io_contract import sanitize_surrogates

AUTH_ERROR_CODES: FrozenSet[int] = frozenset({8, 9, 2002, 2003, 2145, 2146, 3001, 3002, 10008, 10009})
RATE_LIMIT_ERROR_CODES: FrozenSet[int] = frozenset(
    {2032, 2154, 2155, 2166, 3002057, 3002060, 3009007, 3009008}
)
RESTRICTED_COMMENT_CODES: FrozenSet[int] = frozenset({2149, 3002039, 3002122, 3002123, 3002124})

CAPTCHA_MSG_RE = re.compile(r"验证|滑块|安全|风控|登录|未登录|请先登录", re.IGNORECASE)
RATE_LIMIT_MSG_RE = re.compile(
    r"频繁|太快|手速|稍后再试|操作过快|休息一下|限流|rate\s*limit|too\s*fast|too\s*many",
    re.IGNORECASE,
)

EXPLICIT_CAPTCHA_RE = re.compile(
    r"滑块|安全验证|安全校验|人机验证|请完成.*验证|验证后继续|请验证|触发验证|captcha",
    re.IGNORECASE,
)
CAPTCHA_VERIFY_RE = re.compile(
    r"滑块|安全验证|安全校验|人机|风控|请完成.*验证|验证后继续|验证码|验证|captcha|verify",
    re.IGNORECASE,
)
AUTH_LOGIN_RE = re.compile(
    r"扫码登录|验证码登录|未登录|请先登录|请登录|重新登录|登录过期|登录失效|登录已失效|"
    r"账号异常|session\s*expired|login\s*required|not\s*log(?:ged)?\s*in",
    re.IGNORECASE,
)
COMMENT_RESTRICTED_DOM_RE = re.compile(
    r"作者已关闭评论|评论已关闭|已关闭评论|评论功能已关闭|"
    r"仅互关朋友可评论|仅好友可评论|仅作者关注的人可评论|仅互关可评论|仅朋友可评论|"
    r"作者限制评论|作者已限制评论|作者设置了评论权限|"
    r"由于作者隐私设置[，, ]*无法评论|当前作品暂不支持评论|暂不支持评论|暂不可评论|暂时无法评论|"
    r"不能评论|无法评论|不允许评论|禁止评论|无权(?:评论|操作)|permission\s*denied",
    re.IGNORECASE,
)
BLOCKED_PRIVACY_RE = re.compile(
    r"拉黑|黑名单|隐私设置|私密账号|对方设置|已将你|无法关注|无法私信|无法互动|"
    r"拒绝接收|拒收|对方已关闭私信|对方未关注你|非互关|最多发送\d+条|只能发送\d+条|blocked|privacy",
    re.IGNORECASE,
)
CONTENT_BLOCKED_RE = re.compile(
    r"敏感词|敏感内容|违规|违禁|审核|不符合.*规范|包含不当|内容.*限制|友善发言|不合规|"
    r"社区规范|content\s*blocked|sensitive",
    re.IGNORECASE,
)
TARGET_MISSING_RE = re.compile(
    r"不存在|已删除|已被删除|找不到了|已下架|不可见|作品已失效|not\s*found|deleted",
    re.IGNORECASE,
)
POSITIVE_SHARE_TOAST_RE = re.compile(r"已分享|分享成功|发送成功|已发送")
NEGATIVE_SHARE_TOAST_RE = re.compile(
    r"分享失败|发送失败|无法分享|不能分享|暂不支持分享|操作频繁|频繁|太快|手速|稍后再试|"
    r"限流|隐私设置|拉黑|黑名单|对方设置|安全验证|滑块|请先登录|未登录|登录失效|不存在|已删除"
)
CHAT_REJECT_TOAST_RE = re.compile(
    r"发送失败|无法发送|消息发送失败|对方未关注你|对方回复前|非互关|互关好友|"
    r"最多发送\d+条|只能发送\d+条|对方已关闭私信|拒绝接收|拒收|拉黑|黑名单|已将你|"
    r"隐私设置|操作过于频繁|操作频繁|发送太快|限流|稍后再试|包含敏感|违反社区",
    re.IGNORECASE,
)

DOUYIN_ERROR_MAP: Dict[int, Dict[str, Any]] = {
    # Comment permission / restriction
    3002123: {
        "error_category": "permission_denied",
        "human_message": "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
        "retryable": False,
        "pause_for_human": False,
    },
    3002122: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    3002124: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    3002039: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    2149: {
        "error_category": "permission_denied",
        "human_message": "作者已关闭或限制评论",
        "retryable": False,
        "pause_for_human": False,
    },
    # Content moderation
    3002043: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    3002044: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    3002050: {
        "error_category": "content_blocked",
        "human_message": "内容触发平台审核限制，请调整文案",
        "retryable": False,
        "pause_for_human": False,
    },
    # Blocked / privacy
    2053: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    2150: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    2151: {
        "error_category": "blocked_by_user",
        "human_message": "由于对方隐私或拉黑设置，当前无法互动",
        "retryable": False,
        "pause_for_human": False,
    },
    # Target missing / deleted
    3002001: {
        "error_category": "target_missing",
        "human_message": "目标作品或评论不存在/已被删除",
        "retryable": False,
        "pause_for_human": False,
    },
    3002002: {
        "error_category": "target_missing",
        "human_message": "目标作品或评论不存在/已被删除",
        "retryable": False,
        "pause_for_human": False,
    },
    # Rate limited
    **{
        code: {
            "error_category": "rate_limited",
            "human_message": "操作过于频繁触发限流，请稍后再试",
            "retryable": False,
            "pause_for_human": False,
        }
        for code in RATE_LIMIT_ERROR_CODES
    },
    # Auth required
    **{
        code: {
            "error_category": "auth_required",
            "human_message": "登录态失效或需要重新登录",
            "retryable": False,
            "pause_for_human": True,
        }
        for code in AUTH_ERROR_CODES
    },
}


def _format_heuristic_message(base_msg: str, detail: str) -> str:
    d = (detail or "").strip()[:120]
    if not d or d == base_msg or d in base_msg:
        return base_msg
    return f"{base_msg}（{d}）"


def translate_douyin_error(
    status_code: Any,
    status_msg: str = "",
    toast_text: str = "",
    action: str = "",
) -> Dict[str, Any]:
    """Translate Douyin status_code + status_msg + toast_text into a structured error descriptor."""
    code: Optional[int] = None
    if status_code is not None and not isinstance(status_code, bool):
        try:
            code = int(str(status_code).strip())
        except (ValueError, TypeError):
            code = None

    clean_msg = str(sanitize_surrogates(status_msg or "")).strip()
    clean_toast = str(sanitize_surrogates(toast_text or "")).strip()
    clean_action = str(sanitize_surrogates(action or "")).strip()
    combined = " ".join(p for p in (clean_msg, clean_toast) if p).strip()
    detail_fallback = clean_toast or clean_msg

    if code is not None and code in DOUYIN_ERROR_MAP:
        entry = DOUYIN_ERROR_MAP[code]
        if not entry["pause_for_human"] and combined and EXPLICIT_CAPTCHA_RE.search(combined):
            return {
                "error_code": code,
                "error_category": "captcha_required",
                "human_message": _format_heuristic_message(
                    "触发平台安全验证/风控，需要人工介入处理", detail_fallback
                ),
                "retryable": False,
                "pause_for_human": True,
                "toast_text": clean_toast,
            }
        return {
            "error_code": code,
            "error_category": str(entry["error_category"]),
            "human_message": str(entry["human_message"]),
            "retryable": bool(entry["retryable"]),
            "pause_for_human": bool(entry["pause_for_human"]),
            "toast_text": clean_toast,
        }

    if combined:
        for pat, cat, msg, pause in (
            (EXPLICIT_CAPTCHA_RE, "captcha_required", "触发平台安全验证/风控，需要人工介入处理", True),
            (AUTH_LOGIN_RE, "auth_required", "登录态失效或需要重新登录", True),
            (CAPTCHA_VERIFY_RE, "captcha_required", "触发平台安全验证/风控，需要人工介入处理", True),
            (RATE_LIMIT_MSG_RE, "rate_limited", "操作过于频繁触发限流，请稍后再试", False),
            (COMMENT_RESTRICTED_DOM_RE, "permission_denied", "作者已关闭或限制评论", False),
            (BLOCKED_PRIVACY_RE, "blocked_by_user", "由于对方隐私或拉黑设置，当前无法互动", False),
            (CONTENT_BLOCKED_RE, "content_blocked", "内容触发平台审核限制，请调整文案", False),
            (TARGET_MISSING_RE, "target_missing", "目标作品或评论不存在/已被删除", False),
        ):
            if pat.search(combined):
                return {
                    "error_code": code,
                    "error_category": cat,
                    "human_message": _format_heuristic_message(msg, detail_fallback),
                    "retryable": False,
                    "pause_for_human": pause,
                    "toast_text": clean_toast,
                }
        return {
            "error_code": code,
            "error_category": "unknown",
            "human_message": detail_fallback[:160],
            "retryable": False,
            "pause_for_human": False,
            "toast_text": clean_toast,
        }

    if code == 0:
        return {
            "error_code": 0,
            "error_category": "none",
            "human_message": "",
            "retryable": False,
            "pause_for_human": False,
            "toast_text": clean_toast,
        }

    prefix = f"{clean_action}操作" if clean_action else "操作"
    fallback_msg = (
        f"{prefix}被平台拒绝（错误码 {code}）"
        if code is not None
        else f"{prefix}被平台拒绝（未知错误）"
    )
    return {
        "error_code": code,
        "error_category": "unknown",
        "human_message": fallback_msg,
        "retryable": False,
        "pause_for_human": False,
        "toast_text": clean_toast,
    }


def classify_toast(toast_text: str, domain: str = "generic") -> Dict[str, Any]:
    """
    Classify a visible Douyin toast message for chat/share/comment/generic verification.
    Returns polarity ('positive'|'negative'|'neutral'), category, pause_for_human, is_definite_failure.
    """
    clean = str(sanitize_surrogates(toast_text or "")).strip()
    if not clean:
        return {
            "toast_text": "",
            "polarity": "neutral",
            "category": "none",
            "pause_for_human": False,
            "is_rate_limited": False,
            "is_definite_failure": False,
        }

    translated = translate_douyin_error(None, toast_text=clean, action=domain)
    cat = translated["error_category"]
    pause = bool(translated["pause_for_human"])
    is_rate_limited = cat == "rate_limited"

    if cat in (
        "captcha_required",
        "auth_required",
        "rate_limited",
        "permission_denied",
        "blocked_by_user",
        "content_blocked",
        "target_missing",
    ):
        return {
            "toast_text": clean,
            "polarity": "negative",
            "category": cat,
            "pause_for_human": pause,
            "is_rate_limited": is_rate_limited,
            "is_definite_failure": True,
            "human_message": translated["human_message"],
        }

    if domain == "chat" and CHAT_REJECT_TOAST_RE.search(clean):
        return {
            "toast_text": clean,
            "polarity": "negative",
            "category": "chat_rejected",
            "pause_for_human": False,
            "is_rate_limited": bool(RATE_LIMIT_MSG_RE.search(clean)),
            "is_definite_failure": True,
            "human_message": _format_heuristic_message("私信发送被平台拒绝", clean),
        }

    if domain == "share":
        if NEGATIVE_SHARE_TOAST_RE.search(clean):
            return {
                "toast_text": clean,
                "polarity": "negative",
                "category": "share_rejected",
                "pause_for_human": False,
                "is_rate_limited": bool(RATE_LIMIT_MSG_RE.search(clean)),
                "is_definite_failure": True,
                "human_message": _format_heuristic_message("分享被平台拒绝", clean),
            }
        if POSITIVE_SHARE_TOAST_RE.search(clean):
            return {
                "toast_text": clean,
                "polarity": "positive",
                "category": "share_success",
                "pause_for_human": False,
                "is_rate_limited": False,
                "is_definite_failure": False,
                "human_message": clean,
            }

    if POSITIVE_SHARE_TOAST_RE.search(clean):
        return {
            "toast_text": clean,
            "polarity": "positive",
            "category": "action_success",
            "pause_for_human": False,
            "is_rate_limited": False,
            "is_definite_failure": False,
            "human_message": clean,
        }

    return {
        "toast_text": clean,
        "polarity": "neutral",
        "category": "unknown",
        "pause_for_human": False,
        "is_rate_limited": False,
        "is_definite_failure": False,
        "human_message": clean,
    }


__all__ = [
    "AUTH_ERROR_CODES",
    "RATE_LIMIT_ERROR_CODES",
    "RESTRICTED_COMMENT_CODES",
    "CAPTCHA_MSG_RE",
    "RATE_LIMIT_MSG_RE",
    "EXPLICIT_CAPTCHA_RE",
    "CAPTCHA_VERIFY_RE",
    "AUTH_LOGIN_RE",
    "COMMENT_RESTRICTED_DOM_RE",
    "BLOCKED_PRIVACY_RE",
    "CONTENT_BLOCKED_RE",
    "TARGET_MISSING_RE",
    "POSITIVE_SHARE_TOAST_RE",
    "NEGATIVE_SHARE_TOAST_RE",
    "CHAT_REJECT_TOAST_RE",
    "DOUYIN_ERROR_MAP",
    "translate_douyin_error",
    "classify_toast",
]
