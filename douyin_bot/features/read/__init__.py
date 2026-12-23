#!/usr/bin/env python3
"""douyin_bot.features.read — Modular read-only work & comment inspection package."""
from __future__ import annotations

import subprocess
import time
import urllib.request

from . import (
    article,
    aweme,
    captions,
    comments,
    common,
    media,
    note,
    replies,
    video,
)
from .common import *  # noqa: F401, F403
from .captions import *  # noqa: F401, F403
from .media import *  # noqa: F401, F403
from .comments import *  # noqa: F401, F403
from .replies import *  # noqa: F401, F403
from .note import *  # noqa: F401, F403
from .article import *  # noqa: F401, F403
from .video import *  # noqa: F401, F403
from .aweme import *  # noqa: F401, F403

SUBMODULES = (common, captions, media, comments, replies, note, article, video, aweme)
