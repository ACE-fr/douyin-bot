#!/usr/bin/env python3
"""douyin_bot.features.react — Modular work like/favorite & comment-like package."""
from __future__ import annotations

import time

from . import comment_like, comment_like_helpers, common, work_react, work_react_helpers
from .common import *  # noqa: F401, F403
from .work_react_helpers import *  # noqa: F401, F403
from .work_react import *  # noqa: F401, F403
from .comment_like_helpers import *  # noqa: F401, F403
from .comment_like import *  # noqa: F401, F403

SUBMODULES = (common, work_react_helpers, work_react, comment_like_helpers, comment_like)
