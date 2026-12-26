#!/usr/bin/env bash
# macOS 专属启动脚本（Windows 电脑请使用 start.bat）
# 只在纯命令行 Docker（Colima + docker CLI）中构建和运行 AccOps，不安装桌面端 Docker，也不要求宿主机安装 Python 或 Node。
# 启动前会自动安全拉取仓库最新代码（本地干净且联网时）并执行 macOS 宿主机环境自检，缺失项优先通过 brew 自动下载补齐。
set -euo pipefail

# 根据 Docker 引擎可用总内存（字节）自适应计算容器内存上限；保留用户手动覆盖的环境变量。
compute_container_memory_limits() {
  local mem_total_bytes="${1:-}"
  local default_postgres_mem="1g"
  local default_backend_mem="4g"
  local default_frontend_mem="256m"
  local default_backend_shm="1gb"

  mem_total_bytes="${mem_total_bytes%%$'\n'*}"
  mem_total_bytes="${mem_total_bytes//[[:space:]]/}"
  if [[ "$mem_total_bytes" =~ ^[0-9]+$ ]]; then
    local total_mb=$(( 10#${mem_total_bytes} / 1048576 ))
    if (( total_mb > 0 )); then
      local frontend_mb postgres_mb backend_mb max_headroom_mb min_backend_mb tiny_available_mb

      if (( total_mb < 3072 )); then
        frontend_mb=192
      else
        frontend_mb=256
      fi

      if (( total_mb < 4096 )); then
        postgres_mb=512
      elif (( total_mb < 8192 )); then
        postgres_mb=768
      else
        postgres_mb=1024
      fi

      # 后端取总内存 65% 并向下取整到 256 MiB，再为 Docker VM 内核与系统保留至少 512 MiB 余量。
      backend_mb=$(( ((total_mb * 65) / 100) / 256 * 256 ))
      max_headroom_mb=$(( total_mb - postgres_mb - frontend_mb - 512 ))
      if (( backend_mb > max_headroom_mb )); then
        backend_mb=$max_headroom_mb
      fi

      min_backend_mb=1536
      tiny_available_mb=$(( total_mb - postgres_mb - frontend_mb - 256 ))
      if (( tiny_available_mb < min_backend_mb )); then
        min_backend_mb=$tiny_available_mb
      fi
      if (( min_backend_mb < 1024 )); then
        min_backend_mb=1024
      fi

      if (( backend_mb < min_backend_mb )); then
        backend_mb=$min_backend_mb
      fi
      if (( backend_mb > 8192 )); then
        backend_mb=8192
      fi

      default_frontend_mem="${frontend_mb}m"
      default_postgres_mem="${postgres_mb}m"
      default_backend_mem="${backend_mb}m"
      if (( backend_mb >= 3072 )); then
        default_backend_shm="1gb"
      else
        default_backend_shm="512m"
      fi
    fi
  fi

  POSTGRES_MEM_LIMIT="${POSTGRES_MEM_LIMIT:-${default_postgres_mem}}"
  BACKEND_MEM_LIMIT="${BACKEND_MEM_LIMIT:-${default_backend_mem}}"
  FRONTEND_MEM_LIMIT="${FRONTEND_MEM_LIMIT:-${default_frontend_mem}}"
  BACKEND_SHM_SIZE="${BACKEND_SHM_SIZE:-${default_backend_shm}}"
  export POSTGRES_MEM_LIMIT BACKEND_MEM_LIMIT FRONTEND_MEM_LIMIT BACKEND_SHM_SIZE
}

configure_container_memory_limits() {
  local raw_mem=""
  if [[ -z "${DOCKER_CMD+x}" ]]; then
    DOCKER_CMD=(docker)
  fi
  raw_mem="$("${DOCKER_CMD[@]}" info --format '{{.MemTotal}}' 2>/dev/null || true)"
  compute_container_memory_limits "$raw_mem"

  local msg="容器内存上限：backend=${BACKEND_MEM_LIMIT}, postgres=${POSTGRES_MEM_LIMIT}, frontend=${FRONTEND_MEM_LIMIT}（shm=${BACKEND_SHM_SIZE}）"
  if declare -F _info >/dev/null 2>&1; then
    _info "$msg"
  else
    printf '  • %s\n' "$msg"
  fi
}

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

if [[ "${BASH_SOURCE[0]:-}" == "${0:-}" ]]; then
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

  # 宿主机状态目录只读挂载、请求队列目录可写挂载；提前创建可避免 Docker 创建成 root 所有的空目录。
  mkdir -p -- .accops/updater .accops/update-requests
  chmod a+x .accops 2>/dev/null || true
  chmod 0755 .accops/updater 2>/dev/null || true
  chmod 0777 .accops/update-requests 2>/dev/null || true

  auto_update_repo "$@"

  if [[ "${ACCOPS_SKIP_ENV_CHECK:-0}" != "1" ]]; then
    ensure_host_env
  fi

  DEPLOYED_SHA="$(git rev-parse HEAD 2>/dev/null || true)"
  if [[ ! "$DEPLOYED_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    DEPLOYED_SHA=""
  fi
  export ACCOPS_DEPLOYED_SHA="$DEPLOYED_SHA"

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

  configure_container_memory_limits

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

  if [[ -n "$DEPLOYED_SHA" ]]; then
    if ! /bin/bash ./scripts/check-update.sh --record-deployment "$DEPLOYED_SHA"; then
      _warn "已启动服务，但写入实际部署版本失败；页面更新提示可能暂不可用。"
    fi
    if [[ "${ACCOPS_INSTALL_UPDATE_AGENT:-1}" != "0" ]]; then
      if ! /bin/bash ./scripts/install-update-agent.sh; then
        _warn "服务已启动，但更新检测 LaunchAgent 安装失败；可稍后手动运行 ./scripts/install-update-agent.sh。"
      fi
    fi
  fi
fi
