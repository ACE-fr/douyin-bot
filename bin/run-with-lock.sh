#!/usr/bin/env bash
# 巡检与手动任务统一互斥锁包装器（向后兼容多模式）：
#   默认（无参 / --nonblock）：flock -n，拿不到锁打印持锁信息并安静 exit 0
#   等待模式（--wait <sec>） ：flock -w <sec>，默认超时 exit 75（可用 --busy-exit 覆盖）
#   防卡死兜底（--timeout <sec>）：用 timeout -k 10 <sec> 包装目标命令
#   持锁元数据（--owner <name>）：拿锁后写入 patrol.lock.meta，退出自动清理
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
if [[ -d "${APP_DIR}/venv/bin" && ":${PATH}:" != *":${APP_DIR}/venv/bin:"* ]]; then
  export PATH="${APP_DIR}/venv/bin:${PATH}"
elif [[ -d "${APP_DIR}/.venv/bin" && ":${PATH}:" != *":${APP_DIR}/.venv/bin:"* ]]; then
  export PATH="${APP_DIR}/.venv/bin:${PATH}"
fi

DEFAULT_STATE_DIR="${DOUYIN_BOT_STATE_DIR:-${SEESTARS_STATE_DIR:-${HOME}/.local/share/douyin-bot}}"
LOCKFILE="${DOUYIN_BOT_LOCKFILE:-${SEESTARS_LOCKFILE:-${DEFAULT_STATE_DIR}/patrol.lock}}"
METAFILE="${LOCKFILE}.meta"

MODE="nonblock"
WAIT_SEC=""
BUSY_EXIT=""
TIMEOUT_SEC=""
OWNER=""

usage() {
  cat <<'USAGE'
Usage: run-with-lock.sh [OPTIONS] [--] <command> [args...]

Options (must appear before <command>):
  --nonblock            Non-blocking mode (default): exit immediately if lock is held
  --wait <sec>          Wait up to <sec> seconds for lock (default busy exit: 75)
  --busy-exit <code>    Exit code when lock is busy (0-255; default: 0 for nonblock, 75 for --wait)
  --timeout <sec>       Kill wrapped command after <sec> seconds (timeout -k 10 <sec>)
  --owner <name>        Owner label recorded in patrol.lock.meta
  -h, --help            Show this help message
USAGE
}

is_nonneg_int() {
  [[ "${1:-}" =~ ^[0-9]+$ ]]
}

is_nonneg_num() {
  [[ "${1:-}" =~ ^(0|[1-9][0-9]*)([.][0-9]+)?$ ]]
}

is_pos_num() {
  [[ "${1:-}" =~ ^(0[.][0-9]*[1-9][0-9]*|[1-9][0-9]*([.][0-9]+)?)$ ]]
}

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "${s}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --nonblock)
      MODE="nonblock"
      WAIT_SEC=""
      shift
      ;;
    --wait)
      [[ $# -ge 2 ]] || { echo "[douyin-bot-lock] --wait requires <sec>" >&2; exit 2; }
      MODE="wait"
      WAIT_SEC="$2"
      shift 2
      ;;
    --wait=*)
      MODE="wait"
      WAIT_SEC="${1#*=}"
      shift
      ;;
    --busy-exit)
      [[ $# -ge 2 ]] || { echo "[douyin-bot-lock] --busy-exit requires <code>" >&2; exit 2; }
      BUSY_EXIT="$2"
      shift 2
      ;;
    --busy-exit=*)
      BUSY_EXIT="${1#*=}"
      shift
      ;;
    --timeout)
      [[ $# -ge 2 ]] || { echo "[douyin-bot-lock] --timeout requires <sec>" >&2; exit 2; }
      TIMEOUT_SEC="$2"
      shift 2
      ;;
    --timeout=*)
      TIMEOUT_SEC="${1#*=}"
      shift
      ;;
    --owner)
      [[ $# -ge 2 ]] || { echo "[douyin-bot-lock] --owner requires <name>" >&2; exit 2; }
      OWNER="$2"
      shift 2
      ;;
    --owner=*)
      OWNER="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      echo "[douyin-bot-lock] Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [[ $# -eq 0 ]]; then
  echo "[douyin-bot-lock] Missing command to run" >&2
  usage >&2
  exit 2
fi

if [[ "${MODE}" == "wait" ]] && ! is_nonneg_num "${WAIT_SEC}"; then
  echo "[douyin-bot-lock] Invalid --wait value: ${WAIT_SEC}" >&2
  exit 2
fi

if [[ -n "${TIMEOUT_SEC}" ]] && ! is_pos_num "${TIMEOUT_SEC}"; then
  echo "[douyin-bot-lock] Invalid --timeout value: ${TIMEOUT_SEC}" >&2
  exit 2
fi

if [[ -z "${BUSY_EXIT}" ]]; then
  if [[ "${MODE}" == "wait" ]]; then
    BUSY_EXIT="75"
  else
    BUSY_EXIT="0"
  fi
fi

if ! is_nonneg_int "${BUSY_EXIT}" || (( BUSY_EXIT > 255 )); then
  echo "[douyin-bot-lock] Invalid --busy-exit code: ${BUSY_EXIT} (must be 0-255)" >&2
  exit 2
fi

if [[ -z "${OWNER}" ]]; then
  OWNER="$(basename -- "$1")"
fi

# Sanitized command summary (avoid recording private message bodies in meta)
CMD_SUMMARY="$1"
if [[ $# -ge 2 ]]; then
  case "$(basename -- "$1")" in
    python|python3|bash|sh|douyin-ctl.py)
      CMD_SUMMARY="$1 $2"
      ;;
  esac
fi

LOCK_HELD=0
cleanup() {
  if [[ "${LOCK_HELD}" -eq 1 ]]; then
    rm -f "${METAFILE}" 2>/dev/null || true
  fi
}
trap cleanup EXIT

mkdir -p "$(dirname -- "${LOCKFILE}")"
exec 9>>"${LOCKFILE}"

LOCK_OK=0
if [[ "${MODE}" == "wait" ]]; then
  if flock -w "${WAIT_SEC}" 9; then
    LOCK_OK=1
  fi
else
  if flock -n 9; then
    LOCK_OK=1
  fi
fi

WAIT_JSON="null"
[[ -n "${WAIT_SEC}" ]] && WAIT_JSON="${WAIT_SEC}"
TIMEOUT_JSON="null"
[[ -n "${TIMEOUT_SEC}" ]] && TIMEOUT_JSON="${TIMEOUT_SEC}"

if [[ "${LOCK_OK}" -ne 1 ]]; then
  HOLDER="unknown"
  if [[ -r "${METAFILE}" ]]; then
    HOLDER="$(tr -d '\r\n' < "${METAFILE}" 2>/dev/null || echo unknown)"
    [[ -n "${HOLDER}" ]] || HOLDER="unknown"
  fi
  NOW="$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z)"
  if [[ "${MODE}" == "wait" ]]; then
    ERR_NAME="lock_wait_timeout"
    MSG="[douyin-bot-lock] 等待锁超时 (${WAIT_SEC}s)，放弃执行 (now=${NOW}, holder=${HOLDER})"
  else
    ERR_NAME="lock_busy"
    MSG="[douyin-bot-lock] 上一轮任务仍在运行，跳过本次触发 (now=${NOW}, holder=${HOLDER})"
  fi
  if [[ "${BUSY_EXIT}" -eq 0 ]]; then
    echo "${MSG}"
  else
    echo "${MSG}" >&2
    printf '{"ok":false,"error":"%s","exit_code":%s,"owner":"%s","mode":"%s","wait_sec":%s,"holder":"%s","detail":"%s"}\n' \
      "${ERR_NAME}" \
      "${BUSY_EXIT}" \
      "$(json_escape "${OWNER}")" \
      "$(json_escape "${MODE}")" \
      "${WAIT_JSON}" \
      "$(json_escape "${HOLDER}")" \
      "$(json_escape "${MSG}")"
  fi
  exit "${BUSY_EXIT}"
fi

LOCK_HELD=1
STARTED_AT="$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z)"

META_TMP="${METAFILE}.tmp.$$"
(
  umask 077
  printf '{"pid":%s,"owner":"%s","mode":"%s","wait_sec":%s,"timeout_sec":%s,"started_at":"%s","cmd":"%s"}\n' \
    "$$" \
    "$(json_escape "${OWNER}")" \
    "$(json_escape "${MODE}")" \
    "${WAIT_JSON}" \
    "${TIMEOUT_JSON}" \
    "$(json_escape "${STARTED_AT}")" \
    "$(json_escape "${CMD_SUMMARY}")" > "${META_TMP}"
)
mv -f "${META_TMP}" "${METAFILE}"

set +e
if [[ -n "${TIMEOUT_SEC}" ]]; then
  timeout -k 10 "${TIMEOUT_SEC}" "$@"
  RC=$?
else
  "$@"
  RC=$?
fi
set -e
if [[ -n "${TIMEOUT_SEC}" && "${RC}" -eq 124 ]]; then
  NOW="$(date -Iseconds 2>/dev/null || date +%Y-%m-%dT%H:%M:%S%z)"
  MSG="[douyin-bot-lock] 命令执行超时 (${TIMEOUT_SEC}s)，已终止 (now=${NOW}, owner=${OWNER})"
  echo "${MSG}" >&2
  printf '{"ok":false,"error":"command_timeout","exit_code":%s,"owner":"%s","timeout_sec":%s,"detail":"%s"}\n' \
    "${RC}" \
    "$(json_escape "${OWNER}")" \
    "${TIMEOUT_JSON}" \
    "$(json_escape "${MSG}")"
fi
exit "${RC}"
