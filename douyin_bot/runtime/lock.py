#!/usr/bin/env python3
"""
douyin_bot.runtime.lock — Cross-platform ancestor PID detection, run-with-lock.sh auto-wrap,
and pure-Python file-lock fallback for standalone pip/uv installations.

Linux reads /proc/<pid>/stat with zero subprocess overhead.
macOS/BSD falls back to `ps -o ppid= -p <pid>` (strictly shell=False).
When `bin/run-with-lock.sh` is unavailable (e.g. standalone wheel installation),
`ensure_locked()` falls back to `python3 -m douyin_bot.runtime.lock`.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, List, Optional, Set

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


def _try_lock_file_nonblocking(fh: Any) -> bool:
    """Acquire an exclusive non-blocking POSIX file lock on open file object `fh` (Linux / macOS / WSL2)."""
    if os.name == "nt":
        raise RuntimeError(
            "Native Win32 Python is unsupported by design; run douyin-bot inside WSL2 (Ubuntu/Debian) "
            "for full native POSIX compatibility."
        )

    import fcntl

    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        return False


def acquire_file_lock(
    lockfile: Path,
    wait_sec: Optional[float] = None,
) -> Optional[Any]:
    """
    Acquire an exclusive POSIX file lock on `lockfile` (Linux / macOS / WSL2).
    Returns the open file handle (caller keeps open until unlock) or None if busy/timed out.
    """
    if os.name == "nt":
        raise RuntimeError(
            "Native Win32 Python is unsupported by design; run douyin-bot inside WSL2 (Ubuntu/Debian) "
            "for full native POSIX compatibility."
        )
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lockfile, "a+", encoding="utf-8")
    wait_mode = wait_sec is not None
    deadline = time.monotonic() + max(0.0, float(wait_sec or 0.0))
    while True:
        if _try_lock_file_nonblocking(fh):
            return fh
        if not wait_mode:
            fh.close()
            return None
        rem = deadline - time.monotonic()
        if rem <= 0:
            fh.close()
            return None
        time.sleep(min(0.05, max(0.005, rem)))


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
    """Re-exec through run-with-lock.sh (or pure-Python POSIX lock module if installed as wheel)."""
    if os.name == "nt":
        raise RuntimeError(
            "Native Win32 Python is unsupported by design; run douyin-bot inside WSL2 (Ubuntu/Debian) "
            "for full native POSIX compatibility."
        )
    if is_already_under_lock(lockfile=lockfile, env_flag=env_flag):
        return
    wrapper = lock_wrapper or config.LOCK_WRAPPER
    env = os.environ.copy()
    env[config.LOCK_ENV_FLAG] = "1"
    if env_flag:
        env[env_flag] = "1"
    if lockfile:
        env["DOUYIN_BOT_LOCKFILE"] = str(lockfile)
    script_path = os.path.abspath(entry_script or sys.argv[0])
    extra_args = list(sys.argv[1:]) if argv is None else list(argv)
    sp = Path(script_path)
    if entry_script is None and sp.name == "__main__.py" and sp.parent.name == "douyin_bot":
        target_exec = [sys.executable, "-m", "douyin_bot", *extra_args]
    else:
        target_exec = [sys.executable, script_path, *extra_args]

    if os.path.exists(wrapper):
        cmd = [
            wrapper,
            "--wait",
            str(lock_wait),
            "--timeout",
            str(lock_timeout),
            "--owner",
            owner,
            "--",
            *target_exec,
        ]
        os.execve(wrapper, cmd, env)

    # Standalone pip/uv wheel POSIX fallback: use built-in Python lock runner
    py_cmd = [
        sys.executable,
        "-m",
        "douyin_bot.runtime.lock",
        "--wait",
        str(lock_wait),
        "--timeout",
        str(lock_timeout),
        "--owner",
        owner,
        "--",
        *target_exec,
    ]
    os.execve(sys.executable, py_cmd, env)


def _run_python_lock_cli(raw_argv: Optional[List[str]] = None) -> int:
    """Pure-Python equivalent of run-with-lock.sh for wheel installs and non-bash hosts."""
    args_in = list(sys.argv[1:] if raw_argv is None else raw_argv)
    cmd_args: List[str] = []
    if "--" in args_in:
        idx = args_in.index("--")
        opt_part, cmd_args = args_in[:idx], args_in[idx + 1 :]
    else:
        opt_part = args_in

    parser = argparse.ArgumentParser(prog="python3 -m douyin_bot.runtime.lock")
    parser.add_argument("--nonblock", action="store_true", default=False)
    parser.add_argument("--wait", type=float, default=None)
    parser.add_argument("--busy-exit", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--owner", default="")
    ns, rest = parser.parse_known_args(opt_part)
    target_cmd = cmd_args or rest
    if not target_cmd:
        print("[douyin-bot-lock] Missing command to run", file=sys.stderr)
        return 2

    mode = "wait" if (ns.wait is not None and not ns.nonblock) else "nonblock"
    busy_exit = ns.busy_exit if ns.busy_exit is not None else (75 if mode == "wait" else 0)
    owner = ns.owner or os.path.basename(target_cmd[0])

    lf_str = (
        config._read_env("DOUYIN_BOT_LOCKFILE", legacy="SEESTARS_LOCKFILE", default="")
        or config.DEFAULT_LOCKFILE
    )
    lf_path = Path(lf_str)
    meta_path = Path(f"{lf_str}.meta")

    fh = acquire_file_lock(lf_path, wait_sec=ns.wait if mode == "wait" else None)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if fh is None:
        holder = "unknown"
        if meta_path.is_file():
            try:
                holder = meta_path.read_text(encoding="utf-8", errors="replace").strip() or "unknown"
            except OSError:
                holder = "unknown"
        err_name = "lock_wait_timeout" if mode == "wait" else "lock_busy"
        msg = (
            f"[douyin-bot-lock] 等待锁超时 ({ns.wait}s)，放弃执行 (now={now_iso}, holder={holder})"
            if mode == "wait"
            else f"[douyin-bot-lock] 上一轮任务仍在运行，跳过本次触发 (now={now_iso}, holder={holder})"
        )
        if busy_exit == 0:
            print(msg)
        else:
            print(msg, file=sys.stderr)
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": err_name,
                        "exit_code": busy_exit,
                        "owner": owner,
                        "mode": mode,
                        "wait_sec": ns.wait,
                        "holder": holder,
                        "detail": msg,
                    },
                    ensure_ascii=False,
                )
            )
        return busy_exit

    cmd_summary = target_cmd[0]
    if len(target_cmd) >= 2 and os.path.basename(target_cmd[0]) in (
        "python",
        "python3",
        "bash",
        "sh",
        "douyin-ctl.py",
        "douyin-ctl",
    ):
        cmd_summary = f"{target_cmd[0]} {target_cmd[1]}"

    try:
        tmp_meta = Path(f"{meta_path}.tmp.{os.getpid()}")
        meta_payload = json.dumps(
            {
                "pid": os.getpid(),
                "owner": owner,
                "mode": mode,
                "wait_sec": ns.wait,
                "timeout_sec": ns.timeout,
                "started_at": now_iso,
                "cmd": cmd_summary,
            },
            ensure_ascii=False,
        )
        fd = os.open(str(tmp_meta), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as mf:
            mf.write(meta_payload + "\n")
        tmp_meta.replace(meta_path)

        proc = subprocess.Popen(target_cmd, shell=False)
        try:
            rc = proc.wait(timeout=ns.timeout if ns.timeout and ns.timeout > 0 else None)
            return int(rc)
        except subprocess.TimeoutExpired:
            try:
                proc.send_signal(signal.SIGTERM)
            except OSError:
                pass
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait()
            end_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            msg = f"[douyin-bot-lock] 命令执行超时 ({ns.timeout}s)，已终止 (now={end_iso}, owner={owner})"
            print(msg, file=sys.stderr)
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "command_timeout",
                        "exit_code": 124,
                        "owner": owner,
                        "timeout_sec": ns.timeout,
                        "detail": msg,
                    },
                    ensure_ascii=False,
                )
            )
            return 124
    finally:
        try:
            meta_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


__all__ = [
    "get_ancestor_pids",
    "is_already_under_lock",
    "acquire_file_lock",
    "ensure_locked",
]


if __name__ == "__main__":
    raise SystemExit(_run_python_lock_cli())
