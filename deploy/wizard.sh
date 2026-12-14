#!/usr/bin/env bash
# 默认只配置。start.sh 复用这一入口，确保预演和首次初始化不会提前渲染配置。
set -euo pipefail
cd "$(dirname "$0")/.."
python=python3
command -v "$python" >/dev/null || python=python
# 由 bash 打开控制终端，兼容 Git Bash 下无法直接打开 /dev/tty 的 Windows Python。
# 无论成功与否，都不把调用者的标准输入交给向导。
if { exec 3</dev/tty; } 2>/dev/null; then
  BP_WIZARD_TTY=1 exec "$python" -B -X utf8 deploy/setup_wizard.py "$@" <&3
else
  BP_WIZARD_TTY=0 exec "$python" -B -X utf8 deploy/setup_wizard.py "$@" </dev/null
fi
