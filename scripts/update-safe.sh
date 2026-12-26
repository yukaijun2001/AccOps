#!/usr/bin/env bash
# 无损更新：快进 Git 源码后调用 start.sh 重建容器，保留数据库、账号与浏览器数据。
set -Eeuo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${ACCOPS_UPDATE_PROJECT_DIR:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd)}"
BRANCH="${ACCOPS_UPDATE_BRANCH:-main}"
REMOTE="${ACCOPS_UPDATE_REMOTE:-origin}"
GIT_BIN="${ACCOPS_UPDATE_GIT_BIN:-git}"
START_SCRIPT="${ACCOPS_UPDATE_START_SCRIPT:-${PROJECT_DIR}/start.sh}"
DOCKER_BIN="${ACCOPS_DOCKER_BIN:-docker}"
YES=0
FORCE=0

usage() {
  cat <<'EOF'
用法：
  ./scripts/update-safe.sh
  ./scripts/update-safe.sh --yes
  ./scripts/update-safe.sh --yes --force

流程：
  1. 检查本地代码干净、分支未分叉，并读取 GitHub main 最新提交
  2. 普通模式确认当前没有运行中的任务；--force 模式跳过检查并强制停止站点
  3. 人工确认后快进源码，执行 start.sh 重建容器
  4. 保留 PostgreSQL 数据卷、账号、支付资料和浏览器 Profile

说明：
  --yes 用于跳过交互确认，适合已经明确确认更新时使用。
  --force 会立即停止 frontend/backend 容器与其中运行中的任务，再执行更新。
  本脚本不会调用会清空数据的 update.sh 或 stop.sh。
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --yes|-y)
      YES=1
      ;;
    --force|-f)
      FORCE=1
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  shift
done

for candidate_dir in /opt/homebrew/bin /usr/local/bin "${HOME:-}/.local/bin"; do
  [[ -n "$candidate_dir" && -d "$candidate_dir" ]] || continue
  case ":${PATH}:" in
    *":${candidate_dir}:"*) ;;
    *) PATH="${PATH}:${candidate_dir}" ;;
  esac
done
export PATH

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

info() {
  printf '  • %s\n' "$*"
}

if [[ "$GIT_BIN" == */* ]]; then
  [[ -x "$GIT_BIN" ]] || die "配置的 git 可执行文件不可用：$GIT_BIN"
elif ! command -v "$GIT_BIN" >/dev/null 2>&1; then
  die "未找到 git。"
fi

if [[ ! "$BRANCH" =~ ^[A-Za-z0-9._/-]+$ ]] \
  || [[ "$BRANCH" == -* ]] \
  || [[ "$BRANCH" == *..* ]] \
  || [[ "$BRANCH" == /* ]] \
  || [[ "$BRANCH" == */ ]]; then
  die "ACCOPS_UPDATE_BRANCH 包含不支持的字符。"
fi

[[ -d "$PROJECT_DIR" ]] || die "项目目录不存在：$PROJECT_DIR"
cd -- "$PROJECT_DIR"

TOP_LEVEL="$("$GIT_BIN" rev-parse --show-toplevel 2>/dev/null || true)"
[[ -n "$TOP_LEVEL" ]] || die "当前目录不是 Git 仓库：$PROJECT_DIR"
TOP_LEVEL="$(cd -P -- "$TOP_LEVEL" && pwd)"
PROJECT_REAL="$(cd -P -- "$PROJECT_DIR" && pwd)"
[[ "$TOP_LEVEL" == "$PROJECT_REAL" ]] || die "安全更新脚本必须位于 Git 项目根目录。"

CURRENT_BRANCH="$("$GIT_BIN" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
[[ "$CURRENT_BRANCH" == "$BRANCH" ]] || die "请先切换到 ${BRANCH} 分支（当前：${CURRENT_BRANCH:-detached HEAD}）。"

DIRTY="$("$GIT_BIN" status --porcelain --untracked-files=no 2>/dev/null || true)"
if [[ -n "$DIRTY" ]]; then
  die "检测到未提交的已跟踪代码改动。请先提交或备份处理后再更新；当前未修改任何文件。"
fi

info "正在读取 GitHub 远端 ${BRANCH} 的最新提交..."
if ! GIT_TERMINAL_PROMPT=0 \
  GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=20}" \
  "$GIT_BIN" -C "$PROJECT_DIR" \
  -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 \
  fetch --no-tags "$REMOTE" "refs/heads/${BRANCH}" >/dev/null 2>&1; then
  die "读取远端失败（网络不可用、仓库权限不足或 Git 未认证）。可先在终端执行 git fetch ${REMOTE} ${BRANCH} 排查。"
fi

LOCAL_SHA="$("$GIT_BIN" rev-parse HEAD)"
if ! REMOTE_SHA="$("$GIT_BIN" rev-parse 'FETCH_HEAD^{commit}' 2>/dev/null)"; then
  die "远端没有返回有效的 ${BRANCH} 提交，更新已中止。"
fi

DEPLOYED_SHA=""
if [[ -f "${PROJECT_DIR}/scripts/check-update.sh" ]]; then
  DEPLOYED_SHA="$(
    ACCOPS_UPDATE_PROJECT_DIR="$PROJECT_DIR" \
    ACCOPS_UPDATE_BRANCH="$BRANCH" \
    /bin/bash "${PROJECT_DIR}/scripts/check-update.sh" --print-deployed-sha 2>/dev/null || true
  )"
fi

if [[ "$LOCAL_SHA" == "$REMOTE_SHA" && -n "$DEPLOYED_SHA" && "$DEPLOYED_SHA" == "$LOCAL_SHA" ]]; then
  info "源码与当前部署均已是最新版本（${LOCAL_SHA:0:7}），无需更新。"
  exit 0
fi

if [[ "$LOCAL_SHA" != "$REMOTE_SHA" ]]; then
  if ! "$GIT_BIN" merge-base --is-ancestor "$LOCAL_SHA" "$REMOTE_SHA" >/dev/null 2>&1; then
    die "本地 ${BRANCH} 与远端已经分叉，无法安全快进。请先人工处理本地提交；当前未修改任何文件。"
  fi
fi

check_readiness() {
  if ! command -v "$DOCKER_BIN" >/dev/null 2>&1; then
    info "未检测到 Docker，当前没有可访问的容器任务，跳过任务状态检查。"
    return 0
  fi
  if ! "$DOCKER_BIN" info >/dev/null 2>&1; then
    info "Docker 当前未运行，跳过容器任务状态检查。"
    return 0
  fi

  local services
  if ! services="$("$DOCKER_BIN" compose -f docker-compose.yml ps --status running --services 2>/dev/null)"; then
    echo "错误：无法读取 Docker Compose 服务状态，更新已中止。" >&2
    return 1
  fi
  if ! printf '%s\n' "$services" | grep -qx 'backend'; then
    info "后端容器当前未运行，跳过任务状态检查。"
    return 0
  fi

  local output rc
  set +e
  output="$("$DOCKER_BIN" compose -f docker-compose.yml exec -T backend python - <<'PY' 2>&1
import json
import sys
import urllib.request

labels = {
    "automation_jobs": "自动化任务",
    "batch_change": "批量改密任务",
    "batch_signout": "批量登出任务",
    "browser_busy": "占用中的浏览器",
    "browser_waiting_manual": "等待人工验证的浏览器",
}
try:
    with urllib.request.urlopen("http://127.0.0.1:17893/api/v1/update/readiness", timeout=5) as resp:
        data = json.load(resp)
except Exception:
    print("无法读取容器内的任务状态，更新已中止。")
    sys.exit(2)

if data.get("busy"):
    reasons = [labels.get(str(item), str(item)) for item in data.get("reasons", [])]
    print("当前仍有运行中的操作：" + "、".join(reasons))
    sys.exit(3)
print("已确认当前没有运行中的自动化或人工接管任务。")
PY
)"
  rc=$?
  set -e

  if [[ $rc -eq 0 ]]; then
    info "$output"
    return 0
  fi
  if [[ $rc -eq 3 ]]; then
    printf '%s\n' "$output" >&2
    return 1
  fi
  printf '%s\n' "$output" >&2
  return 1
}

stop_running_site() {
  if ! command -v "$DOCKER_BIN" >/dev/null 2>&1; then
    die "强制更新需要可用的 Docker，但未检测到 docker 命令。"
  fi
  if ! "$DOCKER_BIN" info >/dev/null 2>&1; then
    die "强制更新无法访问 Docker Engine，请先启动 Docker。"
  fi

  local running services=()
  if ! running="$("$DOCKER_BIN" compose -f docker-compose.yml ps --status running --services 2>/dev/null)"; then
    die "无法读取 Docker Compose 服务状态，强制更新已中止。"
  fi
  for service in frontend backend; do
    if printf '%s\n' "$running" | grep -qx "$service"; then
      services+=("$service")
    fi
  done

  if [[ ${#services[@]} -eq 0 ]]; then
    info "站点容器当前未运行，将直接重新部署"
    return 0
  fi

  info "强制停止站点及其中任务：${services[*]}"
  if ! "$DOCKER_BIN" compose -f docker-compose.yml stop -t 3 "${services[@]}"; then
    die "强制停止站点失败，更新已中止。"
  fi
}

if [[ "$FORCE" != "1" ]]; then
  BUSY_RC=0
  check_readiness || BUSY_RC=$?
  if [[ $BUSY_RC -ne 0 ]]; then
    die "当前不满足安全更新条件，请等待任务结束或稍后重试。当前源码尚未修改。"
  fi
fi

if [[ "$LOCAL_SHA" != "$REMOTE_SHA" ]]; then
  printf '\n准备安全更新：%s -> %s\n' "${LOCAL_SHA:0:7}" "${REMOTE_SHA:0:7}"
elif [[ -n "$DEPLOYED_SHA" ]]; then
  printf '\n当前运行版本尚未更新到最新源码：%s -> %s\n' "${DEPLOYED_SHA:0:7}" "${LOCAL_SHA:0:7}"
else
  printf '\n当前部署版本未知；将使用本地最新源码重新部署：%s\n' "${LOCAL_SHA:0:7}"
fi
cat <<'EOF'
  • 将快进 Git 源码并重建容器
  • 保留 PostgreSQL、账号、支付资料、浏览器 Profile 与自动化日志
  • 不使用会清空数据的 update.sh / stop.sh
EOF
if [[ "$FORCE" == "1" ]]; then
  printf '  • 强制模式会立即停止 frontend/backend 容器及其中正在运行的任务\n'
fi

if [[ "$YES" != "1" ]]; then
  if [[ ! -t 0 ]]; then
    die "当前不是交互终端，无法确认更新。确认无误后请使用 ./scripts/update-safe.sh --yes。"
  fi
  printf '确认继续更新？[y/N] '
  read -r answer || answer=""
  case "$answer" in
    y|Y|yes|YES|Yes)
      ;;
    *)
      printf '已取消，未做任何修改。\n'
      exit 0
      ;;
  esac
fi

if [[ "$LOCAL_SHA" != "$REMOTE_SHA" ]]; then
  if ! "$GIT_BIN" -C "$PROJECT_DIR" merge --ff-only "$REMOTE_SHA" >/dev/null 2>&1; then
    die "Git 快进失败，可能是未跟踪文件与上游文件冲突。当前部署尚未重启。"
  fi
fi

DEPLOY_SHA="$("$GIT_BIN" rev-parse HEAD)"
if [[ "$DEPLOY_SHA" != "$LOCAL_SHA" && "$DEPLOY_SHA" != "$REMOTE_SHA" ]]; then
  die "源码提交状态异常，已中止重启。"
fi

if [[ "$FORCE" == "1" ]]; then
  stop_running_site
else
  BUSY_RC=0
  check_readiness || BUSY_RC=$?
  if [[ $BUSY_RC -ne 0 ]]; then
    die "源码已快进到 ${DEPLOY_SHA:0:7}，但检测到新任务开始运行，尚未重启。请等待任务结束后重新运行 ./scripts/update-safe.sh。"
  fi
fi

if [[ ! -f "$START_SCRIPT" ]]; then
  die "缺少启动脚本：$START_SCRIPT"
fi

printf '\n正在重建并启动 AccOps（保留全部数据）...\n'
if ! ACCOPS_AUTO_UPDATE=0 /bin/bash "$START_SCRIPT"; then
  die "部署脚本执行失败。源码已更新，但容器可能仍是旧版本；修复错误后可重新运行 ./scripts/update-safe.sh。"
fi

printf '\n安全更新完成：当前部署 %s\n' "${DEPLOY_SHA:0:7}"
