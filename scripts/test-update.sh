#!/usr/bin/env bash
# update.sh 的隔离集成测试：只操作临时 Git 仓库和伪造的 stop/start 脚本，不触碰 Docker。
set -Eeuo pipefail

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/accops-update-test.XXXXXX")"
cleanup() {
  /bin/rm -rf "$sandbox"
}
trap cleanup EXIT

repo="$sandbox/origin.git"
seed="$sandbox/seed repo"
install_parent="$sandbox/device user"
install_dir="$install_parent/Acc Ops"
marker="$sandbox/markers.log"
test_tmp="$sandbox/tmp"
mkdir -p "$test_tmp" "$install_parent"

git init --bare -q "$repo"
git init -q -b main "$seed"
git -C "$seed" config user.name test
git -C "$seed" config user.email test@example.com

script_root="$(cd -P -- "$(dirname -- "$0")/.." && pwd)"
/bin/cp -- "$script_root/update.sh" "$seed/update.sh"
cat > "$seed/stop.sh" <<'EOF'
#!/usr/bin/env bash
echo "stop:$PWD" >> "$TEST_MARKERS"
if [[ "${TEST_STOP_FAIL:-0}" == "1" ]]; then
  exit 17
fi
EOF
cat > "$seed/start.sh" <<'EOF'
#!/usr/bin/env bash
echo "start:$PWD" >> "$TEST_MARKERS"
[[ -d .git ]] || exit 1
EOF
printf 'version=old\n' > "$seed/version.txt"
git -C "$seed" add update.sh stop.sh start.sh version.txt
git -C "$seed" commit -q -m initial
git -C "$seed" remote add origin "$repo"
git -C "$seed" push -q -u origin main

git clone -q "$repo" "$install_dir"
printf 'dirty-local-only\n' > "$install_dir/dirty.txt"
printf 'version=local\n' > "$install_dir/version.txt"
printf 'version=new\n' > "$seed/version.txt"
git -C "$seed" add version.txt
git -C "$seed" commit -q -m latest
git -C "$seed" push -q origin main

(
  cd "$install_dir"
  TMPDIR="$test_tmp" TEST_MARKERS="$marker" ./update.sh > "$sandbox/run.log"
)

[[ ! -e "$install_dir/dirty.txt" ]]
[[ "$(cat "$install_dir/version.txt")" == "version=new" ]]
[[ -d "$install_dir/.git" ]]
[[ -x "$install_dir/update.sh" ]]
[[ "$(sed -n '1p' "$marker")" == "stop:$install_dir" ]]
[[ "$(sed -n '2p' "$marker")" == "start:$install_dir" ]]
if [[ -n "$(find "$test_tmp" -name 'accops-update.*' -print -quit)" ]]; then
  echo "temporary bootstrap script leaked" >&2
  exit 1
fi

# stop.sh 失败时必须立即退出，不能删除源码。
printf 'keep-on-stop-failure\n' > "$install_dir/sentinel.txt"
if TMPDIR="$test_tmp" TEST_MARKERS="$marker" TEST_STOP_FAIL=1 \
  "$install_dir/update.sh" > "$sandbox/stop-fail.log" 2>&1; then
  echo "expected stop.sh failure" >&2
  exit 1
fi
[[ -f "$install_dir/sentinel.txt" ]]
[[ "$(cat "$install_dir/version.txt")" == "version=new" ]]

# 远端不可访问时也必须保留旧源码。
git -C "$install_dir" remote set-url origin "$sandbox/missing.git"
if TMPDIR="$test_tmp" TEST_MARKERS="$marker" \
  "$install_dir/update.sh" > "$sandbox/remote-fail.log" 2>&1; then
  echo "expected inaccessible origin failure" >&2
  exit 1
fi
[[ -f "$install_dir/sentinel.txt" ]]
[[ "$(cat "$install_dir/version.txt")" == "version=new" ]]

printf 'update.sh integration tests passed\n'
