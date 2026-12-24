"""Compare a crowded run with single-user reference runs: same user, same plane, same sky."""
import json
import sys
from pathlib import Path

big, refs = Path(sys.argv[1]), [Path(p) for p in sys.argv[2:]]


def first(path):
    d = json.loads((path / "alerts.json").read_text())
    out = {}
    for p in d["pushes"]:
        if p["kind"] == "flight_alert":
            out.setdefault((p["user"], str(p["hex"]).lower()), p["t"])
    return out, d["window"]


a, wa = first(big)
total = same = 0
delays = []
for r in refs:
    b, wb = first(r)
    lo, hi = max(wa[0], wb[0]), min(wa[1], wb[1])
    for key, t in b.items():
        if lo <= t <= hi:
            total += 1
            if key in a:
                same += 1
                delays.append(a[key] - t)
delays.sort()
q = lambda p: round(delays[min(len(delays) - 1, int(p * len(delays)))], 1) if delays else None
print(json.dumps({"reference_alerts": total, "also_in_big_run": same, "pct": round(100 * same / total, 1) if total else None, "delay_s_p50": q(.5), "delay_s_p95": q(.95), "delay_s_max": q(1)}))
