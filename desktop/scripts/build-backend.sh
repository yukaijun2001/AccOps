#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -P -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd -P -- "${SCRIPT_DIR}/.." && pwd)"
ROOT_DIR="$(cd -P -- "${DESKTOP_DIR}/.." && pwd)"
OUT_DIR="${DESKTOP_DIR}/build/backend"
WORK_DIR="${DESKTOP_DIR}/build/backend-work"

cd "${ROOT_DIR}"

rm -rf "${OUT_DIR}" "${WORK_DIR}"
mkdir -p "${OUT_DIR}"

uv run \
  --project "${ROOT_DIR}/backend" \
  --with "pyinstaller==6.22.3" \
  pyinstaller \
  --noconfirm \
  --clean \
  --distpath "${OUT_DIR}" \
  --workpath "${WORK_DIR}" \
  "${DESKTOP_DIR}/pyinstaller/accops-backend.spec"

TEST_BIN="${OUT_DIR}/accops-backend/accops-backend"
if [[ ! -x "${TEST_BIN}" ]]; then
  echo "后端打包失败：未生成 ${TEST_BIN}" >&2
  exit 1
fi

echo "后端 sidecar 已生成：${TEST_BIN}"
