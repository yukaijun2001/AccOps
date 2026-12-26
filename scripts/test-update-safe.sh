#!/usr/bin/env bash
# update-safe.sh 的隔离测试：使用临时 Git 仓库、伪造 Docker 与伪造 start.sh，不触碰真实容器。
set -Eeuo pipefail

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/accops-update-safe.XXXXXX")"
cleanup() {
  rm -rf -- "$sandbox"
}
trap cleanup EXIT

origin="$sandbox/origin.git"
seed="$sandbox/seed"
project="$sandbox/install dir/Acc Ops"
fake_bin="$sandbox/bin"
marker="$sandbox/start.marker"
mkdir -p "$fake_bin" "$(dirname "$project")"

git init --bare -q "$origin"
git init -q -b main "$seed"
git -C "$seed" config user.name tester
git -C "$seed" config user.email tester@example.com

script_root="$(cd -P -- "$(dirname -- "$0")/.." && pwd)"
mkdir -p "$seed/scripts"
/bin/cp -- "$script_root/scripts/update-safe.sh" "$seed/scripts/update-safe.sh"
/bin/cp -- "$script_root/scripts/check-update.sh" "$seed/scripts/check-update.sh"
chmod +x "$seed/scripts/update-safe.sh" "$seed/scripts/check-update.sh"
printf 'version=1\n' > "$seed/app.txt"
printf 'services: {}\n' > "$seed/docker-compose.yml"
git -C "$seed" add .
git -C "$seed" commit -q -m v1
git -C "$seed" remote add origin "$origin"
git -C "$seed" push -q -u origin main

git clone -q "$origin" "$project"
v1_sha="$(git -C "$seed" rev-parse HEAD)"

cat > "$fake_bin/docker" <<'EOF'
#!/usr/bin/env bash
if [[ -n "${TEST_DOCKER_LOG:-}" ]]; then
  printf '%s\n' "$*" >> "$TEST_DOCKER_LOG"
fi
case " $* " in
  *" info "*)
    exit 0
    ;;
  *" ps --status running --services "*)
    printf 'postgres\nbackend\nfrontend\n'
    exit 0
    ;;
  *" exec -T backend python - "*)
    cat >/dev/null
    if [[ -n "${FAKE_READINESS_OUTPUT:-}" ]]; then
      printf '%s\n' "$FAKE_READINESS_OUTPUT"
    fi
    exit "${FAKE_READINESS_EXIT:-0}"
    ;;
esac
exit 0
EOF
chmod +x "$fake_bin/docker"

cat > "$sandbox/start-stub.sh" <<'EOF'
#!/usr/bin/env bash
{
  printf 'called\n'
  printf 'auto_update=%s\n' "${ACCOPS_AUTO_UPDATE:-}"
  printf 'head=%s\n' "$(git rev-parse HEAD)"
} >> "$TEST_START_MARKER"
EOF
chmod +x "$sandbox/start-stub.sh"

printf 'user data\n' > "$project/user-data.txt"
ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$v1_sha"

printf 'version=2\n' > "$seed/app.txt"
git -C "$seed" add app.txt
git -C "$seed" commit -q -m v2
git -C "$seed" push -q origin main
v2_sha="$(git -C "$seed" rev-parse HEAD)"

run_safe() {
  PATH="$fake_bin:$PATH" \
  TEST_START_MARKER="$marker" \
  TEST_DOCKER_LOG="${docker_log:-}" \
  ACCOPS_UPDATE_PROJECT_DIR="$project" \
  ACCOPS_UPDATE_START_SCRIPT="$sandbox/start-stub.sh" \
    /bin/bash "$project/scripts/update-safe.sh" "$@"
}

# 已跟踪文件有改动时必须拒绝，且不能调用 start.sh。
printf 'dirty\n' >> "$project/app.txt"
if run_safe --yes > "$sandbox/dirty.log" 2>&1; then
  echo "expected dirty worktree refusal" >&2
  exit 1
fi
[[ ! -e "$marker" ]]
[[ "$(git -C "$project" rev-parse HEAD)" == "$v1_sha" ]]
git -C "$project" checkout -- app.txt

# 有任务运行时不能更新。
if FAKE_READINESS_EXIT=3 FAKE_READINESS_OUTPUT='busy' \
  run_safe --yes > "$sandbox/busy.log" 2>&1; then
  echo "expected busy refusal" >&2
  exit 1
fi
[[ ! -e "$marker" ]]
[[ "$(git -C "$project" rev-parse HEAD)" == "$v1_sha" ]]

# 非交互终端且没有 --yes 时必须拒绝。
if run_safe < /dev/null > "$sandbox/no-tty.log" 2>&1; then
  echo "expected non-interactive confirmation refusal" >&2
  exit 1
fi
[[ "$(git -C "$project" rev-parse HEAD)" == "$v1_sha" ]]

# 空闲并显式确认后，只快进并调用 start.sh；用户数据与未跟踪文件保留。
run_safe --yes > "$sandbox/success.log"
[[ "$(git -C "$project" rev-parse HEAD)" == "$v2_sha" ]]
[[ "$(cat "$project/app.txt")" == "version=2" ]]
[[ "$(cat "$project/user-data.txt")" == "user data" ]]
grep -q '^called$' "$marker"
grep -q '^auto_update=0$' "$marker"
grep -q "^head=${v2_sha}$" "$marker"

# 源码已经是远端最新但尚未部署时，重复执行仍会触发一次无损部署。
ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$v1_sha"
: > "$marker"
run_safe --yes > "$sandbox/redeploy.log"
grep -q '^called$' "$marker"
grep -q "^head=${v2_sha}$" "$marker"

printf 'version=3\n' > "$seed/app.txt"
git -C "$seed" add app.txt
git -C "$seed" commit -q -m v3
git -C "$seed" push -q origin main
v3_sha="$(git -C "$seed" rev-parse HEAD)"

# --force 跳过繁忙状态检查，先强制停止站点，再快进和部署。
ACCOPS_UPDATE_PROJECT_DIR="$project" \
  /bin/bash "$project/scripts/check-update.sh" --record-deployment "$v2_sha"
: > "$marker"
docker_log="$sandbox/docker-force.log"
: > "$docker_log"
FAKE_READINESS_EXIT=3 FAKE_READINESS_OUTPUT='busy' \
  run_safe --yes --force > "$sandbox/force.log"
[[ "$(git -C "$project" rev-parse HEAD)" == "$v3_sha" ]]
grep -q '^called$' "$marker"
grep -q "^head=${v3_sha}$" "$marker"
grep -q 'compose -f docker-compose.yml stop -t 3 frontend backend' "$docker_log"
if grep -q 'exec -T backend python' "$docker_log"; then
  echo "force update must skip readiness query" >&2
  exit 1
fi

printf 'update-safe tests passed\n'
