#!/usr/bin/env bash
# 本地（无 Docker 环境）启动两个进程：控制台 :8000、服务入口 :8001
# 数据与标识图写到独立目录，与代码目录分离。
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$(pwd)/.pylib:$(pwd)"
export DRILL_DB="${DRILL_DB:-$(pwd)/.rundata/drill.db}"
export IMAGE_DIR="${IMAGE_DIR:-$(pwd)/.rundata/badge-images}"
mkdir -p "$(dirname "$DRILL_DB")" "$IMAGE_DIR"

# 本地直连网关（无 /gateway 前缀），样例页图片地址为 /builds/<id>/badge.png
MODE=web PORT=8000 python3 -m app.main &
WEB_PID=$!
MODE=gateway PORT=8001 python3 -m app.main &
GW_PID=$!
trap 'kill $WEB_PID $GW_PID 2>/dev/null || true' EXIT

echo "web:     http://127.0.0.1:8000/"
echo "gateway: http://127.0.0.1:8001/  （样例页，含当前构建标识图）"
echo "         http://127.0.0.1:8001/version"
wait
