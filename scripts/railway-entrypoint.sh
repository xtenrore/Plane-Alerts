#!/bin/sh
set -eu

# Railway should never start a seemingly healthy Plane Alerts service with empty
# core production credentials. Gemini is deliberately optional: deterministic
# trajectory, alert, camera and environment intelligence must continue without AI.
if [ -n "${RAILWAY_ENVIRONMENT:-}" ]; then
  missing=""
  [ -n "${TELEGRAM_BOT_TOKEN:-}" ] || missing="$missing TELEGRAM_BOT_TOKEN"
  if [ "${DATABASE_BACKEND:-mongodb}" != "sqlite" ] && [ "${DATABASE_BACKEND:-mongodb}" != "local" ]; then
    [ -n "${MONGO_URI:-}" ] || missing="$missing MONGO_URI"
  fi

  if [ -n "$missing" ]; then
    echo "FATAL: Railway runtime configuration is incomplete. Missing:$missing" >&2
    echo "Refusing to start so the deployment cannot look healthy while Telegram or storage are disabled." >&2
    exit 78
  fi

  if [ -n "${GEMINI_API_KEY:-}" ]; then
    echo "Railway runtime configuration check passed: Telegram and storage (${DATABASE_BACKEND:-mongodb}) are configured; optional Gemini advisor is enabled."
  else
    echo "Railway runtime configuration check passed: Telegram and storage (${DATABASE_BACKEND:-mongodb}) are configured; Gemini advisor is disabled and the deterministic fallback remains active."
  fi
fi

exec python "$(dirname "$0")/planealerts" serve app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
