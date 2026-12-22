#!/usr/bin/env bash
# 只在 Docker 中构建和运行 AccOps，不要求宿主机安装 Python 或 Node。
set -euo pipefail
cd -- "$(dirname -- "$0")"

compose() { docker compose -f docker-compose.yml "$@"; }

if ! docker compose version >/dev/null 2>&1; then
  echo '请安装 Docker 和支持 up --wait 的 Docker Compose 插件。' >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo '无法访问 Docker Engine，请先启动 Docker 或检查当前 Docker 上下文。' >&2
  exit 1
fi

compose build
# 宿主端口在创建容器时确定。先从后端配置卷读取页面保存的值；临时覆盖不会写回。
if [[ -z "${FRONTEND_PORT:-}" ]]; then
  FRONTEND_PORT="$(compose run --rm --no-deps -T --entrypoint python backend \
    -c 'from config import ACTIVE; print(ACTIVE.frontend_port)')"
fi
if [[ ! "$FRONTEND_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || (( FRONTEND_PORT > 65535 || FRONTEND_PORT == 17893 )); then
  echo '前端端口必须为 1 至 65535 之间的整数，且不能与后端端口 17893 相同。' >&2
  exit 1
fi
export FRONTEND_PORT

if ! compose up -d --wait --wait-timeout 180 postgres \
  || ! compose up -d --force-recreate --no-deps --wait --wait-timeout 180 backend \
  || ! compose up -d --force-recreate --no-deps --wait --wait-timeout 180 frontend; then
  compose ps -a >&2 || true
  echo 'AccOps 启动失败，请运行 docker compose logs --tail=100 查看日志。' >&2
  exit 1
fi
compose ps
address="$(compose port frontend 8080)"
printf 'AccOps 已启动：http://%s\n' "$address"
compose exec -T backend sh -c '
  if [ -s /app/.accops/recovery-code ]; then
    printf "数据库连接失败，请在页面输入本次恢复码：%s\n" "$(cat /app/.accops/recovery-code)"
  fi'
