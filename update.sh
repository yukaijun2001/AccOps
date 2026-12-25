#!/usr/bin/env bash
# macOS 专属：彻底清理旧部署与源码，再重新克隆最新仓库并启动 AccOps。
# 项目路径和仓库地址均在运行时获取，支持不同 macOS 设备上的任意安装目录。
set -Eeuo pipefail

usage() {
  cat <<'EOF'
用法：
  ./update.sh

执行流程：
  1. 动态确认当前项目目录和 origin 仓库地址
  2. 执行旧项目的 stop.sh，停止并清除本机本项目容器、镜像、网络、数据卷及运行数据
  3. 删除整个旧项目源码目录
  4. 重新 clone origin 最新源码到原路径
  5. 执行新项目的 start.sh 完成部署

注意：此命令会删除所有本机本项目数据，且不保留未提交的本地改动。
EOF
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi
if (( $# > 0 )); then
  usage >&2
  exit 2
fi

if [[ "${ACCOPS_FRESH_UPDATE_BOOTSTRAP:-0}" != "1" ]]; then
  if [[ "$(uname -s 2>/dev/null || echo unknown)" != "Darwin" ]]; then
    echo '错误：update.sh 仅适用于 macOS。' >&2
    exit 1
  fi
  if ! command -v git >/dev/null 2>&1; then
    echo '错误：未找到 git，无法重新克隆仓库。' >&2
    exit 1
  fi

  script_source="${BASH_SOURCE[0]}"
  while [[ -L "$script_source" ]]; do
    script_dir="$(cd -P -- "$(dirname -- "$script_source")" && pwd)"
    script_source="$(readlink "$script_source")"
    [[ "$script_source" == /* ]] || script_source="${script_dir}/${script_source}"
  done
  script_dir="$(cd -P -- "$(dirname -- "$script_source")" && pwd)"

  if ! project_dir="$(git -C "$script_dir" rev-parse --show-toplevel 2>/dev/null)"; then
    echo "错误：无法从脚本位置识别 Git 仓库：${script_dir}" >&2
    exit 1
  fi
  project_dir="$(cd -P -- "$project_dir" && pwd)"
  if [[ "$project_dir" != "$script_dir" ]]; then
    echo '错误：update.sh 必须放在 Git 仓库根目录。' >&2
    exit 1
  fi

  for required_file in stop.sh start.sh; do
    if [[ ! -f "${project_dir}/${required_file}" ]]; then
      echo "错误：项目根目录缺少 ${required_file}：${project_dir}" >&2
      exit 1
    fi
  done

  if ! repo_url="$(git -C "$project_dir" remote get-url origin 2>/dev/null)" || [[ -z "$repo_url" ]]; then
    echo '错误：当前仓库未配置 origin 远端。' >&2
    exit 1
  fi

  if [[ "$project_dir" == "/" || "$project_dir" == "$HOME" || -z "$(basename -- "$project_dir")" ]]; then
    echo "错误：拒绝清理不安全的项目路径：${project_dir}" >&2
    exit 1
  fi
  parent_dir="$(dirname -- "$project_dir")"
  if [[ ! -d "$parent_dir" || ! -w "$parent_dir" ]]; then
    echo "错误：项目父目录不存在或不可写：${parent_dir}" >&2
    exit 1
  fi

  # 清理前先确认远端仍可访问；失败时旧项目和旧部署保持不变。
  printf '[AccOps] 检查远端仓库是否可访问...\n'
  if ! git ls-remote "$repo_url" HEAD >/dev/null 2>&1; then
    echo '错误：无法访问 origin 仓库，请检查网络、仓库权限和 Git 登录状态；旧项目未做任何修改。' >&2
    exit 1
  fi

  # 脚本自身位于即将删除的目录中。复制到临时文件后 exec，确保删除源码后仍能
  # 完整执行 clone 与部署，并在退出时清理临时脚本。
  bootstrap_script="$(mktemp "${TMPDIR:-/tmp}/accops-update.XXXXXX")"
  /bin/cp -- "$script_source" "$bootstrap_script"
  /bin/chmod 700 "$bootstrap_script"

  export ACCOPS_FRESH_UPDATE_BOOTSTRAP=1
  export ACCOPS_FRESH_UPDATE_PROJECT_DIR="$project_dir"
  export ACCOPS_FRESH_UPDATE_REPO_URL="$repo_url"
  export ACCOPS_FRESH_UPDATE_BOOTSTRAP_SCRIPT="$bootstrap_script"
  exec /bin/bash "$bootstrap_script"
fi

project_dir="${ACCOPS_FRESH_UPDATE_PROJECT_DIR:-}"
repo_url="${ACCOPS_FRESH_UPDATE_REPO_URL:-}"
bootstrap_script="${ACCOPS_FRESH_UPDATE_BOOTSTRAP_SCRIPT:-}"

cleanup_bootstrap() {
  if [[ -n "$bootstrap_script" && -f "$bootstrap_script" ]]; then
    /bin/rm -f "$bootstrap_script"
  fi
}
trap cleanup_bootstrap EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

if [[ -z "$project_dir" || -z "$repo_url" || ! -d "$project_dir" ]]; then
  echo '错误：更新上下文无效，未执行清理。' >&2
  exit 1
fi

parent_dir="$(dirname -- "$project_dir")"
cd "$parent_dir"

printf '[AccOps] 1/4 停止服务并清除旧容器、镜像、数据卷和运行数据...\n'
(
  cd "$project_dir"
  /bin/bash ./stop.sh
)

printf '[AccOps] 2/4 删除旧项目源码：%s\n' "$project_dir"
/bin/rm -rf "$project_dir"

printf '[AccOps] 3/4 重新克隆最新源码到原路径...\n'
if ! git clone -- "$repo_url" "$project_dir"; then
  echo '错误：重新克隆失败，旧项目已删除；修复网络或 Git 登录状态后可重新克隆。' >&2
  exit 1
fi
if [[ ! -f "${project_dir}/start.sh" || ! -d "${project_dir}/.git" ]]; then
  echo '错误：新仓库缺少 start.sh 或 .git，部署中止。' >&2
  exit 1
fi

printf '[AccOps] 4/4 使用最新源码启动服务...\n'
(
  cd "$project_dir"
  /bin/bash ./start.sh
)

printf '[AccOps] 全新更新部署完成：%s\n' "$project_dir"
