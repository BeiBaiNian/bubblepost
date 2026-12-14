#!/usr/bin/env bash
# 配置确认和 PG 预检通过后才渲染应用配置并启动。
set -euo pipefail
exec bash "$(dirname "$0")/wizard.sh" --start "$@"
