#!/usr/bin/env bash
# Zero-downtime state migration script for Raspberry Pi 5 (v2.1 Section 5.2).
#
# Migrates legacy /var/lib/seestars/{state.db,send.env} -> ~/.local/share/douyin-bot/
# while keeping a full timestamped backup for 1-minute rollback.
#
# Defaults to --dry-run (read-only preview). Pass --apply to execute migration.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

OLD_STATE="${OLD_STATE:-/var/lib/seestars}"
NEW_STATE="${NEW_STATE:-${HOME}/.local/share/douyin-bot}"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="${BACKUP_DIR:-${HOME}/douyin-bot-migration-backup-${TS}}"
APPLY=0

usage() {
  cat <<'EOF'
Usage: scripts/migrate-pi5.sh [options]

Options:
  --dry-run               Preview planned migration steps without modifying disk (default)
  --apply                 Execute backup, copy state.db, rewrite send.env -> DOUYIN_BOT_*, verify WAL/schema
  --old-state <dir>       Legacy state directory (default: /var/lib/seestars)
  --new-state <dir>       Target state directory (default: ~/.local/share/douyin-bot)
  --backup-dir <dir>      Backup directory (default: ~/douyin-bot-migration-backup-<timestamp>)
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) APPLY=0; shift ;;
    --apply) APPLY=1; shift ;;
    --old-state) OLD_STATE="$2"; shift 2 ;;
    --new-state) NEW_STATE="$2"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[migrate-pi5] Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

PYTHON_BIN="${APP_DIR}/venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3 2>/dev/null || echo python3)"
fi

echo "[migrate-pi5] Mode:       $([[ ${APPLY} -eq 1 ]] && echo 'APPLY' || echo 'DRY-RUN (no files modified)')"
echo "[migrate-pi5] Old state:  ${OLD_STATE}"
echo "[migrate-pi5] New state:  ${NEW_STATE}"
echo "[migrate-pi5] Backup dir: ${BACKUP_DIR}"

HAS_DB=0
HAS_ENV=0
[[ -f "${OLD_STATE}/state.db" ]] && HAS_DB=1
[[ -f "${OLD_STATE}/send.env" ]] && HAS_ENV=1

echo "[migrate-pi5] Source state.db: $([[ ${HAS_DB} -eq 1 ]] && echo 'FOUND' || echo 'MISSING')"
echo "[migrate-pi5] Source send.env: $([[ ${HAS_ENV} -eq 1 ]] && echo 'FOUND' || echo 'MISSING')"

if [[ ${HAS_DB} -eq 0 && ${HAS_ENV} -eq 0 ]]; then
  echo "[migrate-pi5] Nothing to migrate from ${OLD_STATE}." >&2
  exit 1
fi

if [[ ${HAS_ENV} -eq 1 ]]; then
  echo "[migrate-pi5] Current send.env variable keys (values hidden):"
  grep -E '^[A-Z0-9_]+=' "${OLD_STATE}/send.env" | cut -d= -f1 | sed 's/^/  - /' || true
fi

if [[ ${APPLY} -eq 0 ]]; then
  echo
  echo "[migrate-pi5] Planned actions:"
  echo "  1. mkdir -p '${BACKUP_DIR}' '${NEW_STATE}/logs' && chmod 700 '${NEW_STATE}' '${BACKUP_DIR}'"
  if [[ ${HAS_DB} -eq 1 ]]; then
    echo "  2. Backup '${OLD_STATE}/state.db' -> '${BACKUP_DIR}/state.db.bak' (WAL-safe copy)"
    echo "  3. Copy '${OLD_STATE}/state.db' -> '${NEW_STATE}/state.db' (chmod 600) and verify WAL + 6 tables"
  fi
  if [[ ${HAS_ENV} -eq 1 ]]; then
    echo "  4. Backup '${OLD_STATE}/send.env' -> '${BACKUP_DIR}/send.env.bak'"
    echo "  5. Convert SEESTARS_* / DOUYIN_SELF_NICKNAME -> DOUYIN_BOT_* into '${NEW_STATE}/send.env' (chmod 600)"
  fi
  echo
  echo "[migrate-pi5] DRY-RUN complete. Re-run with --apply to perform migration."
  exit 0
fi

mkdir -p "${BACKUP_DIR}" "${NEW_STATE}/logs"
chmod 700 "${NEW_STATE}" "${BACKUP_DIR}"

if [[ ${HAS_DB} -eq 1 ]]; then
  # Use Python sqlite3 backup API so active WAL journals are copied consistently
  "${PYTHON_BIN}" - "${OLD_STATE}/state.db" "${BACKUP_DIR}/state.db.bak" "${NEW_STATE}/state.db" <<'PY'
import sqlite3, sys
src_path, bak_path, dst_path = sys.argv[1:4]
for out_path in (bak_path, dst_path):
    src = sqlite3.connect(src_path, timeout=10.0)
    dst = sqlite3.connect(out_path)
    try:
        src.execute("PRAGMA busy_timeout = 10000")
        src.backup(dst)
    finally:
        dst.close()
        src.close()
PY
  chmod 600 "${BACKUP_DIR}/state.db.bak" "${NEW_STATE}/state.db"

  # Ensure WAL mode and all 6 tables exist on the migrated database
  PYTHONPATH="${APP_DIR}" "${PYTHON_BIN}" - "${NEW_STATE}/state.db" <<'PY'
import sys
from douyin_bot.runtime import db

db_path = db.init_db(sys.argv[1])
with db.open_db(db_path) as con:
    mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    tables = sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
print(f"[migrate-pi5] Verified migrated DB: journal_mode={mode} tables={','.join(tables)}")
PY
fi

if [[ ${HAS_ENV} -eq 1 ]]; then
  cp -a "${OLD_STATE}/send.env" "${BACKUP_DIR}/send.env.bak"
  chmod 600 "${BACKUP_DIR}/send.env.bak"
  sed -E \
    -e 's/^SEESTARS_ALLOW_SEND=/DOUYIN_BOT_ALLOW_SEND=/' \
    -e 's/^DOUYIN_SELF_NICKNAME=/DOUYIN_BOT_SELF_NICKNAME=/' \
    -e 's/^SEESTARS_EXTRA_SENSITIVE_REGEX=/DOUYIN_BOT_EXTRA_SENSITIVE_REGEX=/' \
    -e 's/^SEESTARS_FUSE_/DOUYIN_BOT_FUSE_/' \
    -e 's/^SEESTARS_STATE_DIR=/DOUYIN_BOT_STATE_DIR=/' \
    -e 's/^SEESTARS_TMP_DIR=/DOUYIN_BOT_TMP_DIR=/' \
    -e 's/^SEESTARS_CDP_HTTP=/DOUYIN_BOT_CDP_HTTP=/' \
    -e 's/^SEESTARS_LOCKFILE=/DOUYIN_BOT_LOCKFILE=/' \
    "${OLD_STATE}/send.env" > "${NEW_STATE}/send.env"
  chmod 600 "${NEW_STATE}/send.env"

  echo "[migrate-pi5] Migrated send.env variable keys (values hidden):"
  grep -E '^[A-Z0-9_]+=' "${NEW_STATE}/send.env" | cut -d= -f1 | sed 's/^/  - /' || true
fi

echo
echo "[migrate-pi5] Migration COMPLETE."
echo "[migrate-pi5] 1-minute rollback command if ever needed:"
echo "  export SEESTARS_STATE_DIR='${OLD_STATE}'"
echo "  # Backups preserved under: ${BACKUP_DIR}"
