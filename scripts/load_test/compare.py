"""Put two runs of the stress suite side by side, as Markdown:   compare.py <old tag> <new tag> [folder with the results]"""
import json
import sys
from pathlib import Path

old, new = sys.argv[1:3]
root = Path(sys.argv[3] if len(sys.argv) > 3 else "/home/Plane Alerts/ops-data/load-test")
TESTS = ["single0", "single7", "single13", "base", "ramp", "wide", "rush", "dense", "shock"]


def load(tag: str, test: str) -> dict | None:
    path = root / f"{tag}-{test}" / "result.json"
    return json.loads(path.read_text()) if path.is_file() else None


def num(value, unit: str = "") -> str:
    return "–" if value is None else f"{round(value, 2 if value < 10 else 0):g}{unit}" if isinstance(value, float) else f"{value}{unit}"


def p95(row: dict | None, page: str) -> str:
    return num(((row or {}).get("website", {}).get(page) or {}).get("p95"), " s")


def failed(row: dict | None) -> str:
    return "–" if row is None else str(sum(w["failed"] for w in row["website"].values()))


head = ["Test", "Users", "Areas", "Alerted in time", "Notice (median)", "Alert round p95", "Frozen", "Page p95", "Next 60 p95", "Failed requests", "Memory"]
print("| " + " | ".join(head) + " |\n|" + "---|" * len(head))
seen = {old: [0, 0], new: [0, 0]}
for test in TESTS:
    a, b = load(old, test), load(new, test)
    if not a and not b:
        continue
    rows_a, rows_b = (a or {}).get("stretches", []), (b or {}).get("stretches", [])
    for i in range(max(len(rows_a), len(rows_b))):
        x, y = (rows[i] if i < len(rows) else None for rows in (rows_a, rows_b))
        both = lambda key, unit="": f"{num((x or {}).get(key), unit)} → {num((y or {}).get(key), unit)}"
        print("| " + " | ".join([
            f"{test}: {(y or x)['stretch']}", both("users"), str((y or x)["areas"]), both("caught_pct", " %"), both("notice_s_p50", " s"), both("round_p95", " s"),
            both("frozen_s", " s"), f"{p95(x, 'page')} → {p95(y, 'page')}", f"{p95(x, 'next60')} → {p95(y, 'next60')}", f"{failed(x)} → {failed(y)}", both("rss_mb", " MB")]) + " |")
    if test.startswith("single"):
        for tag, rows in ((old, rows_a), (new, rows_b)):
            seen[tag][0] += sum(r["alerted_in_time"] for r in rows)
            seen[tag][1] += sum(r["passes"] for r in rows)
print("\nOne user alone, all single runs together: " + ", ".join(f"{tag} {s[0]} of {s[1]} passes alerted in time" for tag, s in seen.items() if s[1]))

print("\n| Test | Messages | Sent twice | False alerts | Lost accounts | Databases | Requests above a source's limit |\n|---|---|---|---|---|---|---|")
for test in TESTS:
    a, b = load(old, test), load(new, test)
    if a or b:
        pair = lambda f: " → ".join(str(f(r)) if r else "–" for r in (a, b))
        print(f"| {test} | " + " | ".join([
            pair(lambda r: r["alerts"]["sent"]), pair(lambda r: r["alerts"]["same_message_again"]), pair(lambda r: r["alerts"]["planes_that_stayed_out"]),
            pair(lambda r: sum(r.get("signup_failures", {}).values()) if isinstance(r.get("signup_failures"), dict) else len(r.get("signup_failures") or [])),
            pair(lambda r: ", ".join(f"{k}: {v}" for k, v in (r.get("databases") or {}).items() if k.endswith(".db") and v != "ok") or "ok"),
            pair(lambda r: r["flight_data"].get("breaches") or "none")]) + " |")

print("\nRequests to outside services, per day at this rate:\n\n| Service | " + " | ".join(f"{t}: {tag}" for t in ("base", "wide") for tag in (old, new)) + " |\n|---|" + "---|" * 4)
runs = [load(tag, t) for t in ("base", "wide") for tag in (old, new)]
per_day = lambda r, host: "–" if not r else f"{r['flight_data']['requests'].get(host, 0) * 1440 / max(1.0, sum(s['minutes'] for s in r['stretches'])):,.0f}"
for host in sorted({h for r in runs if r for h in r["flight_data"]["requests"]}):
    print(f"| {host} | " + " | ".join(per_day(r, host) for r in runs) + " |")
