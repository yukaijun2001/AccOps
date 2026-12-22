#!/bin/sh
set -eu
umask 077
# The database health check ensures the private shared secret already exists.
password=$(cat /run/accops/db-secret/postgres-password)
export GAM_DATABASE_URL="postgresql://accops:$password@postgres:5432/accops"

display_num="${DISPLAY#:}"
display_num="${display_num%%.*}"
x11_socket="/tmp/.X11-unix/X${display_num}"

Xvfb "$DISPLAY" -screen 0 "${ACCOPS_XVFB_SCREEN:-1440x900x24}" -nolisten tcp &

# 等待 Xvfb socket 就绪后再启动窗口管理器与 VNC，避免竞态失败。
i=0
while [ "$i" -lt 50 ] && [ ! -S "$x11_socket" ]; do
  sleep 0.1
  i=$((i + 1))
done

if [ -S "$x11_socket" ]; then
  if command -v openbox >/dev/null 2>&1; then
    openbox --sm-disable >/dev/null 2>&1 &
  fi
  if command -v x11vnc >/dev/null 2>&1; then
    # 仅绑定容器回环 127.0.0.1，所有外部访问必须经由 FastAPI JWT 鉴权的 WebSocket 代理。
    x11vnc -display "$DISPLAY" \
      -rfbport "${ACCOPS_VNC_PORT:-5900}" \
      -localhost \
      -no6 \
      -listen 127.0.0.1 \
      -forever \
      -shared \
      -nopw \
      -noxdamage \
      -xkb \
      -bg \
      -o /tmp/x11vnc.log >/dev/null 2>&1 || true
  fi
fi

exec "$@"
