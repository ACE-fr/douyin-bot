#!/usr/bin/env python3
"""douyin_bot.features.browse — Modular feed, discovery, notifications, follow & single-session engage."""
from __future__ import annotations

import time

from . import discovery, feed, parsers_common, parsers_notice_follow, profile_search, social
from .parsers_common import *  # noqa: F401, F403
from .parsers_notice_follow import *  # noqa: F401, F403
from .feed import *  # noqa: F401, F403
from .profile_search import *  # noqa: F401, F403
from .discovery import *  # noqa: F401, F403
from .social import *  # noqa: F401, F403

SUBMODULES = (parsers_common, parsers_notice_follow, feed, profile_search, discovery, social)
