#!/usr/bin/env bash
# Generic Linux / Raspberry Pi 5 watchdog for douyin-bot.
# - Uses DOUYIN_BOT_* (with read-only fallback to SEESTARS_*).
# - All SQLite event writes use Python sqlite3 with parameterized `?` placeholders (zero SQL string interpolation).
# - Safely falls back when vcgencmd / free / systemctl are absent.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

STATE_DIR="${DOUYIN_BOT_STATE_DIR:-${SEESTARS_STATE_DIR:-${HOME}/.local/share/douyin-bot}}"
LOG_DIR="${DOUYIN_BOT_LOG_DIR:-${STATE_DIR}/logs}"
LOG="${LOG_DIR}/watchdog.log"
DB="${STATE_DIR}/state.db"
LOCKFILE="${DOUYIN_BOT_LOCKFILE:-${SEESTARS_LOCKFILE:-${STATE_DIR}/patrol.lock}}"
TMP_DIR="${DOUYIN_BOT_TMP_DIR:-${SEESTARS_TMP_DIR:-/tmp/douyin-bot}}"
UNPARK_STAMP="${TMP_DIR}/work-unparked-since"
CDP_HTTP="${DOUYIN_BOT_CDP_HTTP:-${SEESTARS_CDP_HTTP:-http://127.0.0.1:9222}}"
CDP_HTTP="${CDP_HTTP%/}"
CHROMIUM_SERVICE="${DOUYIN_BOT_CHROMIUM_SERVICE:-}"
IDLE_PARK_SEC="${DOUYIN_BOT_IDLE_PARK_SEC:-600}"

PYTHON_BIN="${APP_DIR}/venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3 2>/dev/null || echo python3)"
fi

mkdir -p "${LOG_DIR}" "${TMP_DIR}" 2>/dev/null || true
TS="$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z)"

log_db_event() {
  local level="$1"
  local action="$2"
  local detail="$3"
  "${PYTHON_BIN}" - "${DB}" "${level}" "${action}" "${detail}" <<'PY' 2>/dev/null || true
import sqlite3, sys
from pathlib import Path

db_path, level, action, detail = sys.argv[1:5]
p = Path(db_path)
p.parent.mkdir(parents=True, exist_ok=True)
con = sqlite3.connect(str(p), timeout=10.0)
try:
    con.execute("PRAGMA busy_timeout = 10000")
    try:
        con.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    con.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT, action TEXT, "
        "detail TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    con.execute(
        "INSERT INTO events(level, action, detail) VALUES(?, ?, ?)",
        (level, action, detail[:500]),
    )
    con.commit()
finally:
    con.close()
PY
}

# 1. Cross-platform temperature probe
TEMP_RAW="0"
if command -v vcgencmd >/dev/null 2>&1; then
  TEMP_RAW="$(vcgencmd measure_temp 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)?' | head -n1 || echo 0)"
elif [[ -r /sys/class/thermal/thermal_zone0/temp ]]; then
  MILLI_C="$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0)"
  if [[ "${MILLI_C}" =~ ^[0-9]+$ ]]; then
    TEMP_RAW="$(( MILLI_C / 1000 ))"
  fi
fi
TEMP_INT="${TEMP_RAW%.*}"
[[ "${TEMP_INT}" =~ ^[0-9]+$ ]] || TEMP_INT=0

# 2. Optional Raspberry Pi throttle check
THROTTLED="unknown"
if command -v vcgencmd >/dev/null 2>&1; then
  THROTTLED="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2 || echo unknown)"
fi

# 3. Disk & available memory probes
DISK_PCT="$(df / 2>/dev/null | awk 'NR==2{gsub("%",""); print $5}' || echo 0)"
[[ "${DISK_PCT}" =~ ^[0-9]+$ ]] || DISK_PCT=0

MEM_AVAIL="9999"
if command -v free >/dev/null 2>&1; then
  MEM_AVAIL="$(free -m 2>/dev/null | awk 'NR==2{print $7}' || echo 9999)"
elif [[ -r /proc/meminfo ]]; then
  MEM_AVAIL="$(awk '/^MemAvailable:/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 9999)"
fi
[[ "${MEM_AVAIL}" =~ ^[0-9]+$ ]] || MEM_AVAIL=9999

# 4. Chromium status: systemd service if explicitly configured, else direct CDP /json/version probe
if [[ -n "${CHROMIUM_SERVICE}" ]] && command -v systemctl >/dev/null 2>&1; then
  CHROMIUM_OK="$(systemctl is-active "${CHROMIUM_SERVICE}" 2>/dev/null || echo down)"
else
  if curl -fsS --max-time 2 "${CDP_HTTP}/json/version" >/dev/null 2>&1; then
    CHROMIUM_OK="active"
  else
    CHROMIUM_OK="down"
  fi
fi

ALERTS=""
[[ "${TEMP_INT}" -ge 75 ]] && ALERTS="${ALERTS} high_temp:${TEMP_RAW}C"
[[ "${THROTTLED}" != "0x0" && "${THROTTLED}" != "unknown" && -n "${THROTTLED}" ]] && ALERTS="${ALERTS} throttled:${THROTTLED}"
[[ "${DISK_PCT}" -ge 85 ]] && ALERTS="${ALERTS} disk:${DISK_PCT}%"
[[ "${MEM_AVAIL}" -lt 300 ]] && ALERTS="${ALERTS} low_mem:${MEM_AVAIL}MB"
[[ "${CHROMIUM_OK}" != "active" ]] && ALERTS="${ALERTS} chromium:${CHROMIUM_OK}"

if [[ -n "${ALERTS}" ]]; then
  echo "${TS} WARN${ALERTS} mem_avail=${MEM_AVAIL}MB temp=${TEMP_RAW}C disk=${DISK_PCT}%" >> "${LOG}"
  log_db_event "WARN" "watchdog" "${ALERTS# }"
fi

# Chat-Tab self-healing & idle work-Tab auto-park safety net:
# When Chromium is active and no task holds patrol.lock:
#   1. If no page tab is on douyin.com/chat, auto-restore it via douyin-ctl.py ensure-chat.
#   2. If a non-/chat work Tab stays off about:blank for >= IDLE_PARK_SEC, park it cleanly.
if [[ "${CHROMIUM_OK}" = "active" ]]; then
  mkdir -p "$(dirname -- "${LOCKFILE}")" 2>/dev/null || true
  if ( exec 9>"${LOCKFILE}" && flock -n 9 ) 2>/dev/null; then
    TABS_JSON="$(curl -fsS --max-time 2 "${CDP_HTTP}/json/list" 2>/dev/null || true)"
    HAS_CHAT=""
    WORK_URL=""
    if [[ -n "${TABS_JSON}" ]]; then
      TAB_PROBE="$(printf '%s' "${TABS_JSON}" | "${PYTHON_BIN}" -c '
import sys, json, urllib.parse
try:
    tabs = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if not isinstance(tabs, list):
    sys.exit(0)
has_chat = "0"
work_url = ""
for t in tabs:
    if t.get("type") != "page":
        continue
    u = t.get("url") or ""
    if u.startswith(("devtools://", "chrome://", "chrome-extension://")):
        continue
    p = urllib.parse.urlparse(u)
    host = (p.hostname or "").lower()
    if (host == "douyin.com" or host.endswith(".douyin.com")) and (p.path == "/chat" or p.path.startswith("/chat/")):
        has_chat = "1"
        continue
    if u.startswith("about:blank"):
        continue
    if not work_url:
        work_url = u
print(f"{has_chat}|{work_url}")
' 2>/dev/null || true)"
      if [[ -n "${TAB_PROBE}" ]]; then
        HAS_CHAT="${TAB_PROBE%%|*}"
        WORK_URL="${TAB_PROBE#*|}"
      fi
    fi

    if [[ "${HAS_CHAT}" = "0" ]]; then
      if "${SCRIPT_DIR}/run-with-lock.sh" --busy-exit 75 --owner watchdog-chat "${SCRIPT_DIR}/douyin-ctl.py" ensure-chat >/dev/null 2>&1; then
        echo "${TS} INFO auto_restored_chat_tab" >> "${LOG}"
        log_db_event "INFO" "auto_restored_chat_tab" "watchdog restored missing /chat tab"
      fi
    fi

    NOW_EPOCH="$(date +%s)"
    if [[ -n "${WORK_URL}" ]]; then
      if [[ -f "${UNPARK_STAMP}" ]]; then
        SINCE="$(cat "${UNPARK_STAMP}" 2>/dev/null || echo "${NOW_EPOCH}")"
        [[ "${SINCE}" =~ ^[0-9]+$ ]] || SINCE="${NOW_EPOCH}"
        AGE=$(( NOW_EPOCH - SINCE ))
        if [[ "${AGE}" -ge "${IDLE_PARK_SEC}" ]]; then
          if "${SCRIPT_DIR}/run-with-lock.sh" --busy-exit 75 --owner watchdog-park "${SCRIPT_DIR}/douyin-ctl.py" park-work >/dev/null 2>&1; then
            rm -f "${UNPARK_STAMP}"
            echo "${TS} INFO auto_parked_idle_work_tab age=${AGE}s url=${WORK_URL}" >> "${LOG}"
            log_db_event "INFO" "watchdog_auto_park" "age=${AGE}s"
          fi
        fi
      else
        echo "${NOW_EPOCH}" > "${UNPARK_STAMP}"
      fi
    else
      rm -f "${UNPARK_STAMP}"
    fi
  else
    # A task is actively using the browser -> reset idle clock
    rm -f "${UNPARK_STAMP}"
  fi
fi

# Cap watchdog.log to last 400 lines to protect SD/TF card
if [[ -f "${LOG}" ]] && [[ "$(wc -l < "${LOG}")" -gt 600 ]]; then
  tail -n 400 "${LOG}" > "${LOG}.tmp" && mv "${LOG}.tmp" "${LOG}"
fi
