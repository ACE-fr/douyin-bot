#!/usr/bin/env python3
"""
douyin_bot.features.comment.publish — Main work-comment & sub-reply publish workflow
and CLI registration.

Supports optional injected `cdp_client` (reusing the active work-tab session without
re-connecting or parking on sub-step exit for single-session `engage`).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.runtime import cdp as cdp_mod
from douyin_bot.runtime import config, db, diag, guards, interact, ledger, safety
from douyin_bot.runtime.io_contract import sanitize_surrogates
from .helpers import (
    CDP_HTTP,
    DEFAULT_COMMENT_TIMEOUT,
    DEFAULT_DRYRUN_SHOT,
    DEFAULT_HEARTBEAT_INTERVAL,
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    SEND_ENV_FILE,
    STATE_DB,
    ActionBudget,
    CommentNetworkCapture,
    _comment_text_matches,
    _is_transient_nav_error,
    _maybe_reexec_with_lock,
    call_js_fn,
    check_three_signals,
    classify_publish_outcome,
    evaluate_ledger_precheck,
    extract_aweme_id,
    is_chat_url,
    normalize_comment_text,
    parse_target,
    resolve_comment_ledger_key,
    validate_comment_text,
    verify_draft_text,
)
from .reply_modal import (
    check_comment_restriction,
    check_safety,
    clear_draft_editor,
    click_and_wait_three_signals,
    click_reply_and_wait_composer,
    close_reply_composer_cleanly,
    count_matching_all_dom_comments,
    detect_page_type,
    expand_comment_section,
    locate_and_prepare_input_box,
    locate_and_prepare_reply_button,
    read_and_stop_playback,
    read_comments_snapshot,
    read_draft_signals,
    read_thread_replies_for_item,
    scroll_and_find_comment_item,
)

CDPClient = cdp_mod.CDPClient

_HYDRATE_COMMENT_PAGE_FN = """(function() {
    "use strict";
    const p = location.pathname || '';
    const isNotePath = p.startsWith('/note/') || p.startsWith('/slides/');
    const noteDetail = document.querySelector('[data-e2e="note-detail"]');
    if (isNotePath || noteDetail) {
        if (!noteDetail) return false;
        const pc = document.querySelector('[data-e2e="player-container"]');
        const hasCtrl = Boolean(pc && (pc.querySelector('xg-icon.xgplayer-play') || [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100)));
        return hasCtrl;
    }
    const vi = document.querySelector('[data-e2e="detail-video-info"]');
    const hasVisibleVideoInfo = Boolean(vi && vi.getBoundingClientRect().height > 0);
    const hasVisibleInput = [...document.querySelectorAll('.comment-input-inner-container')].some(e => {
        const r = e.getBoundingClientRect();
        return r.width >= 120 && r.height >= 24 && r.height <= 200;
    });
    const hasCommentList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
    const hasPlayer = Boolean(document.querySelector('xg-icon.xgplayer-play, video'));
    return (hasVisibleVideoInfo && hasPlayer) || hasVisibleInput || (p.startsWith('/article/') && hasCommentList);
})"""


# ---------------------------------------------------------------------------
# Environment, State DB & Tab Helpers (delegated to douyin_bot.runtime)
# ---------------------------------------------------------------------------

def load_send_env(env_file: Path = SEND_ENV_FILE) -> Dict[str, str]:
    return config.load_send_env(env_file)


def db_get_state(key: str, default: str = "", db_path: Path = STATE_DB) -> str:
    return db.db_get_state(key, default=default, db_path=db_path)


def log_safety_pause(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not Path(db_path).exists():
        return
    db.log_safety_pause(action, detail, db_path=db_path)


def log_info_event(action: str, detail: str, db_path: Path = STATE_DB) -> None:
    if not Path(db_path).exists():
        return
    db.log_info_event(action, detail, db_path=db_path)


def list_page_tabs() -> List[Dict[str, Any]]:
    return cdp_mod.list_page_tabs(cdp_http=CDP_HTTP)


def browser_cdp_call(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    return cdp_mod.browser_cdp_call(method, params=params, timeout=timeout, cdp_http=CDP_HTTP)


def get_work_tab() -> Dict[str, Any]:
    return cdp_mod.get_work_tab()


def park_work_and_refocus_chat(cdp: CDPClient, work_target_id: str) -> Dict[str, Any]:
    return cdp_mod.park_work_and_refocus_chat(cdp, work_target_id, db_path=STATE_DB)


def _resolve_args_fields(args: argparse.Namespace) -> Tuple[str, str]:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    pos_text = getattr(args, "text_pos", None)
    opt_text = getattr(args, "text_opt", None)

    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    if pos_text and opt_text:
        raise ValueError("duplicate_text_arg:use_either_positional_or_--text")

    target = opt_target if opt_target is not None else (pos_target or "")
    text = opt_text if opt_text is not None else (pos_text or "")
    if not target:
        raise ValueError("missing_target")
    if not text:
        raise ValueError("missing_text")
    return target, text


def _jump_to_comment_via_notification(
    cdp: Any,
    net: Any,
    aweme_id: str,
    target_cid: str,
    author_hint: str,
    budget: ActionBudget,
) -> Dict[str, Any]:
    """Lazily import notification-jump fallback from Phase 3 browse module (with legacy fallback)."""
    try:
        from douyin_bot.features.browse import discovery as _disc
        jump_fn = getattr(_disc, "jump_to_comment_via_notification", None)
        if callable(jump_fn):
            return jump_fn(cdp, net, aweme_id=aweme_id, target_cid=target_cid, author_hint=author_hint, budget=budget)
    except Exception:
        pass
    try:
        import douyin_browse as _dbrowse
        return _dbrowse.jump_to_comment_via_notification(
            cdp,
            net,
            aweme_id=aweme_id,
            target_cid=target_cid,
            author_hint=author_hint,
            budget=budget,
        )
    except Exception as exc:
        return {"jumped": False, "reason": f"jump_exception:{repr(exc)[:100]}"}


def _hydrate_and_safety_check(
    cdp: Any,
    net: CommentNetworkCapture,
    *,
    target_url: str,
    raw_target: str,
    expected_id: Optional[str],
    reuse_if_loaded: bool,
    budget: ActionBudget,
    t0: float,
) -> Dict[str, Any]:
    """Navigate (unless reusing loaded tab), wait for visible DOM hydration, and run safety probe."""
    cdp.call("Network.enable", config.NETWORK_ENABLE_PARAMS)
    cdp.bring_to_front()
    try:
        cdp.pause_media()
    except Exception:
        pass

    reuse_loaded = False
    if reuse_if_loaded and expected_id:
        try:
            cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
            if extract_aweme_id(cur_tab_url) == expected_id:
                reuse_loaded = True
        except Exception:
            reuse_loaded = False

    cdp.events.clear()
    if not reuse_loaded:
        cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

    hydrate_dl = time.time() + 15.0
    while time.time() < hydrate_dl and not budget.expired():
        budget.beat("comment_hydrate", f"target={expected_id or raw_target}")
        cdp.pump_events(0.25)
        net.drain(cdp)
        try:
            ready = call_js_fn(cdp, _HYDRATE_COMMENT_PAGE_FN)
        except RuntimeError as exc:
            if _is_transient_nav_error(exc):
                time.sleep(0.30)
                continue
            raise
        if ready:
            break
        if time.time() - t0 > 3.0:
            try:
                early = check_safety(cdp)
                if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                    break
            except RuntimeError as exc:
                if _is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise

    time.sleep(0.5)
    net.collect(cdp)

    safety_res: Dict[str, Any] = {}
    for attempt in range(4):
        try:
            safety_res = check_safety(cdp)
            break
        except RuntimeError as exc:
            if _is_transient_nav_error(exc) and attempt < 3:
                time.sleep(0.5)
                cdp.pump_events(0.25)
                net.collect(cdp)
                continue
            raise
    return safety_res


def _resolve_reply_target_with_fallbacks(
    cdp: Any,
    net: CommentNetworkCapture,
    *,
    aweme_id: str,
    reply_to: str,
    reply_to_is_cid: bool,
    target_url: str,
    cur_url: str,
    page_type: str,
    playback: Dict[str, Any],
    snap_before: Dict[str, Any],
    budget: ActionBudget,
) -> Tuple[Dict[str, Any], str, str, Dict[str, Any]]:
    """
    Locate target comment item with hot-post scroll cap, notification-jump insert_ids pinning
    fallback, and remaining-scroll re-nav recovery.
    """
    est_total = int(snap_before.get("xhr_total") or snap_before.get("header_count") or 0)
    init_max_scrolls = 0 if (reply_to_is_cid and est_total > 60) else (6 if est_total > 120 else 18)
    find_res = scroll_and_find_comment_item(
        cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=init_max_scrolls, budget=budget, page_type=page_type
    )
    if not find_res.get("found") and not find_res.get("timed_out") and not budget.expired():
        jump_res = _jump_to_comment_via_notification(
            cdp,
            net,
            aweme_id=aweme_id,
            target_cid=reply_to if reply_to_is_cid else "",
            author_hint="" if reply_to_is_cid else reply_to,
            budget=budget,
        )
        if jump_res.get("jumped"):
            cur_url = str(jump_res.get("url") or cur_url)
            page_type = detect_page_type(cdp) or str(jump_res.get("page_type") or "modal")
            playback = read_and_stop_playback(cdp)
            find_res = scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=3, budget=budget, page_type=page_type
            )
            find_res["notification_jump"] = jump_res
        else:
            find_res["notification_jump"] = jump_res
            if not find_res.get("found") and init_max_scrolls < 18 and not budget.expired():
                cdp.call("Page.navigate", {"url": target_url}, timeout=budget.cap_timeout(15.0, floor_s=3.0))
                time.sleep(1.5)
                cdp.pump_events(0.4)
                net.collect(cdp)
                cur_url = str(cdp.eval_js("location.href") or target_url)
                page_type = detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
                expand_comment_section(cdp, net, page_type, budget=budget)
                find_res = scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=reply_to, max_scrolls=14, budget=budget, page_type=page_type
                )
                find_res["notification_jump"] = jump_res
    return find_res, cur_url, page_type, playback


def run_comment(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    cdp_client: Optional[CDPClient] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Execute controlled work-comment or sub-reply workflow (default dry-run).
    When `cdp_client` is injected (e.g. from single-session `engage`), reuses that
    CDP session without reconnecting, parking, or closing the WebSocket.
    """
    t0 = time.time()

    # 1. Static argument & safety validation (before lock or browser)
    try:
        raw_target, text = _resolve_args_fields(args)
        target_url, expected_id, _type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "error": str(e), "sent": False}, EXIT_INVALID_ARG

    text_ok, text_err = validate_comment_text(text, send_env_file=send_env_file)
    if not text_ok:
        return {"ok": False, "error": text_err, "sent": False}, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "error": f"invalid_max_attempts:{args.max_attempts}", "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    reply_to = (getattr(args, "reply_to", None) or "").strip()
    is_reply = bool(reply_to)
    reply_to_is_cid = bool(is_reply and re.fullmatch(r"\d{15,22}", reply_to))

    if want_send and not task_id:
        return {
            "ok": False,
            "error": "missing_--task-id_required_for_--send",
            "sent": False,
        }, EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = load_send_env(send_env_file)
    allow_send_env = config.is_send_allowed(send_env_file=send_env_file, loaded_env=env)
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "dry_run": True,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_DOUYIN_BOT_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)

    fsm_state = db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "dry_run": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "task_id": task_id,
        }, EXIT_CAPTCHA_OR_AUTH

    # 2. Early safety guards & ledger pre-check when key is deterministic
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target_key = ""
    ledger_action_type = "comment_reply" if is_reply else "comment"

    if real_send:
        early_guard = guards.evaluate_write_safety_guards(
            ledger_action_type,
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "aweme_id": expected_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    can_early_ledger_check = bool(task_id and expected_id and (not is_reply or reply_to_is_cid))
    if can_early_ledger_check:
        ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
            expected_id or "", reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
        )
        if real_send:
            ledger.init_schema(db_path)
        existing_row = ledger.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if Path(db_path).exists() else None
        ledger_precheck = evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "dry_run": False,
                    "sent": False,
                    "skipped": True,
                    "already_confirmed": True,
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
                    "cid": ledger_precheck.get("cid"),
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "task_id": task_id,
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Acquire or reuse work Tab CDP session
    owns_cdp = cdp_client is None
    if owns_cdp:
        work_tab = get_work_tab()
        if is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    else:
        cdp = cdp_client

    net = CommentNetworkCapture()
    budget = ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {
        "parked": False,
        "skipped": bool(getattr(args, "no_park", False) or not owns_cdp),
        **({"shared_session": True} if not owns_cdp else {}),
    }
    claimed_row = False
    enter_dispatched = False
    aweme_id = expected_id or ""
    input_idx: Optional[int] = None
    input_nonce: Optional[str] = None
    item_nonce: Optional[str] = None
    reply_btn_nonce: Optional[str] = None
    reply_target_info: Optional[Dict[str, Any]] = None
    reply_mode_info: Optional[Dict[str, Any]] = None
    result_payload: Dict[str, Any] = {"ok": False, "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = getattr(cdp, "target_id", "")
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        # 4. Hydrate & read-only safety check (NEVER click login modal!)
        safety_res = _hydrate_and_safety_check(
            cdp,
            net,
            target_url=target_url,
            raw_target=raw_target,
            expected_id=expected_id,
            reuse_if_loaded=bool(getattr(args, "reuse_if_loaded", False) or not owns_cdp),
            budget=budget,
            t0=t0,
        )
        if safety_res["captcha_detected"] or safety_res["login_expired"]:
            reason = "captcha_detected" if safety_res["captcha_detected"] else "login_expired"
            log_safety_pause(f"comment_{reason}", f"target={raw_target} url={safety_res['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "safety": safety_res,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if safety_res["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "url": safety_res["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL aweme_id drift check & short-URL post-redirect ledger backfill
        cur_url = safety_res["url"] or str(cdp.eval_js("location.href") or "")
        if is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_id = extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "url_aweme_id_drifted",
                    "drifted": True,
                    "expected_aweme_id": expected_id,
                    "actual_aweme_id": actual_id,
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = expected_id
        else:
            if not actual_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "cannot_resolve_aweme_id_from_redirect",
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = actual_id
            if task_id and (not is_reply or reply_to_is_cid):
                ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                    aweme_id, reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
                )
                if real_send:
                    ledger.init_schema(db_path)
                existing_row = ledger.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if Path(db_path).exists() else None
                ledger_precheck = evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "sent": False,
                            "skipped": True,
                            "already_confirmed": True,
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "reply_to": reply_to or None,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "cid": ledger_precheck.get("cid"),
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_OK)
                        return result_payload, result_code
                    if ledger_precheck["action"] == "block":
                        _set_result({
                            "ok": False,
                            "dry_run": False,
                            "sent": False,
                            "error": "blocked_by_ledger_state",
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "reply_to": reply_to or None,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        if not ledger_target_key:
            ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                aweme_id, reply_to=reply_to, target_cid=reply_to if reply_to_is_cid else ""
            )

        # Live account fingerprint lock + safety guards BEFORE any DOM clicks
        if real_send:
            write_guard = guards.evaluate_write_safety_guards(
                ledger_action_type,
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not write_guard["ok"]:
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": write_guard["error"],
                    "blocked_by": write_guard["blocked_by"],
                    "safety_guards": write_guard,
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 6. Stop playback & autoplay
        playback = read_and_stop_playback(cdp)

        # 7. Detect rendered page type, expand comment section & check comment restriction
        budget.beat("comment_panel", f"aweme={aweme_id}")
        page_type = detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
        panel_info = expand_comment_section(cdp, net, page_type, budget=budget)

        restriction = check_comment_restriction(cdp, net, aweme_id=aweme_id)
        if restriction.get("restricted"):
            if real_send and task_id:
                ledger.init_schema(db_path)
                ledger.mark(
                    task_id,
                    ledger_target_key,
                    ledger_action_type,
                    ledger.STATUS_FAILED_DEFINITE,
                    detail=f"comment_restricted:{restriction['reason']}",
                    upsert=True,
                    db_path=db_path,
                )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "comment_restricted",
                "reason": restriction["reason"],
                "error_code": restriction.get("error_code"),
                "error_category": "permission_denied",
                "human_message": restriction.get("human_message") or "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
                "retryable": False,
                "toast_text": "",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "ledger_status": ledger.STATUS_FAILED_DEFINITE if (real_send and task_id) else None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "restriction": restriction,
                "playback": playback,
                "comment_panel": panel_info,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 8. Baseline comments snapshot & dedupe audit (or locate sub-reply target)
        snap_before = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        comments_before_summary = {
            "xhr_total": snap_before["xhr_total"],
            "dom_item_count": snap_before["dom_item_count"],
            "header_count": snap_before["header_count"],
            "audit_reliable": snap_before["audit_reliable"],
            "checked_count": len(snap_before["comments"]),
        }

        if is_reply:
            find_res, cur_url, page_type, playback = _resolve_reply_target_with_fallbacks(
                cdp,
                net,
                aweme_id=aweme_id,
                reply_to=reply_to,
                reply_to_is_cid=reply_to_is_cid,
                target_url=target_url,
                cur_url=cur_url,
                page_type=page_type,
                playback=playback,
                snap_before=snap_before,
                budget=budget,
            )
            if not find_res.get("found"):
                is_to = bool(find_res.get("timed_out"))
                diag_info = diag.capture_failure_diag(
                    cdp,
                    "comment_reply_target_not_found",
                    hint={"aweme_id": aweme_id, "page_type": page_type, "timed_out": is_to},
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "timed_out": is_to,
                    "error": "timeout_exceeded" if is_to else "reply_target_not_found",
                    "reason": find_res.get("reason", "comment_item_not_found"),
                    "error_code": None,
                    "error_category": "timeout" if is_to else "target_missing",
                    "human_message": (
                        f"在超时预算内未找到匹配 --reply-to={reply_to!r} 的目标评论"
                        if is_to
                        else f"未在评论区找到匹配 --reply-to={reply_to!r} 的目标评论"
                    ),
                    "retryable": is_to,
                    "toast_text": "",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to,
                    "page_type": page_type,
                    "url": cur_url,
                    "comments_before": comments_before_summary,
                    "reply_search": find_res,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            item_nonce = find_res.get("item_nonce")
            reply_target_info = find_res.get("target_comment") or {}
            resolved_target_cid = (reply_target_info.get("cid") or "").strip()
            ledger_target_key, ledger_action_type = resolve_comment_ledger_key(
                aweme_id, reply_to=reply_to, target_cid=resolved_target_cid
            )

            if task_id and (ledger_precheck is None or not reply_to_is_cid):
                if real_send:
                    ledger.init_schema(db_path)
                existing_row = ledger.get_action(task_id, ledger_target_key, ledger_action_type, db_path=db_path) if Path(db_path).exists() else None
                ledger_precheck = evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "sent": False,
                            "skipped": True,
                            "already_confirmed": True,
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "reply_to": reply_to,
                            "reply_target": reply_target_info,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "cid": ledger_precheck.get("cid"),
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_OK)
                        return result_payload, result_code
                    if ledger_precheck["action"] == "block":
                        _set_result({
                            "ok": False,
                            "dry_run": False,
                            "sent": False,
                            "error": "blocked_by_ledger_state",
                            "aweme_id": aweme_id,
                            "task_id": task_id,
                            "reply_to": reply_to,
                            "reply_target": reply_target_info,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": ledger_action_type,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

            thread_snap = read_thread_replies_for_item(cdp, net, item_nonce or "", resolved_target_cid)
            from .helpers import check_duplicate_comments
            dedupe = check_duplicate_comments(
                thread_snap["replies"],
                author_substr=args.author,
                target_text=text,
                mode=args.dedupe,
            )
            dedupe["scope"] = "reply_thread"
            dedupe["thread_replies_checked"] = len(thread_snap["replies"])
            comments_before_summary["thread_audit_reliable"] = thread_snap["audit_reliable"]
        else:
            from .helpers import check_duplicate_comments
            dedupe = check_duplicate_comments(
                snap_before["comments"],
                author_substr=args.author,
                target_text=text,
                mode=args.dedupe,
            )

        if dedupe["duplicate"]:
            matched_cid = (dedupe.get("matched_comment") or {}).get("cid") or None
            if real_send and task_id:
                ledger.mark(
                    task_id, ledger_target_key, ledger_action_type, ledger.STATUS_CONFIRMED,
                    cid=matched_cid,
                    detail=f"audit_existing_{args.dedupe}",
                    upsert=True,
                    db_path=db_path,
                )
            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "sent": False,
                "skipped": True,
                "reason": f"duplicate_comment_{args.dedupe}",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "page_type": page_type,
                "url": cur_url,
                "cid": matched_cid,
                "drifted": False,
                "playback": playback,
                "comment_panel": panel_info,
                "dedupe": dedupe,
                "ledger_precheck": ledger_precheck,
                "comments_before": comments_before_summary,
            }, EXIT_OK)
            return result_payload, result_code

        # 9 & 10. Open & focus composer (sub-reply '回复' flow OR top-level input box flow)
        if is_reply:
            loc = locate_and_prepare_reply_button(cdp, item_nonce or "")
            if not loc.get("found"):
                diag_info = diag.capture_failure_diag(
                    cdp, "reply_button_not_found", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_button_not_found",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "url": cur_url,
                    "input_locate": loc,
                    "comments_before": comments_before_summary,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            reply_btn_nonce = loc.get("btn_nonce")
            occ = loc.get("occlusion") or {}
            if not occ.get("ok"):
                occ_safety = check_safety(cdp)
                if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                    reason = (
                        "occluded_by_login_or_captcha_refused"
                        if occ.get("hit_is_login_or_captcha")
                        else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                    )
                    log_safety_pause(f"comment_reply_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "reply_to": reply_to,
                        "reply_target": reply_target_info,
                        "input_locate": loc,
                        "safety": occ_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                diag_info = diag.capture_failure_diag(
                    cdp, "reply_button_occluded", hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_button_occluded",
                    "aweme_id": aweme_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "input_locate": loc,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            cur_url_pre_click = str(cdp.eval_js("location.href") or "")
            if extract_aweme_id(cur_url_pre_click) != aweme_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "url_aweme_id_drifted",
                    "drifted": True,
                    "expected_aweme_id": aweme_id,
                    "actual_aweme_id": extract_aweme_id(cur_url_pre_click),
                    "url": cur_url_pre_click,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            signals = click_reply_and_wait_composer(
                cdp,
                item_nonce=item_nonce or "",
                reply_btn_loc=loc,
                target_author=str((reply_target_info or {}).get("author") or ""),
                page_type=page_type,
            )
            reply_mode_info = {
                "mode": signals.get("mode"),
                "placeholder": signals.get("placeholder"),
                "reply_mode_ok": bool(signals.get("reply_mode_ok")),
            }
            if not signals.get("ready"):
                sig_safety = check_safety(cdp)
                if sig_safety["captcha_detected"] or sig_safety["login_expired"]:
                    reason = "captcha_detected" if sig_safety["captcha_detected"] else "login_expired"
                    log_safety_pause(f"comment_reply_click_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "reply_to": reply_to,
                        "reply_target": reply_target_info,
                        "signals": signals,
                        "safety": sig_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                diag_info = diag.capture_failure_diag(
                    cdp, "reply_composer_not_ready", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "reply_composer_not_ready",
                    "aweme_id": aweme_id,
                    "reply_to": reply_to,
                    "reply_target": reply_target_info,
                    "page_type": page_type,
                    "input_locate": loc,
                    "signals": signals,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            input_idx = int(signals.get("idx", 0))
            input_nonce = signals.get("target_nonce")
            composer_click_pt = signals.get("click_point") or loc["click_point"]
        else:
            loc = locate_and_prepare_input_box(cdp, expected_aweme_id=aweme_id)
            if not loc.get("found"):
                diag_info = diag.capture_failure_diag(
                    cdp, "comment_input_not_found", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "comment_input_not_found",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "input_locate": loc,
                    "comments_before": comments_before_summary,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            occ = loc.get("occlusion") or {}
            if not occ.get("ok"):
                occ_safety = check_safety(cdp)
                if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                    reason = (
                        "occluded_by_login_or_captcha_refused"
                        if occ.get("hit_is_login_or_captcha")
                        else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                    )
                    log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "input_locate": loc,
                        "safety": occ_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                diag_info = diag.capture_failure_diag(
                    cdp, "comment_input_occluded", hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "comment_input_occluded",
                    "aweme_id": aweme_id,
                    "page_type": page_type,
                    "input_locate": loc,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            input_idx = int(loc["idx"])
            cur_url_pre_click = str(cdp.eval_js("location.href") or "")
            if extract_aweme_id(cur_url_pre_click) != aweme_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "url_aweme_id_drifted",
                    "drifted": True,
                    "expected_aweme_id": aweme_id,
                    "actual_aweme_id": extract_aweme_id(cur_url_pre_click),
                    "url": cur_url_pre_click,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

            input_nonce = loc.get("target_nonce")
            composer_click_pt = loc["click_point"]
            signals = click_and_wait_three_signals(cdp, input_idx, composer_click_pt, target_nonce=input_nonce)
            if not signals.get("ready"):
                sig_safety = check_safety(cdp)
                if sig_safety["captcha_detected"] or sig_safety["login_expired"]:
                    reason = "captcha_detected" if sig_safety["captcha_detected"] else "login_expired"
                    log_safety_pause(f"comment_click_{reason}", f"aweme={aweme_id}", db_path=db_path)
                    _set_result({
                        "ok": False,
                        "dry_run": not real_send,
                        "sent": False,
                        "error": reason,
                        "aweme_id": aweme_id,
                        "signals": signals,
                        "safety": sig_safety,
                    }, EXIT_CAPTCHA_OR_AUTH)
                    return result_payload, result_code
                diag_info = diag.capture_failure_diag(
                    cdp, "draft_editor_not_ready", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "draft_editor_not_ready",
                    "aweme_id": aweme_id,
                    "page_type": page_type,
                    "input_locate": loc,
                    "signals": signals,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        # 11. Clear stale draft if any, insertText, and verify composer innerText
        pre_state = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        if normalize_comment_text(pre_state.get("draft_text") or ""):
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            signals = click_and_wait_three_signals(cdp, input_idx, composer_click_pt, target_nonce=input_nonce)
            if not signals.get("ready"):
                diag_info = diag.capture_failure_diag(
                    cdp, "draft_editor_lost_focus_after_clear", hint={"aweme_id": aweme_id}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "sent": False,
                    "error": "draft_editor_lost_focus_after_clear",
                    "aweme_id": aweme_id,
                    "signals": signals,
                    **diag_info,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        cdp.call("Input.insertText", {"text": text})
        time.sleep(0.28)
        after_type_state = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        draft_check = verify_draft_text(after_type_state.get("draft_text") or "", text)
        if not draft_check["matched"]:
            diag_info = diag.capture_failure_diag(
                cdp, "draft_text_mismatch", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            if is_reply:
                close_reply_composer_cleanly(
                    cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                    reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                )
            else:
                clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "sent": False,
                "error": "draft_text_mismatch",
                "aweme_id": aweme_id,
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
                "page_type": page_type,
                "input_locate": loc,
                "signals": signals,
                "draft_verify": draft_check,
                **diag_info,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 12. DRY-RUN EXIT BOUNDARY (zero Enter pressed, zero ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.10)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            draft_cleared = False
            reply_closed = None
            if not getattr(args, "keep_draft", False):
                if is_reply:
                    cleanup = close_reply_composer_cleanly(
                        cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                        reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                    )
                    draft_cleared = bool(cleanup.get("cleared"))
                    reply_closed = bool(cleanup.get("closed"))
                else:
                    draft_cleared = clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)

            snap_after_dry = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
            comments_after_summary = {
                "xhr_total": snap_after_dry["xhr_total"],
                "dom_item_count": snap_after_dry["dom_item_count"],
                "header_count": snap_after_dry["header_count"],
                "unchanged": (
                    snap_after_dry["xhr_total"] == snap_before["xhr_total"]
                    and snap_after_dry["dom_item_count"] == snap_before["dom_item_count"]
                ),
            }
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "sent": False,
                "blocked_by": blocked_by,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "reply_target": reply_target_info,
                "reply_mode": reply_mode_info,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "comment_panel": panel_info,
                "dedupe": dedupe,
                "ledger_precheck": ledger_precheck,
                "input_locate": loc,
                "signals": signals,
                "draft_verify": {**draft_check, "cleared": draft_cleared, **({"reply_closed": reply_closed} if is_reply else {})},
                "comments_before": comments_before_summary,
                "comments_after": comments_after_summary,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 13. REAL SEND PATH: audit-retry release -> claim() -> pre-Enter triple guard -> Enter -> dual verify -> mark()
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            audit_ok = bool(comments_before_summary.get("thread_audit_reliable") if is_reply else snap_before["audit_reliable"])
            if not audit_ok:
                if is_reply:
                    close_reply_composer_cleanly(cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce)
                else:
                    clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "reply_to": reply_to or None,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": ledger_action_type,
                    "ledger_precheck": ledger_precheck,
                    "comments_before": comments_before_summary,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code
            ledger.release_for_retry_after_audit(
                task_id,
                ledger_target_key,
                ledger_action_type,
                audit_detail=f"audit_absent_before_retry:{args.dedupe}",
                db_path=db_path,
            )

        claim_res = ledger.claim(
            task_id,
            ledger_target_key,
            ledger_action_type,
            detail=f"sending:{normalize_comment_text(text)[:40]}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            if is_reply:
                close_reply_composer_cleanly(
                    cdp, input_idx, input_nonce=input_nonce, item_nonce=item_nonce, reply_btn_nonce=reply_btn_nonce,
                    reply_mode=str((reply_mode_info or {}).get("mode") or ""),
                )
            else:
                clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        time.sleep(random.uniform(0.8, 1.8))

        pre_send_safety = check_safety(cdp)
        if pre_send_safety["captcha_detected"] or pre_send_safety["login_expired"]:
            reason = "captcha_before_enter" if pre_send_safety["captcha_detected"] else "login_expired_before_enter"
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            ledger.mark(task_id, ledger_target_key, ledger_action_type, ledger.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            log_safety_pause(f"comment_{reason}", f"aweme={aweme_id}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "claim": claim_res,
                "safety": pre_send_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre_enter = pre_send_safety["url"] or str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre_enter) != aweme_id:
            ledger.mark(task_id, ledger_target_key, ledger_action_type, ledger.STATUS_FAILED_DEFINITE, detail="drifted_before_enter", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": extract_aweme_id(cur_url_pre_enter),
                "url": cur_url_pre_enter,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        pre_enter_sig = read_draft_signals(cdp, input_idx, target_nonce=input_nonce)
        if not check_three_signals(pre_enter_sig) or not verify_draft_text(pre_enter_sig.get("draft_text") or "", text)["matched"]:
            diag_info = diag.capture_failure_diag(
                cdp, "lost_focus_or_text_before_enter", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            clear_draft_editor(cdp, input_idx, target_nonce=input_nonce)
            ledger.mark(task_id, ledger_target_key, ledger_action_type, ledger.STATUS_FAILED_DEFINITE, detail="lost_focus_or_text_before_enter", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "sent": False,
                "error": "lost_focus_or_text_before_enter",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "reply_to": reply_to or None,
                "ledger_target": ledger_target_key,
                "ledger_action_type": ledger_action_type,
                "claim": claim_res,
                **diag_info,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        if is_reply:
            before_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
        else:
            before_same_text_dom = sum(
                1 for item in snap_before["dom_items"]
                if _comment_text_matches(item.get("text") or "", text)
            )

        cdp.events.clear()
        net.reset_publish()
        enter_dispatched = True
        cdp.dispatch_key("Enter", "Enter", 13)

        publish_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        dom_matched = False

        wait_dl = time.time() + 5.5
        got_xhr_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.30)
            net.collect(cdp, include_unfinished_publish=(time.time() > wait_dl - 1.0))
            if net.publish_responses and publish_res is None:
                publish_res = net.publish_responses[-1]
                got_xhr_ts = time.time()
                if publish_res.get("status_code") not in (None, 0):
                    time.sleep(0.35)
                    toast_text = safety.capture_visible_toast(cdp) or toast_text
                    break

            if is_reply:
                after_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
            else:
                snap_now = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
                after_same_text_dom = sum(
                    1 for item in snap_now["dom_items"]
                    if _comment_text_matches(item.get("text") or "", text)
                )
            if after_same_text_dom > before_same_text_dom:
                dom_matched = True

            if publish_res and dom_matched:
                break
            if publish_res and publish_res.get("status_code") == 0 and publish_res.get("cid") and got_xhr_ts and (time.time() - got_xhr_ts >= 1.8):
                break

        net.collect(cdp, include_unfinished_publish=True)
        if net.publish_responses:
            publish_res = net.publish_responses[-1]
        if not toast_text and (not publish_res or publish_res.get("status_code") != 0):
            toast_text = safety.capture_visible_toast(cdp)
        snap_post = read_comments_snapshot(cdp, net, aweme_id=aweme_id)
        if is_reply:
            after_same_text_dom = count_matching_all_dom_comments(cdp, text, item_nonce=item_nonce)
        else:
            after_same_text_dom = sum(
                1 for item in snap_post["dom_items"]
                if _comment_text_matches(item.get("text") or "", text)
            )
        if after_same_text_dom > before_same_text_dom:
            dom_matched = True

        post_safety = check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (extract_aweme_id(post_url) != aweme_id)

        outcome = classify_publish_outcome(
            publish_res=publish_res,
            dom_matched=dom_matched,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
            action=ledger_action_type,
        )

        ledger.mark(
            task_id,
            ledger_target_key,
            ledger_action_type,
            outcome["ledger_status"],
            cid=outcome["cid"],
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            guards.record_write_fuse_event(ledger_action_type, target_key=ledger_target_key, db_path=db_path)
        except Exception:
            pass
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = guards.record_rate_limit_cooldown(
                    f"{ledger_action_type}:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        elif outcome.get("ok") and outcome.get("ledger_status") == ledger.STATUS_CONFIRMED:
            guards.reset_cooldown_streak_on_success(db_path=db_path)
        if outcome["pause_for_human"]:
            log_safety_pause(f"comment_submit_{outcome['reason']}", f"aweme={aweme_id} task={task_id}", db_path=db_path)
        else:
            log_info_event(
                f"comment_{outcome['ledger_status'].lower()}",
                f"task={task_id} aweme={aweme_id} cid={outcome['cid'] or ''} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "sent": True,
            "aweme_id": aweme_id,
            "task_id": task_id,
            "reply_to": reply_to or None,
            "reply_target": reply_target_info,
            "reply_mode": reply_mode_info,
            "ledger_target": ledger_target_key,
            "ledger_action_type": ledger_action_type,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "cid": outcome["cid"],
            "reply_id": outcome.get("reply_id"),
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_confirmed": outcome["dom_confirmed"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "claim": claim_res,
            "publish_xhr": publish_res,
            "publish_requests": net.publish_requests,
            "publish_failures": net.publish_failures,
            "input_locate": loc,
            "signals": signals,
            "draft_verify": draft_check,
            "comments_before": comments_before_summary,
            "comments_after": {
                "xhr_total": snap_post["xhr_total"],
                "dom_item_count": snap_post["dom_item_count"],
                "header_count": snap_post["header_count"],
                "dom_matched": dom_matched,
            },
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and ledger_target_key:
            try:
                fallback_status = ledger.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else ledger.STATUS_FAILED_DEFINITE
                ledger.mark(
                    task_id,
                    ledger_target_key,
                    ledger_action_type,
                    fallback_status,
                    detail=f"exception:{repr(e)[:200]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        _set_result({
            "ok": False,
            "dry_run": not real_send,
            "sent": enter_dispatched,
            "error": repr(e)[:300],
            "aweme_id": aweme_id,
            "task_id": task_id,
            "reply_to": reply_to or None,
            "ledger_target": ledger_target_key or None,
            "ledger_action_type": ledger_action_type,
            "ledger_status": (ledger.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else ledger.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and enter_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        for nonce in (input_nonce, reply_btn_nonce, item_nonce):
            if nonce:
                interact.clear_element_tag(cdp, nonce)
        if owns_cdp:
            if not getattr(args, "no_park", False):
                try:
                    park_info = park_work_and_refocus_chat(cdp, cdp.target_id)
                except Exception as pe:
                    park_info = {"parked": False, "error": repr(pe)[:160]}
            result_payload["park"] = park_info
            cdp.close()
        else:
            result_payload["park"] = park_info


# ---------------------------------------------------------------------------
# CLI Registration
# ---------------------------------------------------------------------------

def add_comment_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("text_pos", nargs="?", default=None, help="评论文本（也可使用 --text）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--text", dest="text_opt", default=None, help="评论文本")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（--send 时必填；dry-run 时用于只读预检）")
    parser.add_argument(
        "--reply-to",
        default="",
        help="楼中楼回复指定评论（支持 cid、'作者:片段'、作者昵称或评论文本片段）",
    )
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env 总闸放行）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练到填字验真不按 Enter（默认行为）")

    parser.add_argument(
        "--dedupe",
        choices=["any", "same-text", "off"],
        default="any",
        help="评论区查重策略：any=作者已有任意评论即跳过（默认）；same-text=仅同文跳过；off=关闭评论区查重",
    )
    parser.add_argument("--author", default=config.get_default_self_author(), help="查重匹配的己方昵称子串（默认读取 DOUYIN_BOT_SELF_NICKNAME 或 send.env）")
    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="仅当只读审计确认远端不存在时，才将 SENDING/UNKNOWN_NEED_AUDIT 释放为 FAILED_DEFINITE 并尝试补发",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument(
        "--screenshot",
        default=DEFAULT_DRYRUN_SHOT,
        help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）",
    )
    parser.add_argument("--keep-draft", action="store_true", default=False, help="dry-run 验真后保留输入框文本不清空")
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab（批量连跑时使用）")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--timeout", type=float, default=DEFAULT_COMMENT_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_COMMENT_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_comment(args: argparse.Namespace) -> None:
    try:
        raw_target, text = _resolve_args_fields(args)
        parse_target(raw_target, args.type)
    except ValueError as e:
        print(json.dumps(sanitize_surrogates({"ok": False, "error": str(e), "sent": False}), ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    text_ok, text_err = validate_comment_text(text)
    if not text_ok:
        print(json.dumps(sanitize_surrogates({"ok": False, "error": text_err, "sent": False}), ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
            owner="comment",
        )

    result, exit_code = run_comment(args)
    print(json.dumps(sanitize_surrogates(result), ensure_ascii=False))
    sys.exit(exit_code)


def register_comment_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "comment",
        help="作品评论原子命令（work Tab + 6 步定位 + 通用富文本三信号 + 账本幂等 + 双验真，默认 dry-run）",
    )
    add_comment_arguments(p)
    p.set_defaults(fn=cmd_comment)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic work-comment CLI (default dry-run; explicit --send required)"
    )
    add_comment_arguments(parser)
    args = parser.parse_args()
    cmd_comment(args)


__all__ = [
    "CDPClient",
    "load_send_env",
    "db_get_state",
    "log_safety_pause",
    "log_info_event",
    "list_page_tabs",
    "browser_cdp_call",
    "get_work_tab",
    "park_work_and_refocus_chat",
    "_resolve_args_fields",
    "run_comment",
    "add_comment_arguments",
    "cmd_comment",
    "register_comment_subparser",
    "main",
]
