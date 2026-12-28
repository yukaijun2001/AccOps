#!/usr/bin/env bash
# macOS 首次部署入口：
#   curl -fsSL https://raw.githubusercontent.com/yukaijun2001/AccOps/main/install.sh | bash
# 支持通过 ACCOPS_INSTALL_DIR 或第一个参数指定安装目录，不依赖固定用户名或绝对路径。
# 克隆完成后直接执行仓库内的 start.sh；后续更新请在页面点击“强制更新”。
set -Eeuo pipefail

DEFAULT_REPO_URL="https://github.com/yukaijun2001/AccOps.git"
BRANCH="${ACCOPS_INSTALL_BRANCH:-main}"
REPO_URL="${ACCOPS_REPO_URL:-$DEFAULT_REPO_URL}"
BOOTSTRAP_TMP=""
STAGE_DIR=""

usage() {
  cat <<'EOF'
用法：
  curl -fsSL <install.sh 地址> | bash
  curl -fsSL <install.sh 地址> | bash -s -- [安装目录]
  curl -fsSL <install.sh 地址> | ACCOPS_INSTALL_DIR="/你的目录/AccOps" bash

说明：
  • 默认安装到 $HOME/AccOps
  • 支持 ACCOPS_INSTALL_DIR 指定任意安装目录
  • 环境变量 ACCOPS_INSTALL_BRANCH（默认 main）与 ACCOPS_REPO_URL 可覆盖默认仓库配置
  • 如果目标目录已经是本次安装创建的 AccOps 仓库，将跳过克隆并继续执行 start.sh
  • 为避免误删，非空且不是 AccOps 仓库的目标目录会被拒绝覆盖
EOF
}

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

info() {
  printf '[AccOps] %s\n' "$*"
}

cleanup() {
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
    rm -rf -- "$STAGE_DIR" 2>/dev/null || true
  fi
  if [[ -n "$BOOTSTRAP_TMP" && -d "$BOOTSTRAP_TMP" ]]; then
    rm -rf -- "$BOOTSTRAP_TMP" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

refresh_host_path() {
  local dir
  for dir in /opt/homebrew/bin /opt/homebrew/sbin /usr/local/bin "${HOME:-}/.docker/cli-plugins" "${HOME:-}/.local/bin"; do
    [[ -d "$dir" ]] || continue
    case ":${PATH}:" in
      *":${dir}:"*) ;;
      *) PATH="${PATH}:${dir}" ;;
    esac
  done

  if ! command -v brew >/dev/null 2>&1 && [[ -x /opt/homebrew/bin/brew ]]; then
    eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || true)"
  elif ! command -v brew >/dev/null 2>&1 && [[ -x /usr/local/bin/brew ]]; then
    eval "$(/usr/local/bin/brew shellenv 2>/dev/null || true)"
  fi
  export PATH
}

git_usable() {
  command -v git >/dev/null 2>&1 || return 1
  local git_bin
  git_bin="$(command -v git)"
  if [[ "$git_bin" == "/usr/bin/git" ]] && ! xcode-select -p >/dev/null 2>&1; then
    return 1
  fi
  git --version >/dev/null 2>&1
}

bootstrap_git_dependencies() {
  local archive_url tmp candidates script_path
  archive_url="${REPO_URL%.git}/archive/refs/heads/${BRANCH}.tar.gz"
  case "$archive_url" in
    http://*|https://*) ;;
    *)
      die "当前设备缺少可用 Git，且自定义仓库地址不是 HTTP(S) 地址；请先安装 Git。"
      ;;
  esac

  info "当前设备缺少可用 Git，先下载源码包并复用环境自检脚本自动补齐依赖..."
  if ! command -v curl >/dev/null 2>&1; then
    die "未找到 curl，无法自动补齐 Git 与 Docker。"
  fi

  tmp="$(mktemp -d "${TMPDIR:-/tmp}/accops-bootstrap.XXXXXX")"
  BOOTSTRAP_TMP="$tmp"
  if ! curl -fsSL --connect-timeout 15 --max-time 180 "$archive_url" -o "${tmp}/source.tar.gz"; then
    die "下载源码包失败，无法自动安装 Git。请检查网络后重试，或先手动安装 Git。"
  fi
  if ! tar -xzf "${tmp}/source.tar.gz" -C "$tmp" 2>/dev/null; then
    die "源码包解压失败，无法自动安装 Git。"
  fi

  candidates=( "$tmp"/*/scripts/ensure-env.sh )
  script_path="${candidates[0]:-}"
  if [[ -z "$script_path" || ! -f "$script_path" ]]; then
    die "源码包内缺少 scripts/ensure-env.sh，无法自动补齐宿主依赖。"
  fi

  info "正在自动安装 Git、Docker、Colima 等宿主依赖，可能需要几分钟..."
  if ! /bin/bash -c 'source "$1"; ensure_host_env' -- "$script_path"; then
    die "宿主依赖自动安装失败。请根据上方错误修复后重新执行同一条首次部署命令。"
  fi

  rm -rf -- "$tmp"
  BOOTSTRAP_TMP=""
  refresh_host_path
  git_usable || die "依赖自检已执行，但仍未找到可用 Git。请按上方提示安装 Git 后重试。"
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  usage
  exit 0
fi
if (( $# > 1 )); then
  usage >&2
  exit 2
fi
if (( $# == 1 )) && [[ "$1" == -* ]]; then
  usage >&2
  exit 2
fi

if [[ "$(uname -s 2>/dev/null || echo unknown)" != "Darwin" ]]; then
  die "install.sh 仅适用于 macOS。Windows 请在项目目录中运行 start.bat。"
fi

if [[ ! "$BRANCH" =~ ^[A-Za-z0-9._/-]+$ ]] \
  || [[ "$BRANCH" == -* ]] \
  || [[ "$BRANCH" == *..* ]] \
  || [[ "$BRANCH" == /* ]] \
  || [[ "$BRANCH" == */ ]]; then
  die "ACCOPS_INSTALL_BRANCH 包含不支持的字符。"
fi

case "$REPO_URL" in
  https://*|http://*|ssh://*|git@*|file://*) ;;
  *) die "ACCOPS_REPO_URL 不是受支持的 Git 仓库地址。" ;;
esac

if (( $# == 1 )); then
  install_dir="$1"
elif [[ -n "${ACCOPS_INSTALL_DIR:-}" ]]; then
  install_dir="$ACCOPS_INSTALL_DIR"
else
  [[ -n "${HOME:-}" ]] || die "无法确定用户主目录，请设置 ACCOPS_INSTALL_DIR 或显式传入安装目录。"
  install_dir="${HOME}/AccOps"
fi
[[ -n "$install_dir" ]] || die "无法确定安装目录，请设置 ACCOPS_INSTALL_DIR。"

if [[ "$install_dir" != /* ]]; then
  install_dir="${PWD}/${install_dir}"
fi
while [[ "$install_dir" != "/" && "$install_dir" == */ ]]; do
  install_dir="${install_dir%/}"
done

install_base="$(basename -- "$install_dir")"
if [[ "$install_dir" == "/" || -z "$install_base" || "$install_base" == "." || "$install_base" == ".." ]]; then
  die "拒绝使用不安全的安装目录：${install_dir}"
fi
if [[ -d "$install_dir" ]]; then
  install_dir="$(cd -P -- "$install_dir" && pwd)"
fi

home_real="${HOME:-}"
if [[ -n "$home_real" && "$home_real" == /* && -d "$home_real" ]]; then
  home_real="$(cd -P -- "$home_real" && pwd)"
fi
if [[ -n "$home_real" && "$install_dir" == "$home_real" ]]; then
  die "拒绝把用户主目录本身当作安装目录，请使用其下独立子目录。"
fi

parent_dir="$(dirname -- "$install_dir")"
install_base="$(basename -- "$install_dir")"
if [[ ! -d "$parent_dir" ]]; then
  if ! mkdir -p -- "$parent_dir"; then
    die "无法创建安装目录的父目录：${parent_dir}"
  fi
fi
parent_dir="$(cd -P -- "$parent_dir" && pwd)"
install_dir="${parent_dir}/${install_base}"

existing_repo=0
existing_empty=0
if [[ -e "$install_dir" || -L "$install_dir" ]]; then
  [[ -d "$install_dir" ]] || die "安装路径已存在但不是目录：${install_dir}"
  if [[ -f "${install_dir}/start.sh" && -f "${install_dir}/scripts/ensure-env.sh" && -d "${install_dir}/.git" ]]; then
    existing_repo=1
  elif [[ -z "$(find "$install_dir" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)" ]]; then
    existing_empty=1
  else
    die "目标目录已存在且非空，且不是 AccOps 仓库；为避免覆盖，请改用 ACCOPS_INSTALL_DIR 指定其他目录：${install_dir}"
  fi
fi

refresh_host_path
if ! git_usable; then
  bootstrap_git_dependencies
fi

if [[ "$existing_repo" == "1" ]]; then
  top_level="$(git -C "$install_dir" rev-parse --show-toplevel 2>/dev/null || true)"
  [[ -n "$top_level" ]] || die "目标目录包含 .git，但无法识别为有效仓库：${install_dir}"
  top_level="$(cd -P -- "$top_level" && pwd)"
  [[ "$top_level" == "$install_dir" ]] || die "目标目录不是 Git 仓库根目录：${install_dir}"
  info "检测到已有 AccOps 仓库，跳过克隆：${install_dir}"
else
  if [[ "$existing_empty" == "1" ]]; then
    info "目标目录为空，准备克隆到：${install_dir}"
  else
    info "准备克隆到：${install_dir}"
  fi

  if ! STAGE_DIR="$(mktemp -d "${parent_dir}/.accops-install.XXXXXX")"; then
    STAGE_DIR=""
    die "安装目录的父目录不可写，无法创建临时克隆目录：${parent_dir}"
  fi
  rmdir -- "$STAGE_DIR"
  if ! GIT_TERMINAL_PROMPT=1 \
    git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 \
    clone --branch "$BRANCH" --single-branch -- "$REPO_URL" "$STAGE_DIR"; then
    rm -rf -- "$STAGE_DIR"
    STAGE_DIR=""
    die "克隆仓库失败，目标目录未被修改。请检查网络、仓库地址或 Git 登录状态后重试。"
  fi

  if [[ ! -f "${STAGE_DIR}/start.sh" || ! -f "${STAGE_DIR}/scripts/ensure-env.sh" ]]; then
    rm -rf -- "$STAGE_DIR"
    STAGE_DIR=""
    die "克隆结果缺少 start.sh 或 scripts/ensure-env.sh，已放弃安装。"
  fi

  if [[ "$existing_empty" == "1" ]]; then
    rmdir -- "$install_dir" || die "目标目录状态已变化，无法完成安装：${install_dir}"
  fi
  if ! mv -- "$STAGE_DIR" "$install_dir"; then
    if [[ "$existing_empty" == "1" ]]; then
      mkdir -p -- "$install_dir" 2>/dev/null || true
    fi
    STAGE_DIR=""
    die "无法把克隆结果移动到安装目录：${install_dir}"
  fi
  STAGE_DIR=""
  info "源码克隆完成：${install_dir}"
fi

cd -- "$install_dir"
info "开始执行 start.sh（缺失的宿主依赖、Docker 镜像和容器将自动安装/构建）..."
if ! /bin/bash ./start.sh; then
  die "首次部署未完成。修复上方错误后重新执行同一条 curl 命令即可继续（不会覆盖已有源码）。"
fi

printf '\n[AccOps] 首次部署完成，项目目录：%s\n' "$install_dir"
printf '[AccOps] 后续发现新版本时，请在网页顶部点击“强制更新”。\n'
