#!/usr/bin/env python3
"""
douyin_bot.runtime.lock — Cross-platform ancestor PID detection and run-with-lock.sh auto-wrap.

Linux reads /proc/<pid>/stat with zero subprocess overhead.
macOS/BSD falls back to `ps -o ppid= -p <pid>` (strictly shell=False).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Set

from . import config


def _read_ppid_proc(pid: int) -> Optional[int]:
    proc_stat = Path(f"/proc/{pid}/stat")
    if not proc_stat.is_file():
        return None
    try:
        stat_text = proc_stat.read_text(encoding="utf-8")
        rp = stat_text.rfind(")")
        if rp < 0:
            return None
        fields = stat_text[rp + 2 :].split()
        if len(fields) < 2:
            return None
        return int(fields[1])
    except (OSError, ValueError, IndexError):
        return None


def _read_ppid_ps(pid: int) -> Optional[int]:
    try:
        proc = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            shell=False,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        return int(raw.splitlines()[0].strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_ancestor_pids(start_pid: Optional[int] = None) -> Set[int]:
    """Return {current_pid, parent_pid, ...} using /proc first and ps fallback on macOS."""
    pids: Set[int] = set()
    self_pid = os.getpid()
    pid = int(start_pid) if start_pid is not None else self_pid
    seen: Set[int] = set()
    use_proc = Path("/proc").is_dir()

    while pid > 1 and pid not in seen:
        seen.add(pid)
        pids.add(pid)
        ppid: Optional[int] = _read_ppid_proc(pid) if use_proc else None
        if ppid is None:
            if pid == self_pid:
                ppid = os.getppid()
            else:
                ppid = _read_ppid_ps(pid)
        if ppid is None or ppid <= 1:
            break
        pid = ppid
    return pids


def is_already_under_lock(
    lockfile: Optional[str] = None,
    env_flag: Optional[str] = None,
    ancestor_pids: Optional[Set[int]] = None,
) -> bool:
    """Return True if current process already runs inside run-with-lock.sh (prevents deadlock)."""
    if os.environ.get(config.LOCK_ENV_FLAG) == "1":
        return True
    if env_flag and os.environ.get(env_flag) == "1":
        if env_flag in config.LEGACY_LOCK_ENV_FLAGS:
            config._warn_legacy_env(env_flag, config.LOCK_ENV_FLAG)
        return True
    # Also recognize any legacy DOUYIN_*_LOCKED marker set by an outer script
    if config._read_env(config.LOCK_ENV_FLAG, legacy=config.LEGACY_LOCK_ENV_FLAGS, default="") == "1":
        return True

    lf = (
        lockfile
        or config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default="")
        or config.DEFAULT_LOCKFILE
    )
    meta_path = Path(f"{lf}.meta")
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        holder_pid = int(meta.get("pid") or 0)
    except Exception:
        return False
    if holder_pid <= 1:
        return False
    ancestors = ancestor_pids if ancestor_pids is not None else get_ancestor_pids()
    return holder_pid in ancestors


def ensure_locked(
    owner: str,
    lock_wait: float = 60.0,
    lock_timeout: float = 180.0,
    env_flag: str = config.LOCK_ENV_FLAG,
    lockfile: Optional[str] = None,
    argv: Optional[List[str]] = None,
    entry_script: Optional[str] = None,
    lock_wrapper: Optional[str] = None,
) -> None:
    """Re-exec through run-with-lock.sh if not already holding the lock."""
    if is_already_under_lock(lockfile=lockfile, env_flag=env_flag):
        return
    wrapper = lock_wrapper or config.LOCK_WRAPPER
    if not os.path.exists(wrapper):
        return
    env = os.environ.copy()
    env[config.LOCK_ENV_FLAG] = "1"
    if env_flag:
        env[env_flag] = "1"
    script_path = os.path.abspath(entry_script or sys.argv[0])
    extra_args = list(sys.argv[1:]) if argv is None else list(argv)
    cmd = [
        wrapper,
        "--wait",
        str(lock_wait),
        "--timeout",
        str(lock_timeout),
        "--owner",
        owner,
        "--",
        sys.executable,
        script_path,
        *extra_args,
    ]
    os.execve(wrapper, cmd, env)


__all__ = [
    "get_ancestor_pids",
    "is_already_under_lock",
    "ensure_locked",
]
