#!/usr/bin/env python3
"""
douyin_bot.runtime.config — Unified DOUYIN_BOT_* configuration with single-point
read-only legacy SEESTARS_* deprecation fallback and cross-platform system probes.

Design guarantees:
  - Default state dir: ~/.local/share/douyin-bot; default tmp dir: /tmp/douyin-bot.
  - Legacy SEESTARS_* / DOUYIN_SELF_NICKNAME / DOUYIN_*_LOCKED fallback lives ONLY here,
    emitting at most one stderr deprecation notice per legacy variable per process
    (never polluting stdout JSON).
  - Zero shell=True in system probes; safe fallbacks when vcgencmd/free/systemctl are absent.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

_WARNED_LEGACY_ENVS: Set[str] = set()

LEGACY_LOCK_ENV_FLAGS: Tuple[str, ...] = (
    "DOUYIN_CTL_LOCKED",
    "DOUYIN_READ_LOCKED",
    "DOUYIN_COMMENT_LOCKED",
    "DOUYIN_REACT_LOCKED",
    "DOUYIN_SHARE_LOCKED",
    "DOUYIN_DIGEST_LOCKED",
)

SEND_ENV_KEY_ALIASES: Tuple[Tuple[str, str], ...] = (
    ("DOUYIN_BOT_ALLOW_SEND", "SEESTARS_ALLOW_SEND"),
    ("DOUYIN_BOT_SELF_NICKNAME", "DOUYIN_SELF_NICKNAME"),
    ("DOUYIN_BOT_EXTRA_SENSITIVE_REGEX", "SEESTARS_EXTRA_SENSITIVE_REGEX"),
    ("DOUYIN_BOT_FUSE_LIKE_24H", "SEESTARS_FUSE_LIKE_24H"),
    ("DOUYIN_BOT_FUSE_FAVORITE_24H", "SEESTARS_FUSE_FAVORITE_24H"),
    ("DOUYIN_BOT_FUSE_COMMENT_24H", "SEESTARS_FUSE_COMMENT_24H"),
    ("DOUYIN_BOT_FUSE_FOLLOW_24H", "SEESTARS_FUSE_FOLLOW_24H"),
    ("DOUYIN_BOT_FUSE_SHARE_24H", "SEESTARS_FUSE_SHARE_24H"),
    ("DOUYIN_BOT_FUSE_CHAT_1H", "SEESTARS_FUSE_CHAT_1H"),
)


def reset_deprecation_warnings() -> None:
    """Clear per-process legacy-env warning cache (intended for unit tests)."""
    _WARNED_LEGACY_ENVS.clear()


def _warn_legacy_env(legacy_name: str, primary_name: str) -> None:
    if legacy_name in _WARNED_LEGACY_ENVS:
        return
    _WARNED_LEGACY_ENVS.add(legacy_name)
    try:
        print(
            f"[douyin-bot] DEPRECATED env {legacy_name} is deprecated; use {primary_name} instead.",
            file=sys.stderr,
        )
    except Exception:
        pass


def _read_env(
    primary: str,
    legacy: Optional[Union[str, Sequence[str]]] = None,
    default: str = "",
) -> str:
    """Single-point env reader with read-only legacy deprecation fallback (stderr only)."""
    val = (os.environ.get(primary) or "").strip()
    if val:
        return val
    legacy_names: Tuple[str, ...]
    if not legacy:
        legacy_names = ()
    elif isinstance(legacy, str):
        legacy_names = (legacy,)
    else:
        legacy_names = tuple(legacy)
    for leg in legacy_names:
        leg_val = (os.environ.get(leg) or "").strip()
        if leg_val:
            _warn_legacy_env(leg, primary)
            return leg_val
    return default


def _env_path(
    primary: str,
    legacy: Optional[str],
    default_path: Union[Path, str],
) -> Path:
    raw = _read_env(primary, legacy=legacy, default="")
    if raw:
        return Path(raw).expanduser()
    return Path(default_path).expanduser()


def _resolve_bin_dir() -> Path:
    raw = _read_env("DOUYIN_BOT_BIN_DIR", legacy="SEESTARS_BIN_DIR", default="")
    if raw:
        return Path(raw).expanduser()
    candidate = Path(__file__).resolve().parents[2] / "bin"
    if candidate.exists():
        return candidate
    opt_new = Path("/opt/douyin-bot/bin")
    if opt_new.exists():
        return opt_new
    opt_legacy = Path("/opt/seestars/bin")
    if opt_legacy.exists():
        return opt_legacy
    return opt_new


def is_loopback_cdp_host(host: Optional[str]) -> bool:
    """Return True iff `host` is a safe local loopback host (never 0.0.0.0 / LAN / public IP)."""
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        import ipaddress

        addr = ipaddress.ip_address(h)
        return bool(addr.is_loopback and not addr.is_unspecified)
    except ValueError:
        return False


def validate_cdp_http_endpoint(
    url: str,
    allow_remote: Optional[bool] = None,
) -> str:
    """
    Enforce local-loopback-only CDP endpoints by default to prevent accidental RCE exposure.
    Non-loopback endpoints require explicit `DOUYIN_BOT_ALLOW_REMOTE_CDP=1`.
    """
    import urllib.parse

    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        raise ValueError(f"Invalid CDP endpoint scheme in {url!r}")
    if is_loopback_cdp_host(parsed.hostname):
        return cleaned
    remote_ok = (
        allow_remote
        if allow_remote is not None
        else (_read_env("DOUYIN_BOT_ALLOW_REMOTE_CDP", default="0") == "1")
    )
    if not remote_ok:
        raise ValueError(
            f"Refused non-loopback CDP endpoint {cleaned!r}: bind Chromium to 127.0.0.1 "
            "or forward via SSH local tunnel (set DOUYIN_BOT_ALLOW_REMOTE_CDP=1 only on a trusted encrypted mesh)."
        )
    return cleaned


def _strip_matching_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


# Core paths & constants
STATE_DIR: Path = _env_path(
    "DOUYIN_BOT_STATE_DIR",
    "SEESTARS_STATE_DIR",
    Path.home() / ".local" / "share" / "douyin-bot",
)
BIN_DIR: Path = _resolve_bin_dir()
TMP_DIR: Path = _env_path("DOUYIN_BOT_TMP_DIR", "SEESTARS_TMP_DIR", "/tmp/douyin-bot")
LOG_DIR: Path = _env_path("DOUYIN_BOT_LOG_DIR", None, STATE_DIR / "logs")

CDP_HTTP: str = _read_env(
    "DOUYIN_BOT_CDP_HTTP",
    legacy="SEESTARS_CDP_HTTP",
    default="http://127.0.0.1:9222",
).rstrip("/")
CHAT_URL: str = "https://www.douyin.com/chat"
WORK_PARK_URL: str = "about:blank"
STATE_DB: Path = STATE_DIR / "state.db"
SEND_ENV_FILE: Path = STATE_DIR / "send.env"
REFS_DIR: Path = STATE_DIR
LOCK_WRAPPER: str = str(BIN_DIR / "run-with-lock.sh")
DEFAULT_LOCKFILE: str = _read_env(
    "DOUYIN_BOT_LOCKFILE",
    legacy="SEESTARS_LOCKFILE",
    default=str(STATE_DIR / "patrol.lock"),
)
LOCK_ENV_FLAG: str = "DOUYIN_BOT_LOCKED"
CHROMIUM_SERVICE: str = _read_env("DOUYIN_BOT_CHROMIUM_SERVICE", default="")

HEADER_SAFE_TOP: float = 68.0
TARGET_TAG_ATTR: str = "data-dybot-target"

# Cap DevTools Network response buffer memory on 4GB Pi 5 (64MB total / 8MB per resource).
NETWORK_ENABLE_PARAMS: Dict[str, int] = {
    "maxTotalBufferSize": 64 * 1024 * 1024,
    "maxResourceBufferSize": 8 * 1024 * 1024,
}
LOGIN_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss", "sid_tt", "uid_tt"})


def load_send_env(send_env_file: Optional[Union[Path, str]] = None) -> Dict[str, str]:
    """
    Parse send.env key=value lines. Mirrors DOUYIN_BOT_* <-> legacy SEESTARS_* keys in the
    returned dict so both new runtime callers and unrefactored bin/*.py scripts work seamlessly.
    """
    env_path = Path(send_env_file) if send_env_file is not None else SEND_ENV_FILE
    env: Dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = _strip_matching_quotes(v)
    for primary, legacy in SEND_ENV_KEY_ALIASES:
        if primary in env and legacy not in env:
            env[legacy] = env[primary]
        elif legacy in env and primary not in env:
            env[primary] = env[legacy]
    return env


def read_config_value(
    primary: str,
    legacy: Optional[str] = None,
    *,
    default: str = "",
    send_env_file: Optional[Union[Path, str]] = None,
    loaded_env: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve a setting: os.environ (primary -> legacy) then send.env (primary -> legacy) -> default."""
    env_val = _read_env(primary, legacy=legacy, default="")
    if env_val:
        return env_val
    file_map = loaded_env if loaded_env is not None else load_send_env(send_env_file)
    # Check raw file keys carefully so deprecation fires only if legacy was used without primary
    p_val = (file_map.get(primary) or "").strip()
    if p_val:
        return p_val
    if legacy:
        l_val = (file_map.get(legacy) or "").strip()
        if l_val:
            _warn_legacy_env(legacy, primary)
            return l_val
    return default


def is_send_allowed(
    send_env_file: Optional[Union[Path, str]] = None,
    loaded_env: Optional[Dict[str, str]] = None,
) -> bool:
    """Return True iff DOUYIN_BOT_ALLOW_SEND (or legacy SEESTARS_ALLOW_SEND) == '1' in send.env."""
    file_map = loaded_env if loaded_env is not None else load_send_env(send_env_file)
    return (file_map.get("DOUYIN_BOT_ALLOW_SEND") or file_map.get("SEESTARS_ALLOW_SEND") or "0").strip() == "1"


def get_default_self_author(send_env_file: Optional[Union[Path, str]] = None) -> str:
    """Resolve default self nickname for comment dedupe from env or gitignored send.env."""
    return read_config_value(
        "DOUYIN_BOT_SELF_NICKNAME",
        "DOUYIN_SELF_NICKNAME",
        default="",
        send_env_file=send_env_file,
    )


# ---------------------------------------------------------------------------
# Cross-Platform System Probes (Zero shell=True, Safe Fallbacks)
# ---------------------------------------------------------------------------

def _run_cmd_safe(argv: List[str], timeout: float = 3.0) -> Optional[str]:
    if not argv or not shutil.which(argv[0]):
        return None
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        out = (proc.stdout or "").strip()
        return out if out else None
    except (OSError, subprocess.SubprocessError):
        return None


def probe_temperature() -> Optional[str]:
    """Read SoC/CPU temperature via vcgencmd (Pi) or /sys/class/thermal (Linux); None if unavailable."""
    vc = _run_cmd_safe(["vcgencmd", "measure_temp"])
    if vc:
        return vc
    thermal = Path("/sys/class/thermal/thermal_zone0/temp")
    if thermal.is_file():
        try:
            milli_c = int(thermal.read_text(encoding="utf-8").strip())
            return f"temp={milli_c / 1000.0:.1f}'C"
        except (OSError, ValueError):
            pass
    return None


def probe_throttled() -> Optional[str]:
    """Read Raspberry Pi throttle flags via vcgencmd; None on non-Pi hosts."""
    return _run_cmd_safe(["vcgencmd", "get_throttled"])


def _format_iec_bytes(kib: int, human: bool) -> str:
    if not human:
        return str(int(round(kib / 1024.0)))
    mib = kib / 1024.0
    if mib >= 1024.0:
        return f"{mib / 1024.0:.1f}Gi"
    return f"{mib:.0f}Mi"


def probe_memory(human: bool = False) -> Dict[str, Optional[str]]:
    """Read RAM & swap usage via `free` or `/proc/meminfo` (no shell=True); None on unsupported OS."""
    flag = "-h" if human else "-m"
    out = _run_cmd_safe(["free", flag])
    if out:
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        mem_str: Optional[str] = None
        swap_str: Optional[str] = None
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 7:
                unit = "" if human else "MB"
                mem_str = f"{parts[2]}/{parts[1]}{unit} (avail {parts[6]}{unit})"
        if len(lines) >= 3:
            parts = lines[2].split()
            if len(parts) >= 3:
                unit = "" if human else "MB"
                swap_str = f"{parts[2]}/{parts[1]}{unit}"
        return {"mem": mem_str, "swap": swap_str}

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            vals: Dict[str, int] = {}
            for ln in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" in ln:
                    k, rest = ln.split(":", 1)
                    toks = rest.strip().split()
                    if toks and toks[0].isdigit():
                        vals[k.strip()] = int(toks[0])
            mem_total = vals.get("MemTotal", 0)
            mem_avail = vals.get("MemAvailable", vals.get("MemFree", 0))
            mem_used = max(0, mem_total - mem_avail)
            swap_total = vals.get("SwapTotal", 0)
            swap_free = vals.get("SwapFree", 0)
            swap_used = max(0, swap_total - swap_free)
            unit = "" if human else "MB"
            mem_str = (
                f"{_format_iec_bytes(mem_used, human)}/{_format_iec_bytes(mem_total, human)}{unit} "
                f"(avail {_format_iec_bytes(mem_avail, human)}{unit})"
                if mem_total > 0
                else None
            )
            swap_str = (
                f"{_format_iec_bytes(swap_used, human)}/{_format_iec_bytes(swap_total, human)}{unit}"
                if swap_total >= 0 and "SwapTotal" in vals
                else None
            )
            return {"mem": mem_str, "swap": swap_str}
        except OSError:
            pass

    return {"mem": None, "swap": None}


def probe_chromium_status(
    cdp_http: Optional[str] = None,
    service_name: Optional[str] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """
    Probe Chromium availability without shell=True.
    When DOUYIN_BOT_CHROMIUM_SERVICE is configured and systemctl exists, checks systemd.
    Otherwise directly probes CDP HTTP /json/version.
    """
    svc = (
        service_name.strip()
        if service_name is not None
        else _read_env("DOUYIN_BOT_CHROMIUM_SERVICE", default="")
    )
    if svc and shutil.which("systemctl"):
        status = _run_cmd_safe(["systemctl", "is-active", svc], timeout=timeout) or "inactive"
        return {
            "active": status == "active",
            "status": status,
            "source": "systemd",
            "service": svc,
            "browser": None,
        }

    base = (cdp_http or CDP_HTTP).rstrip("/")
    try:
        validate_cdp_http_endpoint(base)
    except ValueError as exc:
        return {
            "active": False,
            "status": "blocked_non_loopback",
            "source": "cdp_http",
            "service": svc or None,
            "browser": None,
            "error": str(exc),
        }
    try:
        with urllib.request.urlopen(f"{base}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        browser = data.get("Browser") if isinstance(data, dict) else None
        return {
            "active": bool(browser),
            "status": "active" if browser else "unknown",
            "source": "cdp_http",
            "service": svc or None,
            "browser": browser,
        }
    except Exception:
        return {
            "active": False,
            "status": "down",
            "source": "cdp_http",
            "service": svc or None,
            "browser": None,
        }


def probe_system_metrics(human: bool = False, cdp_http: Optional[str] = None) -> Dict[str, Any]:
    """Combined cross-platform host & Chromium probe (never raises, zero shell=True)."""
    mem_info = probe_memory(human=human)
    return {
        "temp": probe_temperature(),
        "throttled": probe_throttled(),
        "mem": mem_info.get("mem"),
        "swap": mem_info.get("swap"),
        "chromium": probe_chromium_status(cdp_http=cdp_http),
    }


__all__ = [
    "LEGACY_LOCK_ENV_FLAGS",
    "SEND_ENV_KEY_ALIASES",
    "STATE_DIR",
    "BIN_DIR",
    "TMP_DIR",
    "LOG_DIR",
    "CDP_HTTP",
    "CHAT_URL",
    "WORK_PARK_URL",
    "STATE_DB",
    "SEND_ENV_FILE",
    "REFS_DIR",
    "LOCK_WRAPPER",
    "DEFAULT_LOCKFILE",
    "LOCK_ENV_FLAG",
    "CHROMIUM_SERVICE",
    "HEADER_SAFE_TOP",
    "TARGET_TAG_ATTR",
    "NETWORK_ENABLE_PARAMS",
    "LOGIN_COOKIE_NAMES",
    "_read_env",
    "_env_path",
    "_resolve_bin_dir",
    "is_loopback_cdp_host",
    "validate_cdp_http_endpoint",
    "_strip_matching_quotes",
    "reset_deprecation_warnings",
    "load_send_env",
    "read_config_value",
    "is_send_allowed",
    "get_default_self_author",
    "probe_temperature",
    "probe_throttled",
    "probe_memory",
    "probe_chromium_status",
    "probe_system_metrics",
]
