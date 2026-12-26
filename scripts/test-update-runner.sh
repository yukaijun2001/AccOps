#!/usr/bin/env bash
# run-requested-update.sh 的隔离测试：使用伪造的 update-safe/check 脚本，不触碰真实容器。
set -Eeuo pipefail

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/accops-update-runner.XXXXXX")"
cleanup() {
  rm -rf -- "$sandbox"
}
trap cleanup EXIT

project="$sandbox/project"
state_dir="$project/.accops/updater"
request_dir="$project/.accops/update-requests"
request_file="$request_dir/apply-request.json"
operation_file="$state_dir/update-operation.json"
deployed_file="$sandbox/deployed-sha"
invocation_file="$sandbox/invocation.txt"
env_file="$sandbox/env.txt"

mkdir -p "$project/scripts" "$state_dir" "$request_dir"
script_root="$(cd -P -- "$(dirname -- "$0")/.." && pwd)"
/bin/cp -- "$script_root/scripts/run-requested-update.sh" "$project/scripts/run-requested-update.sh"
chmod +x "$project/scripts/run-requested-update.sh"

old_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
new_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
request_id="0123456789abcdef0123456789abcdef"

cat > "$sandbox/update-safe-stub.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" > "$TEST_INVOCATION_FILE"
printf 'install_agent=%s\n' "${ACCOPS_INSTALL_UPDATE_AGENT:-}" > "$TEST_ENV_FILE"
printf 'runner_copy=%s\n' "${ACCOPS_UPDATE_RUNNER_COPY_PATH:-}" >> "$TEST_ENV_FILE"
if [[ "${TEST_UPDATE_EXIT:-0}" != "0" ]]; then
  printf '错误：当前仍有运行中的操作：批量改密任务\n'
  exit "$TEST_UPDATE_EXIT"
fi
printf '%s\n' "$TEST_NEW_SHA" > "$TEST_DEPLOYED_FILE"
EOF

cat > "$sandbox/check-stub.sh" <<'EOF'
#!/usr/bin/env bash
cat -- "$TEST_DEPLOYED_FILE"
EOF
chmod +x "$sandbox/update-safe-stub.sh" "$sandbox/check-stub.sh"

write_request() {
  printf '{"schema":1,"request_id":"%s","target_sha":"%s","requested_at":"2026-12-26T01:00:00Z"}\n' \
    "$request_id" "$new_sha" > "$request_file"
}

run_requested_update() {
  ACCOPS_UPDATE_PROJECT_DIR="$project" \
  ACCOPS_UPDATE_STATE_DIR="$state_dir" \
  ACCOPS_UPDATE_REQUEST_DIR="$request_dir" \
  ACCOPS_UPDATE_OPERATION_FILE="$operation_file" \
  ACCOPS_UPDATE_SAFE_SCRIPT="$sandbox/update-safe-stub.sh" \
  ACCOPS_UPDATE_CHECK_SCRIPT="$sandbox/check-stub.sh" \
  TEST_INVOCATION_FILE="$invocation_file" \
  TEST_ENV_FILE="$env_file" \
  TEST_DEPLOYED_FILE="$deployed_file" \
  TEST_NEW_SHA="$new_sha" \
  TEST_UPDATE_EXIT="${1:-0}" \
    /bin/bash "$project/scripts/run-requested-update.sh"
}

printf '%s\n' "$old_sha" > "$deployed_file"
write_request
run_requested_update 0

[[ ! -e "$request_file" ]]
[[ "$(cat "$invocation_file")" == "--yes --force" ]]
grep -q '^install_agent=0$' "$env_file"
runner_copy="$(sed -n 's/^runner_copy=//p' "$env_file")"
[[ -n "$runner_copy" ]]
[[ "$runner_copy" != "$project/scripts/run-requested-update.sh" ]]
[[ ! -e "$runner_copy" ]]
grep -q "\"status\":\"completed\"" "$operation_file"
grep -q "\"phase\":\"completed\"" "$operation_file"
grep -q "\"target_sha\":\"$new_sha\"" "$operation_file"
grep -q "\"deployed_sha\":\"$new_sha\"" "$operation_file"
grep -q '更新完成' "$operation_file"

printf '%s\n' "$old_sha" > "$deployed_file"
write_request
set +e
run_requested_update 3
rc=$?
set -e

[[ "$rc" == "3" ]]
[[ ! -e "$request_file" ]]
grep -q "\"status\":\"failed\"" "$operation_file"
grep -q "\"phase\":\"failed\"" "$operation_file"
grep -q '当前仍有运行中的操作' "$operation_file"

printf 'update runner tests passed\n'
