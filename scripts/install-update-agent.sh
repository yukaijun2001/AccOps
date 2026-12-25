#!/usr/bin/env bash
# 安装 macOS LaunchAgent：每 5 分钟在宿主机检查 GitHub 是否有新提交。
set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${ACCOPS_UPDATE_PROJECT_DIR:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd)}"
STATE_DIR="${ACCOPS_UPDATE_STATE_DIR:-${PROJECT_DIR}/.accops/updater}"
CHECK_SCRIPT="${PROJECT_DIR}/scripts/check-update.sh"
LABEL="${ACCOPS_UPDATE_AGENT_LABEL:-com.accops.update-check}"
INTERVAL="${ACCOPS_UPDATE_INTERVAL_SECONDS:-300}"
SKIP_LOAD="${ACCOPS_UPDATE_AGENT_SKIP_LOAD:-0}"

if [[ ! "$LABEL" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "错误：LaunchAgent 标签包含不支持的字符。" >&2
  exit 1
fi
if [[ ! "$INTERVAL" =~ ^[1-9][0-9]{0,4}$ ]] || (( 10#$INTERVAL < 60 || 10#$INTERVAL > 86400 )); then
  echo "错误：ACCOPS_UPDATE_INTERVAL_SECONDS 必须是 60 到 86400 之间的整数。" >&2
  exit 1
fi
if [[ ! -f "$CHECK_SCRIPT" ]]; then
  echo "错误：缺少更新检查脚本：$CHECK_SCRIPT" >&2
  exit 1
fi

HOME_DIR="${HOME:-}"
if [[ -z "$HOME_DIR" ]]; then
  echo "错误：无法识别当前用户 HOME 目录。" >&2
  exit 1
fi
AGENT_DIR="${ACCOPS_UPDATE_AGENT_DIR:-${HOME_DIR}/Library/LaunchAgents}"

if [[ "$SKIP_LOAD" != "1" && "$(uname -s 2>/dev/null || echo unknown)" != "Darwin" ]]; then
  echo "错误：LaunchAgent 仅支持 macOS。" >&2
  exit 1
fi

mkdir -p -- "$AGENT_DIR" "$STATE_DIR"
if [[ -z "${ACCOPS_UPDATE_STATE_DIR:-}" ]]; then
  chmod a+x "${PROJECT_DIR}/.accops" 2>/dev/null || true
fi
chmod 0755 "$STATE_DIR" 2>/dev/null || true

xml_escape() {
  printf '%s' "$1" \
    | sed \
      -e 's/&/\&amp;/g' \
      -e 's/</\&lt;/g' \
      -e 's/>/\&gt;/g' \
      -e 's/"/\&quot;/g' \
      -e "s/'/\&apos;/g"
}

PROJECT_DIR_XML="$(xml_escape "$PROJECT_DIR")"
CHECK_SCRIPT_XML="$(xml_escape "$CHECK_SCRIPT")"
STATE_DIR_XML="$(xml_escape "$STATE_DIR")"
LABEL_XML="$(xml_escape "$LABEL")"
HOME_DIR_XML="$(xml_escape "$HOME_DIR")"

GIT_BIN="${ACCOPS_UPDATE_GIT_BIN:-}"
if [[ -z "$GIT_BIN" ]]; then
  GIT_BIN="$(command -v git 2>/dev/null || true)"
fi
AGENT_PATH="${ACCOPS_UPDATE_AGENT_PATH:-/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin}"
if [[ -n "$GIT_BIN" && "$GIT_BIN" == */* ]]; then
  GIT_DIR="${GIT_BIN%/*}"
  case ":${AGENT_PATH}:" in
    *":${GIT_DIR}:"*) ;;
    *) AGENT_PATH="${GIT_DIR}:${AGENT_PATH}" ;;
  esac
fi
AGENT_PATH_XML="$(xml_escape "$AGENT_PATH")"
GIT_ENV_XML=""
if [[ -n "$GIT_BIN" ]]; then
  GIT_BIN_XML="$(xml_escape "$GIT_BIN")"
  GIT_ENV_XML="      <key>ACCOPS_UPDATE_GIT_BIN</key>
      <string>${GIT_BIN_XML}</string>"
fi

PLIST="${AGENT_DIR}/${LABEL}.plist"
TMP_PLIST="$(mktemp "${PLIST}.tmp.XXXXXX")"
cleanup_tmp() {
  if [[ -n "${TMP_PLIST:-}" && -f "$TMP_PLIST" ]]; then
    rm -f -- "$TMP_PLIST"
  fi
}
trap cleanup_tmp EXIT

cat > "$TMP_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL_XML}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${CHECK_SCRIPT_XML}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR_XML}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${AGENT_PATH_XML}</string>
    <key>HOME</key>
    <string>${HOME_DIR_XML}</string>
${GIT_ENV_XML}
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>${INTERVAL}</integer>
  <key>ProcessType</key>
  <string>Background</string>
  <key>StandardOutPath</key>
  <string>${STATE_DIR_XML}/launchd-check.out.log</string>
  <key>StandardErrorPath</key>
  <string>${STATE_DIR_XML}/launchd-check.err.log</string>
</dict>
</plist>
EOF

chmod 0644 "$TMP_PLIST"
mv -f -- "$TMP_PLIST" "$PLIST"
TMP_PLIST=""

if [[ "$SKIP_LOAD" != "1" ]]; then
  UID_VALUE="$(id -u)"
  LOADED=0
  for domain in "gui/${UID_VALUE}" "user/${UID_VALUE}"; do
    launchctl bootout "${domain}/${LABEL}" >/dev/null 2>&1 || true
  done
  for domain in "gui/${UID_VALUE}" "user/${UID_VALUE}"; do
    if launchctl bootstrap "$domain" "$PLIST" >/dev/null 2>&1; then
      launchctl enable "${domain}/${LABEL}" >/dev/null 2>&1 || true
      LOADED=1
      break
    fi
  done
  if [[ "$LOADED" != "1" ]]; then
    if launchctl load -w "$PLIST" >/dev/null 2>&1; then
      LOADED=1
    fi
  fi
  if [[ "$LOADED" != "1" ]]; then
    echo "错误：LaunchAgent 已写入但加载失败：$PLIST" >&2
    exit 1
  fi
fi

printf '已安装更新检测：每 %s 秒检查一次 GitHub main（%s）\n' "$INTERVAL" "$PLIST"
