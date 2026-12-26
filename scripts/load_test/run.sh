#!/usr/bin/env bash
# Run one load test with no network at all (only its own loopback) and fixed CPU and memory limits.
#   scripts/load_test/run.sh <name> [--tmpfs SIZE] [run.py options]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; repo="${LOAD_TEST_REPO:-$(cd "$here/../.." && pwd)}"  # LOAD_TEST_REPO: test another checkout with these tools
name="$1"; shift
base="${LOAD_TEST_DIR:-/home/Plane Alerts/ops-data/load-test}"; out="$base/$name"; data="$out/data"; props=()
if [[ "${1:-}" == "--tmpfs" ]]; then data="/mnt-loadtest"; props+=(-p "TemporaryFileSystem=/mnt-loadtest:size=$2"); shift 2; fi
[[ -e "$out" ]] && { echo "$out exists; choose another name" >&2; exit 1; }
mkdir -p "$out"
exec systemd-run --wait --pipe --quiet --collect --unit="plane-alerts-loadtest-$name" \
  -p PrivateNetwork=yes -p "CPUQuota=${LOAD_TEST_CPU:-300%}" -p "MemoryMax=${LOAD_TEST_MEM:-3500M}" -p MemorySwapMax=0 -p Nice=10 -p RuntimeMaxSec=8h \
  -p 'ReadOnlyPaths="/home/Plane Alerts/plane-alerts"' -p "WorkingDirectory=$repo" --setenv=LOAD_TEST_REPO="$repo" "${props[@]}" \
  "$repo/.venv/bin/python" "$here/run.py" --out "$out" --data "$data" "$@"
