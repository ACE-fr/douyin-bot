#!/usr/bin/env bash
# Safely deploy code from local douyin-bot repo to a Raspberry Pi runtime directory.
#
# Defaults to DRY-RUN (zero remote mutations). Pass --apply to write files.
# Never syncs secrets, cookies, state.db, venv, .git, or Pi-local playbooks.
#
# Optional local config file (gitignored): `.sync.env.local` in repo root:
#   PI_SSH_TARGET=seestars@<tailscale-or-lan-ip>
#   PI_APP_DIR=/opt/seestars
#   PI_SSH_KEY=~/.ssh/id_rsa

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
PI_ENV_FILE="${PI_ENV_FILE:-/var/lib/seestars/send.env}"

APPLY=0
WITH_CONFIG=0
SKIP_ENV_CHECK=0
RUN_TESTS=1
COMMIT_REMOTE=0

usage() {
  cat <<'EOF'
Usage: scripts/sync-to-pi.sh [options]

Options:
  --host <user@host>   SSH target (or set PI_SSH_TARGET in .sync.env.local / env)
  --dir <remote_dir>   Remote app directory (default: /opt/seestars)
  --key <path>         SSH identity file (or set PI_SSH_KEY)
  --dry-run            Preview rsync diff without modifying Pi (default)
  --apply              Actually push files to Pi and run remote verification
  --with-config        Also sync config/chromium-flags.txt (skipped by default)
  --skip-env-check     Allow --apply even if DOUYIN_SELF_NICKNAME is missing in remote send.env
  --no-test            Skip remote py_compile + unittest after --apply
  --commit-remote      After --apply & tests pass, create a local checkpoint commit in Pi's git repo
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) PI_SSH_TARGET="$2"; shift 2 ;;
    --dir) PI_APP_DIR="$2"; shift 2 ;;
    --key) PI_SSH_KEY="$2"; shift 2 ;;
    --dry-run) APPLY=0; shift ;;
    --apply) APPLY=1; shift ;;
    --with-config) WITH_CONFIG=1; shift ;;
    --skip-env-check) SKIP_ENV_CHECK=1; shift ;;
    --no-test) RUN_TESTS=0; shift ;;
    --commit-remote) COMMIT_REMOTE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[sync-to-pi] Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "${PI_SSH_TARGET}" ]]; then
  echo "[sync-to-pi] ERROR: Missing target host. Pass --host user@host or set PI_SSH_TARGET in .sync.env.local" >&2
  exit 2
fi

# Expand leading ~ in PI_SSH_KEY if provided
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

RSYNC_SSH_CMD="ssh"
for opt in "${SSH_OPTS[@]}"; do
  printf -v qopt '%q' "$opt"
  RSYNC_SSH_CMD+=" ${qopt}"
done

echo "[sync-to-pi] Repo:   ${REPO_ROOT}"
echo "[sync-to-pi] Target: ${PI_SSH_TARGET}:${PI_APP_DIR}"
echo "[sync-to-pi] Mode:   $([[ ${APPLY} -eq 1 ]] && echo 'APPLY (will update remote files)' || echo 'DRY-RUN (read-only preview)')"

# 1. Preflight: SSH connectivity & remote directory
if ! run_ssh "test -d '${PI_APP_DIR}' && test -d '${PI_APP_DIR}/bin'"; then
  echo "[sync-to-pi] ERROR: Cannot reach ${PI_SSH_TARGET} or missing ${PI_APP_DIR}/bin" >&2
  exit 1
fi

# 2. Preflight: Check remote send.env defines DOUYIN_SELF_NICKNAME (never prints values!)
ENV_STATUS="$(run_ssh "
  if [ ! -f '${PI_ENV_FILE}' ]; then
    echo 'MISSING_FILE'
  elif grep -qE '^DOUYIN_SELF_NICKNAME=[^[:space:]#]+' '${PI_ENV_FILE}'; then
    echo 'OK'
  else
    echo 'MISSING_NICKNAME'
  fi
")"

case "${ENV_STATUS}" in
  OK)
    echo "[sync-to-pi] Preflight send.env: OK (DOUYIN_SELF_NICKNAME configured)"
    ;;
  MISSING_FILE|MISSING_NICKNAME)
    echo "[sync-to-pi] WARN: Remote ${PI_ENV_FILE} is ${ENV_STATUS}." >&2
    echo "             Sanitized douyin-bot reads DOUYIN_SELF_NICKNAME from ${PI_ENV_FILE} for comment deduplication." >&2
    echo "             Fix on Pi: echo 'DOUYIN_SELF_NICKNAME=<your_nickname>' >> ${PI_ENV_FILE} && chmod 600 ${PI_ENV_FILE}" >&2
    if [[ ${APPLY} -eq 1 && ${SKIP_ENV_CHECK} -eq 0 ]]; then
      echo "[sync-to-pi] ABORTED: Configure DOUYIN_SELF_NICKNAME on Pi first, or pass --skip-env-check." >&2
      exit 3
    fi
    ;;
esac

# 3. Preflight: Check if remote Pi git repo has uncommitted local edits (informational)
REMOTE_DIRTY="$(run_ssh "if [ -d '${PI_APP_DIR}/.git' ]; then git -C '${PI_APP_DIR}' status --porcelain; fi")"
if [[ -n "${REMOTE_DIRTY}" ]]; then
  echo "[sync-to-pi] WARN: Remote ${PI_APP_DIR} has uncommitted changes (consider running sync-from-pi.sh first):" >&2
  echo "${REMOTE_DIRTY}" | sed 's/^/             /' >&2
fi

# 4. Preflight: Warn if patrol.lock appears busy right now
if run_ssh "command -v flock >/dev/null 2>&1 && test -f /var/lib/seestars/patrol.lock && ! flock -n /var/lib/seestars/patrol.lock true"; then
  echo "[sync-to-pi] WARN: Remote /var/lib/seestars/patrol.lock is currently held by a running command." >&2
fi

RSYNC_COMMON=(
  -avz
  --itemize-changes
  -e "${RSYNC_SSH_CMD}"
  --exclude "__pycache__/"
  --exclude "*.py[cod]"
  --exclude "*.bak"
  --exclude "*.bak.*"
  --exclude "*.env"
  --exclude "*.db"
  --exclude "*.db-*"
  --exclude "*.lock"
  --exclude "*.lock.meta"
  --exclude "*.log"
  --exclude ".git/"
  --exclude "venv/"
  --exclude "README-douyin-ctl.md"
)

if [[ ${APPLY} -eq 0 ]]; then
  RSYNC_COMMON+=(--dry-run)
fi

echo
echo "=== Syncing bin/ ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/bin/" "${PI_SSH_TARGET}:${PI_APP_DIR}/bin/"

echo
echo "=== Syncing tests/ ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/tests/" "${PI_SSH_TARGET}:${PI_APP_DIR}/tests/"

echo
echo "=== Syncing requirements.txt ==="
rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/requirements.txt" "${PI_SSH_TARGET}:${PI_APP_DIR}/requirements.txt"

if [[ ${WITH_CONFIG} -eq 1 ]]; then
  echo
  echo "=== Syncing config/chromium-flags.txt (--with-config enabled) ==="
  rsync "${RSYNC_COMMON[@]}" "${REPO_ROOT}/config/chromium-flags.txt" "${PI_SSH_TARGET}:${PI_APP_DIR}/config/chromium-flags.txt"
else
  echo
  echo "=== Skipping config/chromium-flags.txt (pass --with-config to overwrite Pi flags) ==="
fi

if [[ ${APPLY} -eq 0 ]]; then
  echo
  echo "[sync-to-pi] DRY-RUN complete. No files were changed on Pi."
  echo "[sync-to-pi] Re-run with --apply to deploy."
  exit 0
fi

# 5. Post-apply verification on Pi
if [[ ${RUN_TESTS} -eq 1 ]]; then
  echo
  echo "=== Remote verification: py_compile + unittest ==="
  run_ssh "
    set -euo pipefail
    PY='${PI_APP_DIR}/venv/bin/python'
    [ -x \"\${PY}\" ] || PY='python3'
    \"\${PY}\" -m py_compile '${PI_APP_DIR}'/bin/*.py
    \"\${PY}\" -m unittest discover -s '${PI_APP_DIR}/tests' -v
  "
fi

# 6. Optional checkpoint commit in Pi's local git repo for easy rollback
if [[ ${COMMIT_REMOTE} -eq 1 ]]; then
  LOCAL_SHA="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
  echo
  echo "=== Creating remote local git checkpoint commit (source ${LOCAL_SHA}) ==="
  run_ssh "
    set -euo pipefail
    if [ -d '${PI_APP_DIR}/.git' ]; then
      git -C '${PI_APP_DIR}' add bin tests requirements.txt $([[ ${WITH_CONFIG} -eq 1 ]] && echo 'config/chromium-flags.txt' || true)
      if ! git -C '${PI_APP_DIR}' diff --cached --quiet; then
        git -C '${PI_APP_DIR}' commit -m 'sync: deploy from douyin-bot @ ${LOCAL_SHA}'
      else
        echo 'Remote git repo already up to date.'
      fi
    fi
  "
fi

echo
echo "[sync-to-pi] Deploy complete."
