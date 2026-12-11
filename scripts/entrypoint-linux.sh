#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${DATA_DIR:-/data}"
PROFILE_DIR="${BROWSER_USER_DATA_DIR:-${DATA_DIR}/chrome-profile}"
XVFB_DISPLAY="${XVFB_DISPLAY:-:99}"
DISPLAY_NUM="${XVFB_DISPLAY#:}"
DISPLAY_NUM="${DISPLAY_NUM%%.*}"

XVFB_PID=""
X11VNC_PID=""
WEBSOCKIFY_PID=""
UVICORN_PID=""

cleanup() {
    echo "[entrypoint] Caught shutdown signal, stopping services gracefully..."
    if [[ -n "${UVICORN_PID}" ]] && kill -0 "${UVICORN_PID}" 2>/dev/null; then
        kill -TERM "${UVICORN_PID}" 2>/dev/null || true
        wait "${UVICORN_PID}" 2>/dev/null || true
    fi
    for pid_var in "${WEBSOCKIFY_PID}" "${X11VNC_PID}" "${XVFB_PID}"; do
        if [[ -n "${pid_var}" ]] && kill -0 "${pid_var}" 2>/dev/null; then
            kill -TERM "${pid_var}" 2>/dev/null || true
            wait "${pid_var}" 2>/dev/null || true
        fi
    done
    echo "[entrypoint] Clean shutdown complete."
}

trap cleanup SIGTERM SIGINT

mkdir -p "${DATA_DIR}" "${PROFILE_DIR}" "${DATA_DIR}/backups"

# Clean stale X11 display locks from previous container lifecycle
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" 2>/dev/null || true

if [[ "${LINUX_ENABLE_XVFB:-true}" == "true" ]]; then
    echo "[entrypoint] Starting Xvfb on ${XVFB_DISPLAY} (1366x900x24)..."
    Xvfb "${XVFB_DISPLAY}" -screen 0 1366x900x24 -ac -nolisten tcp &
    XVFB_PID="$!"
    export DISPLAY="${XVFB_DISPLAY}"

    for _ in $(seq 1 40); do
        if [[ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]]; then
            break
        fi
        if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
            echo "[entrypoint] ERROR: Xvfb exited prematurely." >&2
            exit 1
        fi
        sleep 0.1
    done

    if [[ "${LINUX_ENABLE_NOVNC:-true}" == "true" ]]; then
        echo "[entrypoint] Starting internal x11vnc (127.0.0.1:5900) & websockify/noVNC (127.0.0.1:6080)..."
        x11vnc -display "${DISPLAY}" -rfbport 5900 -localhost -nopw -forever -shared -quiet &
        X11VNC_PID="$!"

        websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900 >/dev/null 2>&1 &
        WEBSOCKIFY_PID="$!"
    fi
fi

export LOG_LEVEL="${LOG_LEVEL:-INFO}"
UVICORN_LOG_LEVEL="$(printf '%s' "${LOG_LEVEL}" | tr '[:upper:]' '[:lower:]')"
if [[ "${UVICORN_LOG_LEVEL}" == "warn" ]]; then
    UVICORN_LOG_LEVEL="warning"
fi

echo "[entrypoint] Launching FastAPI / Uvicorn on ${APP_HOST:-0.0.0.0}:${APP_PORT:-8090} (log_level=${LOG_LEVEL})..."
uvicorn backend.main:app \
    --host "${APP_HOST:-0.0.0.0}" \
    --port "${APP_PORT:-8090}" \
    --log-level "${UVICORN_LOG_LEVEL}" &
UVICORN_PID="$!"

wait "${UVICORN_PID}"
