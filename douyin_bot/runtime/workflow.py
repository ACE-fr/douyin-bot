#!/usr/bin/env python3
"""
douyin_bot.runtime.workflow — Unified 12-step WriteWorkflowRunner state machine.

Enforces Red Line #2 across ALL write operations (like, favorite, comment-like, comment,
follow, share, reply/say, chat-react, chat-recall):
  1. Static input validation & task_id resolution (explicit strict idempotency or auto_<uuid> audit key)
  2. Pre-browser write gates (send.env allow switch, FSM state, optional chat whitelist, cooldown, write fuse)
  3. Pre-browser 5-state ledger precheck (skip CONFIRMED, block SENDING/UNKNOWN unless audit_retry)
  4. CDP session acquisition (reuses externally injected CDPClient for single-session `engage`, or opens tab)
  5. Navigate, hydrate, stop playback & backfill canonical target_key (e.g., post-redirect aweme_id)
  6. Read-only page safety check (captcha / login -> log_safety_pause + exit 3; unavailable -> exit 4)
  7. Live account fingerprint lock + full write safety guards (exit 5 BEFORE any DOM click)
  8. Optional read-only remote audit release when `--audit-retry` is set on SENDING/UNKNOWN_NEED_AUDIT
  9. Pre-write locate & pre-state check (failure stays UNDISPATCHED -> exit 4 + diag + safe park; dry-run exits 0)
 10. Atomic ledger claim (SENDING) & dispatch (marking ctx.dispatched=True)
 11. Post-write verification & ledger finalization (CONFIRMED->0, FAILED_DEFINITE->4, UNKNOWN/ambiguous->6)
 12. Guaranteed finally cleanup & work-Tab parking (skipped when using externally injected CDPClient or no_park)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from . import cdp as cdp_mod
from . import config, db, diag, guards, ledger, safety
from .io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
    TaskBudget,
    sanitize_surrogates,
)
from .network import CDPNetworkTap


@dataclass
class WriteWorkflowContext:
    """Mutable per-run context threaded through all 12 steps of WriteWorkflowRunner."""

    action_type: str
    target_key: str
    task_id: str
    task_id_is_auto: bool
    tab_role: str
    dry_run: bool
    db_path: Path
    send_env_file: Path
    budget: TaskBudget
    cdp: Optional[Any] = None
    owns_cdp: bool = False
    network_tap: Optional[CDPNetworkTap] = None
    safety_result: Dict[str, Any] = field(default_factory=dict)
    locate_result: Dict[str, Any] = field(default_factory=dict)
    dispatch_result: Dict[str, Any] = field(default_factory=dict)
    verify_result: Dict[str, Any] = field(default_factory=dict)
    ledger_row: Optional[Dict[str, Any]] = None
    existing_ledger_row: Optional[Dict[str, Any]] = None
    claimed: bool = False
    dispatched: bool = False
    diag_info: Dict[str, Any] = field(default_factory=dict)
    park_info: Dict[str, Any] = field(default_factory=dict)
    steps_completed: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


class WriteWorkflowRunner:
    """12-step controlled write lifecycle engine shared across work-tab and chat-tab writers."""

    def __init__(
        self,
        *,
        action_type: str,
        target_key: str = "",
        task_id: Optional[str] = None,
        tab_role: str = "work",
        dry_run: bool = True,
        audit_retry: bool = False,
        max_attempts: int = 2,
        text_to_check: str = "",
        chat_name: Optional[str] = None,
        require_whitelist: bool = False,
        cdp: Optional[Any] = None,
        network_tap: Optional[CDPNetworkTap] = None,
        park_on_exit: Optional[bool] = None,
        timeout_s: float = 45.0,
        heartbeat_s: float = 5.0,
        db_path: Optional[Union[Path, str]] = None,
        send_env_file: Optional[Union[Path, str]] = None,
        diag_tag: Optional[str] = None,
    ) -> None:
        self.action_type = str(action_type).strip()
        self.initial_target_key = str(target_key or "").strip()
        self.raw_task_id = task_id
        self.tab_role = tab_role
        self.dry_run = bool(dry_run)
        self.audit_retry = bool(audit_retry)
        self.max_attempts = max(1, int(max_attempts))
        self.text_to_check = str(text_to_check or "")
        self.chat_name = chat_name
        self.require_whitelist = bool(require_whitelist)
        self.injected_cdp = cdp
        self.network_tap = network_tap
        if park_on_exit is None:
            self.park_on_exit = (cdp is None) and (tab_role == "work")
        else:
            self.park_on_exit = bool(park_on_exit)
        self.timeout_s = float(timeout_s)
        self.heartbeat_s = float(heartbeat_s)
        self.db_path = db._resolve_db_path(db_path)
        self.send_env_file = Path(send_env_file) if send_env_file is not None else config.SEND_ENV_FILE
        self.diag_tag = diag_tag or f"wf_{self.action_type}"

    def _base_payload(self, ctx: WriteWorkflowContext, started_at: float) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "action_type": ctx.action_type,
            "target_key": ctx.target_key,
            "task_id": ctx.task_id,
            "task_id_is_auto": ctx.task_id_is_auto,
            "tab_role": ctx.tab_role,
            "dry_run": ctx.dry_run,
            "ms": round((time.monotonic() - started_at) * 1000.0, 1),
            "steps_completed": list(ctx.steps_completed),
        }
        if ctx.diag_info:
            payload.update(ctx.diag_info)
        if ctx.park_info:
            payload["park"] = ctx.park_info
        return payload

    def _maybe_diag(self, ctx: WriteWorkflowContext, suffix: str, hint: Optional[Dict[str, Any]] = None) -> None:
        if ctx.cdp is None or ctx.diag_info:
            return
        merged_hint = {"action_type": ctx.action_type, "target_key": ctx.target_key, **(hint or {})}
        ctx.diag_info = diag.capture_failure_diag(ctx.cdp, f"{self.diag_tag}_{suffix}", hint=merged_hint)

    def _check_ledger_precheck(
        self,
        ctx: WriteWorkflowContext,
        started_at: float,
    ) -> Optional[Tuple[Dict[str, Any], int]]:
        if ctx.dry_run or not ctx.target_key:
            return None
        ledger.init_schema(ctx.db_path)
        existing = ledger.get_action(ctx.task_id, ctx.target_key, ctx.action_type, db_path=ctx.db_path)
        ctx.existing_ledger_row = existing
        pre = ledger.evaluate_ledger_precheck(
            existing,
            audit_retry=self.audit_retry,
            max_attempts=self.max_attempts,
        )
        decision = pre["decision"]
        if decision == "skip_confirmed":
            out = self._base_payload(ctx, started_at)
            out.update({
                "ok": True,
                "sent": False,
                "skipped": True,
                "ledger_status": ledger.STATUS_CONFIRMED,
                "cid": pre.get("cid"),
                "reason": pre["reason"],
            })
            return sanitize_surrogates(out), EXIT_OK
        if decision == "block_audit":
            out = self._base_payload(ctx, started_at)
            out.update({
                "ok": False,
                "sent": False,
                "error": pre["reason"],
                "ledger_status": pre["status"],
                "attempt_count": pre["attempt_count"],
                "cid": pre.get("cid"),
            })
            return sanitize_surrogates(out), EXIT_UNKNOWN_AUDIT
        if decision == "block_max_attempts":
            out = self._base_payload(ctx, started_at)
            out.update({
                "ok": False,
                "sent": False,
                "error": pre["reason"],
                "ledger_status": pre["status"],
                "attempt_count": pre["attempt_count"],
            })
            return sanitize_surrogates(out), EXIT_FAILED_DEFINITE
        return None

    def run(
        self,
        *,
        dispatch: Callable[[WriteWorkflowContext], Dict[str, Any]],
        verify: Callable[[WriteWorkflowContext, Dict[str, Any]], Dict[str, Any]],
        validate: Optional[Callable[[WriteWorkflowContext], Optional[Tuple[Dict[str, Any], int]]]] = None,
        open_session: Optional[Callable[[WriteWorkflowContext], Any]] = None,
        navigate_and_prepare: Optional[Callable[[WriteWorkflowContext], Optional[Dict[str, Any]]]] = None,
        safety_check: Optional[Callable[[WriteWorkflowContext], Dict[str, Any]]] = None,
        audit_remote: Optional[Callable[[WriteWorkflowContext], Dict[str, Any]]] = None,
        locate_and_prepare: Optional[Callable[[WriteWorkflowContext], Dict[str, Any]]] = None,
        on_park: Optional[Callable[[WriteWorkflowContext], Dict[str, Any]]] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """Execute the 12-step write workflow and return (json_payload, exit_code)."""
        started_at = time.monotonic()
        resolved_tid, is_auto = ledger.resolve_task_id(self.raw_task_id)
        budget = TaskBudget(timeout_s=self.timeout_s, heartbeat_s=self.heartbeat_s)
        ctx = WriteWorkflowContext(
            action_type=self.action_type,
            target_key=self.initial_target_key,
            task_id=resolved_tid,
            task_id_is_auto=is_auto,
            tab_role=self.tab_role,
            dry_run=self.dry_run,
            db_path=self.db_path,
            send_env_file=self.send_env_file,
            budget=budget,
            network_tap=self.network_tap,
        )

        # Step 1: Static input & sensitive text validation
        if validate is not None:
            val_err = validate(ctx)
            if val_err is not None:
                payload, code = val_err
                out = self._base_payload(ctx, started_at)
                out.update(payload)
                return sanitize_surrogates(out), int(code)
        if self.text_to_check:
            sens_hit = guards.check_sensitive_text(self.text_to_check, send_env_file=ctx.send_env_file)
            if sens_hit:
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "error": sens_hit,
                    "blocked_by": [sens_hit],
                })
                return sanitize_surrogates(out), EXIT_BLOCKED_GATE
        ctx.steps_completed.append("1_validate")

        # Step 2: Pre-browser write gates (skipped on dry_run)
        if not ctx.dry_run:
            blocked_by: List[str] = []
            if not config.is_send_allowed(send_env_file=ctx.send_env_file):
                blocked_by.append("send_env_disabled")
            fsm_state = db.db_get_state("fsm_state", "IDLE", db_path=ctx.db_path)
            if fsm_state == "PAUSED_FOR_HUMAN":
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "fsm_state": fsm_state,
                    "error": "fsm_paused_for_human",
                })
                return sanitize_surrogates(out), EXIT_CAPTCHA_OR_AUTH
            if self.require_whitelist:
                chat_target = str(self.chat_name or ctx.target_key or "").strip()
                if not chat_target or not guards.is_chat_allowed(chat_target, db_path=ctx.db_path):
                    blocked_by.append(f"chat_not_in_whitelist:{chat_target}")
            if blocked_by:
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "error": blocked_by[0],
                    "blocked_by": blocked_by,
                })
                return sanitize_surrogates(out), EXIT_BLOCKED_GATE

            pre_guard = guards.evaluate_write_safety_guards(
                ctx.action_type,
                cdp=None,
                db_path=ctx.db_path,
                send_env_file=ctx.send_env_file,
                check_account=False,
            )
            if not pre_guard["ok"]:
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "error": pre_guard["error"],
                    "blocked_by": pre_guard["blocked_by"],
                    "safety_guards": pre_guard,
                })
                return sanitize_surrogates(out), EXIT_BLOCKED_GATE
        ctx.steps_completed.append("2_pre_gates")

        # Step 3: Pre-browser 5-state ledger precheck
        pre_res = self._check_ledger_precheck(ctx, started_at)
        if pre_res is not None:
            return pre_res
        ctx.steps_completed.append("3_ledger_precheck")

        # Steps 4..12 run inside a guaranteed finally block for safe tab parking & socket close.
        result_payload: Dict[str, Any]
        result_code: int
        try:
            # Step 4: Session acquisition (inject or open)
            if self.injected_cdp is not None:
                ctx.cdp = self.injected_cdp
                ctx.owns_cdp = False
            elif open_session is not None:
                ctx.cdp = open_session(ctx)
                ctx.owns_cdp = True
            elif ctx.tab_role == "chat":
                ctx.cdp, ensured = cdp_mod.connect_chat_hydrated(bring_to_front=True)
                ctx.owns_cdp = True
                ctx.extra["chat_ensured"] = ensured
            else:
                ctx.cdp = cdp_mod.connect_tab(role="work", bring_to_front=True, create_if_missing=True)
                ctx.owns_cdp = True

            if ctx.network_tap is not None and ctx.cdp is not None:
                ctx.network_tap.enable(ctx.cdp)
            ctx.steps_completed.append("4_session")

            # Step 5: Navigate, hydrate, stop playback & backfill target_key
            prev_target_key = ctx.target_key
            if navigate_and_prepare is not None:
                nav_res = navigate_and_prepare(ctx)
                if isinstance(nav_res, dict):
                    ctx.extra["navigate"] = nav_res
                    if nav_res.get("target_key"):
                        ctx.target_key = str(nav_res["target_key"]).strip()
                    if nav_res.get("ok") is False:
                        self._maybe_diag(ctx, "navigate_failed", {"error": nav_res.get("error")})
                        out = self._base_payload(ctx, started_at)
                        out.update({
                            "ok": False,
                            "sent": False,
                            "error": nav_res.get("error") or "navigate_failed",
                            "navigate": nav_res,
                        })
                        return sanitize_surrogates(out), int(nav_res.get("exit_code") or EXIT_FAILED_DEFINITE)

            if not ctx.target_key:
                out = self._base_payload(ctx, started_at)
                out.update({"ok": False, "sent": False, "error": "missing_target_key"})
                return sanitize_surrogates(out), EXIT_INVALID_ARG

            # Re-run Step 3 ledger precheck if target_key was backfilled (e.g. short-link redirect)
            if ctx.target_key != prev_target_key:
                backfill_res = self._check_ledger_precheck(ctx, started_at)
                if backfill_res is not None:
                    return backfill_res
            ctx.steps_completed.append("5_navigate_prepare")

            # Step 6: Read-only page safety check
            s_res = safety_check(ctx) if safety_check is not None else safety.check_safety(ctx.cdp)
            ctx.safety_result = s_res if isinstance(s_res, dict) else {}
            if ctx.safety_result.get("captcha_detected") or ctx.safety_result.get("login_expired"):
                reason = "captcha_detected" if ctx.safety_result.get("captcha_detected") else "login_expired"
                db.log_safety_pause(
                    reason,
                    f"action={ctx.action_type} target={ctx.target_key} url={ctx.safety_result.get('url', '')}",
                    db_path=ctx.db_path,
                )
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "fsm_state": "PAUSED_FOR_HUMAN",
                    "error": reason,
                    "safety": ctx.safety_result,
                })
                return sanitize_surrogates(out), EXIT_CAPTCHA_OR_AUTH
            if ctx.safety_result.get("unavailable"):
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "error": "target_unavailable",
                    "safety": ctx.safety_result,
                })
                return sanitize_surrogates(out), EXIT_FAILED_DEFINITE
            ctx.steps_completed.append("6_safety")

            # Step 7: Live Account Fingerprint Lock + full safety guards (BEFORE any DOM click!)
            if not ctx.dry_run:
                live_guard = guards.evaluate_write_safety_guards(
                    ctx.action_type,
                    cdp=ctx.cdp,
                    db_path=ctx.db_path,
                    send_env_file=ctx.send_env_file,
                    check_account=True,
                )
                if not live_guard["ok"]:
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": False,
                        "sent": False,
                        "error": live_guard["error"],
                        "blocked_by": live_guard["blocked_by"],
                        "safety_guards": live_guard,
                    })
                    return sanitize_surrogates(out), EXIT_BLOCKED_GATE
            ctx.steps_completed.append("7_live_guards")

            # Step 8: Remote read-only audit release when --audit-retry on SENDING/UNKNOWN_NEED_AUDIT
            if (
                not ctx.dry_run
                and self.audit_retry
                and ctx.existing_ledger_row
                and ctx.existing_ledger_row.get("status") in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT)
            ):
                if audit_remote is None:
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": False,
                        "sent": False,
                        "error": "audit_hook_missing",
                        "ledger_status": ctx.existing_ledger_row.get("status"),
                    })
                    return sanitize_surrogates(out), EXIT_UNKNOWN_AUDIT
                audit_res = audit_remote(ctx) or {}
                if audit_res.get("confirmed"):
                    row = ledger.mark(
                        ctx.task_id,
                        ctx.target_key,
                        ctx.action_type,
                        ledger.STATUS_CONFIRMED,
                        cid=audit_res.get("cid"),
                        detail=str(audit_res.get("detail") or "audit_confirmed_present"),
                        db_path=ctx.db_path,
                    )
                    ctx.ledger_row = row
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": True,
                        "sent": False,
                        "skipped": True,
                        "ledger_status": ledger.STATUS_CONFIRMED,
                        "cid": row.get("cid"),
                        "audit": audit_res,
                    })
                    return sanitize_surrogates(out), EXIT_OK
                if audit_res.get("absent"):
                    ctx.existing_ledger_row = ledger.release_for_retry_after_audit(
                        ctx.task_id,
                        ctx.target_key,
                        ctx.action_type,
                        audit_detail=str(audit_res.get("detail") or "audit_confirmed_absent"),
                        db_path=ctx.db_path,
                    )
                else:
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": False,
                        "sent": False,
                        "error": str(audit_res.get("error") or "audit_inconclusive"),
                        "ledger_status": ctx.existing_ledger_row.get("status"),
                        "audit": audit_res,
                    })
                    return sanitize_surrogates(out), EXIT_UNKNOWN_AUDIT
            ctx.steps_completed.append("8_audit_release")

            # Step 9: Pre-write locate & state check (failure MUST stay undispatched -> exit 4!)
            if locate_and_prepare is not None:
                loc = locate_and_prepare(ctx) or {}
                ctx.locate_result = loc
                if loc.get("already_satisfied"):
                    if not ctx.dry_run:
                        ctx.ledger_row = ledger.mark(
                            ctx.task_id,
                            ctx.target_key,
                            ctx.action_type,
                            ledger.STATUS_CONFIRMED,
                            cid=loc.get("cid"),
                            detail=str(loc.get("detail") or "already_satisfied_before_click"),
                            db_path=ctx.db_path,
                        )
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": True,
                        "sent": False,
                        "already_satisfied": True,
                        "ledger_status": ledger.STATUS_CONFIRMED if not ctx.dry_run else None,
                        "locate": loc,
                    })
                    return sanitize_surrogates(out), EXIT_OK
                if not loc.get("ok", True):
                    self._maybe_diag(ctx, "locate_failed", {"error": loc.get("error")})
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": False,
                        "sent": False,
                        "dispatched": False,
                        "error": str(loc.get("error") or "locate_failed"),
                        "locate": loc,
                    })
                    return sanitize_surrogates(out), int(loc.get("exit_code") or EXIT_FAILED_DEFINITE)
            ctx.steps_completed.append("9_locate_prepare")

            if ctx.dry_run:
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": True,
                    "sent": False,
                    "locate": ctx.locate_result,
                })
                return sanitize_surrogates(out), EXIT_OK

            # Step 10: Atomic ledger claim (SENDING) & dispatch
            claim_res = ledger.claim(
                ctx.task_id,
                ctx.target_key,
                ctx.action_type,
                detail=f"attempt_dispatch:{ctx.action_type}",
                allow_retry_failed=True,
                max_attempts=self.max_attempts,
                db_path=ctx.db_path,
            )
            if not claim_res["can_send"]:
                st = claim_res.get("status")
                code = (
                    EXIT_OK
                    if st == ledger.STATUS_CONFIRMED
                    else (EXIT_UNKNOWN_AUDIT if st in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT) else EXIT_FAILED_DEFINITE)
                )
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": st == ledger.STATUS_CONFIRMED,
                    "sent": False,
                    "error": None if st == ledger.STATUS_CONFIRMED else claim_res["reason"],
                    "ledger_status": st,
                    "attempt_count": claim_res.get("attempt_count", 0),
                    "cid": claim_res.get("cid"),
                })
                return sanitize_surrogates(out), code

            ctx.claimed = True
            try:
                disp = dispatch(ctx) or {}
                ctx.dispatch_result = disp
                # Mark dispatched unless the hook explicitly signals pre-click abort (dispatched=False).
                ctx.dispatched = bool(disp.get("dispatched", True))
                if not ctx.dispatched:
                    err = str(disp.get("error") or "dispatch_aborted_before_click")
                    ctx.ledger_row = ledger.mark(
                        ctx.task_id,
                        ctx.target_key,
                        ctx.action_type,
                        ledger.STATUS_FAILED_DEFINITE,
                        detail=err,
                        db_path=ctx.db_path,
                    )
                    self._maybe_diag(ctx, "dispatch_aborted", {"error": err})
                    out = self._base_payload(ctx, started_at)
                    out.update({
                        "ok": False,
                        "sent": False,
                        "dispatched": False,
                        "error": err,
                        "ledger_status": ledger.STATUS_FAILED_DEFINITE,
                        "dispatch": disp,
                    })
                    return sanitize_surrogates(out), EXIT_FAILED_DEFINITE
            except Exception as exc:
                # Fail-safe: if dispatch threw after setting ctx.dispatched=True -> UNKNOWN_NEED_AUDIT (6),
                # else pre-dispatch exception -> FAILED_DEFINITE (4).
                fallback_status = (
                    ledger.STATUS_UNKNOWN_NEED_AUDIT if ctx.dispatched else ledger.STATUS_FAILED_DEFINITE
                )
                fallback_code = EXIT_UNKNOWN_AUDIT if ctx.dispatched else EXIT_FAILED_DEFINITE
                err_msg = f"dispatch_exception:{type(exc).__name__}:{exc}"[:300]
                ctx.ledger_row = ledger.mark(
                    ctx.task_id,
                    ctx.target_key,
                    ctx.action_type,
                    fallback_status,
                    detail=err_msg,
                    db_path=ctx.db_path,
                )
                self._maybe_diag(ctx, "dispatch_exc", {"error": err_msg})
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "dispatched": ctx.dispatched,
                    "error": err_msg,
                    "ledger_status": fallback_status,
                })
                return sanitize_surrogates(out), fallback_code
            ctx.steps_completed.append("10_claim_dispatch")

            # Step 11: Post-write verification & ledger finalization (never auto-retries click!)
            guards.record_write_fuse_event(ctx.action_type, target_key=ctx.target_key, db_path=ctx.db_path)
            try:
                ver = verify(ctx, ctx.dispatch_result) or {}
            except Exception as exc:
                err_msg = f"verify_exception:{type(exc).__name__}:{exc}"[:300]
                ctx.ledger_row = ledger.mark(
                    ctx.task_id,
                    ctx.target_key,
                    ctx.action_type,
                    ledger.STATUS_UNKNOWN_NEED_AUDIT,
                    detail=err_msg,
                    db_path=ctx.db_path,
                )
                self._maybe_diag(ctx, "verify_exc", {"error": err_msg})
                out = self._base_payload(ctx, started_at)
                out.update({
                    "ok": False,
                    "sent": False,
                    "dispatched": True,
                    "error": err_msg,
                    "ledger_status": ledger.STATUS_UNKNOWN_NEED_AUDIT,
                })
                return sanitize_surrogates(out), EXIT_UNKNOWN_AUDIT

            ctx.verify_result = ver
            raw_status = str(ver.get("status") or ledger.STATUS_UNKNOWN_NEED_AUDIT)
            if raw_status not in (
                ledger.STATUS_CONFIRMED,
                ledger.STATUS_FAILED_DEFINITE,
                ledger.STATUS_UNKNOWN_NEED_AUDIT,
            ):
                raw_status = ledger.STATUS_UNKNOWN_NEED_AUDIT

            detail_str = str(ver.get("detail") or ver.get("error") or raw_status.lower())[:500]
            ctx.ledger_row = ledger.mark(
                ctx.task_id,
                ctx.target_key,
                ctx.action_type,
                raw_status,
                cid=ver.get("cid"),
                detail=detail_str,
                db_path=ctx.db_path,
            )
            ctx.steps_completed.append("11_verify_finalize")

            cooldown_info: Optional[Dict[str, Any]] = None
            if raw_status == ledger.STATUS_CONFIRMED:
                guards.reset_cooldown_streak_on_success(db_path=ctx.db_path)
                result_code = EXIT_OK
                ok_flag = True
            elif raw_status == ledger.STATUS_FAILED_DEFINITE:
                ok_flag = False
                if ver.get("rate_limited"):
                    cooldown_info = guards.record_rate_limit_cooldown(
                        f"{ctx.action_type}:{ver.get('error') or 'rate_limited'}",
                        db_path=ctx.db_path,
                    )
                if ver.get("captcha_or_auth"):
                    db.log_safety_pause(
                        str(ver.get("error") or "captcha_or_auth"),
                        f"action={ctx.action_type} target={ctx.target_key}",
                        db_path=ctx.db_path,
                    )
                    result_code = EXIT_CAPTCHA_OR_AUTH
                else:
                    self._maybe_diag(ctx, "failed_definite", {"error": ver.get("error")})
                    result_code = int(ver.get("exit_code") or EXIT_FAILED_DEFINITE)
            else:
                # UNKNOWN_NEED_AUDIT: MUST return exit 6, NEVER auto-retry click
                ok_flag = False
                self._maybe_diag(ctx, "unknown_need_audit", {"error": ver.get("error") or detail_str})
                result_code = EXIT_UNKNOWN_AUDIT

            result_payload = self._base_payload(ctx, started_at)
            result_payload.update({
                "ok": ok_flag,
                "sent": ok_flag,
                "dispatched": True,
                "ledger_status": raw_status,
                "cid": ctx.ledger_row.get("cid") if ctx.ledger_row else ver.get("cid"),
                "attempt_count": ctx.ledger_row.get("attempt_count") if ctx.ledger_row else None,
                "verify": ver,
            })
            if not ok_flag:
                result_payload["error"] = ver.get("error") or detail_str
            if cooldown_info is not None:
                result_payload["cooldown"] = cooldown_info
                result_payload["rate_limited"] = True
            return sanitize_surrogates(result_payload), result_code
        finally:
            # Step 12: Guaranteed safe park & close cleanup
            if self.park_on_exit and ctx.cdp is not None and ctx.tab_role == "work":
                try:
                    if on_park is not None:
                        ctx.park_info = on_park(ctx) or {}
                    else:
                        ctx.park_info = cdp_mod.park_work_and_refocus_chat(
                            ctx.cdp,
                            work_target_id=str(getattr(ctx.cdp, "target_id", "") or ""),
                            db_path=ctx.db_path,
                        )
                except Exception:
                    pass
            if ctx.owns_cdp and ctx.cdp is not None:
                try:
                    ctx.cdp.close()
                except Exception:
                    pass
            ctx.steps_completed.append("12_cleanup")


__all__ = [
    "WriteWorkflowContext",
    "WriteWorkflowRunner",
]
