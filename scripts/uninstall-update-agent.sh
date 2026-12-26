#!/usr/bin/env bash
# 卸载 macOS 更新检测与页面更新执行 LaunchAgent；不会删除项目数据或状态日志。
set -euo pipefail

LABEL="${ACCOPS_UPDATE_AGENT_LABEL:-com.accops.update-check}"
APPLY_LABEL="${ACCOPS_UPDATE_APPLY_AGENT_LABEL:-com.accops.update-apply}"
if [[ ! "$LABEL" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "错误：LaunchAgent 标签包含不支持的字符。" >&2
  exit 1
fi
if [[ ! "$APPLY_LABEL" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "错误：更新执行 LaunchAgent 标签包含不支持的字符。" >&2
  exit 1
fi

HOME_DIR="${HOME:-}"
if [[ -z "$HOME_DIR" ]]; then
  echo "错误：无法识别当前用户 HOME 目录。" >&2
  exit 1
fi
AGENT_DIR="${ACCOPS_UPDATE_AGENT_DIR:-${HOME_DIR}/Library/LaunchAgents}"

uninstall_agent() {
  local label="$1"
  local plist="${AGENT_DIR}/${label}.plist"

  if [[ "$(uname -s 2>/dev/null || echo unknown)" == "Darwin" ]]; then
    local uid_value domain
    uid_value="$(id -u)"
    for domain in "gui/${uid_value}" "user/${uid_value}"; do
      launchctl bootout "${domain}/${label}" >/dev/null 2>&1 || true
    done
    launchctl unload -w "$plist" >/dev/null 2>&1 || true
  fi

  rm -f -- "$plist"
  printf '已卸载 LaunchAgent：%s\n' "$plist"
}

uninstall_agent "$LABEL"
uninstall_agent "$APPLY_LABEL"
