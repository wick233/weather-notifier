#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="$(command -v python3)"
LOG_DIR="${PROJECT_DIR}/data"
LOG_FILE="${LOG_DIR}/cron.log"

mkdir -p "${LOG_DIR}"

DAILY_LINE="0 6 * * * cd ${PROJECT_DIR} && ${PYTHON_BIN} main.py daily >> ${LOG_FILE} 2>&1 # weather-notifier-daily"
WATCH_LINE="*/5 * * * * cd ${PROJECT_DIR} && ${PYTHON_BIN} main.py watch >> ${LOG_FILE} 2>&1 # weather-notifier-watch"

if [[ "${1:-}" == "--print" ]]; then
  echo "${DAILY_LINE}"
  echo "${WATCH_LINE}"
  exit 0
fi

EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
FILTERED_CRON="$(printf '%s\n' "${EXISTING_CRON}" | grep -v '# weather-notifier-daily' | grep -v '# weather-notifier-watch' || true)"

{
  if [[ -n "${FILTERED_CRON}" ]]; then
    printf '%s\n' "${FILTERED_CRON}"
  fi
  printf '%s\n' "${DAILY_LINE}"
  printf '%s\n' "${WATCH_LINE}"
} | crontab -

echo "已成功写入 crontab："
crontab -l | grep 'weather-notifier-'
