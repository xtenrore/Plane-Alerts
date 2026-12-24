#!/usr/bin/env bash
# The full stress suite, about 1 h 45 min:   scripts/load_test/suite.sh <tag> [checkout to test]
# It never touches the live server, but shares the machine with it. So it stops itself when the live alert
# loop is slow three checks in a row, or when less than 1.5 GB of memory is left.
set -u
cd "$(dirname "$0")"; tag="$1"; export LOAD_TEST_REPO="${2:-$(cd ../.. && pwd)}"
L="${LOAD_TEST_DIR:-/home/Plane Alerts/ops-data/load-test}"; mkdir -p "$L"
( slow=0; while sleep 20; do
    ms=$(curl -s -m 8 http://127.0.0.1:8000/health | grep -oE '"last_cycle_duration_ms": ?[0-9.]+' | grep -oE '[0-9]+' | head -1)
    mem=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
    if [[ -z "$ms" || "$ms" -gt 3000 || "$mem" -lt 1500 ]]; then slow=$((slow+1)); else slow=0; fi
    echo "$(date -u +%T) live_ms=${ms:-none} free_mb=$mem" >> "$L/$tag-live.log"
    if [[ $slow -ge 3 ]]; then echo "STOPPED to protect the live server" >> "$L/$tag-live.log"; systemctl stop "plane-alerts-loadtest-$tag-*"; slow=0; fi
  done ) & guard=$!
trap 'kill $guard 2>/dev/null' EXIT
t() { local name="$tag-$1"; shift; ./run.sh "$name" "$@" > "$L/$name.txt" 2>&1; }

# 100 people in 30 cities: the goal for launch day.
t base --waves 0:100 --minutes 24
# Twice as many people every 7 minutes until it breaks. New places appear the way they do in real life.
t ramp --waves 0:100,7:200,14:400,21:800,28:1600 --join-seconds 150 --spread growth --areas 120 --minutes 35
export LOAD_TEST_CPU=220%
# One disaster after another, with time to recover in between.
t shock --tmpfs 700M --waves 0:100 --minutes 33 --faults "4:*=down;6:;9:push.sim.test=hang;11:;13:opendata.adsb.fi=503,api.adsb.lol=503;15:" --lock 18:20 --kill 21,25 --fill-disk 28:30 & a=$!
# Every person in a different part of the world: the worst case for free flight data.
t wide --waves 0:100 --areas 100 --minutes 14
# A post goes viral: 25 new visitors a second for 2 minutes, then 100 sign-ups within a minute.
t rush --waves 0:100,10:200 --join-seconds 60 --spike 5:120:25 --minutes 14
wait $a
# Everybody under one very busy sky (about 900 planes within reach, like London or New York).
t dense --waves 0:100 --areas 1 --background 900 --minutes 10
echo finished
