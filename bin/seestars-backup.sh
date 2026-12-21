#!/usr/bin/env bash
# 每日轻量脱敏归档（零常驻负载，按需定期本地/云端备份）
# 严格只打包脚本、配置、state.db 快照与巡检日志尾部；绝不含抖音 profile Cookie 或任何凭据文件！
set -euo pipefail

BACKUP_DIR="/var/lib/seestars/backups"
mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

TS="$(date +%Y%m%d-%H%M)"
STAGE="$(mktemp -d /tmp/seestars-bk.XXXXXX)"
trap 'rm -rf "${STAGE}"' EXIT

mkdir -p "${STAGE}/bin" "${STAGE}/config" "${STAGE}/state"

# 1. Scripts & docs (excluding backups and __pycache__)
cp -a /opt/seestars/bin/*.py /opt/seestars/bin/*.sh "${STAGE}/bin/" 2>/dev/null || true
cp -a /opt/seestars/README-douyin-ctl.md "${STAGE}/" 2>/dev/null || true
cp -a /opt/seestars/config/chromium-flags.txt "${STAGE}/config/" 2>/dev/null || true

# 2. Consistent SQLite snapshot (no lock corruption)
if [ -f /var/lib/seestars/state.db ]; then
  sqlite3 /var/lib/seestars/state.db ".backup '${STAGE}/state/state.db'"
fi

# 3. Tail of non-sensitive local logs (capped)
if [ -f /var/log/seestars/watchdog.log ]; then
  tail -n 200 /var/log/seestars/watchdog.log > "${STAGE}/state/watchdog-tail.log"
fi
if [ -f /var/log/seestars/blocked-protocols.log ]; then
  tail -n 100 /var/log/seestars/blocked-protocols.log > "${STAGE}/state/blocked-protocols-tail.log"
fi

# 4. Pack & keep only latest 7 rolling archives (< 1MB total)
ARCHIVE="${BACKUP_DIR}/seestars-backup-${TS}.tar.gz"
tar -C "${STAGE}" -czf "${ARCHIVE}" .
chmod 600 "${ARCHIVE}"
ln -sfn "${ARCHIVE}" "${BACKUP_DIR}/latest.tar.gz"

# Prune older than latest 7
ls -1t "${BACKUP_DIR}"/seestars-backup-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
echo "BACKUP_OK ${ARCHIVE} ($(du -h "${ARCHIVE}" | awk '{print $1}'))"
