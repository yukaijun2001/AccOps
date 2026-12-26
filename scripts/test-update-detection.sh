#!/usr/bin/env bash
# check-update.sh / install-update-agent.sh 的隔离测试：不访问真实远端、不加载 LaunchAgent。
set -Eeuo pipefail

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/accops-update-detection.XXXXXX")"
cleanup() {
  rm -rf -- "$sandbox"
}
trap cleanup EXIT

origin="$sandbox/origin.git"
seed="$sandbox/seed repo"
install_parent="$sandbox/device user & ops"
project="$install_parent/Acc Ops"
mkdir -p "$install_parent"

git init --bare -q "$origin"
git init -q -b main "$seed"
git -C "$seed" config user.name tester
git -C "$seed" config user.email tester@example.com

script_root="$(cd -P -- "$(dirname -- "$0")/.." && pwd)"
mkdir -p "$seed/scripts"
/bin/cp -- "$script_root/scripts/check-update.sh" "$seed/scripts/check-update.sh"
/bin/cp -- "$script_root/scripts/install-update-agent.sh" "$seed/scripts/install-update-agent.sh"
/bin/cp -- "$script_root/scripts/uninstall-update-agent.sh" "$seed/scripts/uninstall-update-agent.sh"
/bin/cp -- "$script_root/scripts/run-requested-update.sh" "$seed/scripts/run-requested-update.sh"
chmod +x \
  "$seed/scripts/check-update.sh" \
  "$seed/scripts/install-update-agent.sh" \
  "$seed/scripts/uninstall-update-agent.sh" \
  "$seed/scripts/run-requested-update.sh"
printf 'version=1\n' > "$seed/app.txt"
git -C "$seed" add app.txt scripts
git -C "$seed" commit -q -m v1
git -C "$seed" remote add origin "$origin"
git -C "$seed" push -q -u origin main

git clone -q "$origin" "$project"
deployed_v1="$(git -C "$seed" rev-parse HEAD)"
status_file="$project/.accops/updater/update-status.json"

ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$deployed_v1"
grep -q '"status":"unknown"' "$status_file"
grep -q "\"deployed_sha\":\"${deployed_v1}\"" "$status_file"

printf 'version=2\n' > "$seed/app.txt"
git -C "$seed" add app.txt
git -C "$seed" commit -q -m v2
git -C "$seed" push -q origin main
v2_sha="$(git -C "$seed" rev-parse HEAD)"

ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=5 \
  /bin/bash "$project/scripts/check-update.sh"
grep -q "\"latest_sha\":\"${v2_sha}\"" "$status_file"
grep -q '"update_available":true' "$status_file"
grep -q "\"deployed_sha\":\"${deployed_v1}\"" "$status_file"

# 即使宿主机已手动 git pull，也不能把源码 HEAD 误当成正在运行的容器版本。
git -C "$project" pull --ff-only -q
ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=5 \
  /bin/bash "$project/scripts/check-update.sh"
grep -q "\"deployed_sha\":\"${deployed_v1}\"" "$status_file"
grep -q '"update_available":true' "$status_file"

ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$v2_sha"
grep -q "\"latest_sha\":\"${v2_sha}\"" "$status_file"
grep -q "\"deployed_sha\":\"${v2_sha}\"" "$status_file"
grep -q '"update_available":false' "$status_file"

[[ "$(ACCOPS_UPDATE_PROJECT_DIR="$project" /bin/bash "$project/scripts/check-update.sh" --print-deployed-sha)" == "$v2_sha" ]]

# 本地已经领先远端时，远端旧提交不能被误报成“有新版本”。
git -C "$project" config user.name tester
git -C "$project" config user.email tester@example.com
printf 'local-only\n' > "$project/local-only.txt"
git -C "$project" add local-only.txt
git -C "$project" commit -q -m local-only
local_sha="$(git -C "$project" rev-parse HEAD)"
ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$local_sha"
ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=5 \
  /bin/bash "$project/scripts/check-update.sh"
grep -q "\"deployed_sha\":\"${local_sha}\"" "$status_file"
grep -q "\"latest_sha\":\"${v2_sha}\"" "$status_file"
grep -q '"update_available":false' "$status_file"

# 损坏的状态文件不能给出错误的“已是最新”结论。
printf '{"schema":1,"deployed_sha":"not-a-sha"}\n' > "$status_file"
if ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=5 \
  /bin/bash "$project/scripts/check-update.sh" >/dev/null 2>&1; then
  echo "expected corrupt status check to fail" >&2
  exit 1
fi

ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$local_sha"
before="$(cat "$status_file")"

# 远端检查失败时保留上一次成功结果。
git -C "$project" remote set-url origin "$sandbox/missing.git"
if ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=2 \
  /bin/bash "$project/scripts/check-update.sh" >/dev/null 2>&1; then
  echo "expected inaccessible remote failure" >&2
  exit 1
fi
[[ "$(cat "$status_file")" == "$before" ]]
git -C "$project" remote set-url origin "$origin"

printf 'version=3\n' > "$seed/app.txt"
git -C "$seed" add app.txt
git -C "$seed" commit -q -m v3
git -C "$seed" push -q origin main
v3_sha="$(git -C "$seed" rev-parse HEAD)"
ACCOPS_UPDATE_PROJECT_DIR="$project" ACCOPS_UPDATE_TIMEOUT=5 \
  /bin/bash "$project/scripts/check-update.sh"
grep -q "\"latest_sha\":\"${v3_sha}\"" "$status_file"
grep -q '"update_available":true' "$status_file"

# 部署到与上一次检测结果不同的提交时，旧 latest 可能已经过期，必须降级为 unknown 等下一次检测。
ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "0000000000000000000000000000000000000000"
grep -q '"status":"unknown"' "$status_file"
grep -q '"latest_sha":""' "$status_file"

agent_dir="$sandbox/agent dir & label"
test_check_label="com.accops.test-check.$$"
test_apply_label="com.accops.test-apply.$$"
ACCOPS_UPDATE_PROJECT_DIR="$project" \
ACCOPS_UPDATE_AGENT_DIR="$agent_dir" \
ACCOPS_UPDATE_AGENT_LABEL="$test_check_label" \
ACCOPS_UPDATE_APPLY_AGENT_LABEL="$test_apply_label" \
ACCOPS_UPDATE_AGENT_SKIP_LOAD=1 \
  /bin/bash "$project/scripts/install-update-agent.sh" >/dev/null

plist="$agent_dir/${test_check_label}.plist"
apply_plist="$agent_dir/${test_apply_label}.plist"
[[ -f "$plist" ]]
[[ -f "$apply_plist" ]]
grep -q "<integer>300</integer>" "$plist"
grep -q "<key>WatchPaths</key>" "$apply_plist"
grep -q "update-requests" "$apply_plist"
grep -q 'device user &amp; ops' "$plist"
if command -v plutil >/dev/null 2>&1; then
  plutil -lint "$plist" >/dev/null
  plutil -lint "$apply_plist" >/dev/null
fi

[[ ! -e "$project/.accops/updater/check.lock" ]]

ACCOPS_UPDATE_AGENT_DIR="$agent_dir" \
ACCOPS_UPDATE_AGENT_LABEL="$test_check_label" \
ACCOPS_UPDATE_APPLY_AGENT_LABEL="$test_apply_label" \
  /bin/bash "$project/scripts/uninstall-update-agent.sh" >/dev/null
[[ ! -e "$plist" ]]
[[ ! -e "$apply_plist" ]]

printf 'update detection tests passed\n'
