#!/usr/bin/env python3
"""
douyin_read.py — Thin compatibility facade re-exporting `douyin_bot.features.read.*`.

All implementation lives in `douyin_bot/features/read/`. Attribute assignments
(e.g. `unittest.mock.patch.object(dread, ...)`) are transparently mirrored onto
every owning submodule in `douyin_bot.features.read`.
"""
from __future__ import annotations

import subprocess
import sys
import time
import types
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

from douyin_bot.features import read as _pkg  # noqa: E402
from douyin_bot.features.read import *  # noqa: E402, F401, F403
from douyin_bot.features.read import (  # noqa: E402, F401
    CDPClient,
    DEFAULT_OUT_DIR,
    NetworkCapture,
    cdpmod,
    websocket,
    _already_under_lock,
    _artifact_group_key,
    _browser_seek_and_check,
    _budget_from_args,
    _build_video_storyboard,
    _call_js_fn_retry,
    _capture_article_inline_screenshots,
    _clean_caption_text,
    _collect_audio_urls,
    _collect_play_urls,
    _detail_indicates_article,
    _detect_work_on_page,
    _emit_heartbeat_safe,
    _empty_audio_info,
    _eval_js_retry,
    _extract_article_dom,
    _extract_comment_text,
    _extract_interaction_sticker_texts,
    _extract_note_meta,
    _extract_work_id_from_prefix,
    _extract_work_stats,
    _extract_work_summary,
    _fetch_caption_text,
    _ffmpeg_extract_audio,
    _ffmpeg_extract_frame,
    _find_and_click_expand_reply_buttons,
    _flip_note_slide,
    _get_ancestor_pids,
    _get_note_carousel_state,
    _is_comment_by_author,
    _is_http_url,
    _is_xhr_article_complete,
    _list_managed_artifacts,
    _locate_expand_reply_button,
    _maybe_capture_read_diag,
    _maybe_reexec_with_lock,
    _normalize_dom_comment_item,
    _open_note_comments_tab,
    _parse_caption_timestamp,
    _parse_url_query_params,
    _probe_page_type_dom,
    _read_article_on_page,
    _read_comments_on_page,
    _read_dom_comments_snapshot,
    _read_jpeg_size,
    _read_note_on_page,
    _read_video_on_page,
    _reset_visible_comment_list_scroll_top,
    _safe_int,
    _scroll_visible_comment_list,
    _select_storyboard_frames,
    _strip_markdown_to_paragraphs,
    _summarize_detect_info,
    _try_switch_comment_sort,
    _wait_slide_settled,
    _add_comments_arguments,
)

_SYNC_TARGETS: Dict[str, Tuple[types.ModuleType, ...]] = {}
for _mod in (_pkg,) + _pkg.SUBMODULES:
    for _sym in list(vars(_mod).keys()):
        if _sym.startswith("__"):
            continue
        _prev = _SYNC_TARGETS.get(_sym, ())
        if _mod not in _prev:
            _SYNC_TARGETS[_sym] = _prev + (_mod,)


class _FacadeModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for target_mod in _SYNC_TARGETS.get(name, ()):
            if hasattr(target_mod, name):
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
    _pkg.main()
