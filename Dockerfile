# syntax=docker/dockerfile:1
# ==============================================================================
# Stage 1: Build React 19 + TypeScript + Tailwind v4 static console bundle
# ==============================================================================
FROM node:22-bookworm-slim AS frontend-builder

WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build

# ==============================================================================
# Stage 2: Python 3.13 + Chromium + Xvfb + x11vnc + websockify/noVNC runtime
# ==============================================================================
FROM python:3.13-slim-bookworm AS runtime

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
        tini \
        chromium \
        fonts-noto-cjk \
        xvfb \
        x11vnc \
        novnc \
        websockify \
        procps \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

RUN groupadd -g 10001 console \
    && useradd -m -u 10001 -g 10001 -s /bin/bash console

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY alembic.ini ./
COPY backend/ ./backend/
COPY data/cf_checkbox.png ./data/cf_checkbox.png
COPY --from=frontend-builder /frontend/dist ./frontend/dist
COPY scripts/entrypoint-linux.sh ./scripts/entrypoint-linux.sh

RUN sed -i 's/\r$//' /app/scripts/entrypoint-linux.sh \
    && chmod 0755 /app/scripts/entrypoint-linux.sh \
    && chmod 0755 /app/data \
    && chmod 0644 /app/data/cf_checkbox.png \
    && install -d -o console -g console /data /data/chrome-profile /data/backups /app/secrets

ENV PATH="/app/.venv/bin:${PATH}" \
    DATA_DIR="/data" \
    BROWSER_USER_DATA_DIR="/data/chrome-profile" \
    BROWSER_EXECUTABLE_PATH="/usr/bin/chromium" \
    APP_HOST="0.0.0.0" \
    APP_PORT="8090" \
    LINUX_ENABLE_XVFB="true" \
    LINUX_ENABLE_NOVNC="true" \
    XVFB_DISPLAY=":99" \
    NOVNC_HOST="127.0.0.1" \
    NOVNC_PORT="6080"

# Xvfb runs as console and expects its shared socket directory to be owned by root.
RUN install -d -m 1777 /tmp/.X11-unix

USER 10001:10001

RUN python -c "from backend.main import app"

# Strictly expose ONLY FastAPI port 8090 (5900/6080 stay internal on 127.0.0.1 behind admin auth)
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["curl", "-fsS", "http://127.0.0.1:8090/health"]

ENTRYPOINT ["/usr/bin/tini", "--", "/app/scripts/entrypoint-linux.sh"]
