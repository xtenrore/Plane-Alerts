#!/usr/bin/env bash
# Starts the installer that fits this computer. The counterpart of setup.bat.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ "$(uname -s)" != "Linux" ]]; then
  echo "ERROR: setup.sh is for Linux. On Windows run setup.bat; elsewhere use Docker Compose (docs/self-hosting.md)." >&2
  exit 1
fi
MODEL=""
if [[ -r /proc/device-tree/model ]]; then MODEL="$(tr -d '\0' </proc/device-tree/model)"; fi
case "$(uname -m)" in
  x86_64|amd64) NAME="setup-linux.sh" ;;
  aarch64|arm64) if [[ "$MODEL" == *"Raspberry Pi"* ]]; then NAME="setup-raspberry-pi.sh"; else NAME="setup-linux-arm64.sh"; fi ;;
  *) echo "ERROR: Plane Alerts needs a 64-bit Intel, AMD or ARM computer. Detected: $(uname -m)" >&2; exit 2 ;;
esac
exec bash "$HERE/$NAME" "$@"
