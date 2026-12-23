#!/usr/bin/env python3
"""douyin_bot.features.react.comment_like — Comment-like executor & CLI registration."""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .comment_like_helpers import (
    prepare_comment_like_button,
    read_comment_like_state,
    tag_comment_like_button,
    verify_comment_like_persistence,
)
from .common import (
    DEFAULT_COMMENT_LIKE_TIMEOUT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_REACT_TIMEOUT,
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    SEND_ENV_FILE,
    STATE_DB,
    ReactNetworkCapture,
    _maybe_reexec_with_lock,
    cdpmod,
    classify_react_outcome,
    compare_counts,
    da,
    dc,
    get_action_spec,
    resolve_react_ledger_key,
    validate_comment_like_submit_request,
)
from .work_react import run_react
from .work_react_helpers import _resolve_target_arg


def run_comment_like(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()
    action_type = "comment_like"
    spec = get_action_spec(action_type)

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

    cid_opt = (getattr(args, "cid", None) or "").strip()
    match_opt = (getattr(args, "match", None) or "").strip()
    if not cid_opt and not match_opt:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--cid_or_--match",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG
    if cid_opt and not re.fullmatch(r"\d{10,25}", cid_opt):
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_cid:{cid_opt}",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {
            "ok": False,
            "action": action_type,
            "error": f"invalid_max_attempts:{args.max_attempts}",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {
            "ok": False,
            "action": action_type,
            "error": "missing_--task-id_required_for_--send",
            "clicked": False,
            "sent": False,
        }, EXIT_INVALID_ARG

    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    env = dc.load_send_env(send_env_file)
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
            "aweme_id": expected_id,
            "cid": cid_opt or None,
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)
    fsm_state = dc.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": action_type,
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "cid": cid_opt or None,
            "task_id": task_id,
        }, EXIT_CAPTCHA_OR_AUTH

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
                "aweme_id": expected_id,
                "cid": cid_opt or None,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 2. Early ledger pre-check when task_id, expected_id & --cid are already known
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target = ""
    if task_id and expected_id and cid_opt:
        ledger_target = resolve_react_ledger_key(action_type, expected_id, cid=cid_opt)
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, ledger_target, action_type, db_path=db_path) if db_path.exists() else None
        ledger_precheck = dc.evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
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
                    "aweme_id": expected_id,
                    "cid": cid_opt,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "ledger_status": da.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": action_type,
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "cid": cid_opt,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Connect to work Tab and execute browser workflow
    work_tab = dc.get_work_tab()
    if dc.is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    click_dispatched = False
    aweme_id = expected_id or ""
    target_cid = cid_opt
    item_nonce: Optional[str] = None
    btn_nonce: Optional[str] = None
    result_payload: Dict[str, Any] = {"ok": False, "action": action_type, "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = action_type
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        try:
            cdp.eval_js(
                "document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;",
                timeout=4.0,
            )
        except Exception:
            pass
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
                if dc.extract_aweme_id(cur_tab_url) == expected_id:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False
        cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait for page hydration
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("comment_like_hydrate", f"target={aweme_id or raw_target}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = cdp.eval_js("""(() => {
                    const p = location.pathname || '';
                    const isNotePath = p.startsWith('/note/') || p.startsWith('/slides/');
                    const noteDetail = document.querySelector('[data-e2e="note-detail"]');
                    if (isNotePath || noteDetail) {
                        if (!noteDetail) return false;
                        const pc = document.querySelector('[data-e2e="player-container"]');
                        const hasCtrl = Boolean(pc && (pc.querySelector('xg-icon.xgplayer-play') || [...pc.querySelectorAll('img')].some(i => i.naturalWidth > 100)));
                        const hasVisList = [...document.querySelectorAll('[data-e2e="comment-list"]')].some(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 50 && r.height > 30;
                        });
                        return hasCtrl || hasVisList;
                    }
                    const vi = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasList = Boolean(document.querySelector('[data-e2e="comment-list"]'));
                    return Boolean((vi && vi.getBoundingClientRect().height > 0) || hasList);
                })()""")
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = dc.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.5)
        net.collect(cdp)

        # 4. Safety check
        safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                safety = dc.check_safety(cdp)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.5)
                    cdp.pump_events(0.25)
                    net.collect(cdp)
                    continue
                raise

        if safety["captcha_detected"] or safety["login_expired"]:
            reason = "captcha_detected" if safety["captcha_detected"] else "login_expired"
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={raw_target} url={safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "task_id": task_id,
                "safety": safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if safety["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL drift check
        cur_url = safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "unexpected_redirect_to_chat",
                "url": cur_url,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        actual_id = dc.extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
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
                    "clicked": False,
                    "sent": False,
                    "error": "cannot_resolve_aweme_id_from_redirect",
                    "url": cur_url,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            aweme_id = actual_id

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
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "task_id": task_id,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 6. Stop playback & expand comment section
        playback = dc.read_and_stop_playback(cdp)
        budget.beat("comment_like_panel", f"aweme={aweme_id}")
        page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))
        panel_info = dc.expand_comment_section(cdp, net, page_type, budget=budget)

        # 7. Find & tag target comment item (scrolling comment list, then notification jump fallback for buried cids)
        query = cid_opt or match_opt
        est_total = max(
            (int(p.get("total") or 0) for p in (getattr(net, "comment_lists", None) or []) if isinstance(p, dict)),
            default=0,
        )
        if cid_opt and est_total > 60:
            find_res = dc.scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=query, max_scrolls=0, budget=budget, page_type=page_type
            )
        else:
            find_res = dc.scroll_and_find_comment_item(
                cdp, net, aweme_id=aweme_id, query=query, budget=budget, page_type=page_type
            )
        if not find_res.get("found") and not find_res.get("timed_out") and not budget.expired():
            try:
                import douyin_browse as _dbrowse
                jump_res = _dbrowse.jump_to_comment_via_notification(
                    cdp,
                    net,
                    aweme_id=aweme_id,
                    target_cid=cid_opt or "",
                    author_hint="" if cid_opt else match_opt,
                    budget=budget,
                )
            except Exception as _jexc:
                jump_res = {"jumped": False, "reason": f"jump_exception:{repr(_jexc)[:100]}"}
            if jump_res.get("jumped"):
                cur_url = str(jump_res.get("url") or cur_url)
                page_type = dc.detect_page_type(cdp) or str(jump_res.get("page_type") or "modal")
                playback = dc.read_and_stop_playback(cdp)
                find_res = dc.scroll_and_find_comment_item(
                    cdp, net, aweme_id=aweme_id, query=query, max_scrolls=3, budget=budget, page_type=page_type
                )
            find_res["notification_jump"] = jump_res
        if not find_res.get("found"):
            is_to = bool(find_res.get("timed_out"))
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_comment_not_found",
                hint={"aweme_id": aweme_id, "page_type": page_type, "timed_out": is_to},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "timed_out": is_to,
                "error": "timeout_exceeded" if is_to else "comment_not_found",
                "reason": find_res.get("reason", "comment_item_not_found"),
                "error_code": None,
                "error_category": "timeout" if is_to else "target_missing",
                "human_message": (
                    f"在超时预算内未找到目标评论（{query}）"
                    if is_to
                    else f"未在评论区找到目标评论（{query}）"
                ),
                "retryable": is_to,
                "toast_text": "",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "match": match_opt or None,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
                "comment_panel": panel_info,
                "comment_search": find_res,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        item_nonce = find_res.get("item_nonce")
        target_comment = find_res.get("target_comment") or {}
        if not target_cid and target_comment.get("cid"):
            target_cid = str(target_comment["cid"]).strip()
        ledger_target = resolve_react_ledger_key(action_type, aweme_id, cid=target_cid, match_query=match_opt)

        # Deferred ledger pre-check when --match or short URL was used
        if task_id and ledger_precheck is None:
            if real_send:
                da.init_schema(db_path)
            existing_row = da.get_action(task_id, ledger_target, action_type, db_path=db_path) if db_path.exists() else None
            ledger_precheck = dc.evaluate_ledger_precheck(
                existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
            )
            if real_send:
                if ledger_precheck["action"] == "skip_confirmed":
                    _set_result({
                        "ok": True,
                        "dry_run": False,
                        "status": "already",
                        "already": True,
                        "already_confirmed": True,
                        "clicked": False,
                        "sent": False,
                        "aweme_id": aweme_id,
                        "cid": target_cid or None,
                        "ledger_target": ledger_target,
                        "task_id": task_id,
                        "ledger_status": da.STATUS_CONFIRMED,
                        "ledger_precheck": ledger_precheck,
                    }, EXIT_OK)
                    return result_payload, result_code
                if ledger_precheck["action"] == "block":
                    _set_result({
                        "ok": False,
                        "dry_run": False,
                        "clicked": False,
                        "sent": False,
                        "error": "blocked_by_ledger_state",
                        "aweme_id": aweme_id,
                        "cid": target_cid or None,
                        "ledger_target": ledger_target,
                        "task_id": task_id,
                        "ledger_precheck": ledger_precheck,
                    }, EXIT_BLOCKED_GATE)
                    return result_payload, result_code

        # 8. Tag like button & read current remote state (fiber + SVG color + XHR user_digged)
        btn_nonce = tag_comment_like_button(cdp, item_nonce or "")
        if not btn_nonce:
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_not_found",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_not_found",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        state_before, dom_btn_before = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
        )
        if not target_cid and (dom_btn_before or {}).get("fiber_cid"):
            target_cid = str(dom_btn_before["fiber_cid"]).strip()
            ledger_target = resolve_react_ledger_key(action_type, aweme_id, cid=target_cid, match_query=match_opt)

        # 8A. State UNCLEAR -> ABORT, ZERO CLICKS!
        if state_before["state"] not in ("active", "inactive"):
            if real_send and ledger_precheck and ledger_precheck["action"] == "audit_then_release":
                _set_result({
                    "ok": False,
                    "dry_run": False,
                    "status": "unclear",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "audit_not_reliable_refuse_retry",
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "ledger_target": ledger_target,
                    "target_comment": target_comment,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "state_before": state_before,
                    "ledger_precheck": ledger_precheck,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_state_unclear",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "unclear",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "state_unclear_refuse_click",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 8B. State ALREADY ACTIVE -> ZERO CLICKS, return "already"!
        if state_before["state"] == "active":
            loc_ro = prepare_comment_like_button(cdp, btn_nonce, dom_btn=dom_btn_before, allow_scroll=False)
            ledger_row = None
            if real_send and task_id:
                detail_msg = (
                    "audit_confirmed_active_remote"
                    if (ledger_precheck and ledger_precheck["action"] == "audit_then_release")
                    else "already_active_remote"
                )
                ledger_row = da.mark(
                    task_id,
                    ledger_target,
                    action_type,
                    da.STATUS_CONFIRMED,
                    cid=target_cid or None,
                    detail=detail_msg,
                    upsert=True,
                    db_path=db_path,
                )
                dc.log_info_event(
                    f"{action_type}_already_confirmed",
                    f"task={task_id} target={ledger_target} detail={detail_msg}",
                    db_path=db_path,
                )
            shot_info = None
            if not real_send:
                shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
                if shot_arg and str(shot_arg).lower() != "none":
                    cdp.bring_to_front()
                    time.sleep(0.08)
                    shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            _set_result({
                "ok": True,
                "dry_run": not real_send,
                "status": "already",
                "already": True,
                "would_click": False,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by if not real_send else [],
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "drifted": False,
                "playback": playback,
                "state_before": state_before,
                "button_locate": loc_ro,
                "ledger_precheck": ledger_precheck,
                "ledger_status": da.STATUS_CONFIRMED if ledger_row else None,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 9. State INACTIVE -> Scroll into view & strict occlusion check
        loc = prepare_comment_like_button(cdp, btn_nonce, dom_btn=dom_btn_before, allow_scroll=True)
        if not loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_not_found",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "inactive",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_not_found",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_safety = dc.check_safety(cdp)
            if occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                dc.log_safety_pause(f"{action_type}_{reason}", f"target={ledger_target}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "cid": target_cid or None,
                    "ledger_target": ledger_target,
                    "task_id": task_id,
                    "button_locate": loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_button_occluded",
                hint={"aweme_id": aweme_id, "cid": target_cid or "", "hit_tag": occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "comment_like_button_occluded",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "page_type": page_type,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 10. DRY-RUN EXIT BOUNDARY (ZERO clicks, ZERO submit XHR, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            state_after_dry, _ = read_comment_like_state(
                cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=True
            )
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "status": "would_click",
                "already": False,
                "would_click": True,
                "clicked": False,
                "sent": False,
                "blocked_by": blocked_by,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "target_comment": target_comment,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": dc.extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "state_before": state_before,
                "state_after": state_after_dry,
                "state_unchanged": (state_after_dry["state"] == state_before["state"]),
                "button_locate": loc,
                "ledger_precheck": ledger_precheck,
                "submit_requests": net.submit_requests,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 11. REAL SEND PATH: audit-retry release -> claim() -> pre-click guard -> single click -> dual verify
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                ledger_target,
                action_type,
                audit_detail="audit_confirmed_inactive_remote",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            ledger_target,
            action_type,
            detail=f"clicking:{loc['source']}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        time.sleep(random.uniform(0.3, 0.7))

        pre_safety = dc.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={ledger_target}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_url_pre) != aweme_id:
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": dc.extract_aweme_id(cur_url_pre),
                "url": cur_url_pre,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        recheck_state, _ = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
        )
        if recheck_state["state"] == "active":
            da.mark(task_id, ledger_target, action_type, da.STATUS_CONFIRMED, cid=target_cid or None, detail="already_active_before_click", db_path=db_path)
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "ledger_status": da.STATUS_CONFIRMED,
                "state_before": recheck_state,
                "claim": claim_res,
            }, EXIT_OK)
            return result_payload, result_code
        if recheck_state["state"] != "inactive":
            diag = cdpmod.capture_failure_diag(
                cdp,
                "comment_like_state_unclear_before_click",
                hint={"aweme_id": aweme_id, "cid": target_cid or ""},
            )
            da.mark(task_id, ledger_target, action_type, da.STATUS_FAILED_DEFINITE, detail="state_became_unclear_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "status": "unclear",
                "clicked": False,
                "sent": False,
                "error": "state_unclear_before_click",
                "aweme_id": aweme_id,
                "cid": target_cid or None,
                "ledger_target": ledger_target,
                "task_id": task_id,
                "state_before": recheck_state,
                "claim": claim_res,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # Arm network listener & perform SINGLE click (NEVER double-click!)
        cdp.events.clear()
        net.reset_submit()
        cdp.bring_to_front()
        time.sleep(0.06)
        click_dispatched = True
        pt = loc["click_point"]
        cdp.human_click(pt["x"], pt["y"])

        # Poll for /aweme/v1/web/comment/digg/ XHR receipt + DOM state flip
        submit_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        state_after: Dict[str, Any] = state_before
        wait_dl = time.time() + 5.0
        got_confirmed_ts: Optional[float] = None
        got_empty_200_ts: Optional[float] = None
        while time.time() < wait_dl:
            cdp.pump_events(0.25)
            net.collect(cdp, include_unfinished_submit=(time.time() > wait_dl - 1.0))
            latest = net.pick_best_submit_response()
            if latest is not None:
                submit_res = latest
                eff_code = submit_res.get("effective_status_code")
                http_st = submit_res.get("http_status")
                is_explicit_reject = (
                    (eff_code is not None and eff_code != 0)
                    or (isinstance(http_st, int) and 400 <= http_st < 500)
                )
                if is_explicit_reject:
                    time.sleep(0.45)
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if http_st == 200 and eff_code == 0:
                    if got_confirmed_ts is None:
                        got_confirmed_ts = time.time()
                elif http_st == 200 and not submit_res.get("parse_ok") and submit_res.get("raw_body_len") == 0:
                    if got_empty_200_ts is None:
                        got_empty_200_ts = time.time()

            state_after, _ = read_comment_like_state(
                cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
            )
            # NEVER early-break on optimistic active DOM unless XHR is genuinely confirmed (HTTP 200 + code 0)!
            if (
                submit_res
                and submit_res.get("http_status") == 200
                and submit_res.get("effective_status_code") == 0
                and state_after.get("state") == "active"
            ):
                break
            if got_confirmed_ts is not None and (time.time() - got_confirmed_ts >= 1.5):
                break
            # Empty HTTP 200 (suspected risk/preflight drop): wait ~1.8s for a real POST OR optimistic DOM revert + toast
            if got_empty_200_ts is not None:
                if state_after.get("state") == "inactive" and (time.time() - got_empty_200_ts >= 0.6):
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if time.time() - got_empty_200_ts >= 1.8:
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break

        net.collect(cdp, include_unfinished_submit=True)
        best_final = net.pick_best_submit_response()
        if best_final is not None:
            submit_res = best_final
        if not toast_text and (not submit_res or submit_res.get("effective_status_code") != 0):
            toast_text = cdpmod.capture_visible_toast(cdp)
        state_after, _ = read_comment_like_state(
            cdp, net, btn_nonce, target_cid=target_cid, aweme_id=aweme_id, check_xhr=False
        )
        count_cmp = compare_counts(state_before.get("count"), state_after.get("count"))

        post_safety = dc.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (dc.extract_aweme_id(post_url) != aweme_id)

        req_validation = validate_comment_like_submit_request(
            net.submit_requests,
            target_cid=target_cid,
            aweme_id=aweme_id,
        )
        outcome = classify_react_outcome(
            action_type=action_type,
            submit_res=submit_res,
            submit_failures=net.submit_failures,
            state_after=state_after,
            count_cmp=count_cmp,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
            toast_text=toast_text,
            request_validation=req_validation,
        )

        # Post-reload persistence verification (default ON for real --send comment-like)
        verify_persist_enabled = bool(getattr(args, "verify_persist", True))
        persistence_check: Optional[Dict[str, Any]] = None
        persistence_verified: Optional[bool] = None
        if outcome["ok"] and outcome["ledger_status"] == da.STATUS_CONFIRMED:
            if verify_persist_enabled:
                # Clear pre-reload element tags cleanly before page reload
                for _nonce in (btn_nonce, item_nonce):
                    if _nonce:
                        cdpmod.clear_element_tag(cdp, _nonce)
                btn_nonce = None
                item_nonce = None
                persistence_check = verify_comment_like_persistence(
                    cdp,
                    net,
                    aweme_id=aweme_id,
                    target_cid=target_cid,
                    query=query,
                    page_type=page_type,
                    budget=budget,
                )
                persistence_verified = persistence_check.get("persistence_verified")
                if persistence_verified is True:
                    outcome["reason"] = f"{outcome['reason']}+{persistence_check['reason']}"
                else:
                    outcome = {
                        **outcome,
                        "ok": False,
                        "ledger_status": persistence_check["ledger_status"],
                        "exit_code": persistence_check["exit_code"],
                        "dual_verified": False,
                        "reason": persistence_check["reason"],
                        "error_category": persistence_check.get("error_category"),
                        "human_message": persistence_check.get("human_message", ""),
                        "retryable": bool(persistence_check.get("retryable", False)),
                    }
            else:
                persistence_check = {"skipped": True, "reason": "disabled_by_--no-verify-persist"}

        da.mark(
            task_id,
            ledger_target,
            action_type,
            outcome["ledger_status"],
            cid=target_cid or None,
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            cdpmod.record_write_fuse_event(action_type, target_key=ledger_target, db_path=db_path)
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
            dc.log_safety_pause(
                f"{action_type}_submit_{outcome['reason']}",
                f"target={ledger_target} task={task_id}",
                db_path=db_path,
            )
        else:
            dc.log_info_event(
                f"{action_type}_{outcome['ledger_status'].lower()}",
                f"task={task_id} target={ledger_target} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != spec["default_dryrun_shot"] and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        _set_result({
            "ok": outcome["ok"],
            "dry_run": False,
            "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "already": False,
            "clicked": True,
            "sent": True,
            "aweme_id": aweme_id,
            "cid": target_cid or None,
            "ledger_target": ledger_target,
            "target_comment": target_comment,
            "task_id": task_id,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "dual_verified": outcome["dual_verified"],
            "persistence_verified": persistence_verified,
            "persistence_check": persistence_check,
            "request_validation": req_validation,
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "count_change": count_cmp,
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "claim": claim_res,
            "submit_xhr": submit_res,
            "submit_requests": net.submit_requests,
            "submit_failures": net.submit_failures,
            "button_locate": loc,
            "state_before": state_before,
            "state_after": state_after,
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, outcome["exit_code"])
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and ledger_target:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    ledger_target,
                    action_type,
                    fallback_status,
                    cid=target_cid or None,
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
            "aweme_id": aweme_id,
            "cid": target_cid or None,
            "ledger_target": ledger_target or None,
            "task_id": task_id,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        for _nonce in (btn_nonce, item_nonce):
            if _nonce:
                cdpmod.clear_element_tag(cdp, _nonce)
        if not getattr(args, "no_park", False):
            try:
                park_info = dc.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        cdp.close()


def add_react_arguments(parser: argparse.ArgumentParser, action_type: str) -> None:
    spec = get_action_spec(action_type)
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    if action_type == "comment_like":
        parser.add_argument("--cid", default="", help="目标评论 cid（15-22 位数字，与 --match 二选一）")
        parser.add_argument("--match", default="", help="按 '作者:片段'、作者昵称或评论文本片段匹配目标评论（与 --cid 二选一）")
        persist_group = parser.add_mutually_exclusive_group()
        persist_group.add_argument(
            "--verify-persist",
            dest="verify_persist",
            action="store_true",
            default=True,
            help="真执行返回 status_code=0 后刷新回读评论列表确认落盘（默认开启，防静默风控丢弃误报成功）",
        )
        persist_group.add_argument(
            "--no-verify-persist",
            dest="verify_persist",
            action="store_false",
            help="跳过点赞后刷新回读落盘校验（不推荐，仅用于排查）",
        )
    parser.add_argument("--task-id", default="", help=f"幂等账本 task_id（action_type={action_type}；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真执行（须同时满足 send.env 总闸放行；已生效时仍零点击返回 already）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练判态与定位，零点击、零写账本（默认行为）")

    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="仅当只读审计可靠确认远端未生效时，才将 SENDING/UNKNOWN_NEED_AUDIT 释放为 FAILED_DEFINITE 并尝试补发",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument(
        "--screenshot",
        default=spec["default_dryrun_shot"],
        help=f"截图路径（dry-run 默认 {spec['default_dryrun_shot']}，传 none 禁用）",
    )
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab（批量连跑时使用）")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    default_to = DEFAULT_COMMENT_LIKE_TIMEOUT if action_type == "comment_like" else DEFAULT_REACT_TIMEOUT
    parser.add_argument("--timeout", type=float, default=default_to, help=f"总超时秒数（默认 {int(default_to)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def _make_cmd_handler(action_type: str) -> Callable[[argparse.Namespace], None]:
    def _handler(args: argparse.Namespace) -> None:
        # Fast-fail static validation before waiting on flock
        try:
            raw_target = _resolve_target_arg(args)
            dc.parse_target(raw_target, args.type)
        except ValueError as e:
            print(json.dumps({"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)

        if action_type == "comment_like":
            cid_val = (getattr(args, "cid", "") or "").strip()
            match_val = (getattr(args, "match", "") or "").strip()
            if not cid_val and not match_val:
                print(json.dumps({
                    "ok": False,
                    "action": action_type,
                    "error": "missing_--cid_or_--match",
                    "clicked": False,
                    "sent": False,
                }, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)
            if cid_val and not re.fullmatch(r"\d{10,25}", cid_val):
                print(json.dumps({
                    "ok": False,
                    "action": action_type,
                    "error": f"invalid_cid:{cid_val}",
                    "clicked": False,
                    "sent": False,
                }, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)

        if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
            print(json.dumps({
                "ok": False,
                "action": action_type,
                "error": "missing_--task-id_required_for_--send",
                "clicked": False,
                "sent": False,
            }, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)

        if not getattr(args, "no_lock", False):
            _maybe_reexec_with_lock(
                lock_wait=float(getattr(args, "lock_wait", 60.0)),
                lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
                owner=action_type,
            )

        result, exit_code = run_react(action_type, args)
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(exit_code)

    return _handler



cmd_like = _make_cmd_handler("like")
cmd_favorite = _make_cmd_handler("favorite")
cmd_comment_like = _make_cmd_handler("comment_like")


def register_react_subparsers(
    subparsers: Any,
) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    p_like = subparsers.add_parser(
        "like",
        help="作品点赞原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_like, "like")
    p_like.set_defaults(fn=cmd_like)

    p_fav = subparsers.add_parser(
        "favorite",
        help="作品收藏原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_fav, "favorite")
    p_fav.set_defaults(fn=cmd_favorite)

    p_clike = subparsers.add_parser(
        "comment-like",
        help="评论点赞原子命令（按 --cid / --match 定位评论 + 先读态防误取消 + 账本幂等 + XHR/DOM 双验真，默认 dry-run）",
    )
    add_react_arguments(p_clike, "comment_like")
    p_clike.set_defaults(fn=cmd_comment_like)

    return p_like, p_fav, p_clike


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic work like/favorite CLI (default dry-run; explicit --send required; never unlikes/unfavorites)"
    )
    sub = parser.add_subparsers(dest="react_cmd", required=True)
    register_react_subparsers(sub)
    args = parser.parse_args()
    args.fn(args)


__all__ = [
    "run_comment_like",
    "add_react_arguments",
    "_make_cmd_handler",
    "register_react_subparsers",
    "main",
    "cmd_like",
    "cmd_favorite",
    "cmd_comment_like",
]
