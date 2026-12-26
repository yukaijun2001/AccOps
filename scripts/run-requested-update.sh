#!/usr/bin/env bash
# 宿主机 LaunchAgent：消费前端提交的更新请求并执行无损安全更新。
set -Eeuo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${ACCOPS_UPDATE_PROJECT_DIR:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd)}"
STATE_DIR="${ACCOPS_UPDATE_STATE_DIR:-${PROJECT_DIR}/.accops/updater}"
REQUEST_DIR="${ACCOPS_UPDATE_REQUEST_DIR:-${PROJECT_DIR}/.accops/update-requests}"
REQUEST_FILE="${ACCOPS_UPDATE_REQUEST_FILE:-${REQUEST_DIR}/apply-request.json}"
OPERATION_FILE="${ACCOPS_UPDATE_OPERATION_FILE:-${STATE_DIR}/update-operation.json}"
LOG_FILE="${ACCOPS_UPDATE_APPLY_LOG_FILE:-${STATE_DIR}/apply.log}"
UPDATE_SAFE_SCRIPT="${ACCOPS_UPDATE_SAFE_SCRIPT:-${PROJECT_DIR}/scripts/update-safe.sh}"
CHECK_SCRIPT="${ACCOPS_UPDATE_CHECK_SCRIPT:-${PROJECT_DIR}/scripts/check-update.sh}"
LOCK_DIR="${ACCOPS_UPDATE_APPLY_LOCK_DIR:-${STATE_DIR}/apply.lock}"

if [[ "${ACCOPS_UPDATE_RUNNER_COPY:-0}" != "1" ]]; then
  RUNNER_COPY="$(mktemp "${TMPDIR:-/tmp}/accops-update-runner.XXXXXX")"
  cleanup_bootstrap() {
    rm -f -- "$RUNNER_COPY"
  }
  trap cleanup_bootstrap EXIT
  cp -- "${BASH_SOURCE[0]}" "$RUNNER_COPY"
  chmod 0700 "$RUNNER_COPY"

  export ACCOPS_UPDATE_PROJECT_DIR="$PROJECT_DIR"
  export ACCOPS_UPDATE_STATE_DIR="$STATE_DIR"
  export ACCOPS_UPDATE_REQUEST_DIR="$REQUEST_DIR"
  export ACCOPS_UPDATE_REQUEST_FILE="$REQUEST_FILE"
  export ACCOPS_UPDATE_OPERATION_FILE="$OPERATION_FILE"
  export ACCOPS_UPDATE_APPLY_LOG_FILE="$LOG_FILE"
  export ACCOPS_UPDATE_SAFE_SCRIPT="$UPDATE_SAFE_SCRIPT"
  export ACCOPS_UPDATE_CHECK_SCRIPT="$CHECK_SCRIPT"
  export ACCOPS_UPDATE_APPLY_LOCK_DIR="$LOCK_DIR"
  export ACCOPS_UPDATE_RUNNER_COPY=1
  export ACCOPS_UPDATE_RUNNER_COPY_PATH="$RUNNER_COPY"

  # 快进源码可能替换仓库中的本脚本；始终从临时副本执行到收尾。
  exec /bin/bash "$RUNNER_COPY" "$@"
fi

RUNNER_COPY_PATH="${ACCOPS_UPDATE_RUNNER_COPY_PATH:-}"

utc_now() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

sanitize_message() {
  printf '%s' "$1" \
    | tr '\r\n' '  ' \
    | sed -e 's/[[:space:]]\{1,\}/ /g' -e 's/\\/\\\\/g' -e 's/"/\\"/g' \
    | cut -c 1-300
}

write_operation() {
  local status="$1"
  local phase="$2"
  local deployed_sha="${3:-}"
  local message
  message="$(sanitize_message "${4:-}")"

  local payload tmp
  payload="$(printf '{"schema":1,"request_id":"%s","status":"%s","phase":"%s","target_sha":"%s","deployed_sha":"%s","message":"%s","updated_at":"%s"}' \
    "$REQUEST_ID" "$status" "$phase" "$TARGET_SHA" "$deployed_sha" "$message" "$(utc_now)")"
  tmp="$(mktemp "${OPERATION_FILE}.tmp.XXXXXX")"
  if ! printf '%s\n' "$payload" > "$tmp"; then
    rm -f -- "$tmp"
    return 1
  fi
  chmod 0644 "$tmp" 2>/dev/null || true
  if ! mv -f -- "$tmp" "$OPERATION_FILE"; then
    rm -f -- "$tmp"
    return 1
  fi
}

LOCK_HELD=0
release_lock() {
  if [[ "$LOCK_HELD" == "1" ]]; then
    rm -f -- "${LOCK_DIR}/owner" 2>/dev/null || true
    rmdir -- "$LOCK_DIR" 2>/dev/null || true
    LOCK_HELD=0
  fi
}
cleanup() {
  release_lock
  if [[ -n "$RUNNER_COPY_PATH" ]]; then
    rm -f -- "$RUNNER_COPY_PATH" 2>/dev/null || true
  fi
}
trap cleanup EXIT

acquire_lock() {
  local attempt owner_pid owner_created
  for attempt in 1 2; do
    if mkdir -- "$LOCK_DIR" 2>/dev/null; then
      printf '%s %s\n' "$$" "$(date +%s)" > "${LOCK_DIR}/owner"
      LOCK_HELD=1
      return 0
    fi
    owner_pid=""
    owner_created=""
    read -r owner_pid owner_created < "${LOCK_DIR}/owner" 2>/dev/null || true
    if [[ "$owner_pid" =~ ^[0-9]+$ ]] && kill -0 "$owner_pid" 2>/dev/null; then
      return 1
    fi
    rm -f -- "${LOCK_DIR}/owner" 2>/dev/null || true
    rmdir -- "$LOCK_DIR" 2>/dev/null || true
  done
  return 1
}

mkdir -p -- "$STATE_DIR" "$REQUEST_DIR"
if [[ -z "${ACCOPS_UPDATE_STATE_DIR:-}" ]]; then
  chmod 0755 "$STATE_DIR" 2>/dev/null || true
fi

# 没有请求时 LaunchAgent 的周期唤醒直接退出，不产生副作用。
[[ -f "$REQUEST_FILE" ]] || exit 0

if ! acquire_lock; then
  exit 0
fi
[[ -f "$REQUEST_FILE" ]] || exit 0

REQUEST_JSON="$(cat -- "$REQUEST_FILE")"
REQUEST_ID="$(sed -n 's/.*"request_id":"\([0-9a-f]\{32\}\)".*/\1/p' <<< "$REQUEST_JSON" | head -n 1)"
TARGET_SHA="$(sed -n 's/.*"target_sha":"\([0-9a-f]\{40\}\)".*/\1/p' <<< "$REQUEST_JSON" | head -n 1)"

if [[ -z "$REQUEST_ID" || -z "$TARGET_SHA" ]]; then
  rm -f -- "$REQUEST_FILE"
  printf '%s invalid update request\n' "$(utc_now)" >> "$LOG_FILE" 2>/dev/null || true
  exit 2
fi

DEPLOYED_BEFORE="$("${CHECK_SCRIPT}" --print-deployed-sha 2>/dev/null || true)"
write_operation "running" "applying" "$DEPLOYED_BEFORE" "正在同步 GitHub 最新源码并重建容器，请保持页面打开"

# 先写入 running 状态再删除请求，保证页面轮询不会遇到短暂空白窗口。
rm -f -- "$REQUEST_FILE"
: > "$LOG_FILE"

EXIT_CODE=0
if [[ ! -f "$UPDATE_SAFE_SCRIPT" ]]; then
  EXIT_CODE=127
  printf '错误：缺少安全更新脚本：%s\n' "$UPDATE_SAFE_SCRIPT" >> "$LOG_FILE"
else
  set +e
  # 更新过程中不能再次卸载正在运行的 LaunchAgent；新版本启动脚本会跳过重装。
  ACCOPS_INSTALL_UPDATE_AGENT=0 /bin/bash "$UPDATE_SAFE_SCRIPT" --yes >> "$LOG_FILE" 2>&1
  EXIT_CODE=$?
  set -e
fi

DEPLOYED_AFTER="$("${CHECK_SCRIPT}" --print-deployed-sha 2>/dev/null || true)"
if [[ "$EXIT_CODE" -eq 0 ]]; then
  write_operation "completed" "completed" "$DEPLOYED_AFTER" "更新完成，页面即将自动刷新"
else
  FAILURE_MESSAGE="$(grep -E '^(错误：|当前仍有运行中的操作：)' "$LOG_FILE" 2>/dev/null | tail -n 1 || true)"
  if [[ -z "$FAILURE_MESSAGE" ]]; then
    FAILURE_MESSAGE="更新失败（退出码 ${EXIT_CODE}），请稍后重试"
  fi
  write_operation "failed" "failed" "$DEPLOYED_AFTER" "$FAILURE_MESSAGE"
fi

exit "$EXIT_CODE"
