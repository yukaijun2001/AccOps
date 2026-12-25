#!/usr/bin/env bash
# macOS 专属停止与彻底清理脚本（Windows 电脑请使用 stop.bat）
# 停止 AccOps 并彻底删除本机的本项目容器、网络、镜像、PostgreSQL 数据库卷及本地运行数据。
# 注意：不会触碰宿主机上其他 Docker 项目的容器、镜像或数据卷。
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ "$(uname -s 2>/dev/null || echo unknown)" != "Darwin" ]]; then
  echo '错误：stop.sh 仅适用于 macOS。Windows 电脑请使用项目根目录下的 stop.bat。' >&2
  exit 1
fi

for _dir in /opt/homebrew/bin /opt/homebrew/sbin /usr/local/bin "${HOME}/.docker/cli-plugins" "${HOME}/.local/bin"; do
  [[ -d "$_dir" ]] || continue
  case ":${PATH}:" in *":${_dir}:"*) ;; *) PATH="${PATH}:${_dir}" ;; esac
done
export PATH

if ! docker compose version >/dev/null 2>&1; then
  echo '请安装 Docker 和 Docker Compose 插件。' >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo '无法访问 Docker Engine，请先启动 Docker 或检查当前 Docker 上下文。' >&2
  exit 1
fi

compose() { docker compose -f docker-compose.yml "$@"; }

PROJECT_NAME="$(compose config 2>/dev/null | sed -n 's/^name:[[:space:]]*//p' | head -n 1)"
if [[ -z "$PROJECT_NAME" ]]; then
  PROJECT_NAME="$(basename "$PWD" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')"
fi

# 1. 预先记录当前本项目容器实际引用的镜像 ID（避免历史无标签旧镜像在 down 后残留）
container_images=()
while IFS= read -r cid; do
  [[ -z "$cid" ]] && continue
  img_id="$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)"
  [[ -n "$img_id" ]] && container_images+=("$img_id")
done < <(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}")

# 2. 停止并移除本项目容器、网络、所有命名/匿名数据卷（含 PostgreSQL 数据库）与 Compose 镜像
compose down --volumes --rmi all --remove-orphans

# 3. 兜底清理仍带有本项目标签的残留容器、数据卷与网络
while IFS= read -r cid; do
  [[ -n "$cid" ]] && docker rm -fv "$cid" >/dev/null 2>&1 || true
done < <(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT_NAME}")

while IFS= read -r vol; do
  [[ -n "$vol" ]] && docker volume rm -f "$vol" >/dev/null 2>&1 || true
done < <(docker volume ls -q --filter "label=com.docker.compose.project=${PROJECT_NAME}")

for vol in postgres-data app-config db-secret browser-profiles automation-logs; do
  docker volume rm -f "${PROJECT_NAME}_${vol}" >/dev/null 2>&1 || true
done

while IFS= read -r net; do
  [[ -n "$net" ]] && docker network rm "$net" >/dev/null 2>&1 || true
done < <(docker network ls -q --filter "label=com.docker.compose.project=${PROJECT_NAME}")

# 4. 清理本项目的全部镜像（含专属标签镜像、服务名镜像以及容器曾使用的旧版本悬空镜像）
while IFS= read -r img_id; do
  [[ -n "$img_id" ]] && docker image rm -f "$img_id" >/dev/null 2>&1 || true
done < <(docker images -aq --filter "label=com.accops.project=accops" 2>/dev/null | sort -u || true)

for svc in postgres backend frontend; do
  while IFS= read -r img_id; do
    [[ -n "$img_id" ]] && docker image rm -f "$img_id" >/dev/null 2>&1 || true
  done < <(docker images -q "${PROJECT_NAME}-${svc}" 2>/dev/null | sort -u || true)
done

for img_id in "${container_images[@]+"${container_images[@]}"}"; do
  # 不使用 -f，确保若镜像意外被其他项目引用则安全跳过
  docker image rm "$img_id" >/dev/null 2>&1 || true
done

# 停止后台更新检测，避免清理 .accops 后 LaunchAgent 再次创建状态目录。
if [[ -f scripts/uninstall-update-agent.sh ]]; then
  /bin/bash ./scripts/uninstall-update-agent.sh >/dev/null 2>&1 || true
fi

# 5. 清理宿主机项目目录下的本地运行数据（不触碰源码与依赖目录）
rm -rf \
  .accops \
  .accops_google_debug.png \
  backend/.browser_profiles \
  backend/.automation_logs \
  backend/.env \
  backend/data \
  backend/accops.db \
  backend/accops.db-wal \
  backend/accops.db-shm \
  backend/.tags-verify*.png \
  backend/.verification_*.png

echo 'AccOps 已停止，本机的本项目容器、镜像、网络、PostgreSQL 数据库及本地运行数据已全部清除。'
