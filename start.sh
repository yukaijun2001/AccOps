#!/usr/bin/env bash
# macOS 专属启动脚本（Windows 电脑请使用 start.bat）
# 只在纯命令行 Docker（Colima + docker CLI）中构建和运行 AccOps，不安装桌面端 Docker，也不要求宿主机安装 Python 或 Node。
# 启动前会自动安全拉取仓库最新代码（本地干净且联网时）并执行 macOS 宿主机环境自检，缺失项优先通过 brew 自动下载补齐。
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
SCRIPT_SELF="${SCRIPT_DIR}/$(basename -- "$0")"
cd -- "$SCRIPT_DIR"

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

auto_update_repo() {
  if [[ "${ACCOPS_AUTO_UPDATE:-1}" == "0" ]]; then
    _info "已禁用启动前自动拉取更新（ACCOPS_AUTO_UPDATE=0），使用本地代码启动。"
    return 0
  fi
  if [[ "${ACCOPS_AUTO_UPDATED:-0}" == "1" ]]; then
    return 0
  fi
  if [[ ! -e ".git" ]]; then
    return 0
  fi

  refresh_host_path
  if ! _is_git_usable; then
    return 0
  fi

  local upstream dirty before_sha after_sha pull_out
  if ! upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null)"; then
    return 0
  fi

  # 仅检查已跟踪文件，避免 .agents/、skills-lock.json 等本地未跟踪文件阻挡正常更新
  dirty="$(git status --porcelain --untracked-files=no 2>/dev/null || true)"
  if [[ -n "$dirty" ]]; then
    _warn "检测到本地存在未提交的代码改动，跳过自动拉取更新（保留本地改动），继续使用当前代码启动。"
    return 0
  fi

  before_sha="$(git rev-parse --short HEAD 2>/dev/null || echo '')"
  printf '[AccOps] 正在检查远程仓库更新（%s）...\n' "$upstream"
  if pull_out="$(GIT_TERMINAL_PROMPT=0 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 pull --ff-only 2>&1)"; then
    after_sha="$(git rev-parse --short HEAD 2>/dev/null || echo '')"
    if [[ -n "$before_sha" && -n "$after_sha" && "$before_sha" != "$after_sha" ]]; then
      _ok "代码已自动更新：${before_sha} -> ${after_sha}，正在使用最新脚本继续启动..."
      ACCOPS_AUTO_UPDATED=1 exec "$SCRIPT_SELF" "$@"
    fi
    _ok "代码已是最新版本（${after_sha:-HEAD}）"
  else
    _warn "自动拉取远程更新未成功（可能离线、网络受限或分支已分叉），继续使用当前本地代码启动。"
    if [[ -n "$pull_out" ]]; then
      _info "$(printf '%s' "$pull_out" | tail -n 1)"
    fi
  fi
}

auto_update_repo "$@"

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
