#!/usr/bin/env bash
# AccOps macOS 宿主机运行环境自检与依赖自动补齐脚本（仅适用于 macOS，兼容 Bash 3.2+）
# Windows 电脑请使用项目根目录下的 start.bat（对应 scripts/ensure-env.ps1）。
#
# 用法：
#   ./scripts/ensure-env.sh              # 自检并自动下载/补齐缺失依赖（brew / curl / git / docker / compose v2）
#   ./scripts/ensure-env.sh --check-only # 仅检测并报告缺失项，不执行下载安装
#   source scripts/ensure-env.sh && ensure_host_env  # 由 start.sh 引入并共享 DOCKER_CMD

ACCOPS_MIN_COMPOSE_VERSION="${ACCOPS_MIN_COMPOSE_VERSION:-2.20.0}"
ACCOPS_COMPOSE_VERSION="${ACCOPS_COMPOSE_VERSION:-v2.32.4}"
ACCOPS_DOCKER_WAIT_SECONDS="${ACCOPS_DOCKER_WAIT_SECONDS:-120}"
ACCOPS_AUTO_INSTALL="${ACCOPS_AUTO_INSTALL:-1}"

# 供 start.sh 复用的 Docker 调用命令
if [[ -z "${DOCKER_CMD+x}" ]]; then
  DOCKER_CMD=(docker)
fi

HOST_OS="unknown"
HOST_ARCH="unknown"
COMPOSE_ARCH=""
MAC_DMG_ARCH=""
CHECK_ONLY=0
MISSING_DEPS=()

_info() { printf '  \033[36m•\033[0m %s\n' "$*"; }
_ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
_warn() { printf '  \033[33m!\033[0m %s\n' "$*" >&2; }
_err()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; }

_append_path_if_dir() {
  local dir="$1"
  [[ -d "$dir" ]] || return 0
  case ":${PATH}:" in
    *":${dir}:"*) ;;
    *) PATH="${PATH}:${dir}" ;;
  esac
}

refresh_host_path() {
  _append_path_if_dir "/opt/homebrew/bin"
  _append_path_if_dir "/opt/homebrew/sbin"
  _append_path_if_dir "/usr/local/bin"
  _append_path_if_dir "/Applications/Docker.app/Contents/Resources/bin"
  _append_path_if_dir "/Applications/OrbStack.app/Contents/MacOS/xbin"
  _append_path_if_dir "/Applications/Rancher Desktop.app/Contents/Resources/resources/darwin/bin"
  _append_path_if_dir "${HOME}/.rd/bin"
  _append_path_if_dir "${HOME}/.docker/cli-plugins"
  _append_path_if_dir "${HOME}/.local/bin"
  export PATH
}

detect_platform() {
  local uname_s uname_m
  uname_s="$(uname -s 2>/dev/null || echo unknown)"
  uname_m="$(uname -m 2>/dev/null || echo unknown)"

  if [[ "$uname_s" != "Darwin" ]]; then
    HOST_OS="$uname_s"
    _err "start.sh 与 scripts/ensure-env.sh 仅适用于 macOS（当前检测到：${uname_s}）。"
    _err "Windows 电脑请使用项目根目录下的 start.bat。"
    return 1
  fi
  HOST_OS="macos"

  case "$uname_m" in
    x86_64|amd64)
      HOST_ARCH="amd64"
      COMPOSE_ARCH="x86_64"
      MAC_DMG_ARCH="amd64"
      ;;
    arm64|aarch64)
      HOST_ARCH="arm64"
      COMPOSE_ARCH="aarch64"
      MAC_DMG_ARCH="arm64"
      ;;
    *)
      HOST_ARCH="$uname_m"
      COMPOSE_ARCH="$uname_m"
      MAC_DMG_ARCH="amd64"
      ;;
  esac
  return 0
}

run_privileged() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    _err "需要 root 或 sudo 权限来执行：$*"
    return 1
  fi
}

# 比较语义化版本：actual >= required 返回 0，否则返回 1
version_gte() {
  local actual="$1"
  local required="$2"
  local a_clean r_clean a_maj a_min a_pat r_maj r_min r_pat

  a_clean="$(printf '%s' "$actual" | sed -En 's/^[^0-9]*([0-9]+\.[0-9]+(\.[0-9]+)?).*/\1/p')"
  r_clean="$(printf '%s' "$required" | sed -En 's/^[^0-9]*([0-9]+\.[0-9]+(\.[0-9]+)?).*/\1/p')"
  [[ -n "$a_clean" && -n "$r_clean" ]] || return 1

  IFS='.' read -r a_maj a_min a_pat <<< "$a_clean"
  IFS='.' read -r r_maj r_min r_pat <<< "$r_clean"
  a_maj="${a_maj:-0}"; a_min="${a_min:-0}"; a_pat="${a_pat:-0}"
  r_maj="${r_maj:-0}"; r_min="${r_min:-0}"; r_pat="${r_pat:-0}"

  if (( 10#$a_maj != 10#$r_maj )); then
    (( 10#$a_maj > 10#$r_maj ))
    return $?
  fi
  if (( 10#$a_min != 10#$r_min )); then
    (( 10#$a_min > 10#$r_min ))
    return $?
  fi
  (( 10#$a_pat >= 10#$r_pat ))
}

ensure_homebrew_macos() {
  refresh_host_path
  if command -v brew >/dev/null 2>&1; then
    return 0
  fi

  if ! command -v curl >/dev/null 2>&1; then
    _err "未检测到 curl，无法自动下载 Homebrew 安装脚本。"
    return 1
  fi

  _warn "macOS 未检测到 Homebrew (brew)，正在自动下载安装..."
  local tmp_script brew_bin
  tmp_script="$(mktemp)"

  if curl -fsSL --connect-timeout 15 --max-time 60 \
    https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh -o "$tmp_script"; then
    if ! bash "$tmp_script"; then
      _warn "官方源安装 Homebrew 失败，尝试使用清华镜像源重试..."
      HOMEBREW_BREW_GIT_REMOTE="https://mirrors.tuna.tsinghua.edu.cn/git/homebrew/brew.git" \
      HOMEBREW_CORE_GIT_REMOTE="https://mirrors.tuna.tsinghua.edu.cn/git/homebrew/homebrew-core.git" \
      HOMEBREW_INSTALL_FROM_API=1 \
      bash "$tmp_script" || true
    fi
  else
    _warn "下载 Homebrew 官方脚本失败，尝试通过清华镜像获取安装脚本..."
    if curl -fsSL --connect-timeout 15 --max-time 60 \
      https://mirrors.tuna.tsinghua.edu.cn/git/homebrew/install.git/raw/HEAD/install.sh -o "$tmp_script" 2>/dev/null; then
      HOMEBREW_BREW_GIT_REMOTE="https://mirrors.tuna.tsinghua.edu.cn/git/homebrew/brew.git" \
      HOMEBREW_CORE_GIT_REMOTE="https://mirrors.tuna.tsinghua.edu.cn/git/homebrew/homebrew-core.git" \
      HOMEBREW_INSTALL_FROM_API=1 \
      bash "$tmp_script" || true
    fi
  fi
  rm -f "$tmp_script"

  refresh_host_path
  if ! command -v brew >/dev/null 2>&1; then
    for brew_bin in /opt/homebrew/bin/brew /usr/local/bin/brew; do
      if [[ -x "$brew_bin" ]]; then
        eval "$("$brew_bin" shellenv 2>/dev/null || true)"
        break
      fi
    done
  fi

  if command -v brew >/dev/null 2>&1; then
    _ok "brew: $(brew --version 2>/dev/null | head -n 1)（已自动安装）"
    return 0
  fi
  _warn "Homebrew 自动安装未完成，将尝试直接下载官方安装包作为兜底。"
  return 1
}

ensure_curl() {
  if command -v curl >/dev/null 2>&1; then
    local ver
    ver="$(curl --version 2>/dev/null | head -n 1 | awk '{print $1" "$2}' || echo 'curl')"
    _ok "curl: ${ver}"
    return 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 || "$ACCOPS_AUTO_INSTALL" != "1" ]]; then
    _err "curl: 未安装"
    MISSING_DEPS+=("curl")
    return 1
  fi

  _warn "未检测到 curl，正在通过 Homebrew 自动安装..."
  if ensure_homebrew_macos && brew install curl; then
    local curl_prefix
    curl_prefix="$(brew --prefix curl 2>/dev/null || true)"
    [[ -n "$curl_prefix" ]] && _append_path_if_dir "${curl_prefix}/bin"
    export PATH
  else
    _err "macOS 缺少 curl，请检查系统基础工具（/usr/bin/curl）或安装 Homebrew。"
    return 1
  fi

  refresh_host_path
  if command -v curl >/dev/null 2>&1; then
    _ok "curl: 安装完成"
    return 0
  fi
  _err "curl 自动安装失败，请手动安装后重试。"
  return 1
}

_is_git_usable() {
  if ! command -v git >/dev/null 2>&1; then
    return 1
  fi
  # macOS 默认 /usr/bin/git 可能是未安装 CLT 时的占位桩程序，运行会弹窗报错
  local git_bin
  git_bin="$(command -v git)"
  if [[ "$git_bin" == "/usr/bin/git" ]] && ! xcode-select -p >/dev/null 2>&1; then
    return 1
  fi
  git --version >/dev/null 2>&1
}

ensure_git() {
  if _is_git_usable; then
    _ok "git: $(git --version 2>/dev/null | head -n 1)"
    return 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 || "$ACCOPS_AUTO_INSTALL" != "1" ]]; then
    _err "git: 未安装或尚未就绪"
    MISSING_DEPS+=("git")
    return 1
  fi

  _warn "未检测到可用 git，正在自动安装..."
  if ensure_homebrew_macos && brew install git; then
    :
  else
    _info "未能通过 Homebrew 安装 git，正在触发 macOS Xcode Command Line Tools 安装（包含 git）..."
    xcode-select --install >/dev/null 2>&1 || true
    _warn "请在系统弹窗中点击「安装」，脚本将等待安装完成（或装好后重新执行 ./start.sh）..."
    local waited=0
    while (( waited < 300 )); do
      if _is_git_usable; then
        break
      fi
      sleep 5
      waited=$(( waited + 5 ))
    done
  fi

  refresh_host_path
  if _is_git_usable; then
    _ok "git: $(git --version 2>/dev/null | head -n 1)（已自动补齐）"
    return 0
  fi
  _err "git 自动安装未完成，请安装 git 后重新运行 ./start.sh。"
  return 1
}

_install_docker_macos() {
  if ensure_homebrew_macos; then
    _info "通过 Homebrew 安装 Docker Desktop（brew install --cask docker）..."
    if brew install --cask docker; then
      refresh_host_path
      return 0
    fi
    _warn "Homebrew 安装失败，改用官方 DMG 安装包下载..."
  fi

  local dmg_url tmp_dir dmg_file mount_point
  dmg_url="https://desktop.docker.com/mac/main/${MAC_DMG_ARCH}/Docker.dmg"
  tmp_dir="$(mktemp -d)"
  dmg_file="${tmp_dir}/Docker.dmg"
  mount_point="${tmp_dir}/mnt"
  mkdir -p "$mount_point"

  _info "正在下载 Docker Desktop (${MAC_DMG_ARCH})：${dmg_url}"
  if ! curl -fL --progress-bar "$dmg_url" -o "$dmg_file"; then
    rm -rf "$tmp_dir"
    _err "下载 Docker Desktop 失败，请检查网络或手动访问 https://www.docker.com/products/docker-desktop/"
    return 1
  fi

  _info "正在挂载并安装 Docker.app 到 /Applications ..."
  if ! hdiutil attach "$dmg_file" -nobrowse -quiet -mountpoint "$mount_point"; then
    rm -rf "$tmp_dir"
    _err "挂载 Docker.dmg 失败，请手动安装 Docker Desktop。"
    return 1
  fi

  local installed=0
  if [[ -x "${mount_point}/Docker.app/Contents/MacOS/install" ]]; then
    if run_privileged "${mount_point}/Docker.app/Contents/MacOS/install" --accept-license --user "${USER}" >/dev/null 2>&1; then
      installed=1
    fi
  fi
  if [[ "$installed" -eq 0 && -d "${mount_point}/Docker.app" ]]; then
    if [[ -w /Applications ]]; then
      rm -rf /Applications/Docker.app
      cp -R "${mount_point}/Docker.app" /Applications/Docker.app && installed=1
    else
      run_privileged rm -rf /Applications/Docker.app
      run_privileged cp -R "${mount_point}/Docker.app" /Applications/Docker.app && installed=1
    fi
  fi

  hdiutil detach "$mount_point" -quiet >/dev/null 2>&1 || true
  rm -rf "$tmp_dir"
  refresh_host_path
  [[ "$installed" -eq 1 ]]
}

ensure_docker() {
  refresh_host_path
  if command -v docker >/dev/null 2>&1; then
    _ok "docker: $(docker --version 2>/dev/null | head -n 1)"
    return 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 || "$ACCOPS_AUTO_INSTALL" != "1" ]]; then
    _err "docker: 未安装"
    MISSING_DEPS+=("docker")
    return 1
  fi

  _warn "未检测到 Docker，正在自动下载并安装..."
  _install_docker_macos || return 1

  refresh_host_path
  if command -v docker >/dev/null 2>&1; then
    _ok "docker: $(docker --version 2>/dev/null | head -n 1)（已自动补齐）"
    return 0
  fi
  _err "Docker 安装完成但未在 PATH 中找到 docker 命令，请重新打开终端后再执行 ./start.sh。"
  return 1
}

_get_compose_version() {
  local out
  out="$("${DOCKER_CMD[@]}" compose version --short 2>/dev/null || true)"
  if [[ -z "$out" ]]; then
    out="$("${DOCKER_CMD[@]}" compose version 2>/dev/null || true)"
  fi
  printf '%s' "$out" | sed -En 's/^[^0-9]*([0-9]+\.[0-9]+(\.[0-9]+)?).*/\1/p' | head -n 1
}

_install_compose_plugin_binary() {
  local url target_dir target_bin tmp_bin
  url="https://github.com/docker/compose/releases/download/${ACCOPS_COMPOSE_VERSION}/docker-compose-darwin-${COMPOSE_ARCH}"
  target_dir="${HOME}/.docker/cli-plugins"
  target_bin="${target_dir}/docker-compose"
  mkdir -p "$target_dir"
  tmp_bin="$(mktemp)"

  _info "正在下载 Docker Compose ${ACCOPS_COMPOSE_VERSION} (darwin-${COMPOSE_ARCH})..."
  if ! curl -fSL --connect-timeout 15 --max-time 180 "$url" -o "$tmp_bin"; then
    rm -f "$tmp_bin"
    _err "下载 Docker Compose 插件失败：${url}"
    _err "请检查网络连接，或手动安装 docker-compose-plugin >= ${ACCOPS_MIN_COMPOSE_VERSION}。"
    return 1
  fi

  chmod +x "$tmp_bin"
  mv "$tmp_bin" "$target_bin"
}

ensure_docker_compose() {
  local ver
  ver="$(_get_compose_version)"
  if [[ -n "$ver" ]] && version_gte "$ver" "$ACCOPS_MIN_COMPOSE_VERSION"; then
    _ok "docker compose: v${ver} (>= ${ACCOPS_MIN_COMPOSE_VERSION})"
    return 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 || "$ACCOPS_AUTO_INSTALL" != "1" ]]; then
    if [[ -n "$ver" ]]; then
      _err "docker compose: 当前版本 v${ver} 过低，需 >= ${ACCOPS_MIN_COMPOSE_VERSION}"
    else
      _err "docker compose: 未安装 v2 插件"
    fi
    MISSING_DEPS+=("docker-compose>=${ACCOPS_MIN_COMPOSE_VERSION}")
    return 1
  fi

  if [[ -n "$ver" ]]; then
    _warn "Docker Compose 当前版本 v${ver} 低于最低要求 ${ACCOPS_MIN_COMPOSE_VERSION}，正在自动升级插件..."
  else
    _warn "未检测到 Docker Compose v2 插件，正在自动下载补齐..."
  fi

  if ensure_homebrew_macos && { brew upgrade docker-compose >/dev/null 2>&1 || brew install docker-compose >/dev/null 2>&1; }; then
    local brew_prefix brew_compose
    brew_prefix="$(brew --prefix 2>/dev/null || true)"
    brew_compose="${brew_prefix}/opt/docker-compose/bin/docker-compose"
    if [[ -x "$brew_compose" ]]; then
      mkdir -p "${HOME}/.docker/cli-plugins"
      ln -sf "$brew_compose" "${HOME}/.docker/cli-plugins/docker-compose"
    fi
    ver="$(_get_compose_version)"
    if [[ -n "$ver" ]] && version_gte "$ver" "$ACCOPS_MIN_COMPOSE_VERSION"; then
      _ok "docker compose: v${ver}（已通过 Homebrew 补齐）"
      return 0
    fi
  fi

  _install_compose_plugin_binary || return 1

  ver="$(_get_compose_version)"
  if [[ -n "$ver" ]] && version_gte "$ver" "$ACCOPS_MIN_COMPOSE_VERSION"; then
    _ok "docker compose: v${ver}（已自动补齐）"
    return 0
  fi
  _err "Docker Compose v2 自动补齐后仍未满足 >= ${ACCOPS_MIN_COMPOSE_VERSION}，请手动检查安装。"
  return 1
}

_start_docker_daemon_macos() {
  local current_ctx
  current_ctx="$(docker context show 2>/dev/null || echo '')"
  if [[ "$current_ctx" == "colima" ]] && command -v colima >/dev/null 2>&1; then
    _info "正在启动 Colima..."
    colima start --cpu 2 --memory 4 >/dev/null 2>&1 || colima start >/dev/null 2>&1 || true
  elif [[ -d "/Applications/OrbStack.app" ]] && [[ "$current_ctx" == "orbstack" || ! -d "/Applications/Docker.app" ]]; then
    _info "正在启动 OrbStack..."
    open -a OrbStack >/dev/null 2>&1 || true
  elif [[ -d "/Applications/Docker.app" ]]; then
    _info "正在启动 Docker Desktop（首次打开时如弹出许可协议，请点击 Accept）..."
    open -a Docker >/dev/null 2>&1 || true
  elif command -v colima >/dev/null 2>&1; then
    _info "正在启动 Colima..."
    colima start --cpu 2 --memory 4 >/dev/null 2>&1 || colima start >/dev/null 2>&1 || true
  elif [[ -d "/Applications/Rancher Desktop.app" ]]; then
    _info "正在启动 Rancher Desktop..."
    open -a "Rancher Desktop" >/dev/null 2>&1 || true
  else
    return 1
  fi
  return 0
}

ensure_docker_running() {
  if "${DOCKER_CMD[@]}" info >/dev/null 2>&1; then
    _ok "Docker Engine: 运行正常"
    return 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 || "$ACCOPS_AUTO_INSTALL" != "1" ]]; then
    _err "Docker Engine: 未启动或无法连接"
    MISSING_DEPS+=("docker-engine")
    return 1
  fi

  _warn "Docker Engine 未运行，正在尝试自动启动..."
  _start_docker_daemon_macos || true

  local waited=0
  local interval=3
  while (( waited < ACCOPS_DOCKER_WAIT_SECONDS )); do
    if "${DOCKER_CMD[@]}" info >/dev/null 2>&1; then
      _ok "Docker Engine: 已启动并就绪"
      return 0
    fi
    if (( waited == 0 || waited % 15 == 0 )); then
      _info "等待 Docker Engine 就绪中...（${waited}s / ${ACCOPS_DOCKER_WAIT_SECONDS}s）"
    fi
    sleep "$interval"
    waited=$(( waited + interval ))
  done

  _err "等待 ${ACCOPS_DOCKER_WAIT_SECONDS} 秒后仍无法连接 Docker Engine。"
  _err "请确认 Docker Desktop / OrbStack / Colima 已正常启动，再重新运行 ./start.sh。"
  return 1
}

check_disk_space() {
  local avail_kb avail_gb
  avail_kb="$(df -Pk . 2>/dev/null | awk 'NR==2 {print $4}' || echo '')"
  if [[ "$avail_kb" =~ ^[0-9]+$ ]]; then
    avail_gb=$(( avail_kb / 1024 / 1024 ))
    if (( avail_gb < 5 )); then
      _warn "可用磁盘空间偏低：${avail_gb} GB（建议至少预留 5 GB 用于构建镜像与浏览器运行）"
    else
      _ok "可用磁盘空间: ${avail_gb} GB"
    fi
  fi
}

ensure_host_env() {
  CHECK_ONLY=0
  MISSING_DEPS=()
  DOCKER_CMD=(docker)

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check-only) CHECK_ONLY=1 ;;
      *) ;;
    esac
    shift
  done

  refresh_host_path
  detect_platform || return 1

  printf '[AccOps] 正在检测 macOS 宿主机运行环境...\n'
  _ok "操作系统: macOS (${HOST_ARCH})"
  if command -v brew >/dev/null 2>&1; then
    _ok "包管理器: $(brew --version 2>/dev/null | head -n 1)"
  else
    _info "包管理器: 未安装 Homebrew（缺少依赖时将自动安装 brew）"
  fi

  local failed=0
  ensure_curl || failed=1
  ensure_git || failed=1
  if ensure_docker; then
    ensure_docker_running || failed=1
    ensure_docker_compose || failed=1
  else
    failed=1
  fi
  check_disk_space

  if [[ "$failed" -ne 0 ]]; then
    if [[ "$CHECK_ONLY" -eq 1 && "${#MISSING_DEPS[@]}" -gt 0 ]]; then
      _err "检测到缺失或未就绪依赖：${MISSING_DEPS[*]}；可直接执行 ./start.sh 自动补齐。"
    fi
    return 1
  fi

  printf '[AccOps] 宿主机依赖自检全部通过！\n'
  return 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  ensure_host_env "$@"
fi
