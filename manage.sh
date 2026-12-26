#!/usr/bin/env bash
# Plane Alerts on this computer: ./manage.sh status|start|stop|restart|logs|doctor|settings|run
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
SERVICE="plane-alerts-community.service"
PY=".venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
SUDO=""
[[ "$(id -u)" -eq 0 ]] || SUDO="sudo"
case "${1:-status}" in
  status) systemctl status --no-pager "$SERVICE" ;;
  start|stop|restart) $SUDO systemctl "$1" "$SERVICE" ;;
  logs) $SUDO journalctl -u "$SERVICE" -f --output=cat ;;
  doctor) $SUDO "$PY" scripts/planealerts doctor "${@:2}" ;;
  settings) $SUDO "$PY" scripts/planealerts settings "${@:2}" ;;
  run) exec "$PY" scripts/planealerts serve "${@:2}" ;;
  *) echo "Usage: ./manage.sh status|start|stop|restart|logs|doctor|settings|run" >&2; exit 1 ;;
esac
