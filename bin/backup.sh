#!/usr/bin/env bash
# 每日轻量脱敏归档（零常驻负载，按需定期本地/云端备份）
# 严格只打包代码、配置、state.db 一致性快照与巡检日志尾部；绝不含抖音 Cookie、send.env 或任何凭据！
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
STATE_DIR="${DOUYIN_BOT_STATE_DIR:-${SEESTARS_STATE_DIR:-${HOME}/.local/share/douyin-bot}}"
LOG_DIR="${DOUYIN_BOT_LOG_DIR:-${STATE_DIR}/logs}"
TMP_DIR="${DOUYIN_BOT_TMP_DIR:-${SEESTARS_TMP_DIR:-/tmp/douyin-bot}}"
BACKUP_DIR="${DOUYIN_BOT_BACKUP_DIR:-${STATE_DIR}/backups}"

PYTHON_BIN="${APP_DIR}/venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3 2>/dev/null || echo python3)"
fi

mkdir -p "${BACKUP_DIR}" "${TMP_DIR}"
chmod 700 "${BACKUP_DIR}"

TS="$(date +%Y%m%d-%H%M)"
STAGE="$(mktemp -d "${TMP_DIR}/douyin-bot-bk.XXXXXX")"
trap 'rm -rf "${STAGE}"' EXIT

mkdir -p "${STAGE}/bin" "${STAGE}/config" "${STAGE}/state"

# 1. Scripts, package & non-secret config (excluding backups, __pycache__, *.env)
cp -a "${APP_DIR}"/bin/*.py "${APP_DIR}"/bin/*.sh "${STAGE}/bin/" 2>/dev/null || true
if [[ -d "${APP_DIR}/douyin_bot" ]]; then
  cp -a "${APP_DIR}/douyin_bot" "${STAGE}/douyin_bot"
  find "${STAGE}/douyin_bot" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
  find "${STAGE}/douyin_bot" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete 2>/dev/null || true
fi
cp -a "${APP_DIR}/pyproject.toml" "${APP_DIR}/requirements.txt" "${STAGE}/" 2>/dev/null || true
cp -a "${APP_DIR}"/config/chromium-flags*.txt "${APP_DIR}/config/send.env.example" "${STAGE}/config/" 2>/dev/null || true

# 2. Consistent WAL-safe SQLite snapshot using Python sqlite3 backup API
if [[ -f "${STATE_DIR}/state.db" ]]; then
  "${PYTHON_BIN}" - "${STATE_DIR}/state.db" "${STAGE}/state/state.db" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path, timeout=10.0)
dst = sqlite3.connect(dst_path)
try:
    src.execute("PRAGMA busy_timeout = 10000")
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
fi

# 3. Tail of non-sensitive local logs (capped)
if [[ -f "${LOG_DIR}/watchdog.log" ]]; then
  tail -n 200 "${LOG_DIR}/watchdog.log" > "${STAGE}/state/watchdog-tail.log"
fi
if [[ -f "${LOG_DIR}/blocked-protocols.log" ]]; then
  tail -n 100 "${LOG_DIR}/blocked-protocols.log" > "${STAGE}/state/blocked-protocols-tail.log"
fi

# 4. Pack & keep only latest 7 rolling archives (< 1MB total)
ARCHIVE="${BACKUP_DIR}/douyin-bot-backup-${TS}.tar.gz"
tar -C "${STAGE}" -czf "${ARCHIVE}" .
chmod 600 "${ARCHIVE}"
ln -sfn "${ARCHIVE}" "${BACKUP_DIR}/latest.tar.gz"

# Prune older than latest 7
ls -1t "${BACKUP_DIR}"/douyin-bot-backup-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
echo "BACKUP_OK ${ARCHIVE} ($(du -h "${ARCHIVE}" | awk '{print $1}'))"
