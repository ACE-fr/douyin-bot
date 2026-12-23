#!/usr/bin/env python3
"""
douyin_bot.features.share.card_share — Atomic share-card workflow (`run_share`),
Option A cross-Tab `share_note` follow-up (delegating to unified `features/chat/`),
and CLI subparser registration.

Key v2.1 invariants:
  - Strict dual-Tab isolation: card share on `work` Tab -> clear tags + park `work` Tab + close `work` CDP
    BEFORE connecting dedicated `/chat` Tab for Option A `share_note` follow-up (ONLY after card CONFIRMED).
  - Option A `share_note` uses unified `features/chat/composer_ops.py` (Slate `composer.js` + `chat_probe.js`
    + `CDPNetworkTap` + `evidence.arbitrate_chat_send("text", ...)`, ZERO CSS Modules hard-locks!).
  - Uses `safety.stop_playback(cdp)` and `call_js_fn` (zero dynamic JS interpolation, zero CDP Runtime domain enable).
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from douyin_bot.adapters.douyin import endpoints, evidence
from douyin_bot.features import chat as chat_feat
from douyin_bot.features.chat.composer_ops import (
    _extract_im_xhrs_from_tap,
    _snapshot_chat_baseline,
    clear_chat_composer,
    focus_chat_input,
    read_chat_composer_state,
)
from douyin_bot.features.chat.helpers import drain_network_tap
from douyin_bot.features.comment import helpers as comment_helpers
from douyin_bot.features.comment import publish as comment_publish
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, diag, guards, interact, ledger, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap
from .helpers import (
    CDPClient,
    DEFAULT_DRYRUN_SHOT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_SHARE_TIMEOUT,
    NEGATIVE_SHARE_TOAST_RE,
    POPOVER_OPEN_TIMEOUT,
    POSITIVE_SHARE_TOAST_RE,
    SEND_ENV_FILE,
    STATE_DB,
    TRIGGER_MIN_SIZE,
    ShareNetworkCapture,
    _maybe_reexec_with_lock,
    call_js_fn,
    check_recipient_whitelist,
    classify_share_outcome,
    ensure_chat_tab,
    extract_aweme_id,
    get_chat_tab,
    get_work_tab,
    is_chat_url,
    normalize_recipient_name,
    park_work_and_refocus_chat,
    parse_target,
    resolve_share_ledger_key,
    select_share_recipient_candidate,
    validate_share_note,
)
from .popover import (
    capture_share_toast,
    close_share_popover,
    is_share_popover_open,
    locate_and_prepare_share_trigger,
    maybe_handle_secondary_share_modal,
    open_share_popover_via_hover,
    read_share_button_post_state,
    search_recipient_in_popover,
    tag_and_prepare_recipient_share_button,
)

_SHARE_TRIGGER_READY_JS = """(function(args) {
  "use strict";
  const minSz = Number((args && args.min_size) || 16);
  const nodes = Array.from(document.querySelectorAll('[data-e2e="video-share-icon-container"], [data-e2e="video-player-share"]'));
  return nodes.some(el => {
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) return false;
    const r = el.getBoundingClientRect();
    return r.width >= minSz && r.height >= minSz;
  });
})"""

_SELF_HEAL_SCROLL_UP_JS = """(function(args) {
  "use strict";
  const overflow = Number((args && args.overflow) || 100);
  const sc = document.querySelector(".parent-route-container.route-scroll-container");
  const delta = -(overflow + 24.0);
  if (sc && sc.scrollHeight > sc.clientHeight + 4) {
    sc.scrollTop = Math.max(0, sc.scrollTop + delta);
  } else {
    window.scrollBy(0, delta);
  }
  return true;
})"""


def send_share_note_via_chat_tab(
    chat_name: str,
    note_text: str,
    aweme_id: str,
    task_id: str,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Dict[str, Any]:
    """
    Option A follow-up: after a share card is CONFIRMED on the work Tab, send --note as a
    follow-up text message to the same whitelisted recipient on the dedicated /chat Tab.
    Protected by its own 5-state idempotent ledger row (action_type='share_note') and
    the Phase 2 chat_send write safety guard (cooldown + chat fuse), using unified
    `features/chat` Slate composer + `evidence.arbitrate_chat_send("text", ...)`.
    """
    clean_chat = normalize_recipient_name(chat_name)
    clean_note = str(note_text or "").strip()
    note_lkey = resolve_share_ledger_key(aweme_id, clean_chat)
    if not clean_note or not clean_chat:
        return {
            "ok": False,
            "sent": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": "empty_note_or_chat",
        }

    # 1. Independent 5-state idempotent ledger check for share_note (never double-send)
    ledger.init_schema(db_path)
    existing = ledger.get_action(task_id, note_lkey, "share_note", db_path=db_path)
    if existing:
        st = existing.get("status")
        if st == ledger.STATUS_CONFIRMED:
            return {
                "ok": True,
                "already_confirmed": True,
                "sent": False,
                "verified": True,
                "note_applied": True,
                "note_via": "chat_followup",
                "note_reason": "already_confirmed_in_ledger",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": ledger.STATUS_CONFIRMED,
            }
        if st in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": f"note_ledger_blocked:{st}",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": st,
            }

    # 2. Phase 2 safety guard for chat_send (cooldown + chat write fuse)
    guard = guards.evaluate_write_safety_guards(
        "chat_send",
        cdp=None,
        check_account=False,
        db_path=db_path,
        send_env_file=send_env_file,
    )
    if not guard.get("ok"):
        return {
            "ok": False,
            "sent": False,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_blocked:{guard.get('error') or 'guard'}",
            "blocked_by": guard.get("blocked_by", []),
            "safety_guards": guard,
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
        }

    # 3. Connect to dedicated hydrated /chat Tab (strict dual-tab isolation)
    claimed_note = False
    enter_dispatched = False
    chat_cdp: Optional[Any] = None
    try:
        ensure_info = ensure_chat_tab(wait_hydrated=True, timeout=12.0)
        if not ensure_info.get("ok"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": ensure_info.get("error") or "ensure_chat_tab_failed",
                "ensure_chat": ensure_info,
            }
        chat_tab = get_chat_tab(create_if_missing=False)
        chat_cdp = CDPClient(
            chat_tab["webSocketDebuggerUrl"],
            timeout=15.0,
            role="chat",
            target_id=chat_tab.get("id", ""),
            tab_url=chat_tab.get("url", ""),
        )
        chat_cdp.bring_to_front()
        time.sleep(0.10)

        chat_safety = safety.check_safety(chat_cdp)
        if chat_safety.get("captcha_detected") or chat_safety.get("login_expired"):
            reason = "chat_captcha_detected" if chat_safety.get("captcha_detected") else "chat_login_expired"
            db.log_safety_pause(f"share_note_{reason}", f"aweme={aweme_id} to={clean_chat}", db_path=db_path)
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": reason,
                "pause_for_human": True,
                "safety": chat_safety,
            }
        cur_chat_url = chat_safety.get("url") or str(chat_cdp.eval_js("location.href") or "")
        if not is_chat_url(cur_chat_url):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": f"chat_tab_not_on_chat_url:{cur_chat_url[:80]}",
            }

        opened = chat_feat.ensure_conversation_open(chat_cdp, clean_chat)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(
                chat_cdp, "share_note_open_chat_failed", hint={"chat": clean_chat, "aweme_id": aweme_id}
            )
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": opened.get("error") or "chat_open_failed",
                "chat_open": opened,
                **d,
            }

        focus_pre = focus_chat_input(chat_cdp, click=True, move_caret_end=True)
        if not focus_pre.get("found"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_not_found",
            }
        if not focus_pre.get("focused"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_focus_failed",
            }

        # 4. Atomic ledger claim -> SENDING right before typing/submitting
        claim_note = ledger.claim(
            task_id,
            note_lkey,
            "share_note",
            detail=f"note_to:{clean_chat[:40]}",
            allow_retry_failed=True,
            max_attempts=2,
            db_path=db_path,
        )
        if not claim_note.get("can_send"):
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "note_ledger_claim_rejected",
                "claim": claim_note,
            }
        claimed_note = True

        baseline = _snapshot_chat_baseline(chat_cdp)
        time.sleep(random.uniform(0.30, 0.65))
        chat_cdp.call("Input.insertText", {"text": clean_note})
        time.sleep(min(1.8, 0.30 + len(clean_note) * 0.025) + random.uniform(0.10, 0.30))

        focus_send = focus_chat_input(chat_cdp, click=False, move_caret_end=True)
        if not focus_send.get("focused"):
            try:
                clear_chat_composer(chat_cdp)
            except Exception:
                pass
            ledger.mark(
                task_id, note_lkey, "share_note", ledger.STATUS_FAILED_DEFINITE,
                detail="chat_input_lost_focus_before_send", db_path=db_path,
            )
            return {
                "ok": False,
                "sent": False,
                "verified": False,
                "note_applied": False,
                "note_via": "chat_followup",
                "note_reason": "chat_input_lost_focus_before_send",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": ledger.STATUS_FAILED_DEFINITE,
            }

        tap = CDPNetworkTap(
            routes={"im_send": endpoints.IM_SEND_RE},
            submit_routes=("im_send",),
            immediate_fetch=True,
        )
        try:
            tap.enable(chat_cdp)
            if hasattr(chat_cdp, "events") and isinstance(chat_cdp.events, list):
                chat_cdp.events.clear()
        except Exception:
            pass

        enter_dispatched = True
        chat_cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        time.sleep(0.05)
        chat_cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        chat_cdp.pump_events(2.0)
        drain_network_tap(tap, chat_cdp)

        send_xhrs_summary, arb_xhrs = _extract_im_xhrs_from_tap(tap)
        comp_state = read_chat_composer_state(chat_cdp)
        composer_cleared = bool(comp_state.get("composer_cleared"))
        after_snap = _snapshot_chat_baseline(chat_cdp)
        toast = capture_share_toast(chat_cdp)
        arb = evidence.arbitrate_chat_send(
            "text",
            baseline,
            after_snap,
            composer_cleared=composer_cleared,
            send_xhrs=arb_xhrs,
            toast_text=toast,
        )

        try:
            focus_chat_input(chat_cdp, click=True, move_caret_end=True)
        except Exception:
            pass

        try:
            with db.open_db(db_path) as con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS send_log ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_name TEXT, "
                    "sent_at TEXT DEFAULT CURRENT_TIMESTAMP)"
                )
                con.execute("INSERT INTO send_log(chat_name) VALUES(?)", (clean_chat,))
        except Exception:
            pass
        try:
            guards.record_write_fuse_event("chat_send", target_key=clean_chat, db_path=db_path)
        except Exception:
            pass

        if arb.get("ok"):
            ledger.mark(
                task_id, note_lkey, "share_note", ledger.STATUS_CONFIRMED,
                cid=arb.get("msg_id") or None,
                detail="sent_via_chat_followup", db_path=db_path,
            )
            guards.reset_cooldown_streak_on_success(db_path=db_path)
            db.log_event(
                "INFO",
                "share_note_confirmed",
                f"task={task_id} target={note_lkey} xhr={len(send_xhrs_summary)}",
                db_path=db_path,
            )
            return {
                "ok": True,
                "sent": True,
                "verified": True,
                "note_applied": True,
                "note_via": "chat_followup",
                "note_reason": "sent_via_chat_followup",
                "ledger_target": note_lkey,
                "ledger_action_type": "share_note",
                "ledger_status": ledger.STATUS_CONFIRMED,
                "chat": clean_chat,
                "found_via": opened.get("found_via"),
                "chat_tab_created": bool(ensure_info.get("created", False)),
                "composer_cleared": composer_cleared,
                "send_xhrs": send_xhrs_summary[:8],
            }

        rate_limited = False
        cooldown_info = None
        if toast and safety.RATE_LIMIT_MSG_RE.search(toast):
            rate_limited = True
            try:
                cooldown_info = guards.record_rate_limit_cooldown(f"share_note:{toast}", db_path=db_path)
            except Exception:
                pass
        final_st = str(arb.get("ledger_status") or ledger.STATUS_UNKNOWN_NEED_AUDIT)
        if final_st not in (ledger.STATUS_FAILED_DEFINITE, ledger.STATUS_UNKNOWN_NEED_AUDIT):
            final_st = ledger.STATUS_UNKNOWN_NEED_AUDIT
        pause_for_human = bool(arb.get("exit_code") == EXIT_CAPTCHA_OR_AUTH)
        if pause_for_human:
            db.log_safety_pause(f"share_note_{arb.get('reason', 'captcha')}", f"aweme={aweme_id} to={clean_chat}", db_path=db_path)
        ledger.mark(
            task_id, note_lkey, "share_note", final_st,
            detail=str(arb.get("detail") or "chat_followup_unverified")[:500], db_path=db_path,
        )
        db.log_event(
            "WARN",
            f"share_note_{final_st.lower()}",
            f"task={task_id} target={note_lkey} xhr={len(send_xhrs_summary)}",
            db_path=db_path,
        )
        return {
            "ok": False,
            "sent": True,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": str(arb.get("reason") or "chat_followup_unverified"),
            "pause_for_human": pause_for_human,
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
            "ledger_status": final_st,
            "chat": clean_chat,
            "found_via": opened.get("found_via"),
            "composer_cleared": composer_cleared,
            "send_xhrs": send_xhrs_summary[:8],
            "toast_text": toast,
            "rate_limited": rate_limited,
            **({"cooldown": cooldown_info} if cooldown_info else {}),
        }
    except Exception as exc:
        if claimed_note:
            try:
                ledger.mark(
                    task_id,
                    note_lkey,
                    "share_note",
                    ledger.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else ledger.STATUS_FAILED_DEFINITE,
                    detail=f"exception:{repr(exc)[:180]}",
                    db_path=db_path,
                )
            except Exception:
                pass
        return {
            "ok": False,
            "sent": enter_dispatched,
            "verified": False,
            "note_applied": False,
            "note_via": "chat_followup",
            "note_reason": f"chat_followup_exception:{repr(exc)[:140]}",
            "error": repr(exc)[:200],
            "ledger_target": note_lkey,
            "ledger_action_type": "share_note",
            "ledger_status": (
                ledger.STATUS_UNKNOWN_NEED_AUDIT if enter_dispatched else ledger.STATUS_FAILED_DEFINITE
            ) if claimed_note else None,
        }
    finally:
        if chat_cdp is not None:
            chat_cdp.close()


# ---------------------------------------------------------------------------
# Main Share Workflow
# ---------------------------------------------------------------------------

def _resolve_target_arg(args: argparse.Namespace) -> str:
    pos_target = getattr(args, "target_pos", None)
    opt_target = getattr(args, "target_opt", None)
    if pos_target and opt_target:
        raise ValueError("duplicate_target_arg:use_either_positional_or_--target")
    target = opt_target if opt_target is not None else (pos_target or "")
    if not target:
        raise ValueError("missing_target")
    return target


def run_share(
    args: argparse.Namespace,
    db_path: Path = STATE_DB,
    send_env_file: Path = SEND_ENV_FILE,
) -> Tuple[Dict[str, Any], int]:
    t0 = time.time()

    # 1. Static argument & safety validation (before lock / browser)
    try:
        raw_target = _resolve_target_arg(args)
        target_url, expected_id, _type_hint = parse_target(raw_target, args.type)
    except ValueError as e:
        return {"ok": False, "action": "share", "error": str(e), "sent": False}, EXIT_INVALID_ARG

    to_raw = (getattr(args, "to", None) or "").strip()
    to_norm = normalize_recipient_name(to_raw)
    if not to_norm:
        return {
            "ok": False,
            "action": "share",
            "error": "missing_--to_recipient",
            "sent": False,
        }, EXIT_INVALID_ARG

    note_text = getattr(args, "note", None) or ""
    note_ok, note_err = validate_share_note(note_text, send_env_file=send_env_file)
    if not note_ok:
        return {
            "ok": False,
            "action": "share",
            "error": note_err,
            "sent": False,
        }, EXIT_INVALID_ARG

    if args.max_attempts < 1 or args.max_attempts > 5:
        return {
            "ok": False,
            "action": "share",
            "error": f"invalid_max_attempts:{args.max_attempts}",
            "sent": False,
        }, EXIT_INVALID_ARG

    want_send = bool(getattr(args, "send", False))
    task_id = (getattr(args, "task_id", None) or "").strip()
    if want_send and not task_id:
        return {
            "ok": False,
            "action": "share",
            "error": "missing_--task-id_required_for_--send",
            "sent": False,
        }, EXIT_INVALID_ARG

    # 2. Pre-browser Safety Gates (strict on --send, informational only on dry-run)
    blocked_by: List[str] = []
    if not want_send:
        blocked_by.append("--dry-run" if getattr(args, "dry_run", False) else "dry_run_default_missing_--send")

    allow_send_env = config.is_send_allowed(send_env_file)
    if not allow_send_env:
        blocked_by.append("send.env_SEESTARS_ALLOW_SEND!=1")
    if want_send and not allow_send_env:
        return {
            "ok": False,
            "action": "share",
            "dry_run": True,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_send_env",
            "blocked_by": ["send.env_SEESTARS_ALLOW_SEND!=1"],
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_BLOCKED_GATE

    whitelist_info = check_recipient_whitelist(to_norm, db_path=db_path)
    if not whitelist_info["allowed"]:
        blocked_by.append(f"chat_not_in_whitelist:{to_norm}")
    if want_send and not whitelist_info["allowed"]:
        return {
            "ok": False,
            "action": "share",
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "blocked_by_whitelist",
            "blocked_by": [f"chat_not_in_whitelist:{to_norm}"],
            "whitelist": whitelist_info,
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_BLOCKED_GATE

    real_send = bool(want_send and allow_send_env and whitelist_info["allowed"])

    fsm_state = db.db_get_state("fsm_state", "IDLE", db_path=db_path)
    if real_send and fsm_state == "PAUSED_FOR_HUMAN":
        return {
            "ok": False,
            "action": "share",
            "dry_run": False,
            "clicked": False,
            "sent": False,
            "error": "fsm_paused_for_human",
            "fsm_state": fsm_state,
            "aweme_id": expected_id,
            "to": to_norm,
            "task_id": task_id,
            "ms": round((time.time() - t0) * 1000, 1),
        }, EXIT_CAPTCHA_OR_AUTH

    if real_send:
        early_guard = guards.evaluate_write_safety_guards(
            "share",
            cdp=None,
            check_account=False,
            db_path=db_path,
            send_env_file=send_env_file,
        )
        if not early_guard["ok"]:
            return {
                "ok": False,
                "action": "share",
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": early_guard["error"],
                "blocked_by": early_guard["blocked_by"],
                "safety_guards": early_guard,
                "aweme_id": expected_id,
                "to": to_norm,
                "task_id": task_id,
                "ms": round((time.time() - t0) * 1000, 1),
            }, EXIT_BLOCKED_GATE

    # 3. Early ledger pre-check when both task_id & expected_id are known
    ledger_precheck: Optional[Dict[str, Any]] = None
    ledger_target_key = resolve_share_ledger_key(expected_id, to_norm) if expected_id else ""
    if task_id and expected_id:
        if real_send:
            ledger.init_schema(db_path)
        existing_row = (
            ledger.get_action(task_id, ledger_target_key, "share", db_path=db_path)
            if Path(db_path).exists()
            else None
        )
        ledger_precheck = comment_helpers.evaluate_ledger_precheck(
            existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
        )
        if real_send:
            if ledger_precheck["action"] == "skip_confirmed":
                return {
                    "ok": True,
                    "action": "share",
                    "dry_run": False,
                    "skipped": True,
                    "already_confirmed": True,
                    "clicked": False,
                    "sent": False,
                    "aweme_id": expected_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": "share",
                    "ledger_status": ledger.STATUS_CONFIRMED,
                    "ledger_precheck": ledger_precheck,
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_OK
            if ledger_precheck["action"] == "block":
                return {
                    "ok": False,
                    "action": "share",
                    "dry_run": False,
                    "clicked": False,
                    "sent": False,
                    "error": "blocked_by_ledger_state",
                    "aweme_id": expected_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                    "ledger_action_type": "share",
                    "ledger_precheck": ledger_precheck,
                    "hint": "SENDING/UNKNOWN_NEED_AUDIT never auto-retries; pass --audit-retry only after auditing /chat.",
                    "ms": round((time.time() - t0) * 1000, 1),
                }, EXIT_BLOCKED_GATE

    # 4. Connect to work Tab and execute browser workflow (strict dual-Tab isolation)
    work_tab = get_work_tab()
    if is_chat_url(work_tab.get("url", "")):
        raise RuntimeError("Safety abort: get_work_tab() returned a /chat tab")

    cdp = CDPClient(work_tab["webSocketDebuggerUrl"], role="work", target_id=work_tab.get("id", ""))
    net = ShareNetworkCapture()
    budget = comment_helpers.ActionBudget(
        timeout_s=float(getattr(args, "timeout", DEFAULT_SHARE_TIMEOUT)),
        heartbeat_s=float(getattr(args, "heartbeat", DEFAULT_HEARTBEAT_INTERVAL)),
    )
    park_info: Dict[str, Any] = {"parked": False, "skipped": bool(getattr(args, "no_park", False))}
    popover_opened = False
    popover_closed_already = False
    tags_cleared = False
    work_parked_already = False
    work_cdp_closed = False
    claimed_row = False
    click_dispatched = False
    trigger_nonce: Optional[str] = None
    btn_nonce: Optional[str] = None
    aweme_id = expected_id or ""
    result_payload: Dict[str, Any] = {"ok": False, "action": "share", "error": "uninitialized"}
    result_code: int = EXIT_RUNTIME_ERR

    def _set_result(payload: Dict[str, Any], code: int) -> None:
        nonlocal result_payload, result_code
        payload["action"] = "share"
        payload["ms"] = round((time.time() - t0) * 1000, 1)
        payload["tab_role"] = "work"
        payload["target_id"] = cdp.target_id
        payload["fsm_state_initial"] = fsm_state
        result_payload = payload
        result_code = code

    try:
        cdp.call("Network.enable", config.NETWORK_ENABLE_PARAMS)
        cdp.bring_to_front()
        try:
            cdp.pause_media()
        except Exception:
            pass

        reuse_loaded = False
        if getattr(args, "reuse_if_loaded", False) and expected_id:
            try:
                cur_tab_url = str(cdp.eval_js("location.href", timeout=4.0) or "")
                if extract_aweme_id(cur_tab_url) == expected_id:
                    reuse_loaded = True
            except Exception:
                reuse_loaded = False

        if hasattr(cdp, "events") and isinstance(cdp.events, list):
            cdp.events.clear()
        if not reuse_loaded:
            cdp.call("Page.navigate", {"url": target_url}, timeout=20.0)

        hydrate_dl = time.time() + 15.0
        while time.time() < hydrate_dl and not budget.expired():
            budget.beat("share_hydrate", f"target={aweme_id or raw_target} to={to_norm}")
            cdp.pump_events(0.25)
            net.drain(cdp)
            try:
                ready = call_js_fn(cdp, _SHARE_TRIGGER_READY_JS, args={"min_size": TRIGGER_MIN_SIZE}, timeout=4.0)
            except RuntimeError as exc:
                if cdp_rt.is_transient_nav_error(exc):
                    time.sleep(0.30)
                    continue
                raise
            if ready:
                break
            if time.time() - t0 > 3.0:
                try:
                    early = safety.check_safety(cdp)
                    if early["captcha_detected"] or early["login_expired"] or early["unavailable"]:
                        break
                except RuntimeError as exc:
                    if cdp_rt.is_transient_nav_error(exc):
                        time.sleep(0.30)
                        continue
                    raise

        time.sleep(0.45)
        net.collect(cdp)

        # 5. Safety check (captcha / login / unavailable)
        page_safety: Dict[str, Any] = {}
        for _attempt in range(4):
            try:
                page_safety = safety.check_safety(cdp)
                break
            except RuntimeError as exc:
                if cdp_rt.is_transient_nav_error(exc) and _attempt < 3:
                    time.sleep(0.45)
                    cdp.pump_events(0.20)
                    net.collect(cdp)
                    continue
                raise

        if page_safety["captcha_detected"] or page_safety["login_expired"]:
            reason = "captcha_detected" if page_safety["captcha_detected"] else "login_expired"
            db.log_safety_pause(f"share_{reason}", f"target={raw_target} url={page_safety['url']}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "safety": page_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        if page_safety["unavailable"]:
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "work_unavailable",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "url": page_safety["url"],
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 6. URL drift check & short-URL aweme_id resolution
        cur_url = page_safety["url"] or str(cdp.eval_js("location.href") or "")
        if is_chat_url(cur_url):
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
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
            ledger_target_key = resolve_share_ledger_key(aweme_id, to_norm)
            if task_id:
                if real_send:
                    ledger.init_schema(db_path)
                existing_row = (
                    ledger.get_action(task_id, ledger_target_key, "share", db_path=db_path)
                    if Path(db_path).exists()
                    else None
                )
                ledger_precheck = comment_helpers.evaluate_ledger_precheck(
                    existing_row, max_attempts=args.max_attempts, audit_retry=bool(args.audit_retry)
                )
                if real_send:
                    if ledger_precheck["action"] == "skip_confirmed":
                        _set_result({
                            "ok": True,
                            "dry_run": False,
                            "skipped": True,
                            "already_confirmed": True,
                            "clicked": False,
                            "sent": False,
                            "aweme_id": aweme_id,
                            "to": to_norm,
                            "task_id": task_id,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": "share",
                            "ledger_status": ledger.STATUS_CONFIRMED,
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
                            "to": to_norm,
                            "task_id": task_id,
                            "ledger_target": ledger_target_key,
                            "ledger_action_type": "share",
                            "ledger_precheck": ledger_precheck,
                        }, EXIT_BLOCKED_GATE)
                        return result_payload, result_code

        # Full Phase 2 safety guards BEFORE any hover/click on real --send
        if real_send:
            write_guard = guards.evaluate_write_safety_guards(
                "share",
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
                    "to": to_norm,
                    "task_id": task_id,
                    "ledger_target": ledger_target_key,
                }, EXIT_BLOCKED_GATE)
                return result_payload, result_code

        # 7. Pause playback & detect page type
        playback = safety.stop_playback(cdp)
        page_type = comment_publish.detect_page_type(cdp, detail_info=net.get_detail_for_aweme(aweme_id))

        # 8. Locate & safely position share trigger (upward-opening clipping guard!)
        trigger_loc = locate_and_prepare_share_trigger(cdp, page_type=page_type, expected_aweme_id=aweme_id)
        if not trigger_loc.get("found"):
            d = diag.capture_failure_diag(
                cdp, "share_trigger_not_found", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_trigger_not_found",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "url": cur_url,
                "trigger_locate": trigger_loc,
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code
        trigger_nonce = trigger_loc.get("target_nonce")

        trig_occ = trigger_loc.get("occlusion") or {}
        if not trig_occ.get("ok"):
            occ_safety = safety.check_safety(cdp)
            if trig_occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if trig_occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                db.log_safety_pause(f"share_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "trigger_locate": trigger_loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            d = diag.capture_failure_diag(
                cdp, "share_trigger_occluded",
                hint={"aweme_id": aweme_id, "page_type": page_type, "hit_tag": trig_occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_trigger_occluded",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "trigger_locate": trigger_loc,
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 9. Open Share Popover via Hover (with self-healing upward clipping recovery if top < 0)
        pop_open = open_share_popover_via_hover(cdp, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=budget)
        popover_opened = bool(pop_open.get("open"))
        if not popover_opened:
            pop_safety = safety.check_safety(cdp)
            if pop_safety["captcha_detected"] or pop_safety["login_expired"]:
                reason = "captcha_detected" if pop_safety["captcha_detected"] else "login_expired"
                db.log_safety_pause(f"share_hover_{reason}", f"aweme={aweme_id}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "safety": pop_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            d = diag.capture_failure_diag(
                cdp, "share_popover_not_mounted", hint={"aweme_id": aweme_id, "page_type": page_type}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_popover_not_mounted",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "trigger_locate": trigger_loc,
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        if (pop_open.get("clipping") or {}).get("clipped_top") and page_type != "note":
            overflow = float((pop_open.get("clipping") or {}).get("top_overflow_px") or 100.0)
            close_share_popover(cdp, timeout=1.0)
            popover_opened = False
            call_js_fn(cdp, _SELF_HEAL_SCROLL_UP_JS, args={"overflow": overflow}, timeout=4.0)
            time.sleep(0.25)
            interact.clear_element_tag(cdp, trigger_nonce)
            trigger_nonce = None
            trigger_loc = locate_and_prepare_share_trigger(cdp, page_type=page_type, expected_aweme_id=aweme_id)
            if trigger_loc.get("found"):
                trigger_nonce = trigger_loc.get("target_nonce")
                pop_open = open_share_popover_via_hover(cdp, net, trigger_loc, timeout=POPOVER_OPEN_TIMEOUT, budget=budget)
                popover_opened = bool(pop_open.get("open"))
            if not popover_opened:
                d = diag.capture_failure_diag(
                    cdp, "share_popover_not_mounted_after_reposition", hint={"aweme_id": aweme_id, "page_type": page_type}
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": "share_popover_not_mounted",
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "page_type": page_type,
                    "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"},
                    **d,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code

        popover_snap = pop_open.get("snapshot") or {}

        # 10. Lookup recipient in currently rendered rows, else search in popover input
        found_via = "initial_list"
        match_res = select_share_recipient_candidate(popover_snap.get("rows") or [], to_norm)
        exact_ambiguous = bool(match_res.get("ambiguous") and match_res.get("match_type") is not None)
        if not match_res.get("found") and not exact_ambiguous:
            found_via = "search"
            search_res = search_recipient_in_popover(cdp, net, to_norm, timeout=2.5)
            if not search_res.get("ok"):
                d = diag.capture_failure_diag(
                    cdp, "share_search_failed",
                    hint={"aweme_id": aweme_id, "to": to_norm, "err": search_res.get("error", "")},
                )
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": search_res.get("error") or "share_search_failed",
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "page_type": page_type,
                    "popover_clipping": pop_open.get("clipping"),
                    "search": search_res,
                    **d,
                }, EXIT_FAILED_DEFINITE)
                return result_payload, result_code
            popover_snap = search_res.get("snapshot") or popover_snap
            match_res = search_res.get("match") or match_res

        if not match_res.get("found"):
            err_name = "ambiguous_recipient" if match_res.get("ambiguous") else "recipient_not_found"
            d = diag.capture_failure_diag(
                cdp, err_name,
                hint={"aweme_id": aweme_id, "to": to_norm, "candidates": match_res.get("candidates", [])[:4]},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": err_name,
                "reason": match_res.get("reason"),
                "candidates": match_res.get("candidates", []),
                "found_via": found_via,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "page_type": page_type,
                "popover_clipping": pop_open.get("clipping"),
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        matched_row = match_res["matched"]
        recipient_summary = {
            "name": matched_row.get("name"),
            "match_type": match_res.get("match_type"),
            "found_via": found_via,
            "is_group": matched_row.get("is_group"),
            "button_text": matched_row.get("button_text"),
            "already_shared": bool(matched_row.get("already_shared")),
        }

        # 11. Tag recipient's '分享' button & verify rect + strict occlusion
        btn_loc = tag_and_prepare_recipient_share_button(cdp, matched_row)
        if not btn_loc.get("found"):
            d = diag.capture_failure_diag(
                cdp, "share_button_not_found", hint={"aweme_id": aweme_id, "to": to_norm}
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_button_not_found",
                "reason": btn_loc.get("reason"),
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "recipient": recipient_summary,
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code
        btn_nonce = btn_loc.get("target_nonce")

        btn_occ = btn_loc.get("occlusion") or {}
        if not btn_occ.get("ok"):
            occ_safety = safety.check_safety(cdp)
            if btn_occ.get("hit_is_login_or_captcha") or occ_safety["captcha_detected"] or occ_safety["login_expired"]:
                reason = (
                    "occluded_by_login_or_captcha_refused"
                    if btn_occ.get("hit_is_login_or_captcha")
                    else ("captcha_detected" if occ_safety["captcha_detected"] else "login_expired")
                )
                db.log_safety_pause(f"share_btn_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=db_path)
                _set_result({
                    "ok": False,
                    "dry_run": not real_send,
                    "clicked": False,
                    "sent": False,
                    "error": reason,
                    "aweme_id": aweme_id,
                    "to": to_norm,
                    "task_id": task_id,
                    "recipient": recipient_summary,
                    "button_locate": btn_loc,
                    "safety": occ_safety,
                }, EXIT_CAPTCHA_OR_AUTH)
                return result_payload, result_code

            d = diag.capture_failure_diag(
                cdp, "share_button_occluded",
                hint={"aweme_id": aweme_id, "to": to_norm, "hit_tag": btn_occ.get("hit_tag", "")},
            )
            _set_result({
                "ok": False,
                "dry_run": not real_send,
                "clicked": False,
                "sent": False,
                "error": "share_button_occluded",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "recipient": recipient_summary,
                "button_locate": btn_loc,
                **d,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 12. DRY-RUN EXIT BOUNDARY (ZERO send clicks, ZERO ledger write!)
        if not real_send:
            shot_info = None
            shot_arg = getattr(args, "screenshot", DEFAULT_DRYRUN_SHOT)
            if shot_arg and str(shot_arg).lower() != "none":
                cdp.bring_to_front()
                time.sleep(0.08)
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)

            close_info = close_share_popover(cdp)
            popover_closed_already = True
            has_note_input = bool(popover_snap.get("has_note_input"))
            if not note_text:
                note_via = None
                note_reason = "no_note_provided"
            elif has_note_input:
                note_via = "share_modal"
                note_reason = "dry_run_not_sent"
            else:
                note_via = "chat_followup"
                note_reason = "dry_run_would_send_via_chat_followup"
            cur_url_end = str(cdp.eval_js("location.href") or "")
            _set_result({
                "ok": True,
                "dry_run": True,
                "sent": False,
                "clicked": False,
                "would_click": not bool(btn_loc.get("already_shared")),
                "blocked_by": blocked_by,
                "whitelist": whitelist_info,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key or resolve_share_ledger_key(aweme_id, to_norm),
                "ledger_action_type": "share",
                "ledger_precheck": ledger_precheck,
                "page_type": page_type,
                "url": cur_url_end,
                "drifted": extract_aweme_id(cur_url_end) != aweme_id,
                "playback": playback,
                "trigger_locate": {k: v for k, v in trigger_loc.items() if k != "target_nonce"},
                "popover": {
                    "open": True,
                    "clipping": pop_open.get("clipping"),
                    "spotlight_xhr_captured": pop_open.get("spotlight_xhr_captured"),
                    "has_note_input": has_note_input,
                    "row_count": popover_snap.get("row_count", 0),
                    "closed": bool(close_info["closed"]),
                },
                "popover_closed": bool(close_info["closed"]),
                "recipient": recipient_summary,
                "button_locate": {k: v for k, v in btn_loc.items() if k != "target_nonce"},
                "note_requested": note_text or None,
                "note_applied": False,
                "note_via": note_via,
                "note_reason": note_reason,
                "screenshot": shot_info,
            }, EXIT_OK)
            return result_payload, result_code

        # 13. REAL SEND PATH
        if btn_loc.get("already_shared"):
            ledger.mark(
                task_id,
                ledger_target_key,
                "share",
                ledger.STATUS_CONFIRMED,
                detail="already_shared_in_popover",
                upsert=True,
                db_path=db_path,
            )
            close_info = close_share_popover(cdp)
            popover_closed_already = True
            _set_result({
                "ok": True,
                "dry_run": False,
                "status": "already",
                "already": True,
                "clicked": False,
                "sent": False,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "ledger_action_type": "share",
                "ledger_status": ledger.STATUS_CONFIRMED,
                "recipient": recipient_summary,
                "popover_closed": close_info["closed"],
            }, EXIT_OK)
            return result_payload, result_code

        if ledger_precheck and ledger_precheck["action"] == "audit_then_release":
            ledger.release_for_retry_after_audit(
                task_id,
                ledger_target_key,
                "share",
                audit_detail="explicit_audit_retry_row_not_shared",
                db_path=db_path,
            )

        claim_res = ledger.claim(
            task_id,
            ledger_target_key,
            "share",
            detail=f"sharing_to:{to_norm[:40]}",
            allow_retry_failed=True,
            max_attempts=args.max_attempts,
            db_path=db_path,
        )
        if not claim_res.get("can_send"):
            close_info = close_share_popover(cdp)
            popover_closed_already = True
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "ledger_claim_rejected",
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "popover_closed": bool(close_info["closed"]),
                "claim": claim_res,
            }, EXIT_BLOCKED_GATE)
            return result_payload, result_code
        claimed_row = True

        time.sleep(random.uniform(0.25, 0.55))

        pre_safety = safety.check_safety(cdp)
        if pre_safety["captcha_detected"] or pre_safety["login_expired"]:
            reason = "captcha_before_click" if pre_safety["captcha_detected"] else "login_expired_before_click"
            ledger.mark(task_id, ledger_target_key, "share", ledger.STATUS_FAILED_DEFINITE, detail=reason, db_path=db_path)
            db.log_safety_pause(f"share_{reason}", f"aweme={aweme_id} to={to_norm}", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": reason,
                "aweme_id": aweme_id,
                "to": to_norm,
                "task_id": task_id,
                "ledger_target": ledger_target_key,
                "claim": claim_res,
                "safety": pre_safety,
            }, EXIT_CAPTCHA_OR_AUTH)
            return result_payload, result_code

        cur_url_pre = pre_safety["url"] or str(cdp.eval_js("location.href") or "")
        if extract_aweme_id(cur_url_pre) != aweme_id:
            ledger.mark(task_id, ledger_target_key, "share", ledger.STATUS_FAILED_DEFINITE, detail="drifted_before_click", db_path=db_path)
            _set_result({
                "ok": False,
                "dry_run": False,
                "clicked": False,
                "sent": False,
                "error": "url_aweme_id_drifted",
                "drifted": True,
                "expected_aweme_id": aweme_id,
                "actual_aweme_id": extract_aweme_id(cur_url_pre),
                "url": cur_url_pre,
                "claim": claim_res,
            }, EXIT_FAILED_DEFINITE)
            return result_payload, result_code

        # 13D. Arm Network capture & perform SINGLE click on recipient's '分享' button
        if hasattr(cdp, "events") and isinstance(cdp.events, list):
            cdp.events.clear()
        net.reset_send()
        cdp.bring_to_front()
        time.sleep(0.05)
        click_dispatched = True
        bpt = btn_loc["click_point"]
        btn_data_userid = str(
            btn_loc.get("data_userid")
            or matched_row.get("data_userid")
            or matched_row.get("uid")
            or ""
        ).strip()
        matched_name = str(matched_row.get("name") or to_norm)
        click_ts = time.time()
        cdp.human_click(bpt["x"], bpt["y"])

        # 13E. Double-verification wait loop
        modal_checked = False
        modal_info: Dict[str, Any] = {
            "modal_found": False,
            "note_applied": False,
            "note_reason": "popover_has_no_note_input" if note_text else "no_note_provided",
            "confirm_clicked": False,
        }
        send_res: Optional[Dict[str, Any]] = None
        toast_text = ""
        dom_flipped = False
        btn_post_state: Dict[str, Any] = {}
        wait_dl = time.time() + budget.cap_timeout(5.0, floor_s=1.5)
        got_xhr_ts: Optional[float] = None

        while time.time() < wait_dl:
            cdp.pump_events(0.15)
            net.collect(cdp, include_unfinished_send=(time.time() > wait_dl - 1.0))
            latest = net.pick_best_send_response()
            if latest is not None:
                send_res = latest
                eff_code = send_res.get("effective_status_code")
                http_st = send_res.get("http_status")
                is_reject = (
                    (send_res.get("parse_ok") and eff_code is not None and eff_code != 0)
                    or (isinstance(http_st, int) and 400 <= http_st < 500)
                )
                if is_reject:
                    time.sleep(0.30)
                    toast_text = capture_share_toast(cdp) or toast_text
                    break
                if http_st == 200 and (eff_code == 0 or send_res.get("binary_ok") or send_res.get("body_evicted_binary")):
                    if got_xhr_ts is None:
                        got_xhr_ts = time.time()

            btn_post_state = read_share_button_post_state(
                cdp, btn_nonce or "", data_userid=btn_data_userid, recipient_name=matched_name,
            )
            if btn_post_state.get("flipped"):
                dom_flipped = True

            cur_toast = capture_share_toast(cdp)
            if cur_toast:
                toast_text = cur_toast

            pos_toast = bool(toast_text and POSITIVE_SHARE_TOAST_RE.search(toast_text) and not NEGATIVE_SHARE_TOAST_RE.search(toast_text))
            neg_toast = bool(toast_text and NEGATIVE_SHARE_TOAST_RE.search(toast_text))

            if not modal_checked and not dom_flipped and not pos_toast and send_res is None and (time.time() - click_ts) >= 0.35:
                modal_checked = True
                modal_info = maybe_handle_secondary_share_modal(cdp, note=note_text)

            if send_res and send_res.get("http_status") == 200 and (
                send_res.get("effective_status_code") == 0
                or send_res.get("binary_ok")
                or (send_res.get("body_evicted_binary") and dom_flipped and pos_toast)
            ) and (dom_flipped or pos_toast):
                break
            if got_xhr_ts is not None and (time.time() - got_xhr_ts >= 1.5):
                break
            if neg_toast and send_res is None:
                break
            if dom_flipped and pos_toast and (time.time() > wait_dl - 3.2):
                break

        net.collect(cdp, include_unfinished_send=True)
        best_final = net.pick_best_send_response()
        if best_final is not None:
            send_res = best_final
        if not dom_flipped:
            btn_post_state = read_share_button_post_state(
                cdp, btn_nonce or "", data_userid=btn_data_userid, recipient_name=matched_name,
            )
            dom_flipped = bool(btn_post_state.get("flipped"))
        if not toast_text:
            toast_text = capture_share_toast(cdp)

        post_safety = safety.check_safety(cdp)
        post_url = post_safety["url"] or str(cdp.eval_js("location.href") or "")
        post_drifted = (extract_aweme_id(post_url) != aweme_id)

        outcome = classify_share_outcome(
            send_res=send_res,
            send_failures=net.send_failures,
            dom_flipped=dom_flipped,
            toast_text=toast_text,
            post_captcha=bool(post_safety.get("captcha_detected")),
            post_login_expired=bool(post_safety.get("login_expired")),
            post_drifted=post_drifted,
        )

        ledger.mark(
            task_id,
            ledger_target_key,
            "share",
            outcome["ledger_status"],
            cid=outcome.get("msg_id"),
            detail=outcome["reason"],
            db_path=db_path,
        )
        cooldown_info: Optional[Dict[str, Any]] = None
        if outcome.get("rate_limited"):
            try:
                cooldown_info = guards.record_rate_limit_cooldown(
                    f"share:{outcome.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        if outcome["ledger_status"] == ledger.STATUS_CONFIRMED:
            try:
                guards.record_write_fuse_event("share", target_key=ledger_target_key, db_path=db_path)
            except Exception:
                pass
            if outcome.get("ok"):
                guards.reset_cooldown_streak_on_success(db_path=db_path)

        if outcome["pause_for_human"]:
            db.log_safety_pause(
                f"share_submit_{outcome['reason']}",
                f"target={ledger_target_key} task={task_id}",
                db_path=db_path,
            )
        else:
            db.log_event(
                "INFO",
                f"share_{outcome['ledger_status'].lower()}",
                f"task={task_id} target={ledger_target_key} reason={outcome['reason']}",
                db_path=db_path,
            )

        shot_info = None
        shot_arg = getattr(args, "screenshot", "")
        if shot_arg and shot_arg != DEFAULT_DRYRUN_SHOT and str(shot_arg).lower() != "none":
            try:
                shot_info = cdp.capture_jpeg(Path(shot_arg), quality=75)
            except Exception:
                pass

        close_info = close_share_popover(cdp)
        popover_closed_already = True

        # Option A: if share card is CONFIRMED and --note was requested (not already applied in modal),
        # park & close work Tab FIRST to preserve strict dual-tab isolation & Pi RAM, then follow up on /chat.
        note_applied = bool(modal_info.get("note_applied", False))
        note_via: Optional[str] = "share_modal" if note_applied else None
        note_reason: Optional[str] = modal_info.get("note_reason") if note_applied else ("no_note_provided" if not note_text else None)
        note_followup: Optional[Dict[str, Any]] = None
        final_ok = bool(outcome["ok"])
        final_exit_code = int(outcome["exit_code"])
        final_warning = outcome.get("warning")

        if note_text and not note_applied:
            if outcome["ledger_status"] == ledger.STATUS_CONFIRMED and not outcome["pause_for_human"]:
                for _nonce in (btn_nonce, trigger_nonce):
                    if _nonce:
                        interact.clear_element_tag(cdp, _nonce)
                tags_cleared = True
                if not getattr(args, "no_park", False):
                    try:
                        park_info = park_work_and_refocus_chat(cdp, cdp.target_id, db_path=db_path)
                    except Exception as pe:
                        park_info = {"parked": False, "error": repr(pe)[:160]}
                    work_parked_already = True
                cdp.close()
                work_cdp_closed = True

                note_followup = send_share_note_via_chat_tab(
                    chat_name=to_norm,
                    note_text=note_text,
                    aweme_id=aweme_id,
                    task_id=task_id,
                    db_path=db_path,
                    send_env_file=send_env_file,
                )
                note_applied = bool(note_followup.get("note_applied"))
                note_via = note_followup.get("note_via") or "chat_followup"
                note_reason = note_followup.get("note_reason")
                if note_followup.get("pause_for_human"):
                    final_ok = False
                    final_exit_code = EXIT_CAPTCHA_OR_AUTH
                    final_warning = "share_card_confirmed_but_chat_note_paused_for_human"
                elif not note_applied:
                    final_warning = "share_card_confirmed_but_note_failed"
            else:
                note_via = None
                note_reason = "skipped_share_card_not_confirmed"

        _set_result({
            "ok": final_ok,
            "dry_run": False,
            "status": "shared" if outcome["ledger_status"] == ledger.STATUS_CONFIRMED else outcome["ledger_status"].lower(),
            "clicked": True,
            "sent": True,
            "aweme_id": aweme_id,
            "to": to_norm,
            "task_id": task_id,
            "ledger_target": ledger_target_key,
            "ledger_action_type": "share",
            "ledger_status": outcome["ledger_status"],
            "page_type": page_type,
            "url": post_url,
            "drifted": post_drifted,
            "msg_id": outcome.get("msg_id"),
            "xhr_confirmed": outcome["xhr_confirmed"],
            "dom_flipped": outcome["dom_flipped"],
            "toast_confirmed": outcome["toast_confirmed"],
            "dual_verified": outcome["dual_verified"],
            "rate_limited": bool(outcome.get("rate_limited", False)),
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            **({"warning": final_warning} if final_warning else {}),
            "reason": outcome["reason"],
            "error_code": outcome.get("error_code"),
            "error_category": outcome.get("error_category"),
            "human_message": outcome.get("human_message", ""),
            "retryable": bool(outcome.get("retryable", False)),
            "toast_text": outcome.get("toast_text", ""),
            "note_requested": note_text or None,
            "note_applied": note_applied,
            "note_via": note_via,
            "note_reason": note_reason,
            **({"note_followup": note_followup} if note_followup is not None else {}),
            "secondary_modal": modal_info,
            "recipient": recipient_summary,
            "button_post_state": btn_post_state,
            "popover_closed": close_info["closed"],
            "claim": claim_res,
            "send_xhr": send_res,
            "send_requests": net.send_requests,
            "send_failures": net.send_failures,
            "safety_after": post_safety,
            "screenshot": shot_info,
        }, final_exit_code)
        return result_payload, result_code

    except Exception as e:
        if claimed_row and task_id and ledger_target_key:
            try:
                fallback_status = ledger.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else ledger.STATUS_FAILED_DEFINITE
                ledger.mark(
                    task_id,
                    ledger_target_key,
                    "share",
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
            "to": to_norm,
            "task_id": task_id,
            "ledger_target": ledger_target_key or None,
            "ledger_status": (ledger.STATUS_UNKNOWN_NEED_AUDIT if click_dispatched else ledger.STATUS_FAILED_DEFINITE) if claimed_row else None,
        }, EXIT_UNKNOWN_AUDIT if (claimed_row and click_dispatched) else EXIT_RUNTIME_ERR)
        return result_payload, result_code

    finally:
        if popover_opened and not popover_closed_already and not work_cdp_closed:
            try:
                close_info = close_share_popover(cdp, timeout=1.5)
                result_payload["popover_closed"] = bool(close_info.get("closed"))
            except Exception:
                result_payload["popover_closed"] = False
        if not tags_cleared and not work_cdp_closed:
            for _nonce in (btn_nonce, trigger_nonce):
                if _nonce:
                    interact.clear_element_tag(cdp, _nonce)
        if not work_parked_already and not getattr(args, "no_park", False) and not work_cdp_closed:
            try:
                park_info = park_work_and_refocus_chat(cdp, cdp.target_id, db_path=db_path)
            except Exception as pe:
                park_info = {"parked": False, "error": repr(pe)[:160]}
        result_payload["park"] = park_info
        if not work_cdp_closed:
            cdp.close()


# ---------------------------------------------------------------------------
# CLI Registration (shared by `douyin-ctl.py share` and standalone CLI)
# ---------------------------------------------------------------------------

def add_share_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target_pos", nargs="?", default=None, help="目标作品 aweme_id 或 /video/ /note/ /article/ URL（也可使用 --target）")
    parser.add_argument("--target", dest="target_opt", default=None, help="目标作品 aweme_id 或 URL")
    parser.add_argument("--to", default="", help="目标好友或群聊名称（--send 时必须在 allowed_chats 白名单内）")
    parser.add_argument("--note", default="", help="可选附言（前置敏感词检查；若抖音分享浮层无附言框，卡片 CONFIRMED 后自动切至 /chat Tab 补发附言）")
    parser.add_argument("--task-id", default="", help="幂等账本 task_id（action_type=share；--send 时必填，dry-run 仅只读预检）")
    parser.add_argument("--type", choices=["auto", "note", "video", "article"], default="auto", help="作品页类型提示（默认 auto）")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--send", action="store_true", default=False, help="显式真发（须同时满足 send.env、白名单、账号锁、冷却、熔断与账本门禁）")
    mode_group.add_argument("--dry-run", action="store_true", default=False, help="仅演练悬停浮层与精确匹配收件人，零点击、零写账本（默认行为）")

    parser.add_argument(
        "--audit-retry",
        action="store_true",
        default=False,
        help="显式释放 SENDING/UNKNOWN_NEED_AUDIT 为 FAILED_DEFINITE 并尝试补发（仅在只读审计 /chat 后使用）",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="账本最大尝试次数（默认 2，上限 5）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_SHARE_TIMEOUT, help=f"总超时秒数（默认 {int(DEFAULT_SHARE_TIMEOUT)}，0=不限）")
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_INTERVAL, help=f"stderr 心跳间隔秒数（默认 {int(DEFAULT_HEARTBEAT_INTERVAL)}，0=关闭）")
    parser.add_argument(
        "--screenshot",
        default=DEFAULT_DRYRUN_SHOT,
        help=f"截图路径（dry-run 默认 {DEFAULT_DRYRUN_SHOT}，传 none 禁用）",
    )
    parser.add_argument("--no-park", action="store_true", default=False, help="结束后不停泊 work Tab")
    parser.add_argument("--reuse-if-loaded", action="store_true", default=False, help="若 work Tab 已在目标作品页上则跳过重新导航")
    parser.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    parser.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    parser.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")


def cmd_share(args: argparse.Namespace) -> None:
    try:
        raw_target = _resolve_target_arg(args)
        parse_target(raw_target, args.type)
    except ValueError as e:
        print(json.dumps({"ok": False, "action": "share", "error": str(e), "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not normalize_recipient_name(getattr(args, "to", "") or ""):
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--to_recipient", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    note_ok, note_err = validate_share_note(getattr(args, "note", "") or "")
    if not note_ok:
        print(json.dumps({"ok": False, "action": "share", "error": note_err, "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if getattr(args, "send", False) and not (getattr(args, "task_id", "") or "").strip():
        print(json.dumps({"ok": False, "action": "share", "error": "missing_--task-id_required_for_--send", "sent": False}, ensure_ascii=False))
        sys.exit(EXIT_INVALID_ARG)

    if not getattr(args, "no_lock", False):
        _maybe_reexec_with_lock(
            lock_wait=float(getattr(args, "lock_wait", 60.0)),
            lock_timeout=float(getattr(args, "lock_timeout", 180.0)),
            owner="share",
        )

    result, exit_code = run_share(args)
    print(json.dumps(sanitize_surrogates(result), ensure_ascii=False))
    sys.exit(exit_code)


def register_share_subparser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "share",
        help="站内分享作品卡片给好友/群聊（work Tab + 悬停浮层防裁剪 + 白名单/熔断/账本幂等，默认 dry-run）",
    )
    add_share_arguments(p)
    p.set_defaults(fn=cmd_share)
    return p


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Douyin atomic in-app share card CLI (default dry-run; explicit --send required)"
    )
    add_share_arguments(parser)
    args = parser.parse_args()
    cmd_share(args)


__all__ = [
    "send_share_note_via_chat_tab",
    "run_share",
    "add_share_arguments",
    "cmd_share",
    "register_share_subparser",
    "main",
]
