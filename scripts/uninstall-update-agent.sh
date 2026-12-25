#!/usr/bin/env bash
# 卸载 macOS 更新检测 LaunchAgent；不会删除项目数据或状态日志。
set -euo pipefail

LABEL="${ACCOPS_UPDATE_AGENT_LABEL:-com.accops.update-check}"
if [[ ! "$LABEL" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "错误：LaunchAgent 标签包含不支持的字符。" >&2
  exit 1
fi

HOME_DIR="${HOME:-}"
if [[ -z "$HOME_DIR" ]]; then
  echo "错误：无法识别当前用户 HOME 目录。" >&2
  exit 1
fi
AGENT_DIR="${ACCOPS_UPDATE_AGENT_DIR:-${HOME_DIR}/Library/LaunchAgents}"
PLIST="${AGENT_DIR}/${LABEL}.plist"

if [[ "$(uname -s 2>/dev/null || echo unknown)" == "Darwin" ]]; then
  UID_VALUE="$(id -u)"
  for domain in "gui/${UID_VALUE}" "user/${UID_VALUE}"; do
    launchctl bootout "${domain}/${LABEL}" >/dev/null 2>&1 || true
  done
  launchctl unload -w "$PLIST" >/dev/null 2>&1 || true
fi

rm -f -- "$PLIST"
printf '已卸载更新检测 LaunchAgent：%s\n' "$PLIST"
