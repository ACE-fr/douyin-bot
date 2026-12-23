#!/usr/bin/env bash
# 按需临时 wayvnc（适配桌面 VNC / macOS「屏幕共享」：一次性随机密码，仅绑 127.0.0.1:5900，最长 15 分钟自动退出）
# 在本地电脑运行：ssh -L 127.0.0.1:15900:127.0.0.1:5900 <user>@<host> <app-dir>/bin/vnc-qr-helper.sh
# 再打开：open vnc://127.0.0.1:15900
set -euo pipefail

TMP_DIR="${DOUYIN_BOT_TMP_DIR:-${SEESTARS_TMP_DIR:-/tmp/douyin-bot}}"
VNC_USER="${DOUYIN_BOT_VNC_USER:-${USER:-douyin-bot}}"
mkdir -p "${TMP_DIR}"

CFGFILE="$(mktemp "${TMP_DIR}/wayvnc.XXXXXX")"
trap 'rm -f "${CFGFILE}"' EXIT INT TERM
chmod 600 "${CFGFILE}"

ONETIME_PW="$(python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8)))')"
cat > "${CFGFILE}" <<CFG
use_relative_paths=false
address=127.0.0.1
port=5900
enable_auth=true
username=${VNC_USER}
password=${ONETIME_PW}
CFG

echo "=========================================="
echo "临时 wayvnc 已就绪（仅 127.0.0.1:5900，最长 15 分钟）"
echo "用户名: ${VNC_USER}"
echo "本次一次性密码: ${ONETIME_PW}"
echo "请在本地运行：open vnc://127.0.0.1:15900"
echo "完成后关掉屏幕共享窗口，按 Ctrl+C 退出。"
echo "=========================================="

if [[ -z "${XDG_RUNTIME_DIR:-}" ]]; then
  if [[ -d "/run/user/$(id -u)" ]]; then
    export XDG_RUNTIME_DIR="/run/user/$(id -u)"
  elif [[ -d "/run/douyin-bot-labwc" ]]; then
    export XDG_RUNTIME_DIR="/run/douyin-bot-labwc"
  elif [[ -d "/run/seestars-labwc" ]]; then
    export XDG_RUNTIME_DIR="/run/seestars-labwc"
  else
    export XDG_RUNTIME_DIR="/run/user/$(id -u)"
  fi
fi
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
exec timeout 900 /usr/bin/wayvnc -C "${CFGFILE}" -g
