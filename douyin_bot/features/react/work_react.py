#!/usr/bin/env python3
"""douyin_bot.features.react.work_react — Work like/favorite executor with single-session reuse."""
from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .common import (
    BUTTON_MIN_SIZE,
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
    cdpmod,
    classify_react_outcome,
    compare_counts,
    da,
    dc,
    get_action_spec,
)
from .work_react_helpers import (
    _resolve_target_arg,
    collect_react_dom_snapshot,
    locate_and_prepare_button,
    read_react_state,
    select_click_target,
)


def run_react(
    action_type: str,
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
    cdp_client: Optional[Any] = None,
) -> Tuple[Dict[str, Any], int]:
    if action_type == "comment_like":
        from .comment_like import run_comment_like
        return run_comment_like(args, db_path=db_path, send_env_file=send_env_file)
    t0 = time.time()
    spec = get_action_spec(action_type)

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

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
            "task_id": task_id,
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env)

    # Check FSM state before real send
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
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 2. Early ledger pre-check when both task_id & expected_id are known
    ledger_precheck: Optional[Dict[str, Any]] = None
    if task_id and expected_id:
        if real_send:
            da.init_schema(db_path)
        existing_row = da.get_action(task_id, expected_id, action_type, db_path=db_path) if db_path.exists() else None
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
                    "task_id": task_id,
                    "ledger_precheck": ledger_precheck,
                    "hint": "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 3. Connect to work Tab (or reuse externally injected CDPClient for single-session `engage`)
    owns_cdp = cdp_client is None
    if owns_cdp:
        work_tab = dc.get_work_tab()
        if dc.is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        cdp = dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    else:
        cdp = cdp_client
    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(args.no_park)}
    claimed_row = False
    click_dispatched = False
    aweme_id = expected_id or ""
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

        # Wait for hydration: require target state anchor with data-e2e-state AND visible click surface.
        # On /article/, ONLY favorite lacks a visible collect button (and may lack state anchor), so gate
        # the detail-video-info early-exit strictly to action_type == "favorite" (like MUST wait for video-player-digg!).
        e2e_attr = spec["e2e_attr"]
        _hydrate_fn = """(function(args) {
                    const p = location.pathname || '';
                    const di = document.querySelector('[data-e2e="detail-video-info"]');
                    const hasDetailBar = Boolean(di && di.getBoundingClientRect().height > 0 && di.querySelector('svg'));
                    if (args.allow_article_early && p.startsWith('/article/') && hasDetailBar) return true;
                    const anchors = [...document.querySelectorAll('[data-e2e="' + args.e2e_attr + '"]')];
                    const hasState = anchors.some(el => Boolean(el.getAttribute('data-e2e-state')));
                    if (!hasState) return false;
                    const anyVisAnchor = anchors.some(el => {
                        const r = el.getBoundingClientRect();
                        return r.width >= args.btn_min && r.height >= args.btn_min;
                    });
                    if (anyVisAnchor) return true;
                    return hasDetailBar;
                })"""
        _hydrate_args = {
            "allow_article_early": (action_type == "favorite"),
            "e2e_attr": e2e_attr or "",
            "btn_min": float(BUTTON_MIN_SIZE),
        }
        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("react_hydrate", f"action={action_type} target={aweme_id or raw_target}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                _call_fn = getattr(cdp, "call_js_fn", None)
                if callable(_call_fn):
                    ready = _call_fn(_hydrate_fn, args=_hydrate_args)
                else:
                    ready = cdp.eval_js(_hydrate_fn)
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

        # 4. Safety check (captcha / login expired / unavailable) — NEVER click login modal!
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
                "task_id": task_id,
                "url": safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 5. URL aweme_id drift check & short URL resolution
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
            if task_id:
                if real_send:
                    da.init_schema(db_path)
                existing_row = da.get_action(task_id, aweme_id, action_type, db_path=db_path) if db_path.exists() else None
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
                            "task_id": task_id,
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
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
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 6. Read-first playback stop & disable autoplay
        playback = dc.read_and_stop_playback(cdp)
        page_type = dc.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))

        # 7. Read current remote state (3-signal cross-check)
        state_before, dom_snap = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=True)

        # 7-ARTICLE: Douyin Web /article/ pages render a 3-item action bar (like/comment/share) with NO visible
        # favorite/collect button; abort cleanly before state_unclear or click rather than mis-clicking comment/share.
        if action_type == "favorite" and page_type == "article" and state_before["state"] != "active":
            probe_loc = select_click_target(
                action_type=action_type,
                state_candidates=dom_snap.get("state_candidates") or [],
                detail_bar=dom_snap.get("detail_bar"),
                expected_aweme_id=aweme_id,
                viewport=dom_snap.get("viewport"),
            )
            if not probe_loc.get("found"):
                if real_send and task_id:
                    da.init_schema(db_path)
                    da.mark(
                        task_id,
                        aweme_id,
                        action_type,
                        da.STATUS_FAILED_DEFINITE,
                        detail="favorite_unsupported_on_article",
                        upsert=True,
                        db_path=db_path,
                    )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "status": "unsupported",
                    "already": False,
                    "clicked": False,
                    "sent": False,
                    "error": "favorite_unsupported_on_article",
                    "reason": probe_loc.get("reason", "favorite_button_not_rendered_on_article"),
                    "error_code": None,
                    "error_category": "unsupported_on_article",
                    "human_message": "抖音网页版长文(/article/)页面暂未提供可见收藏按钮",
                    "retryable": False,
                    "toast_text": "",
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "playback": playback,
                    "state_before": state_before,
                    "button_locate": probe_loc,
                    "ledger_precheck": ledger_precheck,
                    "ledger_status": da.STATUS_FAILED_DEFINITE if (real_send and task_id) else None,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        # 7A. State UNCLEAR -> ABORT, ZERO CLICKS!
        if state_before["state"] != "active" and state_before["state"] != "inactive":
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
                    "task_id": task_id,
                    "page_type": page_type,
                    "url": cur_url,
                    "playback": playback,
                    "state_before": state_before,
                    "ledger_precheck": ledger_precheck,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear",
                hint={"aweme_id": aweme_id, "page_type": page_type},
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
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
                "state_before": state_before,
                "ledger_precheck": ledger_precheck,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 7B. State ALREADY ACTIVE -> ZERO CLICKS, return "already" (never toggle-cancel!)
        if state_before["state"] == "active":
            # Read-only button locate (no scroll, no click) for dry-run / diagnostic verification
            loc_ro = locate_and_prepare_button(cdp, action_type, aweme_id, dom_snap, allow_scroll=False)
            ledger_row = None
            if real_send and task_id:
                detail_msg = (
                    "audit_confirmed_active_remote"
                    if (ledger_precheck and ledger_precheck["action"] == "audit_then_release")
                    else "already_active_remote"
                )
                ledger_row = da.mark(
                    task_id,
                    aweme_id,
                    action_type,
                    da.STATUS_CONFIRMED,
                    detail=detail_msg,
                    upsert=True,
                    db_path=db_path,
                )
                dc.log_info_event(
                    f"{action_type}_already_confirmed",
                    f"task={task_id} aweme={aweme_id} detail={detail_msg}",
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

        # 8. State is INACTIVE -> Locate clickable button & check occlusion
        loc = locate_and_prepare_button(cdp, action_type, aweme_id, dom_snap, allow_scroll=True)
        if not loc.get("found"):
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_not_found",
                hint={"aweme_id": aweme_id, "page_type": page_type},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "status": "inactive",
                "already": False,
                "clicked": False,
                "sent": False,
                "error": f"{action_type}_button_not_found",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "playback": playback,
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
                dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "task_id": task_id,
                    "button_locate": loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_button_occluded",
                hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": f"{action_type}_button_occluded",
                "aweme_id": aweme_id,
                "task_id": task_id,
                "page_type": page_type,
                "state_before": state_before,
                "button_locate": loc,
                **diag,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 9. DRY-RUN EXIT BOUNDARY (ZERO clicks, ZERO submit XHR, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            state_after_dry, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=True)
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

        # 10. REAL SEND PATH: audit-retry release -> claim() -> pre-click guard -> single click -> dual verify
        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            da.release_for_retry_after_audit(
                task_id,
                aweme_id,
                action_type,
                audit_detail="audit_confirmed_inactive_remote",
                db_path=db_path,
            )

        claim_res = da.claim(
            task_id,
            aweme_id,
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
                "task_id": task_id,
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        # Brief humanized pause before clicking
        time.sleep(random.uniform(0.3, 0.7))

        # Final pre-click safety + drift + state guard
        pre_safety = dc.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            dc.log_safety_pause(f"{action_type}_{reason}", f"aweme={aweme_id}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_url_pre) != aweme_id:
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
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

        recheck_state, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
        if recheck_state["state"] == "active":
            da.mark(task_id, aweme_id, action_type, da.STATUS_CONFIRMED, detail="already_active_before_click", db_path=db_path)
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "task_id": task_id,
                "ledger_status": da.STATUS_CONFIRMED,
                "state_before": recheck_state,
                "claim": claim_res,
            }, EXIT_OK)
            return result_payload, result_code
        if recheck_state["state"] != "inactive":
            diag = cdpmod.capture_failure_diag(
                cdp,
                f"{action_type}_state_unclear_before_click",
                hint={"aweme_id": aweme_id},
            )
            da.mark(task_id, aweme_id, action_type, da.STATUS_FAILED_DEFINITE, detail="state_became_unclear_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "status": "unclear",
                "clicked": False,
                "sent": False,
                "error": "state_unclear_before_click",
                "aweme_id": aweme_id,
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

        # Poll for submit XHR receipt + DOM state flip + count update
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
                    # Wait briefly for toast mount & any optimistic UI rollback
                    time.sleep(0.45)
                    toast_text = cdpmod.capture_visible_toast(cdp) or toast_text
                    break
                if http_st == 200 and eff_code == 0:
                    if got_confirmed_ts is None:
                        got_confirmed_ts = time.time()
                elif http_st == 200 and not submit_res.get("parse_ok") and submit_res.get("raw_body_len") == 0:
                    if got_empty_200_ts is None:
                        got_empty_200_ts = time.time()

            state_after, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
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

        # Final collect & read-back
        net.collect(cdp, include_unfinished_submit=True)
        best_final = net.pick_best_submit_response()
        if best_final is not None:
            submit_res = best_final
        if not toast_text and (not submit_res or submit_res.get("effective_status_code") != 0):
            toast_text = cdpmod.capture_visible_toast(cdp)
        state_after, _ = read_react_state(cdp, net, action_type, aweme_id=aweme_id, check_xhr=False)
        count_cmp = compare_counts(state_before.get("count"), state_after.get("count"))

        post_safety = dc.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (dc.extract_aweme_id(post_url) != aweme_id)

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
        )

        da.mark(
            task_id,
            aweme_id,
            action_type,
            outcome["ledger_status"],
            detail=outcome["reason"],
            db_path=db_path,
        )
        try:
            cdpmod.record_write_fuse_event(action_type, target_key=aweme_id, db_path=db_path)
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
                f"aweme={aweme_id} task={task_id}",
                db_path=db_path,
            )
        else:
            dc.log_info_event(
                f"{action_type}_{outcome['ledger_status'].lower()}",
                f"task={task_id} aweme={aweme_id} reason={outcome['reason']}",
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
            "task_id": task_id,
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "ledger_status": outcome["ledger_status"],
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "dual_verified": outcome["dual_verified"],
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
        if claimed_row and task_id and aweme_id:
            try:
                fallback_status = da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE
                da.mark(
                    task_id,
                    aweme_id,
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
            "aweme_id": aweme_id,
            "task_id": task_id,
            "ledger_status": (da.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else da.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if owns_cdp and not getattr(args, "no_park", False):
            try:
                park_info = dc.park_work_and_refocus_chat(cdp, cdp.target_id)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        if owns_cdp:
            cdp.close()


__all__ = [
    "run_react",
]
