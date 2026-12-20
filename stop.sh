#!/usr/bin/env bash
# 只移除本项目的容器和网络，保留 PostgreSQL、配置等命名卷。
set -euo pipefail
cd -- "$(dirname -- "$0")"
if ! docker compose version >/dev/null 2>&1; then
  echo '请安装 Docker 和 Docker Compose 插件。' >&2
  exit 1
fi
docker compose -f docker-compose.yml down
echo 'AccOps 已停止，数据库和配置卷已保留。'
