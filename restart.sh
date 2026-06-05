#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${ROOT_DIR}/venv/bin/python"
APP_FILE="${ROOT_DIR}/app.py"
LOG_FILE="${ROOT_DIR}/app.log"

IB_HOST="${IB_HOST:-127.0.0.1}"
IB_PORT="${IB_PORT:-4001}"
APP_PORT="${APP_PORT:-5000}"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Virtualenv python not found at ${PYTHON_BIN}"
  exit 1
fi

if [[ ! -f "${APP_FILE}" ]]; then
  echo "app.py not found at ${APP_FILE}"
  exit 1
fi

EXISTING_PID="$(lsof -nP -iTCP:${APP_PORT} -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
if [[ -n "${EXISTING_PID}" ]]; then
  echo "Stopping existing app (pid=${EXISTING_PID}) on port ${APP_PORT}..."
  kill "${EXISTING_PID}" || true
  sleep 1
fi

echo "Starting app on port ${APP_PORT} (IB_HOST=${IB_HOST}, IB_PORT=${IB_PORT})..."
cd "${ROOT_DIR}"
nohup env IB_HOST="${IB_HOST}" IB_PORT="${IB_PORT}" "${PYTHON_BIN}" "${APP_FILE}" > "${LOG_FILE}" 2>&1 &

NEW_PID=""
for _ in $(seq 1 60); do
  NEW_PID="$(lsof -nP -iTCP:${APP_PORT} -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
  if [[ -n "${NEW_PID}" ]]; then
    break
  fi
  sleep 1
done

if [[ -n "${NEW_PID}" ]]; then
  echo "App started successfully (pid=${NEW_PID})."
  echo "Open: http://127.0.0.1:${APP_PORT}"
  echo "Logs: ${LOG_FILE}"
else
  echo "App did not start listening on port ${APP_PORT} within 60s."
  echo "Check logs: ${LOG_FILE}"
  tail -20 "${LOG_FILE}" 2>/dev/null || true
  exit 1
fi
