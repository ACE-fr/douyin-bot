#!/usr/bin/env python3
"""
bin/douyin_share.py — Backward-compatible thin re-export facade for douyin_bot.features.share.
"""
from __future__ import annotations

import sys
import time  # noqa: F401
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_actions as da  # noqa: E402, F401
import douyin_cdp as cdpmod  # noqa: E402, F401
import douyin_chat  # noqa: E402, F401
import douyin_comment as dc  # noqa: E402, F401
from douyin_bot.features.share import card_share, helpers, popover  # noqa: E402
from douyin_bot.features.share import *  # noqa: E402, F401, F403
from douyin_bot.features.share import __all__ as _SHARE_ALL  # noqa: E402

_SUBMODULES: Tuple[Any, ...] = (helpers, popover, card_share)

_OWNER_MODULES: Dict[str, Tuple[Any, ...]] = {
    "get_work_tab": (helpers, card_share),
    "ensure_chat_tab": (helpers, card_share),
    "get_chat_tab": (helpers, card_share),
    "park_work_and_refocus_chat": (helpers, card_share),
    "CDPClient": (helpers, card_share),
    "locate_and_prepare_share_trigger": (popover, card_share),
    "open_share_popover_via_hover": (popover, card_share),
    "search_recipient_in_popover": (popover, card_share),
    "tag_and_prepare_recipient_share_button": (popover, card_share),
    "read_share_button_post_state": (popover, card_share),
    "maybe_handle_secondary_share_modal": (popover, card_share),
    "capture_share_toast": (popover, card_share),
    "is_share_popover_open": (popover, card_share),
    "close_share_popover": (popover, card_share),
    "inspect_share_popover": (popover,),
    "send_share_note_via_chat_tab": (card_share,),
}


class _FacadeModule(types.ModuleType):
    """Module proxy forwarding attribute patches to the owning share submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        targets = _OWNER_MODULES.get(name)
        if targets is not None:
            for mod in targets:
                if hasattr(mod, name):
                    setattr(mod, name, value)
        else:
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)


if __name__ in sys.modules:
    _cur = sys.modules[__name__]
    if not isinstance(_cur, _FacadeModule):
        _cur.__class__ = _FacadeModule

__all__ = list(_SHARE_ALL) + ["da", "cdpmod", "douyin_chat", "dc", "time"]

if __name__ == "__main__":
    main()
