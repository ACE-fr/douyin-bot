#!/usr/bin/env python3
"""
douyin_react.py — Thin compatibility facade re-exporting `douyin_bot.features.react.*`.

All implementation lives in `douyin_bot/features/react/`. Attribute assignments
(e.g. `unittest.mock.patch.object(dr, ...)`) are transparently mirrored onto
every owning submodule in `douyin_bot.features.react`.
"""
from __future__ import annotations

import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

from douyin_bot.features import react as _pkg  # noqa: E402
from douyin_bot.features.react import *  # noqa: E402, F401, F403
from douyin_bot.features.react import (  # noqa: E402, F401
    ReactNetworkCapture,
    cdpmod,
    da,
    dc,
    _already_under_lock,
    _default_dryrun_shot_path,
    _make_cmd_handler,
    _maybe_reexec_with_lock,
    _rect_center,
    _rect_is_visible,
    _resolve_target_arg,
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
