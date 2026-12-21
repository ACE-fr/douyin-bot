#!/usr/bin/env bash
set -u
LOG="/var/log/seestars/watchdog.log"
DB="/var/lib/seestars/state.db"
LOCKFILE="/var/lib/seestars/patrol.lock"
UNPARK_STAMP="/tmp/seestars-work-unparked-since"
IDLE_PARK_SEC=600
TS="$(date -Iseconds)"

TEMP_RAW="$(vcgencmd measure_temp 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)?' | head -n1 || echo 0)"
TEMP_INT="${TEMP_RAW%.*}"
THROTTLED="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2 || echo unknown)"
DISK_PCT="$(df / | awk 'NR==2{gsub("%",""); print $5}')"
MEM_AVAIL="$(free -m | awk 'NR==2{print $7}')"
CHROMIUM_OK="$(systemctl is-active douyin-chromium.service 2>/dev/null || echo down)"

ALERTS=""
[ "${TEMP_INT:-0}" -ge 75 ] && ALERTS="${ALERTS} high_temp:${TEMP_RAW}C"
[ "${THROTTLED}" != "0x0" ] && [ "${THROTTLED}" != "unknown" ] && ALERTS="${ALERTS} throttled:${THROTTLED}"
[ "${DISK_PCT:-0}" -ge 85 ] && ALERTS="${ALERTS} disk:${DISK_PCT}%"
[ "${MEM_AVAIL:-9999}" -lt 300 ] && ALERTS="${ALERTS} low_mem:${MEM_AVAIL}MB"
[ "${CHROMIUM_OK}" != "active" ] && ALERTS="${ALERTS} chromium:${CHROMIUM_OK}"

if [ -n "${ALERTS}" ]; then
  echo "${TS} WARN${ALERTS} mem_avail=${MEM_AVAIL}MB temp=${TEMP_RAW}C disk=${DISK_PCT}%" >> "${LOG}"
  sqlite3 "${DB}" "INSERT INTO events(level, action, detail) VALUES('WARN', 'watchdog', '${ALERTS}');" 2>/dev/null || true
fi

# Chat-Tab self-healing & idle work-Tab auto-park safety net:
# When Chromium is active and no task holds patrol.lock:
#   1. If no page tab is on douyin.com/chat, auto-restore it via douyin-ctl.py ensure-chat.
#   2. If a non-/chat work Tab stays off about:blank for >= 10 minutes, park it cleanly to release RAM & CPU.
if [ "${CHROMIUM_OK}" = "active" ]; then
  if ( exec 9>"${LOCKFILE}" && flock -n 9 ) 2>/dev/null; then
    TABS_JSON="$(curl -fsS --max-time 2 http://127.0.0.1:9222/json/list 2>/dev/null || true)"
    HAS_CHAT=""
    WORK_URL=""
    if [ -n "${TABS_JSON}" ]; then
      TAB_PROBE="$(printf '%s' "${TABS_JSON}" | /opt/seestars/venv/bin/python -c '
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
      if [ -n "${TAB_PROBE}" ]; then
        HAS_CHAT="${TAB_PROBE%%|*}"
        WORK_URL="${TAB_PROBE#*|}"
      fi
    fi

    if [ "${HAS_CHAT}" = "0" ]; then
      if /opt/seestars/bin/run-with-lock.sh --busy-exit 75 --owner watchdog-chat /opt/seestars/bin/douyin-ctl.py ensure-chat >/dev/null 2>&1; then
        echo "${TS} INFO auto_restored_chat_tab" >> "${LOG}"
        sqlite3 "${DB}" "INSERT INTO events(level, action, detail) VALUES('INFO', 'auto_restored_chat_tab', 'watchdog restored missing /chat tab');" 2>/dev/null || true
      fi
    fi

    NOW_EPOCH="$(date +%s)"
    if [ -n "${WORK_URL}" ]; then
      if [ -f "${UNPARK_STAMP}" ]; then
        SINCE="$(cat "${UNPARK_STAMP}" 2>/dev/null || echo "${NOW_EPOCH}")"
        AGE=$(( NOW_EPOCH - SINCE ))
        if [ "${AGE}" -ge "${IDLE_PARK_SEC}" ]; then
          if /opt/seestars/bin/run-with-lock.sh --busy-exit 75 --owner watchdog-park /opt/seestars/bin/douyin-ctl.py park-work >/dev/null 2>&1; then
            rm -f "${UNPARK_STAMP}"
            echo "${TS} INFO auto_parked_idle_work_tab age=${AGE}s url=${WORK_URL}" >> "${LOG}"
            sqlite3 "${DB}" "INSERT INTO events(level, action, detail) VALUES('INFO', 'watchdog_auto_park', 'age=${AGE}s');" 2>/dev/null || true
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

# Cap watchdog.log to last 400 lines to protect TF card
if [ -f "${LOG}" ] && [ "$(wc -l < "${LOG}")" -gt 600 ]; then
  tail -n 400 "${LOG}" > "${LOG}.tmp" && mv "${LOG}.tmp" "${LOG}"
fi
