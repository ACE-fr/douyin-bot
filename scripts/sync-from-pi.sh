#!/usr/bin/env bash
# Safely pull committed code from a Raspberry Pi (/opt/seestars) into local douyin-bot.
#
# Uses `git archive` on Pi so `.git/` history, untracked backups, secrets, logs,
# and runtime files are NEVER copied. Defaults to DRY-RUN; pass --apply to copy.
# Automatically runs `scripts/pii-check.py` after --apply.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -f "${REPO_ROOT}/.sync.env.local" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.sync.env.local"
fi

PI_SSH_TARGET="${PI_SSH_TARGET:-}"
PI_APP_DIR="${PI_APP_DIR:-/opt/seestars}"
PI_SSH_KEY="${PI_SSH_KEY:-}"
PI_REF="HEAD"

APPLY=0
WITH_CONFIG=0

usage() {
  cat <<'EOF'
Usage: scripts/sync-from-pi.sh [options]

Options:
  --host <user@host>   SSH target (or set PI_SSH_TARGET in .sync.env.local / env)
  --dir <remote_dir>   Remote app directory (default: /opt/seestars)
  --key <path>         SSH identity file (or set PI_SSH_KEY)
  --ref <git_ref>      Remote git ref to export (default: HEAD)
  --dry-run            Preview diff against local repo without overwriting (default)
  --apply              Apply pulled files into local working tree and run PII check
  --with-config        Also pull config/chromium-flags.txt
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PI_SSH_TARGET="$2"; shift 2 ;;
    --dir) PI_APP_DIR="$2"; shift 2 ;;
    --key) PI_SSH_KEY="$2"; shift 2 ;;
    --ref) PI_REF="$2"; shift 2 ;;
    --dry-run) APPLY=0; shift ;;
    --apply) APPLY=1; shift ;;
    --with-config) WITH_CONFIG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[sync-from-pi] Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "${PI_SSH_TARGET}" ]]; then
  echo "[sync-from-pi] ERROR: Missing target host. Pass --host user@host or set PI_SSH_TARGET in .sync.env.local" >&2
  exit 2
fi

if [[ -n "${PI_SSH_KEY}" ]]; then
  PI_SSH_KEY="${PI_SSH_KEY/#\~/$HOME}"
fi

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=8)
if [[ -n "${PI_SSH_KEY}" ]]; then
  SSH_OPTS+=(-i "${PI_SSH_KEY}")
fi

run_ssh() {
  ssh "${SSH_OPTS[@]}" "${PI_SSH_TARGET}" "$@"
}

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/douyin-bot-pull.XXXXXX")"
trap 'rm -rf "${TMP_DIR}"' EXIT

ARCHIVE_PATHS=(bin tests)
if [[ ${WITH_CONFIG} -eq 1 ]]; then
  ARCHIVE_PATHS+=(config/chromium-flags.txt)
fi

echo "[sync-from-pi] Source: ${PI_SSH_TARGET}:${PI_APP_DIR} (${PI_REF})"
echo "[sync-from-pi] Dest:   ${REPO_ROOT}"
echo "[sync-from-pi] Paths:  ${ARCHIVE_PATHS[*]}"
echo "[sync-from-pi] Mode:   $([[ ${APPLY} -eq 1 ]] && echo 'APPLY' || echo 'DRY-RUN')"

# Warn if Pi has uncommitted edits (git archive only exports committed ref)
REMOTE_DIRTY="$(run_ssh "git -C '${PI_APP_DIR}' status --porcelain -- ${ARCHIVE_PATHS[*]}")"
if [[ -n "${REMOTE_DIRTY}" ]]; then
  echo "[sync-from-pi] WARN: Pi has uncommitted changes (git archive exports ${PI_REF} only):" >&2
  echo "${REMOTE_DIRTY}" | sed 's/^/               /' >&2
fi

# Export cleanly via git archive (never copies .git/ or untracked runtime/backup files)
run_ssh "git -C '${PI_APP_DIR}' archive --format=tar '${PI_REF}' -- ${ARCHIVE_PATHS[*]}" | tar -xf - -C "${TMP_DIR}"

# Guard: never allow sensitive/excluded files through
find "${TMP_DIR}" \( -name '*.env' -o -name '*.db*' -o -name '*.bak*' -o -name '*.log' -o -name 'README-douyin-ctl.md' \) -delete

RSYNC_OPTS=(-av --itemize-changes --exclude "__pycache__/" --exclude "*.py[cod]")
if [[ ${APPLY} -eq 0 ]]; then
  RSYNC_OPTS+=(--dry-run)
fi

for sub in bin tests; do
  if [[ -d "${TMP_DIR}/${sub}" ]]; then
    echo
    echo "=== Preview/Copy ${sub}/ ==="
    rsync "${RSYNC_OPTS[@]}" "${TMP_DIR}/${sub}/" "${REPO_ROOT}/${sub}/"
  fi
done

if [[ ${WITH_CONFIG} -eq 1 && -f "${TMP_DIR}/config/chromium-flags.txt" ]]; then
  echo
  echo "=== Preview/Copy config/chromium-flags.txt ==="
  rsync "${RSYNC_OPTS[@]}" "${TMP_DIR}/config/chromium-flags.txt" "${REPO_ROOT}/config/chromium-flags.txt"
fi

if [[ ${APPLY} -eq 0 ]]; then
  echo
  echo "=== PII pre-scan of staged archive ==="
  python3 "${REPO_ROOT}/scripts/pii-check.py" "${TMP_DIR}" || true
  echo
  echo "[sync-from-pi] DRY-RUN complete. Re-run with --apply to copy into working tree."
  exit 0
fi

echo
echo "=== Running mandatory PII / secret / real-ID gate ==="
PII_RC=0
python3 "${REPO_ROOT}/scripts/pii-check.py" || PII_RC=$?

echo
echo "=== Local git diff summary ==="
git -C "${REPO_ROOT}" status -s
git -C "${REPO_ROOT}" diff --stat

if [[ ${PII_RC} -ne 0 ]]; then
  echo
  echo "[sync-from-pi] ACTION REQUIRED: PII check reported issues above." >&2
  echo "               Sanitize all flagged lines (e.g. move personal nicknames to DOUYIN_SELF_NICKNAME," >&2
  echo "               use synthetic IDs in tests/, keep personal IPs out), then re-run:" >&2
  echo "                 python3 scripts/pii-check.py" >&2
  exit 1
fi

echo
echo "[sync-from-pi] Pull & PII check PASSED. Next steps:"
echo "  1. Review 'git diff' carefully (ensure zero personal nicknames/group names/real IDs)."
echo "  2. Run unit tests: python3 -m unittest discover -s tests -v"
echo "  3. Commit and push to origin/main."
