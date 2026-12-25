#!/usr/bin/env bash
# 宿主机侧的更新检测器：只比较 GitHub 远端 main 与实际部署 SHA，不执行自动更新。
set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${ACCOPS_UPDATE_PROJECT_DIR:-$(cd -P -- "${SCRIPT_DIR}/.." && pwd)}"
BRANCH="${ACCOPS_UPDATE_BRANCH:-main}"
REMOTE="${ACCOPS_UPDATE_REMOTE:-origin}"
TIMEOUT="${ACCOPS_UPDATE_TIMEOUT:-20}"
UPDATER_DIR="${ACCOPS_UPDATE_STATE_DIR:-${PROJECT_DIR}/.accops/updater}"
STATUS_FILE="${ACCOPS_UPDATE_STATUS_FILE:-${UPDATER_DIR}/update-status.json}"
LOCK_DIR="${ACCOPS_UPDATE_LOCK_DIR:-${UPDATER_DIR}/check.lock}"
LOG_FILE="${ACCOPS_UPDATE_LOG_FILE:-${UPDATER_DIR}/check.log}"

usage() {
  cat <<'EOF'
用法：
  scripts/check-update.sh
  scripts/check-update.sh --record-deployment <40位提交SHA>
  scripts/check-update.sh --print-deployed-sha

说明：
  默认模式从真实 Git 远端 main 读取最新提交，并与状态文件里记录的实际部署 SHA 比较。
  --record-deployment 由 start.sh 在容器部署成功后调用，不访问网络。
  此脚本不会执行 git pull，也不会重启服务。
EOF
}

case "${1:-}" in
  --help|-h)
    usage
    exit 0
    ;;
  --record-deployment)
    if [[ $# -ne 2 ]]; then
      usage >&2
      exit 2
    fi
    MODE="record"
    DEPLOYED_ARG="$2"
    ;;
  --print-deployed-sha)
    if [[ $# -ne 1 ]]; then
      usage >&2
      exit 2
    fi
    MODE="print-deployed"
    DEPLOYED_ARG=""
    ;;
  "")
    MODE="check"
    DEPLOYED_ARG=""
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac

for candidate_dir in /opt/homebrew/bin /usr/local/bin "${HOME:-}/.local/bin"; do
  [[ -n "$candidate_dir" && -d "$candidate_dir" ]] || continue
  case ":${PATH}:" in
    *":${candidate_dir}:"*) ;;
    *) PATH="${PATH}:${candidate_dir}" ;;
  esac
done
export PATH

if [[ ! "$TIMEOUT" =~ ^[1-9][0-9]{0,2}$ ]] || (( 10#$TIMEOUT > 120 )); then
  echo "错误：ACCOPS_UPDATE_TIMEOUT 必须是 1 到 120 之间的整数。" >&2
  exit 2
fi

if [[ ! "$BRANCH" =~ ^[A-Za-z0-9._/-]+$ ]] \
  || [[ "$BRANCH" == -* ]] \
  || [[ "$BRANCH" == *..* ]] \
  || [[ "$BRANCH" == /* ]] \
  || [[ "$BRANCH" == */ ]]; then
  echo "错误：ACCOPS_UPDATE_BRANCH 包含不支持的字符。" >&2
  exit 2
fi

is_sha() {
  [[ "$1" =~ ^[0-9a-f]{40}$ ]]
}

utc_now() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

valid_timestamp() {
  [[ -z "$1" || "$1" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]
}

STATUS_VALID=0
REC_STATUS=""
REC_BRANCH=""
REC_DEPLOYED=""
REC_LATEST=""
REC_AVAILABLE=""
REC_CHECKED_AT=""
REC_ATTEMPT_AT=""

read_status() {
  STATUS_VALID=0
  REC_STATUS=""
  REC_BRANCH=""
  REC_DEPLOYED=""
  REC_LATEST=""
  REC_AVAILABLE=""
  REC_CHECKED_AT=""
  REC_ATTEMPT_AT=""

  [[ -f "$STATUS_FILE" && -r "$STATUS_FILE" ]] || return 1
  local line_count line
  line_count="$(awk 'END { print NR + 0 }' "$STATUS_FILE" 2>/dev/null || echo 0)"
  [[ "$line_count" == "1" ]] || return 1
  line="$(cat -- "$STATUS_FILE" 2>/dev/null || true)"

  local pattern='^\{"schema":1,"status":"(ok|unknown)","branch":"([A-Za-z0-9._/-]+)","deployed_sha":"([0-9a-f]{40})?","latest_sha":"([0-9a-f]{40})?","update_available":(true|false),"checked_at":"([0-9TZ:-]{0,20})","last_attempt_at":"([0-9TZ:-]{0,20})"\}$'
  [[ "$line" =~ $pattern ]] || return 1

  REC_STATUS="${BASH_REMATCH[1]}"
  REC_BRANCH="${BASH_REMATCH[2]}"
  REC_DEPLOYED="${BASH_REMATCH[3]}"
  REC_LATEST="${BASH_REMATCH[4]}"
  REC_AVAILABLE="${BASH_REMATCH[5]}"
  REC_CHECKED_AT="${BASH_REMATCH[6]}"
  REC_ATTEMPT_AT="${BASH_REMATCH[7]}"

  valid_timestamp "$REC_CHECKED_AT" || return 1
  valid_timestamp "$REC_ATTEMPT_AT" || return 1
  if [[ "$REC_STATUS" == "ok" ]]; then
    [[ -n "$REC_LATEST" && -n "$REC_CHECKED_AT" ]] || return 1
  fi
  if [[ -n "$REC_DEPLOYED" ]] && ! is_sha "$REC_DEPLOYED"; then
    return 1
  fi
  if [[ -n "$REC_LATEST" ]] && ! is_sha "$REC_LATEST"; then
    return 1
  fi

  STATUS_VALID=1
  return 0
}

if [[ "$MODE" == "print-deployed" ]]; then
  if read_status && [[ -n "$REC_DEPLOYED" ]]; then
    printf '%s\n' "$REC_DEPLOYED"
    exit 0
  fi
  exit 1
fi

if [[ "$MODE" == "record" ]] && ! is_sha "$DEPLOYED_ARG"; then
  echo "错误：部署提交必须是 40 位小写十六进制 SHA。" >&2
  exit 2
fi

if [[ ! -e "${PROJECT_DIR}/.git" ]]; then
  exit 0
fi

mkdir -p -- "$UPDATER_DIR"
mkdir -p -- "$(dirname -- "$STATUS_FILE")"
mkdir -p -- "$(dirname -- "$LOCK_DIR")"
mkdir -p -- "$(dirname -- "$LOG_FILE")"
if [[ -z "${ACCOPS_UPDATE_STATE_DIR:-}" ]]; then
  chmod a+x "${PROJECT_DIR}/.accops" 2>/dev/null || true
fi
chmod 0755 "$UPDATER_DIR" 2>/dev/null || true

log_message() {
  local size=0
  if [[ -f "$LOG_FILE" ]]; then
    size="$(wc -c < "$LOG_FILE" 2>/dev/null | tr -d '[:space:]' || echo 0)"
    if [[ "$size" =~ ^[0-9]+$ ]] && (( size > 262144 )); then
      if tail -n 200 "$LOG_FILE" > "${LOG_FILE}.tmp" 2>/dev/null; then
        mv -f -- "${LOG_FILE}.tmp" "$LOG_FILE" 2>/dev/null || true
        chmod 0644 "$LOG_FILE" 2>/dev/null || true
      fi
    fi
  fi
  printf '%s %s\n' "$(utc_now)" "$1" >> "$LOG_FILE" 2>/dev/null || true
}

LOCK_HELD=0
release_lock() {
  if [[ "$LOCK_HELD" == "1" ]]; then
    rm -f -- "${LOCK_DIR}/owner" 2>/dev/null || true
    rmdir -- "$LOCK_DIR" 2>/dev/null || true
    LOCK_HELD=0
  fi
}
trap release_lock EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

acquire_lock() {
  local wait_seconds="$1"
  local now deadline owner_pid owner_created
  now="$(date +%s)"
  deadline=$((now + wait_seconds))

  while true; do
    if mkdir -- "$LOCK_DIR" 2>/dev/null; then
      printf '%s %s\n' "$$" "$(date +%s)" > "${LOCK_DIR}/owner"
      LOCK_HELD=1
      return 0
    fi

    if [[ -f "${LOCK_DIR}/owner" ]]; then
      owner_pid=""
      owner_created=""
      read -r owner_pid owner_created < "${LOCK_DIR}/owner" || true
      if [[ "$owner_pid" =~ ^[0-9]+$ ]] && ! kill -0 "$owner_pid" 2>/dev/null; then
        rm -f -- "${LOCK_DIR}/owner" 2>/dev/null || true
        rmdir -- "$LOCK_DIR" 2>/dev/null || true
        continue
      fi
    fi

    now="$(date +%s)"
    if (( now >= deadline )); then
      return 1
    fi
    sleep 0.2
  done
}

write_status() {
  local status="$1"
  local deployed="$2"
  local latest="$3"
  local available="$4"
  local checked_at="$5"
  local attempt_at="$6"
  local payload tmp

  payload="$(printf '{"schema":1,"status":"%s","branch":"%s","deployed_sha":"%s","latest_sha":"%s","update_available":%s,"checked_at":"%s","last_attempt_at":"%s"}' \
    "$status" "$BRANCH" "$deployed" "$latest" "$available" "$checked_at" "$attempt_at")"
  tmp="$(mktemp "${STATUS_FILE}.tmp.XXXXXX")"
  if ! printf '%s\n' "$payload" > "$tmp"; then
    rm -f -- "$tmp"
    return 1
  fi
  chmod 0644 "$tmp" 2>/dev/null || true
  if ! mv -f -- "$tmp" "$STATUS_FILE"; then
    rm -f -- "$tmp"
    return 1
  fi
}

if [[ "$MODE" == "record" ]]; then
  if ! acquire_lock "$((TIMEOUT + 3))"; then
    log_message "写入部署版本时未能获取检查锁。"
    exit 1
  fi

  preserved_status="unknown"
  preserved_latest=""
  preserved_checked=""
  preserved_attempt=""
  if read_status \
    && [[ "$REC_STATUS" == "ok" ]] \
    && [[ "$REC_BRANCH" == "$BRANCH" ]] \
    && [[ "$REC_LATEST" == "$DEPLOYED_ARG" ]]; then
    preserved_status="ok"
    preserved_latest="$REC_LATEST"
    preserved_checked="$REC_CHECKED_AT"
    preserved_attempt="$REC_ATTEMPT_AT"
  fi

  write_status \
    "$preserved_status" \
    "$DEPLOYED_ARG" \
    "$preserved_latest" \
    "false" \
    "$preserved_checked" \
    "$preserved_attempt"
  exit 0
fi

if ! acquire_lock 0; then
  log_message "已有更新检查正在执行，本次跳过。"
  exit 0
fi

if ! read_status || [[ -z "$REC_DEPLOYED" ]]; then
  log_message "状态文件不存在或缺少实际部署版本，跳过更新检查。"
  exit 2
fi

GIT_BIN="${ACCOPS_UPDATE_GIT_BIN:-git}"
if [[ "$GIT_BIN" == */* ]]; then
  if [[ ! -x "$GIT_BIN" ]]; then
    log_message "配置的 git 可执行文件不可用。"
    exit 2
  fi
elif ! command -v "$GIT_BIN" >/dev/null 2>&1; then
  log_message "未找到 git，无法检查远端更新。"
  exit 2
fi

run_with_timeout() {
  local seconds="$1"
  shift
  if [[ -x /usr/bin/perl ]]; then
    /usr/bin/perl -e 'alarm shift @ARGV; exec @ARGV or exit 127' "$seconds" "$@"
    return $?
  fi
  if command -v perl >/dev/null 2>&1; then
    perl -e 'alarm shift @ARGV; exec @ARGV or exit 127' "$seconds" "$@"
    return $?
  fi

  "$@" &
  local child=$!
  (
    sleep "$seconds"
    kill -TERM "$child" 2>/dev/null || true
    sleep 1
    kill -KILL "$child" 2>/dev/null || true
  ) &
  local watchdog=$!
  local rc=0
  wait "$child" || rc=$?
  kill "$watchdog" 2>/dev/null || true
  wait "$watchdog" 2>/dev/null || true
  return "$rc"
}

set +e
remote_output="$(
  GIT_TERMINAL_PROMPT=0 \
  GIT_HTTP_LOW_SPEED_LIMIT=1000 \
  GIT_HTTP_LOW_SPEED_TIME="$TIMEOUT" \
  GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=${TIMEOUT}}" \
  run_with_timeout "$TIMEOUT" \
    "$GIT_BIN" -C "$PROJECT_DIR" \
    -c http.lowSpeedLimit=1000 -c http.lowSpeedTime="$TIMEOUT" \
    ls-remote --refs "$REMOTE" "refs/heads/${BRANCH}" 2>/dev/null
)"
remote_rc=$?
set -e

if [[ $remote_rc -ne 0 ]]; then
  log_message "检查远端更新失败（退出码 ${remote_rc}），保留上一次结果。"
  exit 2
fi

remote_line_count="$(printf '%s\n' "$remote_output" | awk 'NF { count += 1 } END { print count + 0 }')"
if [[ "$remote_line_count" != "1" ]]; then
  log_message "远端 ${BRANCH} 分支未返回唯一提交，保留上一次结果。"
  exit 2
fi

remote_sha="$(printf '%s\n' "$remote_output" | awk 'NF { print tolower($1); exit }')"
if ! is_sha "$remote_sha"; then
  log_message "远端返回了无法识别的提交 SHA，保留上一次结果。"
  exit 2
fi

checked_at="$(utc_now)"
available="false"
if [[ "$REC_DEPLOYED" != "$remote_sha" ]]; then
  available="true"
  # ls-remote 只能给出提交号；如果该提交已在本机对象库中，再确认它确实是
  # 当前部署提交的后代。这样本地领先远端时不会被误报成“GitHub 有新版本”。
  if "$GIT_BIN" -C "$PROJECT_DIR" cat-file -e "${remote_sha}^{commit}" 2>/dev/null; then
    if "$GIT_BIN" -C "$PROJECT_DIR" merge-base --is-ancestor "$REC_DEPLOYED" "$remote_sha" 2>/dev/null; then
      available="true"
    else
      available="false"
      if ! "$GIT_BIN" -C "$PROJECT_DIR" merge-base --is-ancestor "$remote_sha" "$REC_DEPLOYED" 2>/dev/null; then
        log_message "远端提交与当前部署历史已分叉，不标记为可快进更新。"
      fi
    fi
  fi
fi

write_status "ok" "$REC_DEPLOYED" "$remote_sha" "$available" "$checked_at" "$checked_at"
