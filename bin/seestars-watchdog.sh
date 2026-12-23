#!/usr/bin/env bash
# Backward-compatible thin wrapper forwarding to generic bin/watchdog.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SCRIPT_DIR}/watchdog.sh" "$@"
