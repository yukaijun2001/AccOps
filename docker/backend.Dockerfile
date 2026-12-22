FROM python:3.11-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99 \
    ACCOPS_XVFB_SCREEN=1440x900x24 \
    ACCOPS_VNC_PORT=5900 \
    ACCOPS_NOVNC_DIR=/usr/share/novnc
WORKDIR /app/backend
RUN apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    chromium \
    chromium-sandbox \
    xvfb \
    x11vnc \
    novnc \
    openbox \
    xdotool \
    fonts-liberation \
    fonts-noto-cjk \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 accops && useradd -m -u 10001 -g accops accops \
    && install -d -o accops -g accops -m 0700 /app/.accops .browser_profiles .automation_logs \
    && test -f /usr/lib/chromium/chrome-sandbox \
    && chown root:root /usr/lib/chromium/chrome-sandbox \
    && chmod 4755 /usr/lib/chromium/chrome-sandbox
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
ENV PATH="/app/backend/.venv/bin:$PATH"
COPY backend/ ./
COPY --chmod=755 docker/backend-entrypoint.sh /usr/local/bin/accops-backend
RUN install -d -o root -g root -m 1777 /tmp/.X11-unix
USER accops
EXPOSE 17893
LABEL com.accops.project="accops"
ENTRYPOINT ["accops-backend"]
CMD ["python", "run.py"]
