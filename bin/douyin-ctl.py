#!/usr/bin/env python3
"""
bin/douyin-ctl.py — Backward-compatible CLI script binding `douyin_bot.cli` into local module globals.

Works seamlessly both when invoked directly (`./bin/douyin-ctl.py ...`) and when dynamically loaded
via `importlib.util.spec_from_file_location` + `unittest.mock.patch.object` without `sys.modules` registration.
"""
from __future__ import annotations

import contextlib
import functools
import sys
import types
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BIN_DIR.parent
for _p in (str(_REPO_ROOT), str(_BIN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from douyin_bot import cli as _cli  # noqa: E402

__version__ = _cli.__version__


def _rebind_function(fn: types.FunctionType) -> types.FunctionType:
    bound = types.FunctionType(
        fn.__code__,
        globals(),
        name=fn.__name__,
        argdefs=fn.__defaults__,
        closure=fn.__closure__,
    )
    bound.__kwdefaults__ = fn.__kwdefaults__
    bound.__annotations__ = dict(getattr(fn, "__annotations__", {}) or {})
    functools.update_wrapper(bound, fn)
    return bound


for _k, _v in vars(_cli).items():
    if _k.startswith("__"):
        continue
    _wrapped = getattr(_v, "__wrapped__", None)
    if isinstance(_wrapped, types.FunctionType) and _wrapped.__module__ == _cli.__name__:
        globals()[_k] = contextlib.contextmanager(_rebind_function(_wrapped))
    elif isinstance(_v, types.FunctionType) and _v.__module__ == _cli.__name__:
        globals()[_k] = _rebind_function(_v)
    else:
        globals()[_k] = _v


if __name__ == "__main__":
    main()  # type: ignore[name-defined]  # noqa: F821
