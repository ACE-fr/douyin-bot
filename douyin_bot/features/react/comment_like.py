#!/usr/bin/env python3
"""douyin_bot.features.react.comment_like — Comment-like executor powered by WriteWorkflowRunner & CLI registration."""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from douyin_bot.runtime.workflow import WriteWorkflowContext, WriteWorkflowRunner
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
    SEND_ENV_FILE,
    STATE_DB,
    ReactNetworkCapture,
    _maybe_reexec_with_lock,
    cdpmod,
    da,
    dc,
    get_action_spec,
    poll_and_classify_react_submit,
    resolve_react_ledger_key,
    validate_comment_like_submit_request,
)
from .work_react import run_react
from .work_react_helpers import _resolve_target_arg

_COMMENT_PAGE_READY_JS = """(() => {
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
})()"""


def run_comment_like(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    """Execute `comment-like` via unified 12-step WriteWorkflowRunner + post-reload persistence verification."""
    t0 = time.time()
    action_type = "comment_like"
    spec = get_action_spec(action_type)

    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = dc.parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, EXIT_INVALID_ARG

    cid_opt = (getattr(args, "cid", None) or "").strip()
    match_opt = (getattr(args, "match", None) or "").strip()
    if not cid_opt and not match_opt:
        return {"ok": False, "action": action_type, "error": "missing_--cid_or_--match", "clicked": False, "sent": False}, EXIT_INVALID_ARG
    if cid_opt and not re.fullmatch(r"\d{10,25}", cid_opt):
        return {"ok": False, "action": action_type, "error": f"invalid_cid:{cid_opt}", "clicked": False, "sent": False}, EXIT_INVALID_ARG
    if args.max_attempts < 1 or args.max_attempts > 5:
        return {"ok": False, "action": action_type, "error": f"invalid_max_attempts:{args.max_attempts}", "clicked": False, "sent": False}, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {"ok": False, "action": action_type, "error": "missing_--task-id_required_for_--send", "clicked": False, "sent": False}, EXIT_INVALID_ARG

    dry_blocked_by: List[str] = []
    if not want_send:
        dry_blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    fsm_initial = dc.db_get_state("fsm_state", "IDLE", db_path=db_path)
    initial_lkey = resolve_react_ledger_key(action_type, expected_id, cid=cid_opt) if (expected_id and cid_opt) else ""
    dry_precheck: Optional[Dict[str, Any]] = None
    if not want_send and task_id and initial_lkey:
        ex_dry = da.get_action(task_id, initial_lkey, action_type, db_path=db_path) if Path(db_path).exists() else None
        dry_precheck = dc.evaluate_ledger_precheck(ex_dry, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))

    net = ReactNetworkCapture(action_type)
    budget = dc.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_COMMENT_LIKE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    no_park = bool(getattr(args, "no_park", False))
    query = cid_opt or match_opt
    st: Dict[str, Any] = {
        "aweme_id": expected_id or "",
        "target_cid": cid_opt,
        "ledger_target": initial_lkey,
        "cur_url": "",
        "page_type": "video",
        "playback": {},
        "probed": False,
        "probe_err": None,
        "item_nonce": None,
        "btn_nonce": None,
        "target_comment": {},
        "state_before": None,
        "dom_btn_before": None,
        "loc": {},
    }

    def _open_session(ctx: WriteWorkflowContext) -> Any:
        work_tab = dc.get_work_tab()
        if dc.is_chat_url(work_tab.get("url", "")):
            raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")
        return dc.CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))

    def _navigate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c = ctx.cdp
        c.call("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS)
        c.bring_to_front()
        try:
            c.eval_js("document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;", timeout=4.0)
        except Exception:
            pass
        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                reuse_loaded = dc.extract_aweme_id(str(c.eval_js("location.href", timeout=4.0) or "")) == expected_id
            except Exception:
                reuse_loaded = False
        c.events.clear()
        if not reuse_loaded:
            c.call("Page.navigate", {"url": target_url}, timeout=20.0)

        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not ctx.budget.expired():
            ctx.budget.beat("comment_like_hydrate", f"target={st['aweme_id'] or raw_target}")
            c.pump_events(0.25)
            net.drain(c)
            try:
                if c.eval_js(_COMMENT_PAGE_READY_JS):
                    break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if time.time() - t0 > 3.0:
                try:
                    early = dc.check_safety(c)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if dc._is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise
        time.sleep(0.5)
        net.collect(c)

        page_s: Dict[str, Any] = {}
        for _att in range(4):
            try:
                page_s = dc.check_safety(c)
                break
            except RuntimeError as exc:
                if dc._is_transient_nav_error(exc) and _att < 3:
                    time.sleep(0.5)
                    c.pump_events(0.25)
                    net.collect(c)
                    continue
                raise
        ctx.extra["page_safety"] = page_s
        if page_s.get("captcha_detected") or page_s.get("login_expired") or page_s.get("unavailable"):
            return {"ok": True, "target_key": ctx.target_key or f"pending:{query[:32]}"}

        cur_url = page_s.get("url") or str(c.eval_js("location.href") or "")
        st["cur_url"] = cur_url
        if dc.is_chat_url(cur_url):
            return {"ok": False, "error": "unexpected_redirect_to_chat", "skip_diag": True, "payload": {"url": cur_url}}

        actual_id = dc.extract_aweme_id(cur_url)
        if expected_id:
            if actual_id != expected_id:
                return {"ok": False, "error": "url_aweme_id_drifted", "skip_diag": True, "payload": {"drifted": True, "expected_aweme_id": expected_id, "actual_aweme_id": actual_id, "url": cur_url}}
            st["aweme_id"] = expected_id
        else:
            if not actual_id:
                return {"ok": False, "error": "cannot_resolve_aweme_id_from_redirect", "skip_diag": True, "payload": {"url": cur_url}}
            st["aweme_id"] = actual_id

        nav_key = resolve_react_ledger_key(action_type, st["aweme_id"], cid=cid_opt) if cid_opt else f"pending:{st['aweme_id']}:{match_opt[:32]}"
        if cid_opt:
            st["ledger_target"] = nav_key
        return {"ok": True, "target_key": nav_key, "payload": {"aweme_id": st["aweme_id"], "url": cur_url}}

    def _safety_check(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        ps = dict(ctx.extra.get("page_safety") or dc.check_safety(ctx.cdp))
        if ps.get("unavailable"):
            ps["error"] = "work_unavailable"
            ps["payload"] = {"url": ps.get("url", "")}
        return ps

    def _probe_comment_and_button(ctx: WriteWorkflowContext) -> Optional[Dict[str, Any]]:
        nonlocal dry_precheck
        if st["probed"]:
            return st["probe_err"]
        st["probed"] = True
        c, aweme_id = ctx.cdp, st["aweme_id"]
        st["playback"] = dc.read_and_stop_playback(c)
        ctx.budget.beat("comment_like_panel", f"aweme={aweme_id}")
        page_type = dc.detect_page_type(c, detail_info=net.get_detail_for_aweme(aweme_id))
        st["page_type"] = page_type
        panel_info = dc.expand_comment_section(c, net, page_type, budget=ctx.budget)

        est_total = max((int(p.get("total") or 0) for p in (getattr(net, "comment_lists", None) or []) if isinstance(p, dict)), default=0)
        find_res = dc.scroll_and_find_comment_item(
            c, net, aweme_id=aweme_id, query=query,
            **({"max_scrolls": 0} if (cid_opt and est_total > 60) else {}),
            budget=ctx.budget, page_type=page_type,
        )
        if not find_res.get("found") and not find_res.get("timed_out") and not ctx.budget.expired():
            try:
                import douyin_browse as _dbrowse
                jump_res = _dbrowse.jump_to_comment_via_notification(
                    c, net, aweme_id=aweme_id, target_cid=cid_opt or "",
                    author_hint="" if cid_opt else match_opt, budget=ctx.budget,
                )
            except Exception as _jexc:
                jump_res = {"jumped": False, "reason": f"jump_exception:{repr(_jexc)[:100]}"}
            if jump_res.get("jumped"):
                st["cur_url"] = str(jump_res.get("url") or st["cur_url"])
                page_type = dc.detect_page_type(c) or str(jump_res.get("page_type") or "modal")
                st["page_type"] = page_type
                st["playback"] = dc.read_and_stop_playback(c)
                find_res = dc.scroll_and_find_comment_item(c, net, aweme_id=aweme_id, query=query, max_scrolls=3, budget=ctx.budget, page_type=page_type)
            find_res["notification_jump"] = jump_res

        if not find_res.get("found"):
            is_to = bool(find_res.get("timed_out"))
            d = cdpmod.capture_failure_diag(c, "comment_like_comment_not_found", hint={"aweme_id": aweme_id, "page_type": page_type, "timed_out": is_to})
            st["probe_err"] = {
                "ok": False, "error": "timeout_exceeded" if is_to else "comment_not_found", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {
                    "clicked": False, "timed_out": is_to,
                    "reason": find_res.get("reason", "comment_item_not_found"),
                    "error_code": None, "error_category": "timeout" if is_to else "target_missing",
                    "human_message": f"在超时预算内未找到目标评论（{query}）" if is_to else f"未在评论区找到目标评论（{query}）",
                    "retryable": is_to, "toast_text": "", "cid": st["target_cid"] or None, "match": match_opt or None,
                    "page_type": page_type, "url": st["cur_url"], "playback": st["playback"],
                    "comment_panel": panel_info, "comment_search": find_res, **d,
                },
            }
            return st["probe_err"]

        st["item_nonce"] = find_res.get("item_nonce")
        st["target_comment"] = find_res.get("target_comment") or {}
        if not st["target_cid"] and st["target_comment"].get("cid"):
            st["target_cid"] = str(st["target_comment"]["cid"]).strip()
        st["ledger_target"] = resolve_react_ledger_key(action_type, aweme_id, cid=st["target_cid"], match_query=match_opt)

        btn_nonce = tag_comment_like_button(c, st["item_nonce"] or "")
        st["btn_nonce"] = btn_nonce
        if not btn_nonce:
            d = cdpmod.capture_failure_diag(c, "comment_like_button_not_found", hint={"aweme_id": aweme_id, "cid": st["target_cid"] or "", "page_type": page_type})
            st["probe_err"] = {
                "ok": False, "target_key": st["ledger_target"], "error": "comment_like_button_not_found", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"clicked": False, "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"], "target_comment": st["target_comment"], "page_type": page_type, "url": st["cur_url"], **d},
            }
            return st["probe_err"]

        sb, dom_btn = read_comment_like_state(c, net, btn_nonce, target_cid=st["target_cid"], aweme_id=aweme_id, check_xhr=True)
        if not st["target_cid"] and (dom_btn or {}).get("fiber_cid"):
            st["target_cid"] = str(dom_btn["fiber_cid"]).strip()
            st["ledger_target"] = resolve_react_ledger_key(action_type, aweme_id, cid=st["target_cid"], match_query=match_opt)
        st["state_before"], st["dom_btn_before"] = sb, dom_btn
        if ctx.dry_run and task_id and dry_precheck is None:
            ex_d = da.get_action(task_id, st["ledger_target"], action_type, db_path=db_path) if Path(db_path).exists() else None
            dry_precheck = dc.evaluate_ledger_precheck(ex_d, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry))
        return None

    def _audit_remote(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        err = _probe_comment_and_button(ctx)
        if err is not None:
            return {"error": err["error"], "exit_code": err["exit_code"], "payload": err["payload"]}
        sb = st["state_before"]
        if sb["state"] == "active":
            loc_ro = prepare_comment_like_button(ctx.cdp, st["btn_nonce"], dom_btn=st["dom_btn_before"], allow_scroll=False)
            dc.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} target={st['ledger_target']} detail=audit_confirmed_active_remote", db_path=ctx.db_path)
            return {
                "confirmed": True, "cid": st["target_cid"] or None, "detail": "audit_confirmed_active_remote",
                "payload": {
                    "status": "already", "already": True, "would_click": False, "clicked": False, "blocked_by": [],
                    "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                    "page_type": st["page_type"], "url": st["cur_url"], "drifted": False, "playback": st["playback"],
                    "state_before": sb, "button_locate": loc_ro, "ledger_precheck": ctx.extra.get("ledger_precheck"),
                    "submit_requests": net.submit_requests, "screenshot": None,
                },
            }
        if sb["state"] == "inactive":
            return {"absent": True, "detail": "audit_confirmed_inactive_remote"}
        return {
            "error": "audit_not_reliable_refuse_retry", "exit_code": EXIT_BLOCKED_GATE,
            "payload": {
                "status": "unclear", "already": False, "clicked": False, "cid": st["target_cid"] or None,
                "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                "page_type": st["page_type"], "url": st["cur_url"], "state_before": sb,
                "ledger_precheck": ctx.extra.get("ledger_precheck"),
            },
        }

    def _locate_and_prepare(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        err = _probe_comment_and_button(ctx)
        if err is not None:
            return err
        c, aweme_id, sb = ctx.cdp, st["aweme_id"], st["state_before"]
        lpre = ctx.extra.get("ledger_precheck") if not ctx.dry_run else dry_precheck

        if sb["state"] not in ("active", "inactive"):
            d = cdpmod.capture_failure_diag(c, "comment_like_state_unclear", hint={"aweme_id": aweme_id, "cid": st["target_cid"] or "", "page_type": st["page_type"]})
            return {
                "ok": False, "target_key": st["ledger_target"], "error": "state_unclear_refuse_click", "skip_diag": True,
                "payload": {
                    "status": "unclear", "already": False, "clicked": False, "cid": st["target_cid"] or None,
                    "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                    "page_type": st["page_type"], "url": st["cur_url"], "state_before": sb, "ledger_precheck": lpre, **d,
                },
            }

        if sb["state"] == "active":
            loc_ro = prepare_comment_like_button(c, st["btn_nonce"], dom_btn=st["dom_btn_before"], allow_scroll=False)
            shot_info = None
            if ctx.dry_run:
                shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
                if shot_arg and str(shot_arg).lower() != "none":
                    c.bring_to_front()
                    time.sleep(0.08)
                    shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            else:
                dc.log_info_event(f"{action_type}_already_confirmed", f"task={task_id} target={st['ledger_target']} detail=already_active_remote", db_path=ctx.db_path)
            return {
                "ok": True, "target_key": st["ledger_target"], "already_satisfied": True,
                "cid": st["target_cid"] or None, "detail": "already_active_remote",
                "payload": {
                    "status": "already", "already": True, "would_click": False, "clicked": False,
                    "blocked_by": dry_blocked_by if ctx.dry_run else [],
                    "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                    "page_type": st["page_type"], "url": st["cur_url"], "drifted": False, "playback": st["playback"],
                    "state_before": sb, "button_locate": loc_ro, "ledger_precheck": lpre,
                    "submit_requests": net.submit_requests, "screenshot": shot_info,
                },
            }

        loc = prepare_comment_like_button(c, st["btn_nonce"], dom_btn=st["dom_btn_before"], allow_scroll=True)
        st["loc"] = loc
        if not loc.get("found"):
            d = cdpmod.capture_failure_diag(c, "comment_like_button_not_found", hint={"aweme_id": aweme_id, "cid": st["target_cid"] or "", "page_type": st["page_type"]})
            return {
                "ok": False, "target_key": st["ledger_target"], "error": "comment_like_button_not_found", "skip_diag": True,
                "payload": {
                    "status": "inactive", "already": False, "clicked": False, "cid": st["target_cid"] or None,
                    "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                    "page_type": st["page_type"], "url": st["cur_url"], "state_before": sb, "button_locate": loc, **d,
                },
            }

        occ = loc.get("occlusion") or {}
        if not occ.get("ok"):
            occ_s = dc.check_safety(c)
            if occ.get("hit_is_login_or_captcha") or occ_s["captcha_detected"] or occ_s["login_expired"]:
                reason = "occluded_by_login_or_captcha_refused" if occ.get("hit_is_login_or_captcha") else ("captcha_detected" if occ_s["captcha_detected"] else "login_expired")
                dc.log_safety_pause(f"{action_type}_{reason}", f"target={st['ledger_target']}", db_path=ctx.db_path)
                return {
                    "ok": False, "target_key": st["ledger_target"], "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True,
                    "payload": {"clicked": False, "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"], "button_locate": loc, "safety": occ_s},
                }
            d = cdpmod.capture_failure_diag(c, "comment_like_button_occluded", hint={"aweme_id": aweme_id, "cid": st["target_cid"] or "", "hit_tag": occ.get("hit_tag", "")})
            return {
                "ok": False, "target_key": st["ledger_target"], "error": "comment_like_button_occluded", "skip_diag": True,
                "payload": {"clicked": False, "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"], "page_type": st["page_type"], "state_before": sb, "button_locate": loc, **d},
            }

        if ctx.dry_run:
            shot_info = None
            shot_arg = getattr(args, "screenshot", spec["default_dryrun_shot"])
            if shot_arg and str(shot_arg).lower() != "none":
                c.bring_to_front()
                time.sleep(0.08)
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            sa_dry, _ = read_comment_like_state(c, net, st["btn_nonce"], target_cid=st["target_cid"], aweme_id=aweme_id, check_xhr=True)
            cur_end = str(c.eval_js("location.href") or "")
            return {
                "ok": True, "target_key": st["ledger_target"],
                "payload": {
                    "status": "would_click", "already": False, "would_click": True, "clicked": False,
                    "blocked_by": dry_blocked_by, "cid": st["target_cid"] or None, "ledger_target": st["ledger_target"],
                    "target_comment": st["target_comment"], "page_type": st["page_type"], "url": cur_end,
                    "drifted": dc.extract_aweme_id(cur_end) != aweme_id, "playback": st["playback"],
                    "state_before": sb, "state_after": sa_dry, "state_unchanged": sa_dry["state"] == sb["state"],
                    "button_locate": loc, "ledger_precheck": dry_precheck,
                    "submit_requests": net.submit_requests, "screenshot": shot_info,
                },
            }
        return {"ok": True, "target_key": st["ledger_target"]}

    def _dispatch(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        c, aweme_id = ctx.cdp, st["aweme_id"]
        time.sleep(random.uniform(0.3, 0.7))
        pre_s = dc.check_safety(c)
        if pre_s["captcha_detected"] or pre_s["login_expired"]:
            reason = "captcha_before_click" if pre_s["captcha_detected"] else "login_expired_before_click"
            dc.log_safety_pause(f"{action_type}_{reason}", f"target={st['ledger_target']}", db_path=ctx.db_path)
            return {"dispatched": False, "error": reason, "exit_code": EXIT_CAPTCHA_OR_AUTH, "skip_diag": True, "payload": {"clicked": False, "claim": ctx.extra.get("claim_result"), "safety": pre_s}}

        cur_pre = pre_s["url"] or str(c.eval_js("location.href") or "")
        if dc.extract_aweme_id(cur_pre) != aweme_id:
            return {
                "dispatched": False, "error": "url_aweme_id_drifted", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"clicked": False, "drifted": True, "expected_aweme_id": aweme_id, "actual_aweme_id": dc.extract_aweme_id(cur_pre), "url": cur_pre, "claim": ctx.extra.get("claim_result")},
            }

        recheck, _ = read_comment_like_state(c, net, st["btn_nonce"], target_cid=st["target_cid"], aweme_id=aweme_id, check_xhr=False)
        if recheck["state"] == "active":
            return {"dispatched": True, "already_active_preclick": True, "recheck_state": recheck}
        if recheck["state"] != "inactive":
            d = cdpmod.capture_failure_diag(c, "comment_like_state_unclear_before_click", hint={"aweme_id": aweme_id, "cid": st["target_cid"] or ""})
            return {
                "dispatched": False, "error": "state_unclear_before_click", "exit_code": EXIT_FAILED_DEFINITE, "skip_diag": True,
                "payload": {"status": "unclear", "clicked": False, "state_before": recheck, "claim": ctx.extra.get("claim_result"), **d},
            }

        c.events.clear()
        net.reset_submit()
        c.bring_to_front()
        time.sleep(0.06)
        pt = st["loc"]["click_point"]
        ctx.dispatched = True
        c.human_click(pt["x"], pt["y"])
        return {"dispatched": True}

    def _verify(ctx: WriteWorkflowContext, disp: Dict[str, Any]) -> Dict[str, Any]:
        if disp.get("already_active_preclick"):
            return {
                "status": da.STATUS_CONFIRMED, "cid": st["target_cid"] or None, "detail": "already_active_before_click",
                "skip_diag": True, "already_active_preclick": True,
                "payload": {"status": "already", "already": True, "clicked": False, "state_before": disp["recheck_state"], "claim": ctx.extra.get("claim_result")},
            }

        c, aweme_id, tcid = ctx.cdp, st["aweme_id"], st["target_cid"]
        polled = poll_and_classify_react_submit(
            cdp=c, net=net, action_type=action_type, aweme_id=aweme_id,
            state_before=st["state_before"],
            read_state_fn=lambda: read_comment_like_state(c, net, st["btn_nonce"], target_cid=tcid, aweme_id=aweme_id, check_xhr=False)[0],
            request_validation_fn=lambda reqs: validate_comment_like_submit_request(reqs, target_cid=tcid, aweme_id=aweme_id),
        )
        outcome = dict(polled["outcome"])

        verify_persist_enabled = bool(getattr(args, "verify_persist", True))
        persistence_check: Optional[Dict[str, Any]] = None
        persistence_verified: Optional[bool] = None
        if outcome["ok"] and outcome["ledger_status"] == da.STATUS_CONFIRMED:
            if verify_persist_enabled:
                for _n in (st["btn_nonce"], st["item_nonce"]):
                    if _n:
                        cdpmod.clear_element_tag(c, _n)
                st["btn_nonce"] = st["item_nonce"] = None
                persistence_check = verify_comment_like_persistence(
                    c, net, aweme_id=aweme_id, target_cid=tcid, query=query,
                    page_type=st["page_type"], budget=ctx.budget,
                )
                persistence_verified = persistence_check.get("persistence_verified")
                if persistence_verified is True:
                    outcome["reason"] = f"{outcome['reason']}+{persistence_check['reason']}"
                else:
                    outcome.update({
                        "ok": False, "ledger_status": persistence_check["ledger_status"],
                        "exit_code": persistence_check["exit_code"], "dual_verified": False,
                        "reason": persistence_check["reason"], "error_category": persistence_check.get("error_category"),
                        "human_message": persistence_check.get("human_message", ""),
                        "retryable": bool(persistence_check.get("retryable", False)),
                    })
            else:
                persistence_check = {"skipped": True, "reason": "disabled_by_--no-verify-persist"}

        if not outcome["pause_for_human"]:
            dc.log_info_event(f"{action_type}_{outcome['ledger_status'].lower()}", f"task={task_id} target={st['ledger_target']} reason={outcome['reason']}", db_path=ctx.db_path)

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != spec["default_dryrun_shot"] and str(shot_arg).lower() != "none":
            try:
                shot_info = c.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        return {
            "status": outcome["ledger_status"],
            "cid": tcid or None,
            "detail": outcome["reason"],
            "error": outcome["reason"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            "cooldown_reason": f"{action_type}:{outcome.get('reason') or 'rate_limited'}",
            "captcha_or_auth": bool(outcome["pause_for_human"]),
            "pause_action": f"{action_type}_submit_{outcome['reason']}",
            "pause_detail": f"target={st['ledger_target']} task={task_id}",
            "exit_code": int(outcome["exit_code"]),
            "skip_diag": True,
            "outcome": outcome,
            "payload": {
                "status": "applied" if outcome["ledger_status"] == da.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
                "already": False, "clicked": True,
                "cid": tcid or None, "ledger_target": st["ledger_target"], "target_comment": st["target_comment"],
                "page_type": st["page_type"], "url": polled["post_url"], "drifted": polled["post_drifted"],
                "xhr_confirmed": outcome["xhr_confirmed"], "dom_flipped": outcome["dom_flipped"],
                "dual_verified": outcome["dual_verified"],
                "persistence_verified": persistence_verified, "persistence_check": persistence_check,
                "request_validation": polled["req_validation"],
                "rate_limited": bool(outcome.get("rate_limited", False)),
                "count_change": polled["count_cmp"], "reason": outcome["reason"],
                "error_code": outcome.get("error_code"), "error_category": outcome.get("error_category"),
                "human_message": outcome.get("human_message", ""), "retryable": bool(outcome.get("retryable", False)),
                "toast_text": outcome.get("toast_text", ""), "claim": ctx.extra.get("claim_result"),
                "submit_xhr": polled["submit_res"], "submit_requests": net.submit_requests,
                "submit_failures": net.submit_failures, "button_locate": st["loc"],
                "state_before": st["state_before"], "state_after": polled["state_after"],
                "safety_after": polled["post_safety"], "screenshot": shot_info,
            },
        }

    def _cleanup(ctx: WriteWorkflowContext) -> None:
        for _n in (st["btn_nonce"], st["item_nonce"]):
            if _n:
                cdpmod.clear_element_tag(ctx.cdp, _n)

    def _on_park(ctx: WriteWorkflowContext) -> Dict[str, Any]:
        try:
            return dc.park_work_and_refocus_chat(ctx.cdp, ctx.cdp.target_id)
        except Exception as pe:
            return {"parked": False, "error": repr(pe)[:160]}

    def _format(ctx: WriteWorkflowContext, payload: Dict[str, Any], code: int) -> Tuple[Dict[str, Any], int]:
        payload["action"] = action_type
        payload["aweme_id"] = st["aweme_id"] or expected_id
        payload["cid"] = st["target_cid"] or cid_opt or None
        if st["ledger_target"]:
            payload.setdefault("ledger_target", st["ledger_target"])
        payload["task_id"] = task_id
        payload["fsm_state_initial"] = fsm_initial
        if ctx.cdp is not None:
            payload["target_id"] = getattr(ctx.cdp, "target_id", "")
        if "clicked" not in payload:
            payload["clicked"] = bool(ctx.dispatched)
        if no_park and "park" not in payload and ctx.cdp is not None:
            payload["park"] = {"parked": False, "skipped": True}

        if code == EXIT_BLOCKED_GATE and payload.get("error") == "send_env_disabled":
            payload["error"] = "blocked_by_send_env"
            payload["blocked_by"] = ["send.env_SEESTARS_ALLOW_SEND!=1"]
            payload["dry_run"] = True
        elif code == EXIT_BLOCKED_GATE and "ledger_precheck" in payload and not ctx.claimed and payload.get("error") != "audit_not_reliable_refuse_retry":
            payload["error"] = "blocked_by_ledger_state"
            payload["hint"] = "UNKNOWN_NEED_AUDIT/SENDING never auto-retries; pass --audit-retry only to perform read-only audit first."
        elif code == EXIT_OK and payload.get("skipped") and payload.get("ledger_status") == da.STATUS_CONFIRMED and not payload.get("already"):
            payload.update({"status": "already", "already": True, "already_confirmed": True, "clicked": False, "sent": False})

        if (ctx.verify_result or {}).get("already_active_preclick"):
            payload["sent"] = False
            payload["clicked"] = False

        outcome = (ctx.verify_result or {}).get("outcome")
        if isinstance(outcome, dict) and ctx.dispatched:
            payload["sent"] = True
            if outcome.get("pause_for_human"):
                payload["ok"] = False
                code = EXIT_CAPTCHA_OR_AUTH
        return payload, code

    wf = WriteWorkflowRunner(
        action_type=action_type,
        target_key=initial_lkey,
        task_id=task_id or None,
        tab_role="work",
        dry_run=not want_send,
        audit_retry=bool(args.audit_retry),
        max_attempts=args.max_attempts,
        ledger_block_exit_code=EXIT_BLOCKED_GATE,
        park_on_exit=not no_park,
        budget=budget,
        db_path=db_path,
        send_env_file=send_env_file,
        diag_tag=action_type,
    )
    try:
        return wf.run(
            open_session=_open_session,
            navigate_and_prepare=_navigate_and_prepare,
            safety_check=_safety_check,
            audit_remote=_audit_remote,
            locate_and_prepare=_locate_and_prepare,
            dispatch=_dispatch,
            verify=_verify,
            cleanup=_cleanup,
            on_park=_on_park,
            format_result=_format,
        )
    except Exception as exc:
        if "Safety abort" in str(exc):
            raise
        return {
            "ok": False, "action": action_type, "dry_run": not want_send, "clicked": False, "sent": False,
            "error": repr(exc)[:300], "aweme_id": st["aweme_id"] or expected_id,
            "cid": st["target_cid"] or cid_opt or None, "ledger_target": st["ledger_target"] or None, "task_id": task_id,
        }, EXIT_RUNTIME_ERR


def add_react_arguments(parser: argparse.ArgumentParser, action_type: str) -> None:
    spec = get_action_spec(action_type)
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /note/ /video/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    if action_type == "comment_like":
        parser.add_argument("--cid", default="", help="目标评论 cid（15-22 位数字，与 --match 二选一）")
        parser.add_argument("--match", default="", help="按 '作者:片段'、作者昵称或评论文本片段匹配目标评论（与 --cid 二选一）")
        persist_group = parser.add_mutually_exclusive_group()
        persist_group.add_argument("--verify-persist", dest="verify_persist", action="store_true", default=True, help="真执行返回 status_code=0 后刷新回读评论列表确认落盘（默认开启）")
        persist_group.add_argument("--no-verify-persist", dest="verify_persist", action="store_false", help="跳过点赞后刷新回读落盘校验")
    parser.add_argument("--task-id", default="", help=f"幂等账本 task_id（action_type={action_type}；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真执行（须同时满足 send.env 总闸放行；已生效时仍零点击返回 already）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练判态与定位，零点击、零写账本（默认行为）")
    parser.add_argument("--audit-retry", action="store_true", default=False, help="仅当只读审计可靠确认远端未生效时释放并补发")
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument("--screenshot", default=spec["default_dryrun_shot"], help=f"截图路径（dry-run 默认 {spec['default_dryrun_shot']}，传 none 禁用）")
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    default_to = DEFAULT_COMMENT_LIKE_TIMEOUT if action_type == "comment_like" else DEFAULT_REACT_TIMEOUT
    parser.add_argument("--timeout", type=float, default=default_to, help=f"总超时秒数（默认 {int(default_to)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def _make_cmd_handler(action_type: str) -> Callable[[argparse.Namespace], None]:
    def _handler(args: argparse.Namespace) -> None:
        try:
            dc.parse_target(_resolve_target_arg(args), args.type)
        except ValueError as e:
            print(json.dumps({"ok": False, "action": action_type, "error": str(e), "clicked": False, "sent": False}, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)
        if action_type == "comment_like":
            cid_val = (getattr(args, "cid", "") or "").strip()
            match_val = (getattr(args, "match", "") or "").strip()
            if not cid_val and not match_val:
                print(json.dumps({"ok": False, "action": action_type, "error": "missing_--cid_or_--match", "clicked": False, "sent": False}, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)
            if cid_val and not re.fullmatch(r"\d{10,25}", cid_val):
                print(json.dumps({"ok": False, "action": action_type, "error": f"invalid_cid:{cid_val}", "clicked": False, "sent": False}, ensure_ascii=False))
                sys.exit(EXIT_INVALID_ARG)
        if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
            print(json.dumps({"ok": False, "action": action_type, "error": "missing_--task-id_required_for_--send", "clicked": False, "sent": False}, ensure_ascii=False))
            sys.exit(EXIT_INVALID_ARG)
        if not getattr(args, "no_lock", False):
            _maybe_reexec_with_lock(lock_wait=float(getattr(args, "lock_wait", 60.0)), lock_timeout=float(getattr(args, "lock_timeout", 180.0)), owner=action_type)
        result, exit_code = run_react(action_type, args)
        print(json.dumps(cdpmod.maybe_prepare_json_output(result), ensure_ascii=False))
        sys.exit(exit_code)
    return _handler


cmd_like = _make_cmd_handler("like")
cmd_favorite = _make_cmd_handler("favorite")
cmd_comment_like = _make_cmd_handler("comment_like")


def register_react_subparsers(subparsers: Any) -> Tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    p_like = subparsers.add_parser("like", help="作品点赞原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）")
    add_react_arguments(p_like, "like")
    p_like.set_defaults(fn=cmd_like)

    p_fav = subparsers.add_parser("favorite", help="作品收藏原子命令（先读态防误取消 + work Tab + 账本幂等 + XHR/DOM 双验真，默认 dry-run）")
    add_react_arguments(p_fav, "favorite")
    p_fav.set_defaults(fn=cmd_favorite)

    p_clike = subparsers.add_parser("comment-like", help="评论点赞原子命令（按 --cid / --match 定位评论 + 先读态防误取消 + 账本幂等 + XHR/DOM 双验真，默认 dry-run）")
    add_react_arguments(p_clike, "comment_like")
    p_clike.set_defaults(fn=cmd_comment_like)
    return p_like, p_fav, p_clike


def main() -> None:
    parser = argparse.ArgumentParser(description="Douyin atomic work like/favorite CLI (default dry-run; explicit --send required)")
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
