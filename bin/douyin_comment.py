#!/usr/bin/env python3
"""
douyin_comment.py — Thin compatibility facade re-exporting `douyin_bot.features.comment.*`.

All implementation lives in `douyin_bot/features/comment/{helpers,reply_modal,publish}.py`.
Attribute patches (such as `unittest.mock.patch.object(dc, ...)`) are transparently
mirrored onto the owning feature submodules for 100% backward test compatibility.
"""
from __future__ import annotations

import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_BIN_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BIN_DIR.parent
for _p in (str(_REPO_ROOT), str(_BIN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import douyin_actions as da  # noqa: E402, F401
import douyin_cdp as cdpmod  # noqa: E402, F401

from douyin_bot.features.comment import (  # noqa: E402
    helpers as _helpers,
    publish as _publish,
    reply_modal as _reply_modal,
)
from douyin_bot.features.comment import (  # noqa: E402, F401
    AWEME_DETAIL_URL_RE,
    CAPTCHA_MSG_RE,
    CDP_HTTP,
    COMMENT_LIST_URL_RE,
    COMMENT_REPLY_LIST_URL_RE,
    COMMENT_RESTRICTED_DOM_RE,
    DEFAULT_COMMENT_TIMEOUT,
    DEFAULT_DRYRUN_SHOT,
    DEFAULT_HEARTBEAT_INTERVAL,
    DEFAULT_LOCKFILE,
    EXIT_BLOCKED_GATE,
    EXIT_CAPTCHA_OR_AUTH,
    EXIT_FAILED_DEFINITE,
    EXIT_INVALID_ARG,
    EXIT_OK,
    EXIT_RUNTIME_ERR,
    EXIT_UNKNOWN_AUDIT,
    HEADER_SAFE_TOP,
    INPUT_MAX_HEIGHT,
    INPUT_MIN_HEIGHT,
    INPUT_MIN_WIDTH,
    LOCK_WRAPPER,
    MAX_COMMENT_CHARS,
    PUBLISH_URL_RE,
    SEND_ENV_FILE,
    SENSITIVE_PATTERNS,
    STATE_DB,
    UNIVERSAL_EDITOR_ENGINES,
    WORK_PARK_URL,
    ActionBudget,
    CDPClient,
    CommentNetworkCapture,
    _already_under_lock,
    _collect_xhr_comments_from_net,
    _comment_text_matches,
    _enrich_dom_items_with_xhr,
    _get_ancestor_pids,
    _is_transient_nav_error,
    _maybe_reexec_with_lock,
    _merge_xhr_and_dom_comments,
    _resolve_args_fields,
    add_comment_arguments,
    browser_cdp_call,
    call_js_fn,
    check_comment_restriction,
    check_duplicate_comments,
    check_safety,
    check_three_signals,
    classify_publish_outcome,
    clear_draft_editor,
    click_and_wait_three_signals,
    click_reply_and_wait_composer,
    close_reply_composer_cleanly,
    cmd_comment,
    collect_comment_input_candidates,
    collect_dom_comment_items_with_meta,
    compute_safe_click_point,
    count_matching_all_dom_comments,
    db_get_state,
    detect_page_type,
    evaluate_comment_restriction,
    evaluate_ledger_precheck,
    expand_comment_section,
    extract_aweme_id,
    extract_new_dom_comment_cid,
    get_work_tab,
    is_chat_url,
    list_page_tabs,
    load_send_env,
    locate_and_prepare_input_box,
    locate_and_prepare_reply_button,
    log_info_event,
    log_safety_pause,
    main,
    needs_scroll_into_view,
    normalize_comment_text,
    park_work_and_refocus_chat,
    parse_publish_payload,
    parse_target,
    read_and_stop_playback,
    read_comments_snapshot,
    read_draft_signals,
    read_thread_replies_for_item,
    register_comment_subparser,
    resolve_comment_ledger_key,
    run_comment,
    scroll_and_find_comment_item,
    scroll_visible_comment_list,
    select_comment_input_candidate,
    select_reply_target_comment,
    validate_comment_text,
    verify_comment_by_insert_ids,
    verify_draft_text,
)

_OWNER_MODULES: Tuple[types.ModuleType, ...] = (_helpers, _reply_modal, _publish)
_SYNC_TARGETS: Dict[str, Tuple[types.ModuleType, ...]] = {}
for _mod in _OWNER_MODULES:
    for _sym in dir(_mod):
        if _sym.startswith("__"):
            continue
        _prev = _SYNC_TARGETS.get(_sym, ())
        if _mod not in _prev:
            _SYNC_TARGETS[_sym] = _prev + (_mod,)


class _FacadeModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            setattr(target_mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            if hasattr(target_mod, name):
                delattr(target_mod, name)


_orig_mod = sys.modules.get(__name__)
if _orig_mod is not None and not isinstance(_orig_mod, _FacadeModule):
    _proxy = _FacadeModule(__name__, __doc__)
    _proxy.__dict__.update(_orig_mod.__dict__)
    sys.modules[__name__] = _proxy


if __name__ == "__main__":
    main()
