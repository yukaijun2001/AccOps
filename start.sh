#!/usr/bin/env bash
# macOS 专属启动脚本（Windows 电脑请使用 start.bat）
# 只在纯命令行 Docker（Colima + docker CLI）中构建和运行 AccOps，不安装桌面端 Docker，也不要求宿主机安装 Python 或 Node。
# 启动前会自动执行 macOS 宿主机环境自检（brew / curl / git / docker / colima / docker compose v2），缺失项优先通过 brew 自动下载补齐。
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ "$(uname -s 2>/dev/null || echo unknown)" != "Darwin" ]]; then
  echo '错误：start.sh 仅适用于 macOS。Windows 电脑请使用项目根目录下的 start.bat。' >&2
  exit 1
fi

# shellcheck source=scripts/ensure-env.sh
source ./scripts/ensure-env.sh

if [[ "${1:-}" == "--check-only" ]]; then
  ensure_host_env --check-only
  exit $?
fi

if [[ "${ACCOPS_SKIP_ENV_CHECK:-0}" != "1" ]]; then
  ensure_host_env
fi

compose() { "${DOCKER_CMD[@]}" compose -f docker-compose.yml "$@"; }
export DOCKER_BUILDKIT=1
export COMPOSE_DOCKER_CLI_BUILD=1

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
