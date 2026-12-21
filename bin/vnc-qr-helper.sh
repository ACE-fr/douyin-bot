#!/usr/bin/env bash
# 按需临时 wayvnc（适配 macOS「屏幕共享」：一次性随机密码，仅绑 127.0.0.1:5900，最长 15 分钟自动退出）
# 在 Mac 运行：ssh -i ~/.ssh/id_rsa -L 127.0.0.1:15900:127.0.0.1:5900 <user>@<pi-ip> /opt/seestars/bin/vnc-qr-helper.sh
# 再打开：open vnc://127.0.0.1:15900
set -euo pipefail

CFGFILE="$(mktemp /tmp/seestars-wayvnc.XXXXXX)"
trap 'rm -f "${CFGFILE}"' EXIT INT TERM
chmod 600 "${CFGFILE}"

ONETIME_PW="$(python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8)))')"
cat > "${CFGFILE}" <<CFG
use_relative_paths=false
address=127.0.0.1
port=5900
enable_auth=true
username=seestars
password=${ONETIME_PW}
CFG

echo "=========================================="
echo "临时 wayvnc 已就绪（V3D 硬件渲染，仅 127.0.0.1:5900，最长 15 分钟）"
echo "用户名: seestars"
echo "本次一次性密码: ${ONETIME_PW}"
echo "请在 Mac 运行：open vnc://127.0.0.1:15900"
echo "完成后关掉屏幕共享窗口，按 Ctrl+C 退出。"
echo "=========================================="

export XDG_RUNTIME_DIR=/run/seestars-labwc
export WAYLAND_DISPLAY=wayland-0
exec timeout 900 /usr/bin/wayvnc -C "${CFGFILE}" -g
