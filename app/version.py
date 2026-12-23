"""Canonical release identifiers for Plane Alerts runtime and reporting."""
from __future__ import annotations

import os
from pathlib import Path

VERSION = "8.5.0"
# v7.6.0: Strictly Apple APNs & Android/Chrome Web Push compliant live alerts — sends
# exactly ONE push per aircraft pass (suppresses Telegram 5s countdown editMessageText
# spam & passed/cancelled pushes + 10-minute per-aircraft cooldown), sets short 60s TTL
# with high urgency to prevent stale delayed pushes, concise lock-screen titles, and
# defaults `renotify: false` + `timestamp` in `sw.js` (v2 cache).
# v7.4.0: Fixed Apple iOS/Safari Web Push `HTTP 400 BadWebPushTopic` (omitting optional
# `Topic` header on `push.apple.com` endpoints and trimming `len % 4 == 1` base64url
# topics on non-Apple endpoints), and prevented HTTP 400 request errors from ever
# auto-deactivating valid user push subscriptions.
# v7.3.0: Fixed `storage_guard_v48._load_active_users_coherent()` monkey-patch so live
# production 5-second ADS-B cycles always merge active v7 Web Push profiles alongside (or
# independently of) legacy Telegram users, completing end-to-end live Web Push alerts &
# `spotted_passes` recording.
# v7.2.0: Exhaustive end-to-end playtest bug-fix release — viewport-fixed ToastBanner &
# per-button inline saving/saved feedback across Dashboard & Admin (fixing silent bottom
# Save buttons in Mail/Rarity Summary, Profiles, and Email), v4.8/v4.23 live monitor
# bridge fix so v7 Web Push users are polled with or without Telegram, v4.3 excluded_types
# enforcement under All Aircraft, SQLiteCollection.count_documents(limit=...), HH:MM:SS
# normalization, FastAPI 422 array formatting, zero-keystroke-storm Admin search, deep
# route tab sync (/summaries, /settings/*), /#leaderboard hash scroll, and bootstrap redirect.
# v7.1.0: Fixed ScrollCraft runtime mount (`window.ScrollCraft.mount`) & Tailwind v4 CSS
# layering/responsive pinning, fixed mobile dashboard grid horizontal overflow (`min-w-0`),
# added full per-profile "Which Planes You Want Alerted" editor below Location Selection,
# and wired `app/v7/live_bridge.py` into the live ADS-B monitor for native Web Push alerts.
# v7.0.0: Native Android & iPhone Web Push PWA (no Telegram required; Telegram becomes
# opt-in Legacy), TypeScript/React + Untitled UI unified GUI, Scrollcraft landing & live
# Top Local Hosters Leaderboard, relational SQLite + Argon2id + AES-256-GCM SecretVault,
# 6-digit email verification + pluggable Resend/SMTP/Brevo/CF email, per-user Rarity &
# AI Daily Summary, zero-port-forwarding LAN-to-Cloud WS relay, supercharged searchable
# Admin + combined Legacy Telegram Owner Dashboard, and private age-encrypted Owner DR.
# v6.5.0: 12 Prediction Lab root-cause fixes (sentinel/ingestion/freshness, trajectory,
# airport arrival, terrain, weather AGL, camera); model PREDICTION_VERSION unchanged.
OPERATIONAL_ROLLBACK_SHA = "1a7a88a733952cb30940503d7aa20672887b3c38"
ROLLBACK_TARGET_RELEASE = "v5.5.3"
COMMUNITY_ROLLBACK_RELEASE = "v5.5.3"
PINNED_MAIN_SHA = "d53535d95b910538341b724d0b1860d2eb049eef"
# v5.1 adds deterministic altitude-aware relevance and true 3D CPA while
# retaining horizontal CPA as the mandatory safe fallback for uncertain data.
# v5.1.1 changes release/deployment infrastructure only.
# v5.1.2 restores compatibility across the installed v4.6/v5.1 predictor
# wrapper chain without changing the physical model itself.
# v5.1.3 completes the same compatibility contract through the older v4.4 and
# v4.3 wrappers discovered by live production verification.
# v5.2 adds shadow-only automatic evaluation and release-to-release metrics.
# v5.2.1 corrects release documentation/identity only; the physical model and
# v5.2 evaluator behavior are unchanged.
# v5.3 reuses observer-independent aircraft motion across users, adds bounded
# spatial candidate filtering, and preserves provider-reported position age in
# the authoritative midpoint ETA correction.
# v5.4 is a user-experience release: presets, profile navigation/recovery,
# validation and Mini App terminology change without modifying physical logic.
# v5.4.2 fixes general-audit setup, storage, self-hosting, interaction,
# enrichment and photography correctness issues.
# v5.4.3 removes the retired external agent sidecar/runtime and Telegram command.
# v5.5.1 moves Prediction Lab audit/shadow evidence from high-volume Mongo writes
# to a bounded persistent file spool and Git data branch.
# v5.5.2 fixes Railway deployment/volume synchronization.
# v5.5.3 isolates historical maintenance from live readiness.
# v5.5.4 installs provider-first destination/path qualification.
# v5.6 removes all remaining retired external-agent residue.
# v5.6.1 moves callsign route history and Prediction Lab compatibility telemetry
# to the Plane Alerts persistent volume while retaining Mongo for durable app data.
# v5.6.2 retires legacy Prediction Lab Mongo exporters/collections.
# v5.6.3 moves notification lifecycle telemetry to bounded volume SQLite,
# retires the Mongo notification/route shells, and enforces a runtime policy that
# prevents high-volume operational Mongo indexes/accessors from reappearing.
# v5.6.4 makes the v5.6.3 operational-Mongo retirement strictly idempotent so
# completed cleanup never reopens Mongo, re-drops retired collections or emits
# repeated retirement logs during normal notification processing.
# v5.6.5 restores and maintains persistent-volume headroom by pruning only
# repository-acknowledged *.synced Prediction Lab evidence; unsynced evidence,
# route/notification SQLite data and durable application data remain untouched.
# v5.6.6 recovers a critically full Plane Alerts volume by removing only an
# incomplete, locally unverified historical operational-Mongo export. A verified
# archive, raw unsynced evidence, runtime SQLite stores and user/application data
# are explicitly protected. It also logs a read-only volume size inventory.
# v5.6.7 fixes Prediction Lab raw-spool discovery/drain, adds lossless NDJSON
# compaction, and reserves disk headroom by shedding optional analytical evidence
# before it can starve operational storage or create an ENOSPC traceback storm.
# v5.6.8 removes only repository-acknowledged spool objects immediately after a
# successful evidence-branch push and chains bounded workflow-dispatch drain passes
# while a saturated backlog remains. A main-workflow push trigger bootstraps the
# first drain pass instead of relying solely on delayed GitHub schedule delivery.
# v5.6.9 targets the live service filesystem for Prediction Lab synchronization,
# because production proved the selected-volume SFTP target could resolve the
# volume attachment yet fail listing /raw. Production then proved Railway file
# transport itself requires an SSH key unavailable to project-token CI.
# v5.6.10 replaces Railway SFTP with a bounded admin-authenticated HTTP bridge.
# GitHub independently validates each raw evidence byte/hash/schema, pushes it to
# prediction-lab-data, then acknowledges exact path+size+SHA before runtime unlink.
# v5.6.11 keeps malformed, legacy, sensitive or oversized raw objects untouched
# while continuing to export valid evidence behind them, preventing one isolated
# object from blocking the repository-acknowledged recovery of the full volume.
# v5.7.1 is the cumulative Bug Fixes Update that consolidates the verified v5.6.x
# storage/reliability recovery as the next public release identity. It adds no new
# trajectory, CPA, ETA, qualification, cancellation, destination-path or timing logic.
# v5.8.0 standardizes user-facing aircraft tracking links on Flightradar24 without
# changing ADS-B ingestion, trajectory, CPA, ETA, qualification, cancellation or timing.
# v5.8.1 repairs the installed Next 60 detail callback, permits failed callback
# retries, bounds acknowledgement bookkeeping, and adds safe Telegram recovery.
# v5.8.2 consolidates the live provider-first destination/path authority into the
# single canonical non-versioned route_guard module without changing its decisions.
# v5.8.3 removes the retired Vercel v3.2 workflow implementation and canonicalizes
# the active v3.3 workflow module/entrypoint without changing live prediction behavior.
# v5.8.4 stops background maintenance from retrying the retired Mongo exporter
# once persistent-volume telemetry is authoritative; SQLite retains its own path.
# v5.8.5 removes boolean tests of Motor's dynamic SQLite-marker collection,
# allowing background Mongo maintenance to reach its indexes and schema.
# v5.8.6 bounds repetitive zero-jump ADS-B rejection warnings while preserving
# all observation rejection, trajectory and alert behavior.
# v5.8.7 points the standalone Docker health check at monitoring readiness,
# matching Docker Compose and Railway's already configured /ready endpoint.
# v5.8.8 consolidates the post-v5.8.7 trajectory/lifecycle/Next60/provider and
# Prediction Lab backlog fixes, and hardens the community stable updater/rollback.
# v6.0.0 introduced standalone v6 diagnostic/airport/terrain/ETA modules.
# v6.0.1 wires Phase 1 privacy-safe live runtime diagnostics and 5-way feedback
# onto pinned main (d53535d95b910538341b724d0b1860d2eb049eef) with verified rollback
# targets (Railway deploy 1a7a88a733952cb30940503d7aa20672887b3c38 and tag v5.5.3),
# fixes runway-aligned airport/arrival selection & short-final threshold suppression
# (3A), wires dedicated-cache curvature-aware pass terrain LOS suppression (3B), and
# prevents single-sample cold-start receding in-radius false alerts while refining
# sub-step radius_entry_s (3C).
# v6.1.0 recalibrates the deterministic manual camera solver (no Auto ISO; 1/2000s
# baseline), switches links to unfiltered adsb.fi, adds 360° AWS Terrarium horizon
# masks + 2km mobility advisory, live METAR/multi-layer directional cloud visibility %
# + inline low-light notes, Google Contrails API + local SAC/ISSR fallback, Advanced
# Settings Your Advanced Settings tab + explicit Save, Unsure free-text feedback with
# alert snapshots, standalone /next60 departure/arrival/seasonal route learning,
# deterministic Prediction Lab bug triage, and Railway Storage Optimization +
# Tiered Low-Storage Plane-Data Eviction Protocol.
# v6.2.0 Bug Fixes Update adds a process-wide Open-Meteo HTTP 429 circuit breaker
# with keyless MET Norway + NOAA METAR live weather fallback, shares weather/sky
# cell caches across /conditions and alert monitoring, and trims upper-air Open-Meteo
# requests by >75% so /conditions and weather advisories stay populated under shared-IP
# rate limits.
PREDICTION_VERSION = "5.3-3d-proximity-age-aware"


def _runtime_commit() -> str:
    """Return deployment-provided commit metadata for the exact running build."""
    for name in ("RAILWAY_GIT_COMMIT_SHA", "GITHUB_SHA", "SOURCE_COMMIT"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    build_file = Path(__file__).with_name("build_commit.txt")
    if build_file.exists():
        value = build_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    return "unknown"


COMMIT = _runtime_commit()
