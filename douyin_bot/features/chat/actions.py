#!/usr/bin/env python3
"""
douyin_bot.features.chat.actions — High-level /chat workflows:
  - Unified `send_chat_message` (`reply` / `say` / cross-Tab `share_note`) with:
      * 5-state SQLite ledger (`douyin_actions`): explicit `--task-id` strict cross-retry idempotency,
        omitted `--task-id` -> `auto_<uuid4_hex[:12]>` single-run audit key (no time-bucket dedupe).
      * 3-modality anti-optimistic verification via `evidence.arbitrate_chat_send`
        (`text`, `image`, `image_text` -> `image_confirmed_text_unverified` exit 6).
      * Exit code contract: 0 CONFIRMED, 3 captcha/auth, 4 FAILED_DEFINITE, 5 gate/guard, 6 UNKNOWN_NEED_AUDIT.
  - `run_read_chat`
  - `run_chat_react`
  - `run_chat_recall`
  - `run_dm_user` (strict dual-Tab isolation, SSR hydration polling, park-work-before-chat-tab #21 fix).
"""
from __future__ import annotations

import base64
import os
import random
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from douyin_bot.adapters.douyin import endpoints, evidence
from douyin_bot.runtime import cdp as cdp_rt
from douyin_bot.runtime import config, db, diag, guards, ledger, safety
from douyin_bot.runtime.io_contract import (
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_UNKNOWN_AUDIT,
    sanitize_surrogates,
)
from douyin_bot.runtime.network import CDPNetworkTap
from .composer_ops import (
    _extract_im_xhrs_from_tap,
    _snapshot_chat_baseline,
    clear_chat_composer,
    clear_quote_bar,
    focus_chat_input,
    insert_group_mentions,
    inspect_inline_dm_drawer,
    locate_profile_dm_button,
    quote_message_in_open_chat,
    read_chat_composer_state,
    send_chat_image,
)
from .helpers import (
    clamp_scroll_up_steps,
    drain_network_tap,
    evaluate_chat_send_gates,
    human_move_and_click,
    normalize_dm_profile_url,
    validate_local_image,
)
from .inbox import _default_health_check, ensure_conversation_open
from .messages import (
    collect_chat_messages,
    react_to_message_in_open_chat,
    recall_message_in_open_chat,
    scroll_chat_history_up,
)


def _record_send_log(chat: str, db_path: Optional[Union[Path, str]] = None) -> None:
    try:
        with db.open_db(db_path) as con:
            con.execute("INSERT INTO send_log(chat_name) VALUES(?)", (chat,))
    except Exception:
        pass


def _finalize_chat_ledger_and_cooldown(
    *,
    task_id: str,
    target_key: str,
    action_type: str,
    arb: Dict[str, Any],
    toast_text: str,
    cdp: Any,
    db_path: Optional[Union[Path, str]] = None,
) -> Tuple[str, int, bool, Optional[Dict[str, Any]], Dict[str, Any]]:
    """
    Finalize douyin_actions row, cooldown/safety-pause state, and diagnostic capture
    according to v2.1 exit code contract (0 / 3 / 4 / 6).
    """
    status = str(arb.get("ledger_status") or ledger.STATUS_UNKNOWN_NEED_AUDIT)
    if status not in (ledger.STATUS_CONFIRMED, ledger.STATUS_FAILED_DEFINITE, ledger.STATUS_UNKNOWN_NEED_AUDIT):
        status = ledger.STATUS_UNKNOWN_NEED_AUDIT
    detail = str(arb.get("detail") or arb.get("reason") or status.lower())[:500]
    msg_id = str(arb.get("msg_id") or "")

    ledger.mark(
        task_id,
        target_key,
        action_type,
        status,
        cid=msg_id or None,
        detail=detail,
        db_path=db_path,
    )

    toast_cls = arb.get("toast") if isinstance(arb.get("toast"), dict) else {}
    rate_limited = False
    cooldown_info: Optional[Dict[str, Any]] = None
    diag_info: Dict[str, Any] = {}

    raw_exit = int(arb.get("exit_code") if arb.get("exit_code") is not None else EXIT_UNKNOWN_AUDIT)

    if raw_exit == EXIT_CAPTCHA_OR_AUTH or toast_cls.get("pause_for_human"):
        db.log_safety_pause(
            str(arb.get("reason") or "chat_send_captcha_or_auth"),
            f"action={action_type} target={target_key} toast={toast_text[:120]}",
            db_path=db_path,
        )
        return status, EXIT_CAPTCHA_OR_AUTH, False, None, diag_info

    if status == ledger.STATUS_CONFIRMED:
        guards.reset_cooldown_streak_on_success(db_path=db_path)
        return status, EXIT_OK, False, None, diag_info

    if status == ledger.STATUS_FAILED_DEFINITE:
        if toast_cls.get("is_rate_limit") or (toast_text and safety.RATE_LIMIT_MSG_RE.search(toast_text)):
            rate_limited = True
            try:
                cooldown_info = guards.record_rate_limit_cooldown(
                    f"{action_type}:{toast_text or arb.get('reason') or 'rate_limited'}",
                    db_path=db_path,
                )
            except Exception:
                pass
        diag_info = diag.capture_failure_diag(
            cdp,
            f"{action_type}_failed_definite",
            hint={"target_key": target_key, "reason": arb.get("reason", "")},
        )
        return status, EXIT_FAILED_DEFINITE, rate_limited, cooldown_info, diag_info

    # UNKNOWN_NEED_AUDIT -> MUST exit 6 (NEVER exit 3!)
    diag_info = diag.capture_failure_diag(
        cdp,
        f"{action_type}_unknown_need_audit",
        hint={"target_key": target_key, "reason": arb.get("reason", "")},
    )
    return ledger.STATUS_UNKNOWN_NEED_AUDIT, EXIT_UNKNOWN_AUDIT, False, None, diag_info


def send_chat_message(
    chat: str,
    *,
    text: str = "",
    image_path: str = "",
    quote_query: str = "",
    mentions: Optional[List[str]] = None,
    send: bool = False,
    keep_draft: bool = False,
    task_id: Optional[str] = None,
    audit_retry: bool = False,
    max_attempts: int = 2,
    action_type: str = "chat_send",
    target_key: Optional[str] = None,
    enforce_whitelist: bool = True,
    verify_timeout: float = 3.5,
    cdp: Optional[Any] = None,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Unified /chat message sender used by `reply`, `say`, and cross-Tab `share --note`.

    Guarantees:
      - 5-state SQLite ledger (`douyin_actions`) with explicit `--task-id` strict idempotency
        or `auto_<uuid>` single-run audit key (no time-bucket dedupe).
      - Safety guards execute BEFORE any DOM clicks (including `ensure_conversation_open`).
      - 3-modality anti-optimistic verification (`text` / `image` / `image_text`).
      - Exit codes: 0 CONFIRMED / dry-run, 2 invalid arg, 3 captcha/auth, 4 FAILED_DEFINITE,
        5 gate/guard blocked, 6 UNKNOWN_NEED_AUDIT.
    """
    clean_text = text or ""
    clean_image = (image_path or "").strip()
    clean_quote = (quote_query or "").strip()
    clean_mentions = [m for m in (mentions or []) if (m or "").strip()]

    if not clean_text and not clean_image:
        return {
            "ok": False,
            "tab_role": "chat",
            "error": "missing_text_and_image",
            "detail": "请至少提供 --text（或 say 的文本）或 --image 本地图片路径。",
        }, EXIT_INVALID_ARG

    img_check = None
    if clean_image:
        img_check = validate_local_image(clean_image)
        if not img_check.get("ok"):
            return {
                "ok": False,
                "tab_role": "chat",
                "error": img_check.get("error") or "invalid_image",
                "image": img_check,
            }, EXIT_INVALID_ARG

    resolved_tid, task_id_is_auto = ledger.resolve_task_id(task_id)
    eff_target_key = (target_key or chat).strip()
    has_text_payload = bool(clean_text or clean_quote or clean_mentions)
    if clean_image and has_text_payload:
        modality = "image_text"
    elif clean_image:
        modality = "image"
    else:
        modality = "text"

    gate_info = evaluate_chat_send_gates(
        chat,
        bool(send),
        text=clean_text,
        db_path=db_path,
        send_env_file=send_env_file,
    )
    blocked_by = list(gate_info["blocked_by"])
    if not enforce_whitelist:
        blocked_by = [b for b in blocked_by if not b.startswith("chat_not_in_whitelist:")]
    last_sec = gate_info["last_sec"]

    existing_row: Optional[Dict[str, Any]] = None
    if not blocked_by:
        fsm_state = db.db_get_state("fsm_state", "IDLE", db_path=db_path)
        if fsm_state == "PAUSED_FOR_HUMAN":
            return sanitize_surrogates({
                "ok": False,
                "tab_role": "chat",
                "dry_run": False,
                "sent": False,
                "fsm_state": fsm_state,
                "error": "fsm_paused_for_human",
                "chat": chat,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
            }), EXIT_CAPTCHA_OR_AUTH

        # Pre-browser 5-state ledger check
        ledger.init_schema(db_path)
        existing_row = ledger.get_action(resolved_tid, eff_target_key, action_type, db_path=db_path)
        pre = ledger.evaluate_ledger_precheck(
            existing_row,
            audit_retry=audit_retry,
            max_attempts=max_attempts,
        )
        if pre["decision"] == "skip_confirmed":
            return sanitize_surrogates({
                "ok": True,
                "tab_role": "chat",
                "dry_run": False,
                "sent": False,
                "skipped": True,
                "ledger_status": ledger.STATUS_CONFIRMED,
                "cid": pre.get("cid"),
                "reason": pre["reason"],
                "chat": chat,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
            }), EXIT_OK
        if pre["decision"] == "block_audit":
            return sanitize_surrogates({
                "ok": False,
                "tab_role": "chat",
                "dry_run": False,
                "sent": False,
                "error": pre["reason"],
                "ledger_status": pre["status"],
                "attempt_count": pre["attempt_count"],
                "cid": pre.get("cid"),
                "chat": chat,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
            }), EXIT_UNKNOWN_AUDIT
        if pre["decision"] == "block_max_attempts":
            return sanitize_surrogates({
                "ok": False,
                "tab_role": "chat",
                "dry_run": False,
                "sent": False,
                "error": pre["reason"],
                "ledger_status": pre["status"],
                "attempt_count": pre["attempt_count"],
                "chat": chat,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
            }), EXIT_FAILED_DEFINITE

        # Light human-like spacing when firing back-to-back within 2.5s
        if last_sec is not None and 0 <= last_sec < 3:
            time.sleep(random.uniform(1.2, 2.6))

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open

    owns_cdp = cdp is None
    chat_ensured: Dict[str, Any] = {}
    if owns_cdp:
        cdp, chat_ensured = _connect_chat(bring_to_front=True)

    claimed = False
    dispatched_any = False
    fuse_recorded = False
    image_phase_confirmed: Optional[bool] = None

    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH
        if not cdp_rt.is_chat_url(health.get("url", "")):
            return {"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health.get('url', '')}"}, 1

        # Phase 2 safety guards on real --send BEFORE any DOM clicks (even opening conversation)
        if not blocked_by:
            guard = guards.evaluate_write_safety_guards(
                "chat_send",
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not guard["ok"]:
                return sanitize_surrogates({
                    "ok": False,
                    "tab_role": "chat",
                    "dry_run": False,
                    "sent": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": chat,
                    "task_id": resolved_tid,
                    "task_id_is_auto": task_id_is_auto,
                }), EXIT_BLOCKED_GATE

        opened = _ensure_open(cdp, chat)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(
                cdp, "reply_open_chat_failed", hint={"chat": chat}
            )
            return {
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **d,
            }, EXIT_FAILED_DEFINITE

        # ------------------------------------------------------------------
        # Dry-Run Preview Path (NEVER calls DOM.setFileInputFiles or Enter!)
        # ------------------------------------------------------------------
        if blocked_by:
            image_dryrun_info = None
            if clean_image and img_check:
                image_dryrun_info = send_chat_image(cdp, img_check["path"], dry_run=True)
                if not image_dryrun_info.get("ok"):
                    d = diag.capture_failure_diag(cdp, "reply_image_input_check_failed", hint={"chat": chat})
                    return {
                        "ok": False,
                        "tab_role": "chat",
                        "error": image_dryrun_info.get("error") or "image_input_check_failed",
                        "image": img_check,
                        "image_check": image_dryrun_info,
                        "blocked_by": blocked_by,
                        **d,
                    }, EXIT_FAILED_DEFINITE

            quote_info = None
            mention_info = None
            composer_preview = ""
            if has_text_payload:
                if clean_quote:
                    quote_info = quote_message_in_open_chat(cdp, chat, clean_quote)
                    if not quote_info.get("ok"):
                        d = {} if "diag_screenshot" in quote_info else diag.capture_failure_diag(
                            cdp, "reply_quote_failed", hint={"chat": chat}
                        )
                        return {"ok": False, "tab_role": "chat", "error": quote_info.get("error"), "quote": quote_info, "blocked_by": blocked_by, **d}, EXIT_FAILED_DEFINITE

                focus_pre = focus_chat_input(cdp, click=True, move_caret_end=True)
                if not focus_pre.get("found"):
                    if quote_info:
                        clear_quote_bar(cdp)
                    return {"ok": False, "tab_role": "chat", "error": "chat_input_not_found", "blocked_by": blocked_by}, 1
                if not focus_pre.get("focused"):
                    if quote_info:
                        clear_quote_bar(cdp)
                    return {"ok": False, "tab_role": "chat", "error": "chat_input_focus_failed", "blocked_by": blocked_by}, 1

                if clean_mentions:
                    mention_info = insert_group_mentions(cdp, clean_mentions)
                    if not mention_info.get("ok"):
                        d = {} if "diag_screenshot" in mention_info else diag.capture_failure_diag(
                            cdp, "reply_mention_failed", hint={"chat": chat}
                        )
                        clear_chat_composer(cdp)
                        if quote_info:
                            clear_quote_bar(cdp)
                        return {"ok": False, "tab_role": "chat", "error": mention_info.get("error"), "mentions": mention_info, "blocked_by": blocked_by, **d}, EXIT_FAILED_DEFINITE

                if clean_text:
                    cdp.call("Input.insertText", {"text": clean_text})
                    time.sleep(min(2.6, 0.40 + len(clean_text) * 0.03) + random.uniform(0.15, 0.55))

                composer_preview = str(read_chat_composer_state(cdp).get("clean_text") or "")

            cdp.bring_to_front()
            time.sleep(0.1)
            shot = (
                str(config.TMP_DIR / "douyin-dryrun.jpg")
                if config._read_env("DOUYIN_BOT_TMP_DIR", legacy="SEESTARS_TMP_DIR", default="").strip()
                else "/tmp/douyin-dryrun.jpg"
            )
            res_shot = cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 65})
            Path(shot).parent.mkdir(parents=True, exist_ok=True)
            Path(shot).write_bytes(base64.b64decode(res_shot["data"]))
            cleaned_composer = False
            cleaned_quote = False
            if has_text_payload and not keep_draft:
                cleaned_composer = clear_chat_composer(cdp)
                if quote_info:
                    cleaned_quote = clear_quote_bar(cdp)
            db.log_event("INFO", "reply_dryrun", f"chat={chat} has_img={bool(clean_image)} blocked={blocked_by}", db_path=db_path)
            return sanitize_surrogates({
                "ok": True,
                "tab_role": "chat",
                "dry_run": True,
                "sent": False,
                "blocked_by": blocked_by,
                "chat": chat,
                "modality": modality,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "image": img_check,
                "image_input": (image_dryrun_info or {}).get("image_input"),
                "image_staged": False,
                "quote": quote_info,
                "mentions": mention_info,
                "composer_preview": composer_preview[:200],
                "preview_chars": len(clean_text),
                "cleaned_up": {"composer": cleaned_composer, "quote_bar": cleaned_quote},
                "screenshot": shot,
            }), EXIT_OK

        # ------------------------------------------------------------------
        # Live Send Path (5-State Ledger + 3-Modality Anti-Optimistic Arbiter)
        # ------------------------------------------------------------------
        if (
            audit_retry
            and existing_row
            and existing_row.get("status") in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT)
        ):
            if clean_text:
                recent = collect_chat_messages(cdp, chat, limit=15)
                if recent.get("ok"):
                    matched = next(
                        (
                            m for m in reversed(recent.get("messages") or [])
                            if m.get("is_from_me") and str(m.get("text") or "").strip() == clean_text.strip()
                        ),
                        None,
                    )
                    if matched:
                        row = ledger.mark(
                            resolved_tid,
                            eff_target_key,
                            action_type,
                            ledger.STATUS_CONFIRMED,
                            cid=str(matched.get("msg_id") or "") or None,
                            detail="audit_confirmed_present_in_chat",
                            db_path=db_path,
                        )
                        return sanitize_surrogates({
                            "ok": True,
                            "tab_role": "chat",
                            "dry_run": False,
                            "sent": False,
                            "skipped": True,
                            "ledger_status": ledger.STATUS_CONFIRMED,
                            "cid": row.get("cid"),
                            "chat": chat,
                            "task_id": resolved_tid,
                            "task_id_is_auto": task_id_is_auto,
                            "audit": {"confirmed": True, "matched_msg_id": matched.get("msg_id") or ""},
                        }), EXIT_OK
            ledger.release_for_retry_after_audit(
                resolved_tid,
                eff_target_key,
                action_type,
                audit_detail="audit_confirmed_absent",
                db_path=db_path,
            )

        claim_res = ledger.claim(
            resolved_tid,
            eff_target_key,
            action_type,
            detail=f"dispatch:{modality}",
            allow_retry_failed=True,
            max_attempts=max_attempts,
            db_path=db_path,
        )
        if not claim_res["can_send"]:
            st = claim_res.get("status")
            code = (
                EXIT_OK
                if st == ledger.STATUS_CONFIRMED
                else (EXIT_UNKNOWN_AUDIT if st in (ledger.STATUS_SENDING, ledger.STATUS_UNKNOWN_NEED_AUDIT) else EXIT_FAILED_DEFINITE)
            )
            return sanitize_surrogates({
                "ok": st == ledger.STATUS_CONFIRMED,
                "tab_role": "chat",
                "dry_run": False,
                "sent": False,
                "error": None if st == ledger.STATUS_CONFIRMED else claim_res["reason"],
                "ledger_status": st,
                "attempt_count": claim_res.get("attempt_count", 0),
                "chat": chat,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
            }), code
        claimed = True

        db.db_set_state("fsm_state", "SEND_VERIFY", db_path=db_path)
        baseline = _snapshot_chat_baseline(cdp)

        image_send_info: Optional[Dict[str, Any]] = None
        if clean_image and img_check:
            image_send_info = send_chat_image(
                cdp,
                img_check["path"],
                dry_run=False,
                verify_timeout=max(3.0, verify_timeout),
                baseline=baseline,
            )
            if image_send_info.get("sent"):
                dispatched_any = True
                if not fuse_recorded:
                    try:
                        guards.record_write_fuse_event("chat_send", target_key=chat, db_path=db_path)
                        fuse_recorded = True
                    except Exception:
                        pass
            img_arb = image_send_info.get("arbitration") or {
                "ok": bool(image_send_info.get("ok")),
                "verified": bool(image_send_info.get("verified")),
                "ledger_status": image_send_info.get("ledger_status") or (ledger.STATUS_CONFIRMED if image_send_info.get("ok") else ledger.STATUS_UNKNOWN_NEED_AUDIT),
                "exit_code": image_send_info.get("exit_code") if image_send_info.get("exit_code") is not None else (EXIT_OK if image_send_info.get("ok") else EXIT_UNKNOWN_AUDIT),
                "reason": image_send_info.get("reason") or image_send_info.get("error") or "image_send_unverified",
                "detail": image_send_info.get("detail") or image_send_info.get("error") or "image_send_unverified",
                "msg_id": image_send_info.get("msg_id") or "",
            }
            img_toast = str(image_send_info.get("toast_text") or "")

            if modality == "image":
                if dispatched_any:
                    _record_send_log(chat, db_path=db_path)
                final_status, exit_code, rate_limited, cooldown_info, diag_info = _finalize_chat_ledger_and_cooldown(
                    task_id=resolved_tid,
                    target_key=eff_target_key,
                    action_type=action_type,
                    arb=img_arb,
                    toast_text=img_toast,
                    cdp=cdp,
                    db_path=db_path,
                )
                if exit_code != EXIT_CAPTCHA_OR_AUTH:
                    db.db_set_state("fsm_state", "IDLE", db_path=db_path)
                db.log_event("INFO" if exit_code == EXIT_OK else "WARN", "reply_image", f"chat={chat} status={final_status} exit={exit_code}", db_path=db_path)
                return sanitize_surrogates({
                    "ok": exit_code == EXIT_OK,
                    "tab_role": "chat",
                    "chat_tab_created": bool(chat_ensured.get("created", False)),
                    "dry_run": False,
                    "sent": bool(image_send_info.get("sent")),
                    "verified": exit_code == EXIT_OK,
                    "modality": modality,
                    "task_id": resolved_tid,
                    "task_id_is_auto": task_id_is_auto,
                    "target_key": eff_target_key,
                    "ledger_status": final_status,
                    "cid": img_arb.get("msg_id") or None,
                    "rate_limited": rate_limited,
                    **({"cooldown": cooldown_info} if cooldown_info else {}),
                    "chat": chat,
                    "image": img_check,
                    "image_send": image_send_info,
                    "error": None if exit_code == EXIT_OK else (img_arb.get("reason") or "image_send_unverified"),
                    **diag_info,
                }), exit_code

            # modality == "image_text"
            if img_arb.get("ledger_status") != ledger.STATUS_CONFIRMED:
                if dispatched_any:
                    _record_send_log(chat, db_path=db_path)
                final_status, exit_code, rate_limited, cooldown_info, diag_info = _finalize_chat_ledger_and_cooldown(
                    task_id=resolved_tid,
                    target_key=eff_target_key,
                    action_type=action_type,
                    arb=img_arb,
                    toast_text=img_toast,
                    cdp=cdp,
                    db_path=db_path,
                )
                if exit_code != EXIT_CAPTCHA_OR_AUTH:
                    db.db_set_state("fsm_state", "IDLE", db_path=db_path)
                return sanitize_surrogates({
                    "ok": False,
                    "tab_role": "chat",
                    "dry_run": False,
                    "sent": bool(image_send_info.get("sent")),
                    "verified": False,
                    "modality": modality,
                    "task_id": resolved_tid,
                    "task_id_is_auto": task_id_is_auto,
                    "target_key": eff_target_key,
                    "ledger_status": final_status,
                    "rate_limited": rate_limited,
                    **({"cooldown": cooldown_info} if cooldown_info else {}),
                    "chat": chat,
                    "image": img_check,
                    "image_send": image_send_info,
                    "error": img_arb.get("reason") or "image_phase_not_confirmed",
                    **diag_info,
                }), exit_code

            image_phase_confirmed = True
            time.sleep(random.uniform(0.6, 1.2))
            text_baseline = _snapshot_chat_baseline(cdp)
        else:
            text_baseline = baseline

        # Stage B: Text / Quote / Mention
        quote_info = None
        mention_info = None

        def _abort_text_stage(err_code: str, extra: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], int]:
            if image_phase_confirmed:
                st_out = ledger.STATUS_UNKNOWN_NEED_AUDIT
                ec_out = EXIT_UNKNOWN_AUDIT
                det = f"image_confirmed_text_unverified:{err_code}"
            else:
                st_out = ledger.STATUS_FAILED_DEFINITE
                ec_out = EXIT_FAILED_DEFINITE
                det = err_code
            ledger.mark(resolved_tid, eff_target_key, action_type, st_out, detail=det, db_path=db_path)
            db.db_set_state("fsm_state", "IDLE", db_path=db_path)
            payload_out: Dict[str, Any] = {
                "ok": False,
                "tab_role": "chat",
                "dry_run": False,
                "sent": bool(image_phase_confirmed),
                "verified": False,
                "modality": modality,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
                "ledger_status": st_out,
                "error": err_code,
                "detail": det,
                "chat": chat,
                "image_send": image_send_info,
            }
            if extra:
                payload_out.update(extra)
            return sanitize_surrogates(payload_out), ec_out

        if clean_quote:
            quote_info = quote_message_in_open_chat(cdp, chat, clean_quote)
            if not quote_info.get("ok"):
                return _abort_text_stage(str(quote_info.get("error") or "quote_failed"), {"quote": quote_info})

        focus_pre = focus_chat_input(cdp, click=True, move_caret_end=True)
        if not focus_pre.get("found"):
            if quote_info:
                clear_quote_bar(cdp)
            return _abort_text_stage("chat_input_not_found")
        if not focus_pre.get("focused"):
            if quote_info:
                clear_quote_bar(cdp)
            return _abort_text_stage("chat_input_focus_failed")

        if clean_mentions:
            mention_info = insert_group_mentions(cdp, clean_mentions)
            if not mention_info.get("ok"):
                clear_chat_composer(cdp)
                if quote_info:
                    clear_quote_bar(cdp)
                return _abort_text_stage(str(mention_info.get("error") or "mention_failed"), {"mentions": mention_info})

        if clean_text:
            cdp.call("Input.insertText", {"text": clean_text})
            time.sleep(min(2.6, 0.40 + len(clean_text) * 0.03) + random.uniform(0.15, 0.55))

        focus_send = focus_chat_input(cdp, click=False, move_caret_end=True)
        if not focus_send.get("focused"):
            return _abort_text_stage("chat_input_lost_focus_before_send")

        tap = CDPNetworkTap(
            routes={"im_send": endpoints.IM_SEND_RE},
            submit_routes=("im_send",),
            immediate_fetch=True,
        )
        try:
            tap.enable(cdp)
            if hasattr(cdp, "events") and isinstance(cdp.events, list):
                cdp.events.clear()
        except Exception:
            pass

        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        time.sleep(0.05)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        dispatched_any = True
        if not fuse_recorded:
            try:
                guards.record_write_fuse_event("chat_send", target_key=chat, db_path=db_path)
                fuse_recorded = True
            except Exception:
                pass

        after_snap: Dict[str, Any] = dict(text_baseline)
        composer_cleared = False
        toast_text = ""
        arb: Dict[str, Any] = {}
        dl = time.time() + max(2.0, float(verify_timeout))
        while True:
            cdp.pump_events(0.35)
            drain_network_tap(tap, cdp)
            comp_state = read_chat_composer_state(cdp)
            composer_cleared = bool(comp_state.get("composer_cleared"))
            cur_snap = _snapshot_chat_baseline(cdp)
            if cur_snap:
                after_snap = cur_snap
            toast_text = safety.capture_visible_toast(cdp) or toast_text
            _, arb_xhrs = _extract_im_xhrs_from_tap(tap)
            arb = evidence.arbitrate_chat_send(
                modality,
                text_baseline,
                after_snap,
                composer_cleared=composer_cleared,
                send_xhrs=arb_xhrs,
                toast_text=toast_text,
                image_phase_confirmed=image_phase_confirmed,
            )
            if (
                arb.get("ledger_status") in (ledger.STATUS_CONFIRMED, ledger.STATUS_FAILED_DEFINITE)
                or arb.get("exit_code") == EXIT_CAPTCHA_OR_AUTH
                or time.time() >= dl
            ):
                break

        send_xhrs_summary, _ = _extract_im_xhrs_from_tap(tap)
        focus_post = focus_chat_input(cdp, click=True, move_caret_end=True)

        _record_send_log(chat, db_path=db_path)
        final_status, exit_code, rate_limited, cooldown_info, diag_info = _finalize_chat_ledger_and_cooldown(
            task_id=resolved_tid,
            target_key=eff_target_key,
            action_type=action_type,
            arb=arb,
            toast_text=toast_text,
            cdp=cdp,
            db_path=db_path,
        )
        if exit_code != EXIT_CAPTCHA_OR_AUTH:
            db.db_set_state("fsm_state", "IDLE", db_path=db_path)
        db.log_event(
            "INFO" if exit_code == EXIT_OK else "WARN",
            "reply_sent",
            f"chat={chat} modality={modality} status={final_status} exit={exit_code} xhr={len(send_xhrs_summary)}",
            db_path=db_path,
        )
        return sanitize_surrogates({
            "ok": exit_code == EXIT_OK,
            "tab_role": "chat",
            "chat_tab_created": bool(chat_ensured.get("created", False)),
            "dry_run": False,
            "sent": True,
            "verified": exit_code == EXIT_OK,
            "modality": modality,
            "task_id": resolved_tid,
            "task_id_is_auto": task_id_is_auto,
            "target_key": eff_target_key,
            "ledger_status": final_status,
            "cid": arb.get("msg_id") or None,
            "reason": arb.get("reason", ""),
            "detail": arb.get("detail", ""),
            "error": None if exit_code == EXIT_OK else (arb.get("reason") or "chat_send_unverified"),
            "composer_cleared": composer_cleared,
            "toast_text": toast_text,
            "rate_limited": rate_limited,
            **({"cooldown": cooldown_info} if cooldown_info else {}),
            "input_refocused": bool(focus_post.get("focused")),
            "send_xhrs": send_xhrs_summary[:8],
            "chat": chat,
            "image": img_check,
            "image_send": image_send_info,
            "quote": quote_info,
            "mentions": mention_info,
            **diag_info,
        }), exit_code
    except Exception as exc:
        if claimed:
            fb_status = ledger.STATUS_UNKNOWN_NEED_AUDIT if dispatched_any else ledger.STATUS_FAILED_DEFINITE
            fb_code = EXIT_UNKNOWN_AUDIT if dispatched_any else EXIT_FAILED_DEFINITE
            err_msg = f"chat_send_exception:{type(exc).__name__}:{exc}"[:300]
            try:
                ledger.mark(resolved_tid, eff_target_key, action_type, fb_status, detail=err_msg, db_path=db_path)
                db.db_set_state("fsm_state", "IDLE", db_path=db_path)
            except Exception:
                pass
            return sanitize_surrogates({
                "ok": False,
                "tab_role": "chat",
                "dry_run": False,
                "sent": dispatched_any,
                "verified": False,
                "task_id": resolved_tid,
                "task_id_is_auto": task_id_is_auto,
                "target_key": eff_target_key,
                "ledger_status": fb_status,
                "error": err_msg,
                "chat": chat,
            }), fb_code
        raise
    finally:
        if owns_cdp and cdp is not None:
            cdp.close()


def run_read_chat(
    chat: str,
    *,
    limit: Optional[int] = None,
    scroll_up: int = 0,
    db_path: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    ensure_chat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Read-only structured messages & shared work URLs from a specific private/group conversation."""
    t0 = time.time()
    req_scroll = clamp_scroll_up_steps(scroll_up)
    effective_limit = (200 if req_scroll > 0 else 15) if limit is None else max(1, int(limit))

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_chat = ensure_chat_fn or cdp_rt.ensure_chat_tab
    _ensure_open = ensure_open_fn or ensure_conversation_open

    cdp, chat_ensured = _connect_chat(bring_to_front=True)
    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH
        if not cdp_rt.is_chat_url(health.get("url", "")):
            cdp.call("Page.navigate", {"url": config.CHAT_URL})
            _ensure_chat(wait_hydrated=True, timeout=12.0)

        opened = _ensure_open(cdp, chat)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(
                cdp, "read_chat_open_failed", hint={"chat": chat}
            )
            return {
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "chat": chat,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **d,
            }, EXIT_FAILED_DEFINITE

        if req_scroll > 0:
            res = scroll_chat_history_up(cdp, steps=req_scroll, chat_name=chat, limit=effective_limit)
        else:
            res = collect_chat_messages(cdp, chat, limit=effective_limit)
            res["scroll_up_steps"] = 0
            res["loaded_more"] = False

        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat_tab_created"] = bool((chat_ensured or {}).get("created", False))
        res["found_via"] = opened.get("found_via")
        return sanitize_surrogates(res), (EXIT_OK if res.get("ok") else EXIT_FAILED_DEFINITE)
    finally:
        cdp.close()


def run_chat_react(
    chat: str,
    *,
    target_query: str = "last_other",
    emoji_query: str = "",
    send: bool = False,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """React with an emoji to a specific message in a /chat conversation (default dry-run, --send executes)."""
    t0 = time.time()
    gate_info = evaluate_chat_send_gates(chat, bool(send), db_path=db_path, send_env_file=send_env_file)
    blocked_by = gate_info["blocked_by"]

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open

    cdp, chat_ensured = _connect_chat(bring_to_front=True)
    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH
        if not cdp_rt.is_chat_url(health.get("url", "")):
            return {"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health.get('url', '')}"}, 1

        if not blocked_by:
            guard = guards.evaluate_write_safety_guards(
                "chat_react",
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not guard["ok"]:
                return sanitize_surrogates({
                    "ok": False,
                    "ms": round((time.time() - t0) * 1000, 1),
                    "tab_role": "chat",
                    "dry_run": False,
                    "reacted": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": chat,
                }), EXIT_BLOCKED_GATE

        opened = _ensure_open(cdp, chat)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(
                cdp, "chat_react_open_failed", hint={"chat": chat}
            )
            return {
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **d,
            }, EXIT_FAILED_DEFINITE

        res = react_to_message_in_open_chat(
            cdp,
            chat_name=chat,
            target_query=target_query,
            emoji_query=emoji_query,
            dry_run=bool(blocked_by),
        )
        if not blocked_by:
            if res.get("ok") or res.get("reacted"):
                try:
                    guards.record_write_fuse_event("chat_react", target_key=chat, db_path=db_path)
                except Exception:
                    pass
            if res.get("ok"):
                guards.reset_cooldown_streak_on_success(db_path=db_path)
            else:
                toast = safety.capture_visible_toast(cdp)
                if toast and safety.RATE_LIMIT_MSG_RE.search(toast):
                    res["rate_limited"] = True
                    try:
                        res["cooldown"] = guards.record_rate_limit_cooldown(f"chat_react:{toast}", db_path=db_path)
                    except Exception:
                        pass
        if not res.get("ok") and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(cdp, "chat_react_failed", hint={"chat": chat, "error": res.get("error", "")}))
        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat"] = chat
        res["chat_tab_created"] = bool((chat_ensured or {}).get("created", False))
        if blocked_by:
            res["blocked_by"] = blocked_by
        db.log_event(
            "INFO" if res.get("ok") else "WARN",
            "chat_react_dryrun" if blocked_by else "chat_react",
            f"chat={chat} target={target_query} emoji={emoji_query} ok={res.get('ok')}",
            db_path=db_path,
        )
        return sanitize_surrogates(res), (EXIT_OK if res.get("ok") else EXIT_FAILED_DEFINITE)
    finally:
        cdp.close()


def run_chat_recall(
    chat: str,
    *,
    target_query: str = "last_me",
    send: bool = False,
    db_path: Optional[Union[Path, str]] = None,
    send_env_file: Optional[Union[Path, str]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    health_check_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    ensure_open_fn: Optional[Callable[[Any, str], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """Recall one of OUR OWN messages in a /chat conversation (default dry-run, --send executes)."""
    t0 = time.time()
    gate_info = evaluate_chat_send_gates(chat, bool(send), db_path=db_path, send_env_file=send_env_file)
    blocked_by = gate_info["blocked_by"]

    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_open = ensure_open_fn or ensure_conversation_open

    cdp, chat_ensured = _connect_chat(bring_to_front=True)
    try:
        health = health_check_fn(cdp) if health_check_fn else _default_health_check(cdp, db_path=db_path)
        if not health.get("logged_in") or health.get("captcha_detected"):
            return {"ok": False, "tab_role": "chat", "fsm_state": "PAUSED_FOR_HUMAN", "page": health}, EXIT_CAPTCHA_OR_AUTH
        if not cdp_rt.is_chat_url(health.get("url", "")):
            return {"ok": False, "tab_role": "chat", "error": f"chat_tab_not_on_chat_url:{health.get('url', '')}"}, 1

        if not blocked_by:
            guard = guards.evaluate_write_safety_guards(
                "chat_recall",
                cdp=cdp,
                db_path=db_path,
                send_env_file=send_env_file,
            )
            if not guard["ok"]:
                return sanitize_surrogates({
                    "ok": False,
                    "ms": round((time.time() - t0) * 1000, 1),
                    "tab_role": "chat",
                    "dry_run": False,
                    "recalled": False,
                    "error": guard["error"],
                    "blocked_by": guard["blocked_by"],
                    "safety_guards": guard,
                    "chat": chat,
                }), EXIT_BLOCKED_GATE

        opened = _ensure_open(cdp, chat)
        if not opened.get("ok"):
            d = {} if "diag_screenshot" in opened else diag.capture_failure_diag(
                cdp, "chat_recall_open_failed", hint={"chat": chat}
            )
            return {
                "ok": False,
                "tab_role": "chat",
                "error": opened.get("error"),
                "blocked_by": blocked_by,
                **{k: opened[k] for k in ("diag_screenshot", "diag_bytes", "diag_hint") if k in opened},
                **d,
            }, EXIT_FAILED_DEFINITE

        res = recall_message_in_open_chat(
            cdp,
            chat_name=chat,
            target_query=target_query,
            dry_run=bool(blocked_by),
        )
        if not blocked_by:
            if res.get("ok") or res.get("recalled"):
                try:
                    guards.record_write_fuse_event("chat_recall", target_key=chat, db_path=db_path)
                except Exception:
                    pass
            if res.get("ok"):
                guards.reset_cooldown_streak_on_success(db_path=db_path)
            elif res.get("error") != "cannot_recall_other_users_message":
                toast = safety.capture_visible_toast(cdp)
                if toast and safety.RATE_LIMIT_MSG_RE.search(toast):
                    res["rate_limited"] = True
                    try:
                        res["cooldown"] = guards.record_rate_limit_cooldown(f"chat_recall:{toast}", db_path=db_path)
                    except Exception:
                        pass
        exit_code = EXIT_OK if res.get("ok") else (EXIT_INVALID_ARG if res.get("error") == "cannot_recall_other_users_message" else EXIT_FAILED_DEFINITE)
        if exit_code == EXIT_FAILED_DEFINITE and "diag_screenshot" not in res:
            res.update(diag.capture_failure_diag(cdp, "chat_recall_failed", hint={"chat": chat, "error": res.get("error", "")}))
        res["ms"] = round((time.time() - t0) * 1000, 1)
        res["tab_role"] = "chat"
        res["chat"] = chat
        res["chat_tab_created"] = bool((chat_ensured or {}).get("created", False))
        if blocked_by:
            res["blocked_by"] = blocked_by
        db.log_event(
            "INFO" if res.get("ok") else "WARN",
            "chat_recall_dryrun" if blocked_by else "chat_recall",
            f"chat={chat} target={target_query} ok={res.get('ok')} err={res.get('error', '')}",
            db_path=db_path,
        )
        return sanitize_surrogates(res), exit_code
    finally:
        cdp.close()


def run_dm_user(
    target: str,
    *,
    wait: float = 2.5,
    no_park: bool = False,
    db_path: Optional[Union[Path, str]] = None,
    connect_work_fn: Optional[Callable[..., Any]] = None,
    connect_chat_fn: Optional[Callable[..., Tuple[Any, Dict[str, Any]]]] = None,
    ensure_chat_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    list_tabs_fn: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    click_fn: Optional[Callable[[Any, float, float], None]] = None,
    safety_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    park_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    locate_btn_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
    inspect_drawer_fn: Optional[Callable[[Any], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], int]:
    """
    Initiate a DM thread from a creator's profile (/user/<sec_uid>) while strictly preserving
    dual-Tab isolation (NEVER leaves or navigates work Tab onto /chat).
    Preserves SSR dead-button hydration polling & #21 park-work-before-chat-tab ordering.
    """
    t0 = time.time()
    try:
        profile_url = normalize_dm_profile_url(target)
    except ValueError as e:
        return {"ok": False, "tab_role": "work", "error": str(e), "target": target}, EXIT_INVALID_ARG

    _connect_work = connect_work_fn or (lambda **kw: cdp_rt.connect_tab(role="work", **kw))
    _connect_chat = connect_chat_fn or cdp_rt.connect_chat_hydrated
    _ensure_chat = ensure_chat_fn or cdp_rt.ensure_chat_tab
    _list_tabs = list_tabs_fn or cdp_rt.list_page_tabs
    _click = click_fn or human_move_and_click
    _check_safety = safety_fn or safety.check_safety
    _park = park_fn or cdp_rt.park_work_and_refocus_chat
    _locate_btn = locate_btn_fn or locate_profile_dm_button
    _inspect_drawer = inspect_drawer_fn or inspect_inline_dm_drawer

    cdp = _connect_work(bring_to_front=True)
    work_tid = getattr(cdp, "target_id", "")
    should_park = not bool(no_park)
    try:
        if hasattr(cdp, "pause_media"):
            cdp.pause_media()
        cdp.call("Page.navigate", {"url": profile_url})
        wait_base = max(0.8, float(wait))
        time.sleep(min(2.0, wait_base))
        if hasattr(cdp, "pause_media"):
            cdp.pause_media()

        s_res = _check_safety(cdp)
        if s_res.get("captcha_detected") or s_res.get("login_expired"):
            db.log_safety_pause("dm_user_safety", f"url={s_res.get('url')}", db_path=db_path)
            return {"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": s_res}, EXIT_CAPTCHA_OR_AUTH

        # Poll for profile SPA hydration (SSR renders a dead '私信' button before hydrating ~4.5s on Pi 5)
        btn = _locate_btn(cdp)
        hydrate_dl = time.time() + max(9.0, wait_base + 6.5)
        while (not btn.get("found") or not btn.get("hydrated", True)) and time.time() < hydrate_dl:
            time.sleep(0.45)
            if hasattr(cdp, "pause_media"):
                cdp.pause_media()
            btn = _locate_btn(cdp)
        if not btn.get("found"):
            s_post = _check_safety(cdp)
            if s_post.get("captcha_detected") or s_post.get("login_expired"):
                db.log_safety_pause("dm_user_safety", f"url={s_post.get('url')}", db_path=db_path)
                return {"ok": False, "tab_role": "work", "fsm_state": "PAUSED_FOR_HUMAN", "safety": s_post}, EXIT_CAPTCHA_OR_AUTH

        profile_title = str(cdp.eval_js("document.title || ''") or "").strip()
        if not btn.get("found"):
            d = diag.capture_failure_diag(cdp, "dm_user_button_not_found", hint={"profile_url": profile_url})
            return {
                "ok": False,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "work",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "error": "profile_dm_button_not_found",
                **d,
            }, EXIT_FAILED_DEFINITE

        href = str(btn.get("href") or "").strip()
        target_attr = str(btn.get("target_attr") or "").strip()
        if href and cdp_rt.is_chat_url(urllib.parse.urljoin("https://www.douyin.com", href)) and target_attr != "_blank":
            dm_url = urllib.parse.urljoin("https://www.douyin.com", href)
            chat_cdp, _ = _connect_chat(bring_to_front=True)
            try:
                chat_cdp.call("Page.navigate", {"url": dm_url})
                _ensure_chat(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            return sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "chat_tab_navigated",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_url": cur_chat_url,
                "chat_title": cur_chat_title,
            }), EXIT_OK

        tabs_before = {t.get("id", "") for t in _list_tabs()}
        _click(cdp, btn["x"], btn["y"])

        new_chat_tabs = []
        work_url_after = ""
        drawer: Dict[str, Any] = {"open": False}
        click_dl = time.time() + 3.5
        while True:
            time.sleep(0.5)
            tabs_after = _list_tabs()
            new_tabs = [t for t in tabs_after if t.get("id", "") not in tabs_before]
            new_chat_tabs = [t for t in new_tabs if cdp_rt.is_chat_url(t.get("url", ""))]
            work_url_after = str(cdp.eval_js("location.href") or "").strip()
            if cdp_rt.is_chat_url(work_url_after) or new_chat_tabs:
                break
            drawer = _inspect_drawer(cdp)
            if drawer.get("open") or time.time() >= click_dl:
                break

        # Regression #21: Park work Tab FIRST so work_tid is no longer on /chat before connect_chat_hydrated!
        if cdp_rt.is_chat_url(work_url_after):
            _park(cdp, work_target_id=work_tid)
            should_park = False
            chat_cdp, _ = _connect_chat(bring_to_front=True)
            try:
                if work_url_after != getattr(chat_cdp, "tab_url", ""):
                    chat_cdp.call("Page.navigate", {"url": work_url_after})
                    _ensure_chat(wait_hydrated=True, timeout=10.0)
                cur_chat_title = str(chat_cdp.eval_js("document.title || ''") or "").strip()
                cur_chat_url = str(chat_cdp.eval_js("location.href") or "").strip()
            finally:
                chat_cdp.close()
            return sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "handed_off_to_chat_tab",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_url": cur_chat_url,
                "chat_title": cur_chat_title,
            }), EXIT_OK

        if new_chat_tabs:
            ntab = new_chat_tabs[0]
            time.sleep(1.0)
            refreshed = next((t for t in _list_tabs() if t.get("id") == ntab.get("id")), ntab)
            return sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "chat",
                "mode": "new_chat_tab_opened",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "chat_target_id": refreshed.get("id", ""),
                "chat_url": refreshed.get("url", ""),
                "chat_title": refreshed.get("title", ""),
            }), EXIT_OK

        if drawer.get("open"):
            return sanitize_surrogates({
                "ok": True,
                "ms": round((time.time() - t0) * 1000, 1),
                "tab_role": "work",
                "mode": drawer.get("kind") or "im_dialog",
                "profile_url": profile_url,
                "profile_title": profile_title,
                "drawer": drawer,
                "note": "私信弹窗 [data-e2e=im-dialog] 已在个人主页打开（work Tab 未跳转 /chat）；如需继续发消息请传 --no-park 或切回 chat Tab。",
            }), EXIT_OK

        toast = safety.capture_visible_toast(cdp)
        d = diag.capture_failure_diag(cdp, "dm_thread_not_opened", hint={"profile_url": profile_url})
        return sanitize_surrogates({
            "ok": False,
            "ms": round((time.time() - t0) * 1000, 1),
            "tab_role": "work",
            "profile_url": profile_url,
            "profile_title": profile_title,
            "dm_button": btn,
            "toast_text": toast,
            "error": "dm_thread_not_opened_after_click",
            **d,
        }), EXIT_FAILED_DEFINITE
    finally:
        try:
            if should_park:
                _park(cdp, work_target_id=work_tid)
        except Exception:
            pass
        cdp.close()


__all__ = [
    "send_chat_message",
    "run_read_chat",
    "run_chat_react",
    "run_chat_recall",
    "run_dm_user",
]
