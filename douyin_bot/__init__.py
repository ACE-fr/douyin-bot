#!/usr/bin/env python3
"""douyin_bot — Lightweight pure-CDP Douyin Web automation package."""
from __future__ import annotations

import site
import sys
from pathlib import Path
from typing import Optional

from ._facades import ensure_facade_imports

__version__ = "2.1.0"


def _bootstrap_repo_venv(repo_root: Optional[Path] = None) -> Optional[Path]:
    """
    Auto-register repo-local venv site-packages on PEP 668 systems when invoked
    via system `#!/usr/bin/env python3` outside an activated virtualenv.
    Returns the registered site-packages Path if added, else None.
    """
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return None
    base = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    candidates = (
        base / "venv" / "lib" / py_ver / "site-packages",
        base / "venv" / "lib64" / py_ver / "site-packages",
        base / ".venv" / "lib" / py_ver / "site-packages",
        base / ".venv" / "lib64" / py_ver / "site-packages",
    )
    for sp in candidates:
        if sp.is_dir():
            sp_str = str(sp)
            if sp_str not in sys.path:
                site.addsitedir(sp_str)
            return sp
    return None


_bootstrap_repo_venv()
ensure_facade_imports()

__all__ = ["__version__", "_bootstrap_repo_venv", "ensure_facade_imports"]
