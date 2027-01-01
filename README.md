# Plane Alerts

Plane Alerts is an aircraft spotting alert platform you can use via **either the Web App (native Android, iPhone, and Desktop Web Push notifications) or Telegram (`@PlaneSpotterXYZBot`)**. It combines live ADS-B observations with deterministic trajectory, closest-point-of-approach (CPA), ETA, confidence and destination/path validation so alerts are based on whether an aircraft is physically expected to pass the observer rather than simple proximity or a temporary heading.

AI is not part of the live qualification path. It does not decide trajectory, CPA, ETA, confidence, destination/path qualification, pass/no-pass, cancellation or notification timing.

**Current code version: Plane Alerts v9.8.1**

**Current prediction version: `v8.8`**

Web App: **[planealerts.xtenrore.com](https://planealerts.xtenrore.com)** · Telegram Bot: **[@PlaneSpotterXYZBot](https://t.me/PlaneSpotterXYZBot)**

## v9.8.1 — The Check Shows Up

- **The captcha shows up at once:** Cloudflare's check at sign-in did not appear in the browser, and only after 15 seconds Google's check took its place. It now appears right away.
- See [release notes](docs/releases/v9.8.1.md).

## v9.8.0 — Take It Back

- **Take a video back:** The Videos tab has an Unpublish button. The video becomes private on YouTube, and one press makes it public again. YouTube has to be connected once more for this.
- **Subscribers:** The Videos tab shows how many people follow the channel, refreshed every few minutes.
- **Why a video was rejected:** Rejecting asks what should be better and keeps the answer.
- **Here today:** The admin page counts everybody who used the site since midnight in the administrator's time zone. Before, it counted sign-ins of the last 24 hours and went down during the day.
- **Limits accept 0:** 0 now means no limit for users, profiles, devices and stations, and numbers above 100 work. Before, the server turned a 0 into its own standard.
- **Small messages stay small:** The short message after saving can no longer be stretched over the screen by some browsers.
- See [release notes](docs/releases/v9.8.0.md).

## v9.7.0 — Clear Terms

- **Legal and contact pages:** Privacy, terms, cookies, KVKK, deleting your data and contact have pages of their own, linked at the bottom of the front page and when signing up.
- **A second check at sign-in:** Where Cloudflare's captcha does not load or does not pass, Google reCAPTCHA takes over by itself, if its keys are set.
- **Readable in dark mode:** Messages on the sign-in page no longer show white text on a light box.
- **Deleted means deleted:** Deleting an account also removes the name and address from the mail log and the admin log.
- **Rules for browsers:** Every answer of the server now says that file types must not be guessed and that its pages must not be shown inside other websites.
- **Flight recorder:** A server can keep the flight data it receives anyway, for checking arrival times against real flights. It is off unless `FLIGHT_RECORD_DIR` is set, and asks no data source anything.
- See [release notes](docs/releases/v9.7.0.md).

## v9.6.0 — The Right Plane

- **The right plane:** A flight whose aircraft is not known yet no longer opens the aircraft that flew it on an earlier day on adsb.fi and adsb.lol, and an aircraft no longer opens its earlier flight on Flightradar24.
- **Captcha:** The check before signing in is always visible. Where it does not load, the page says so and offers to try again.
- **Icon:** The icon has its own address, `/icon`, and shows in the tab of browsers that need a PNG.
- **No AI Ops at night:** The server no longer starts the old AI triage by itself.
- **Next 60 mistake log:** A plane that lands inside the circle counts as one that came.
- See [release notes](docs/releases/v9.6.0.md).

## v9.5.0 — A calmer Next 60

- **Next 60, calmer times:** The expected time of a flight that is still far away no longer goes back and forth from minute to minute. Every new estimate is joined with the ones before. Close by, the newest position still counts at once.
- **Next 60, no more gaps:** A flight that is turning, or that nobody receives for a moment, stays on the list until it is known to go elsewhere.
- **Checked on recorded traffic:** In three replays of 25 minutes, jumps of more than two minutes fell from 6.1 to 2.9 % of all steps, and rows that vanished and came back from 58 to 19. As many flights came true as before, and the times are about as exact.
- **Videos:** Two loops that start at the same moment no longer send the same upload together.
- See [release notes](docs/releases/v9.5.0.md).

## v9.4.0 — Videos for the Channel

- **Videos:** The owner's admin page has a new tab. Connect a YouTube channel with one button, watch and approve videos, and they are published by themselves, one a day. Nothing is uploaded without an approval, and never twice. The tab is off on home servers unless `V7_VIDEOS=on` is set.
- See [release notes](docs/releases/v9.4.0.md).

## v9.3.0 — It Gets Up Again by Itself

- **Recovery:** A part of the server that stops or hangs is started again by itself, without restarting the rest. After five failures in half an hour it stops trying and the owner is told. A server that is completely frozen is restarted by the system.
- **Uptime:** A new admin page shows how long the server was up, every outage with its cause, and memory, processor, answer times and more for up to 90 days.
- **When the server is away:** The page says so instead of failing, shows the last known flights with their age, tells whether it is your own connection, and comes back by itself.
- **Next 60 checks itself:** The server compares its lists with what really flew past and writes every mistake to the Prediction Lab.
- See [release notes](docs/releases/v9.3.0.md).

## v9.2.0 — The Website at Cloudflare, and Pages That Know at Once

- **Website on Cloudflare:** The official site can be served by Cloudflare Pages while the server at home only answers questions. Pages arrive from a place near the visitor. Home servers keep one address and need nothing.
- **Live page:** An open page is told at once when something changed, instead of asking every 30 seconds. Without that line it asks as before.
- **Captcha:** Sign-in, sign-up and "forgot password" can be protected with Cloudflare Turnstile. It is off unless both keys are set.
- **Personal answers** are marked so that no cache may keep them, and only the site's own address can use a sign-in.
- See [release notes](docs/releases/v9.2.0.md).

## v9.1.0 — One Picture of the World, Your Own Keys, and Requests

- **Requests:** What users ask for reaches the owner on one page, with approve, decline, reminders and an archive. The user gets one email and one notification.
- **API keys:** Up to three keys for each account, with their use today and a way to ask for higher limits. The public API still works without a key.
- **Your own keys:** Keys for OpenSky, adsb.lol, Gemini, OpenRouter, Groq and Mistral under "Advanced settings", with your own interval. They are stored encrypted and used only for you.
- **One picture of the world:** With an OpenSky account the server takes one picture for everybody every 90 seconds. It answers the public API and shows early which aircraft could come to whom; exact positions still come from adsb.fi.
- **Use my receiver:** A home server with an ADS-B receiver shows this choice on each profile.
- **Front page:** The buttons above the station list are gone, they only sorted.
- See [release notes](docs/releases/v9.1.0.md).

## v9.0.0 — A First Sign-in That Works on Every Phone, and One Look for Every Email

- **Home Screen first:** setup starts with drawn steps for the phone and browser you are using, because an iPhone only gives alerts to an app on the Home Screen. A computer shows a QR code for the phone.
- **Every upcoming flight once:** the buttons for 0–15, 15–30 and 30–60 minutes no longer show the same flight.
- **New emails:** the daily summary, codes and test emails are white, black and easy to read, also in dark mode.
- **The last old pages are gone:** Next 60 inside Telegram, the page for a full server, the old admin page and the text of the installer.
- See [release notes](docs/releases/v9.0.0.md).

## v8.8.0 — Ready for Many Users

- **Security fixes. Please update soon.**
- **Alerts That Do Not Wait (`app/worker/lookout.py`, `app/worker/v36.py`, `app/worker/alert_delivery.py`):** Flight data is fetched in the background, every person is matched separately, and failed messages are tried again until the aircraft has passed. With 100 users in 30 places the slowest rounds fall from 62 s to 0.3 s.
- **No Alerts for Aircraft on the Ground (`app/worker/monitor.py`, `app/intelligence/prediction_v46.py`):** Parked, taxiing and rolling aircraft are not announced; after take-off they are.
- **Next 60 Lists Fewer Flights That Do Not Come (`app/intelligence/next60_likelihood.py`, `app/intelligence/next60_engine_v61.py`):** 68% of the listed flights came on recorded traffic, 64% before, and a forecast takes a third of the time.
- **iPad Windows, Late Notifications and Written Rules (`frontend/`, `app/v7/ai_profile_builder.py`):** Windows show all of their text in Safari 18, a notification opened late no longer counts down from the start, and "Describe it in words" can change a saved profile.
- **Accounts, Storage and Memory (`app/v7/`, `app/storage_space.py`, `app/spare_memory.py`):** Emails for codes come first, saving goes on after a full disk, and memory has limits.
- **Safer Updates (`scripts/community_installer_v55.py`, `docker-compose.yml`):** The updater survives power cuts and goes back without internet. Docker users: save the accounts first, see the notes.
- See [release notes](docs/releases/v8.8.0.md).

## v8.7.0 — New Web Interface, Forecasts from Recorded Traffic & Estimated Paths

- **New Web Interface (`frontend/`, `app/v7/static_dist/`):** New landing page, sign-in, three-step setup, dashboard, admin and live API page (`/developers`) in black and white with light and dark mode, and a new logo.
- **Forecasts Follow Recorded Traffic (`app/intelligence/traffic_flow.py`, `app/intelligence/route_point_index.py`, `app/worker/monitor.py`):** Turns are foreseen from how earlier flights continued. On recorded flights 83% of announced passes really happened, up from 43%, and 73% of real passes were announced, up from 33%.
- **Better Next 60 Times (`app/intelligence/next60_engine_v61.py`, `app/intelligence/flight_positions.py`):** The middle time error falls from 7.7 to 3.1 minutes.
- **Tracker Warning and Estimated Path (`app/intelligence/estimated_path.py`, `app/v7/user_routes.py`):** Tracker links of Next 60 flights first say that the flight may not be in the air and offer its estimated path on a map.
- **Light and Weather in Flight Details (`app/intelligence/pass_sky.py`):** For example "After sunset" and "Rain".
- See [release notes](docs/releases/v8.7.0.md).

## v8.6.0 — Believable Next 60, Better Arrival Times & Clean Restarts

- **Next 60 Lists Flights That Really Come (`app/intelligence/pass_likelihood.py`, `app/intelligence/next60_engine_v61.py`, `app/bot/next60.py`, `app/route_oracle/oracle_engine.py`):** Rows are rated by how often a flight came and by what similar flights did in the last three hours. Flights that already passed, fly away or are too far to arrive are removed. On recorded traffic 63% of listed flights came within the hour, up from 18%, with more real passes listed.
- **Better Arrival Times for Climbing and Descending Aircraft (`app/intelligence/trajectory.py`, `app/intelligence/midpoint_scale_v53.py`):** The projection follows how real speed changes with height. The middle error drops by about a quarter from 2 to 7 minutes out.
- **Clean Restarts (`app/task_shutdown.py`, `app/main.py`, `app/intelligence/route_oracle_client_v68.py`):** A stop signal during a route check is no longer lost, so the server stops in seconds instead of being killed after 90.
- **Privacy and Wording (`app/v7/public_api_v1.py`, `frontend/`):** Coordinate examples are `0, 0`, and the web interface drops technical sales text.
- See [release notes](docs/releases/v8.6.0.md).

## v8.5.0 — Alert Reliability, Account Privacy & Patched Dependencies

- **One Bad Profile No Longer Stops Everyone's Alerts (`app/v7/profile_rules.py`, `app/v7/live_bridge.py`, `app/v7/user_routes.py`):** Malformed profile `rules` are refused with `422`, and a stored bad row skips only that user. A failed database read keeps the last good user list.
- **Much Less Work Per Alert and Per `/next60` Request (`app/local_database_v55.py`, `app/intelligence/route_point_index.py`, `app/v7/public_api_v1.py`):** Records are found by key instead of decoding the whole collection, stored tracks are kept in a compact in-memory index, and public forecasts for the same place share one result for 30 seconds.
- **Account and API Hardening (`app/v7/auth_routes.py`, `app/v7/security.py`, `app/v7/node_routes.py`):** Password reset gives the same answer for known and unknown addresses, forwarding headers count only when a proxy sent them, and pairing codes allow 10 tries in 15 minutes.
- **Correct Summaries, Passes and Labels (`app/v7/daily_summary.py`, `app/v7/rarity.py`, `app/aircraft/categories.py`):** Undelivered daily summaries are retried, a pass is stored once, and ordinary airliners are no longer labelled VIP or Cargo.
- **Patched Dependencies (`requirements.lock`):** Updates FastAPI, Starlette, Pillow, cryptography, PyMongo and eight other packages with published security advisories.
- See [release notes](docs/releases/v8.5.0.md).

## v8.4.0 — Prediction Lab Fixes: `/next60` Shadow Link Guard, Route-Guard Backoff & Audit Timeout Hardening

- **Fixes Cross-Continent `/next60` `adsb.fi` Links (`app/bot/next60.py`, `tests/test_v84_prediction_lab_fixes.py`):** Suppresses `?find_callsign=` links on shadow/historical `/next60` rows lacking an exact `icao24`, preventing callsign collisions from sending observers to unrelated aircraft in other continents.
- **Reduces `adsb.lol` Cooldown Churn & Audit Timeouts (`app/intelligence/route_guard.py`, `app/prediction_lab_audit.py`):** Raises `adsb.lol` / `adsb.lol-single` `429`/`201 empty_body` cooldown backoff from `180 s` to `600 s`, and raises `audit_work` timeout from `3.0 s` to `10.0 s` to prevent `kind=outcome TimeoutError` during SQLite flushes.
- See [release notes](docs/releases/v8.4.0.md).

## v8.3.0 — Eliminate False v7 `delivery_failure` Storms & Harden Telemetry Timeouts

- **Eliminates False `ALERT_TELEGRAM_DELIVERY_FAILED` Storms (`app/worker/notifications.py`, `app/v7/live_bridge.py`, `app/worker/monitor.py`, `tests/test_v83_delivery_and_telemetry.py`):** Distinguishes intentional v7 suppressions (`poor_conditions`, `no_active_channel`, `non_live_stage`) from real transport failures (`total_failed > 0`), eliminating **`4,024`** false `delivery_failure` records (**30.1%** of Prediction Lab `diagnostic_v6` traffic) and 5-second retry loops for web-only/poor-condition-suppressed users.
- **Hardens Notification Telemetry Timeouts (`app/worker/notification_telemetry.py`):** Raises `_WORK_TIMEOUT_S` to `10.0 s` and decouples auxiliary `_photo_snapshot` work into a non-fatal `6.0 s` timeout.
- See [release notes](docs/releases/v8.3.0.md).

## v8.2.0 — Complete Jules & Gemini CLI Obsidian UI Rebuild, Animated CLI Hero & Setup Guide Replay

- **Full Visual Rebuild (`frontend/src/pages/landing-page.tsx`, `frontend/src/styles/app.css`, `frontend/src/pages/dashboard-page.tsx`, `frontend/src/pages/auth-page.tsx`):** Rebuilt the entire Landing Page and unified the Dashboard/Auth surfaces in the precision **Google Jules & Gemini CLI** obsidian/violet/cyan theme (strictly human-authored `@untitledui/icons` + `react-aria-components`), featuring an animated live CLI terminal hero showcase, scanning glow accents, copyable Public API `curl` card (with non-HTTPS clipboard fallback), and smooth GPU-composited ScrollCraft panning.
- **Replayable Setup Guide & Research Agent Instant Email Loop:** Added a **Setup Guide** button in the Dashboard header so any user can replay the animated word-by-word Onboarding Wizard anytime, and fixed the Research Agent daemon to immediately acknowledge and answer `[PA-RESEARCH]` owner emails within seconds.
- See [release notes](docs/releases/v8.2.0.md).

## v8.1.0 — Turn-Stability & Terminal Commitment-Horizon Gating (80-Airport Turning-Alert Fix)

- **Eliminates Premature Turning-Alert Cancellations (`app/intelligence/lifecycle.py`, `app/worker/monitor.py`, `tests/test_turning_arrival_v81_fixes.py`)**: Holds initial alerts outside the alert radius while an aircraft is actively turning (`|turn_rate| >= 0.45°/s`), descending on a distant STAR/vectoring leg (`vr <= -2.0 m/s`, `ETA > 150 s`), or climbing on a distant SID leg (`vr >= +2.5 m/s`, `ETA > 120 s`), cutting cancelled turning alerts from **54/80 → 0/80** across randomized real commercial airports while preserving immediate in-radius alerts, full cruise lead time, and **20/20** genuine straight-in passes (~137 s lead time).
- **Accurate Prediction Lab Root-Cause Attribution (`app/prediction_lab_v66.py`)**: Separates `departure_turn_during_climb`, `star_arrival_turn_before_radius`, and `route_veto_late_arrival` instead of mislabeling climbing departures as `arrival_turn_late_detection`.
- See [release notes](docs/releases/v8.1.0.md).

## v8.0.0 — Master Plan Flagship Release: Cancellation-Safe SQLite Transactions & Full Smart Spotting Suite

- **Cancellation-Safe SQLite Transactions (`app/local_database_v55.py`, `tests/test_v80_release.py`)**: Fixes live `OperationalError: cannot start a transaction within a transaction` errors under `asyncio.wait_for` timeout cancellation by guarding SQLite worker threads with a thread-level `RLock` and `in_transaction` rollback/commit checks.
- **Full Master-Plan Platform**: Consolidates the Jules / Gemini CLI dark UI theme, smooth 60–120 fps horizontal ScrollCraft panning, animated First-Run Onboarding Wizard + Leaflet CARTO Dark map picker, `"Request a Setting"` → Prediction Lab handoff, live Next 60 / Recent Passes auto-pruning, server-aggregated rare catches, per-aircraft airline exclusions, cached airframe-age predicates, NOAA solar + cloud poor-visibility controls, bottom-bar AI Profile Builder, Live & Smart `r = 15 km` location mode, and Public No-Auth API (`/api/v1/*`).
- See [release notes](docs/releases/v8.0.0.md).

## v7.9.0 — Jules/Gemini CLI Redesign, Animated Onboarding, Smart Alerting, AI Profile Builder, Smart 15 km Location & Public API v1

- **Critical Bug Fixes & Smooth Scroll**: Fixed live `terrain_visibility_v6.py:832` `NameError`, Next 60 passed-plane auto-pruning across Web & Telegram (zero Refresh click required), Recent Spotted Passes 20-minute live feed TTL, Landing Page server rare catches aggregation, `0, 0` default coordinates, native `Use My GPS` diagnostics, isolated Profile `Delete` confirmation (never triggering `Activate`), and silky 60–120 fps horizontal ScrollCraft panning (`railOver` caching + damped GPU `translate3d` + ref-driven hero radar).
- **Jules / Gemini CLI Theme & First-Run Onboarding**: Redesigned the UI in a precision obsidian/violet/cyan dark aesthetic using strictly human-authored Untitled UI components, and added an animated first-run onboarding wizard with device-detected PWA install guides, interactive Leaflet dark map location picking, and `"Request a Setting"` → Prediction Lab handoff.
- **Smart Alerting, AI Profile Builder, Smart `r = 15 km` Location & Public API v1**: Added per-aircraft airline exclusions, cached airframe manufacture-year/age predicates, local NOAA solar + cloud poor-visibility suppress/warn controls, a bottom-bar AI natural-language profile builder with clarification & honest refusal, Live & Smart `r = 15 km` corridor tracking, and a generous no-auth per-IP rate-limited Public API (`/api/v1/*`, `120 req/min`, `5,000 req/day`).
- See [release notes](docs/releases/v7.9.0.md).

## v7.8.0 — Prediction Lab Fix: Eliminate Live `v35` Provider Starvation & Sentinel Contention

- Adds `AircraftDataProvider.time_until_ready_s()` (`app/aircraft/providers.py`) and updates shadow-only `sentinel_network` (`app/sentinel_network.py`) to yield providers currently pinned as sticky by live `v35` user regions and re-check `can_request_now()` before each query.
- Updates `v35.SharedRegionPoller.poll()` (`app/worker/v35.py`) to briefly await a healthy closed-circuit provider's remaining `_min_interval` (`<= 2.1s`) instead of immediately falling back to stale `v35_region_continuity` data (`909` live dropouts/24h) or triggering `adsb_no_provider_available` (`128`/24h).
- See [release notes](docs/releases/v7.8.0.md).

## v7.7.0 — Interactive Push Plane Info Drawer, Next 60 in Flight Feed, FR24 App / ADSB.fi / ADSB.lol Links & Prediction Lab Fixes

- Clicking any live Web Push notification now opens Plane Alerts directly into the **Plane Info Drawer** (`GET /api/v7/me/plane-info`, `sw.js` `v3`) with full live/spotted telemetry, rarity reasons, a distinct amber/yellow **Open in Flightradar24** app button (FR24 radar icon + external arrow opening the FR24 app via Universal Link), and **ADSB.fi** / **ADSB.lol** web tracking buttons.
- Adds the **Next 60 Minutes** forecast card (`GET /api/v7/me/next60`, filterable `0–15m` / `15–30m` / `30–60m`) directly to the **Flight Feed** page, with a **Plane Info** button next to every Next 60 and Recent Spotted Pass plane box.
- Persists and exposes observer terrain `elevation_m` on v7 `user_profiles` (`app/v7/migrations/003_profile_observer_elevation.sql`, `app/v7/live_bridge.py`, `app/v7/user_routes.py`, `app/intelligence/elevation_v51.py`), eliminating `TERRAIN_UNKNOWN_OBSERVER_ELEVATION` and unlocking full 3D CPA & terrain horizon line-of-sight masking for all native Web Push users.
- Resets stale `observed_closest_km` and `stable_previous_cpa` across prior terminal (`passed`/`cancelled`) encounters in `app/worker/monitor.py` so circling/multi-pass aircraft cannot falsely finalize subsequent passes from an earlier pass's minimum distance.
- Adds bounded per-source cooldowns and empty-body HTTP `201`/`204` handling in `app/intelligence/route_guard.py` so rate-limited `adsb.lol` endpoints (`429`/empty `201`) short-circuit cleanly without `JSONDecodeError` log storms or lookup latency stalls.
- See [release notes](docs/releases/v7.7.0.md).

## v7.6.0 — Fix Live Web Push `NotificationDispatcher` Delivery Ack & 5-Second Repeat Spam

- Fixes `NotificationDispatcher.dispatch_to_user()` (`app/v7/channels/dispatcher.py`) and `app/v7/live_bridge.py` so successful `HTTP 201` Web Push deliveries are always recognized (`total_delivered > 0` and `"ok": True`), immediately arming the per-pass deduplication / 10-minute cooldown cache and returning a synthetic `message_id` so `monitor.py` never retries the same aircraft every 5 seconds.
- Upgrades the regression test to run through the real `NotificationDispatcher` instead of a mocked return dict.
- See [release notes](docs/releases/v7.6.0.md).

## v7.5.0 — Apple & Android Web Push Compliance (1 Alert Per Pass, 60s TTL & `renotify: false`)

- Enforces strictly **one** native Web Push notification per aircraft pass in `app/v7/live_bridge.py` (ignoring Telegram's 5-second `editMessageText` live-countdown updates and `passed`/`cancelled` chatter, backed by a 10-minute per-aircraft cooldown).
- Sets short `TTL: 60s` + `Urgency: high` on live flight alerts (preventing stale delayed lock-screen notifications when phones wake up), shortens lock-screen titles for iPhone/Android/Watch, and updates `sw.js` (`v2`) to default `renotify: false` with event `timestamp`.
- See [release notes](docs/releases/v7.5.0.md).

## v7.4.0 — Apple iOS/Safari Web Push `BadWebPushTopic` Fix & Subscription Auto-Disable Protection

- Fixes Apple `web.push.apple.com` rejecting live flight alert (`plane-pass-XXXXXX`, len 17) and daily summary (`pa-summary-YYYY-MM-DD`, len 21) pushes with `HTTP 400 BadWebPushTopic` by omitting the optional `Topic` header on Apple endpoints (while keeping Service Worker `tag` collapsing intact) and enforcing valid base64url length on non-Apple endpoints.
- Prevents HTTP `400` request errors from incrementing `fail_count` or auto-disabling valid user push subscriptions (only `404`/`410` or repeated endpoint/auth failures deactivate a device).
- See [release notes](docs/releases/v7.4.0.md).

## v7.3.0 — Production `storage_guard_v48` Coherent Loader Bridge for Live v7 Web Push Polling

- Fixes `storage_guard_v48._load_active_users_coherent()` (installed at production startup) to merge active v7 Web Push profiles alongside or independently of legacy Telegram users so live 5-second `v4_cycle` monitoring, native overhead Web Push alerts, and `spotted_passes` recording run continuously for every active v7 profile.
- See [release notes](docs/releases/v7.3.0.md).

## v7.2.0 — Full End-to-End Playtest Bug Fixes, Viewport-Fixed Save Feedback & Live v7 Monitor Pipeline Fix

- Fixes bottom-of-page Save buttons appearing unresponsive across `Rarity & Daily AI Summary`, `Locations & Profiles`, `Email & SMTP`, and Admin by introducing a viewport-fixed **`ToastBanner`** (`bottom-right`) + inline per-button saving/saved confirmation badges, browser `HH:MM:SS` time normalization, FastAPI `422` validation message parsing, `try/catch` protection across all async handlers, zero-keystroke-storm Admin search, deep route tab mapping (`/summaries`, `/settings/*`), `/#leaderboard` hash scrolling, Owner bootstrap redirect, and `aria-label` forwarding.
- Fixes `StorageRuntimeV48` & `cadence_guard_v423` so active v7 Web Push profiles are always polled by the live 5-second ADS-B loop (even with zero legacy Telegram users), enforces `excluded_types` under `All Aircraft`, and fixes `SQLiteCollection.count_documents(..., limit=1)` startup crashes.
- See [release notes](docs/releases/v7.2.0.md).

## v7.1.0 — ScrollCraft & Mobile Scrolling Fixes, Per-Profile Plane Alert Selection & Live Web Push Monitor Bridge

- Fixes ScrollCraft runtime mounting (`window.ScrollCraft.mount`), Tailwind v4 CSS layering, desktop sticky/horizontal pan geometry, and mobile Dashboard CSS grid horizontal overflow (`min-w-0`) so both desktop and iPhone/Android viewports scroll smoothly with zero clipping.
- Adds the per-profile **"Which Planes You Want Alerted"** editor directly below Location Selection in `Locations & Profiles` (one-click presets, all 9 canonical aircraft categories with ICAO badges, custom & excluded ICAO chips, altitude/elevation bounds) and wires `app/v7/live_bridge.py` directly into the live ADS-B monitor for real native Web Push alerts and Flight Feed pass recording.
- See [release notes](docs/releases/v7.1.0.md).

## v7.0.0 — Native Android/iPhone Web Push PWA, Unified TypeScript GUI, Daily AI Rarity Summaries, Zero-Port-Forwarding Relay & Combined Admin

- Adds native Android, iPhone (iOS 16.4+ Safari Home Screen PWA), and Desktop push notifications using RFC 8291/8292 W3C Web Push (`app/v7/channels/webpush.py`) with zero Telegram requirement and an interactive **"Help — how do I do this?" / "Guide me through"** browser onboarding modal; Telegram (`@PlaneSpotterXYZBot`) remains available as an opt-in Legacy channel.
- Ships a prebuilt TypeScript + React 19 + Tailwind v4 + Untitled UI PWA (`frontend/` → `app/v7/static_dist/`) featuring the Scrollcraft radar landing page, live **Top Local Hosters Leaderboard**, relational SQLite storage with Argon2id + AES-256-GCM SecretVault, 6-digit email verification, per-user Rarity Engine + local-time Daily AI Summaries, pluggable Resend/SMTP/Brevo/Cloudflare email (with user-selectable own SMTP vs. provided free email), zero-port-forwarding LAN-to-Cloud WebSocket node relay (`0.0.0.0:8000` with `--terminal` & `--browser-setup` and Static DHCP IP guidance), and a supercharged searchable Admin + Combined Legacy Telegram Owner Dashboard.
- See [release notes](docs/releases/v7.0.0.md).

## v6.8.0 — ADSB.lol Cloud-Streamed Route History & Trajectory Branching Oracle

- Adds the ADSB.lol Cloud-Streamed Route History & Trajectory Branching Oracle (`app/route_oracle/`, `app/intelligence/route_oracle_client_v68.py`, `app/intelligence/route_oracle_fallback_v68.py`) with dynamic year-rollover discovery (`globe_history` redirect + `orgs/adsblol/repos`), zero-disk streaming `.tar.aa`/`.tar.ab` ingestion, callsign-keyed leg segmentation with UTC-midnight stitching, and go-around/holding anomaly detection.
- Solves multi-branch route futures across a rolling 7d → 30d → 365d waterfall (callsign-first with O→D corridor fallback), timezone-aware active-flight exclusion, Last Turn Point (`T_last`) holding, live ETA fusion, dynamic ETA-aware timeout, radius-entry override, immediate trajectory-change cancellation, `/next60` curved-path projection, and an automatic community local regional fallback (450 km bbox, 30d / 500 MB default FIFO cap, opt-in up to 365d via `app/settings_cli.py`).
- See [release notes](docs/releases/v6.8.0.md).

## v6.7.0 — Community Telemetry, Terminal Settings CLI, Auto-Update Controls & EULA

- Adds fail-silent instant anonymous community telemetry (`app/telemetry_v67.py`) with zero PII, exponential backoff (`5m -> 24h`), bounded FIFO retry outbox, and 15-minute aggregate summary heartbeats.
- Adds the interactive Terminal Settings CLI (`app/settings_cli.py`, `scripts/plane-alerts-settings.sh`) for telemetry, overnight auto-update interval/enable controls, and Prediction Lab storage caps, plus the `/terms` EULA disclosure command.
- See [release notes](docs/releases/v6.7.0.md).

## v6.6.0 — Deep Engine Weak-Points Audit & Prediction Lab Expansion

- Delivers permanent root-cause fixes across ETA/CPA/trajectory/turn/3D/geo/history, `v35` failover livelock, custom radii, alert lifecycle, airport go-around/analytic rollout CPA, terrain 429/horizon rings, weather, and Next-60.
- Adds `app/prediction_lab_v66.py` with pre-change trajectory mistake attribution, immediate `👎` logging with replay side-clues & 3-strike unhelpful mute, hourly `.ndjson.gz` compaction, oldest-first FIFO storage governing, and repeated-issue clustering.
- See [release notes](docs/releases/v6.6.0.md).

## v6.5.0 — Prediction Lab Triage Bug Fixes & Resilience Update

- Fixes 12 root-cause issues across Sentinel Network failover, v35 ADS-B polling, data freshness/jitter, `alt_baro="ground"`, trajectory CPA/slant/reasons/confidence, airport runway heading recovery / landing-threshold containment / high-QNH negative baro AGL, terrain horizon mask profiles, weather MSL-to-AGL conversion, pending-route confirmation, and camera zero-slant safety.
- See [release notes](docs/releases/v6.5.0.md).

## v6.4.0 — Private AI Ops Bug Fixes Update

- Merges Main Admin's live `/100` Prediction Lab triage queue directly into `/ai-ops`, adds GitHub API diagnostics and Railway background execution fallback, filters routine no-error passes out of `prediction-lab-data` sync, and adds AI legit-issue review with non-blocking same-condition side clues.
- See [release notes](docs/releases/v6.4.0.md).

## v6.3.0 — Private AI Ops v2

- Introduces the data-only `prediction-lab-data` branch, `ALL_KEYS` multi-provider key router, Private AI Ops v2 triage and false-unhelpful investigation, exact + CSPRNG multi-location parallel-geometry replay verification, autonomous execution with daily backups, and the `/ai-ops` dashboard.
- See [release notes](docs/releases/v6.3.0.md).

## v6.2.0 — Bug Fixes Update

- Adds a process-wide Open-Meteo 429 circuit breaker with keyless MET Norway Locationforecast 2.0 + NOAA METAR fallback, deduplicates per-cell weather/cloud fetches, and cuts upper-air Open-Meteo quota usage by >75%.
- See [release notes](docs/releases/v6.2.0.md).

## v6.1.0 — Spotting Intelligence, Seasonal `/next60`, Triage & Railway Storage Update

- Recalibrates deterministic camera exposure, switches external aircraft links to unfiltered `globe.adsb.fi`, adds persistent 360° observer terrain horizon masks, multi-layer cloud + METAR ceiling visibility advisories, Google Contrails API + SAC fallback, free seasonal `/next60` forecasting, deterministic Prediction Lab bug fingerprinting, and tiered low-storage plane-data eviction.
- See [release notes](docs/releases/v6.1.0.md).

## v6.0.1 — Main-Based Live Diagnostic & Verified Prediction Fixes

- Wires live Phase 1 privacy-safe decision diagnostics (`app/worker/diagnostics_runtime_v6.py`), `/stats` and authenticated `/admin/api/v36/diagnostics-v6`, Prediction Lab NDJSON bundle collection, and 5-way Telegram feedback (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`).
- Eliminates 0-runway heliport shadowing via spatial-cell-cached `nearby_runway_airports()`, adds unassisted short-final runway-threshold arrival suppression (`1.0°–6.2°` glidepath, `<= 1,250m` AGL) and runway takeoff-roll `DEPARTURE` detection while protecting genuine passes before runway thresholds.
- Evaluates pass-level `4/3` Earth-curvature terrain LOS on dedicated `90m` Copernicus DEM cache (`clear`, `blocked`, `unknown`) and suppresses single-sample receding cold-start false alerts while preserving `5.3-3d-proximity-age-aware`. See [release notes](docs/releases/v6.0.1.md).

## v6.0.0 — Main-Based Diagnostic, Airport/Arrival, Terrain LOS, and ETA/CPA Release

- Pins current `main` baseline and verified rollback route (`v5.8.8` / community stable `v5.5.3`) while treating inherited Error Museum records as unverified historical context.
- Adds privacy-safe Phase 1 decision diagnostics and 5-way user feedback (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`) with bounded retention and `unknown` coverage handling.
- Adds Phase 2 5-class failure triage (`DATA_FRESHNESS`, `ETA_TRAJECTORY`, `AIRPORT_LOGIC`, `TERRAIN_VISIBILITY`, `NOTIFICATION_LIFECYCLE`).
- Adds Phase 3A explainable runway-threshold airport/arrival detection, Phase 3B curvature-aware terrain line-of-sight visibility (`clear`, `blocked`, `unknown`), and Phase 3C age-aware ETA/CPA attribution and confirmed-pass scoring while preserving `5.3-3d-proximity-age-aware`.
- Adds Phase 4 denominator-explicit release validation metrics. See [release notes](docs/releases/v6.0.0.md).

## v5.8.8 — Prediction and community self-host reliability

- Fixes recurring trajectory-change alert churn, stabilizes provider handoffs, and restores reliable Next 60 history/replay behavior.
- Recovers Prediction Lab backlog without dropping unsynchronized evidence and strengthens terminal-arrival filtering.
- Adds verified community updater state tracking and rollback protection for configuration, installation metadata, setup checkpoints and SQLite data.
- Separates the weekly community installer/platform matrix from normal Railway CI and makes publication require successful exact-commit application CI and community validation.
- See [release notes](docs/releases/v5.8.8.md).

## v5.8.7 — Docker monitoring readiness

The standalone Docker image now checks `/ready`, so a stopped or degraded monitor cannot be reported healthy merely because `/health` responds. Docker Compose and Railway already use `/ready`. See [release notes](docs/releases/v5.8.7.md).

## v5.8.6 — Bounded ADS-B diagnostics

Repeated zero-jump ADS-B rejection warnings are now limited to one per minute with a count of suppressed repeats on the next warning. Other rejection diagnostics and all aircraft decisions remain unchanged. See [release notes](docs/releases/v5.8.6.md).

## v5.8.5 — Mongo maintenance truth testing

Fixed a Motor collection truth-value error that kept background maintenance retrying after the v5.8.4 migration fix. The same SQLite-marker check is now safe during storage shutdown, local-backend switching and backend labeling. See [release notes](docs/releases/v5.8.5.md).

## v5.8.4 — Storage maintenance recovery

Background maintenance no longer re-enters the retired Prediction Lab Mongo exporter after persistent-volume telemetry becomes authoritative. This removes a recurring maintenance retry while preserving the legacy migration when retirement has not been established and the separate SQLite path. Live prediction and alert behavior are unchanged. See [release notes](docs/releases/v5.8.4.md).

## v5.8.3 — Dead workflow cleanup

The Vercel workflow runtime now has one unambiguous active module: `vercel_runtime/plane_workflows.py`. The active v3.3 workflow implementation previously lived beside an obsolete v3.2 implementation under the temporary-looking `plane_workflows_fixed.py` name.

- The exact active v3.3 workflow implementation now owns the stable `plane_workflows.py` filename.
- Vercel ingress imports the canonical module and `pyproject.toml` registers `plane_workflows:wf` as the workflow entrypoint.
- The retired v3.2 workflow implementation and the misleading `plane_workflows_fixed.py` filename are removed.
- Vercel latency regressions now test the canonical workflow together with `plane_runtime_support.py` instead of depending on both old and new workflow files.
- Architecture coverage prevents `plane_workflows_fixed` references from returning and verifies the canonical workflow remains on the `planev33` durable namespace rather than the retired `planev32` graph.

This is an architecture/maintenance release. Railway runtime configuration, dependencies, storage schema, providers, installer behavior and the deterministic prediction/alert path are unchanged. The prediction version remains `5.3-3d-proximity-age-aware`. Full community platform validation remains part of the weekly community release process.

## Real-time architecture

The alert-critical path is deliberately ordered by priority:

```text
ADS-B ingestion
  -> freshness / canonical observation
  -> deterministic trajectory
  -> horizontal CPA + uncertainty-aware 3D CPA / ETA / confidence
  -> cached background destination resolution
  -> deterministic destination/path conflict check
  -> qualification / cancellation lifecycle
  -> Telegram delivery
```

Destination-provider calls never block the five-second monitoring loop. Provider metadata supplies intended airport information; deterministic live geometry decides whether that destination is compatible with a genuine observer pass. Historical route samples and airport/runway inference remain supporting evidence for Prediction Lab, analytics and diagnostics rather than live alert authorities.

Non-critical persistence, photography enrichment, historical learning and Prediction Lab evidence are isolated from the five-second monitoring path. A slow provider, database query, filesystem write or analytical service must not unnecessarily delay live aircraft evaluation.

## Prediction behavior

Plane Alerts continuously recalculates aircraft motion from fresh observations and bounded history. The production stack includes:

- current distance and horizontal CPA,
- altitude-aware 3D relevance when altitude evidence is trustworthy,
- ETA/time-to-CPA with provider-reported position age,
- confidence and uncertainty handling,
- cached destination intent from public route providers,
- deterministic airport-before-observer and destination/path-conflict validation,
- cancellation latching and fresh direct-presence recovery,
- observed-pass semantics that do not treat a projected close pass as ground truth.

Missing or stale ADS-B coverage is handled explicitly; missing data is not proof that a prediction succeeded or failed.

## Next 60 Minutes

`/next60` prefers fresh live deterministic approach state. Historical candidates are derived from bounded route history. The 30–60 minute horizon remains shadow-only and cannot override live CPA.

Each visible aircraft can be opened in Flightradar24 from Telegram. Callsigns are used for direct live-flight links where available; Plane Alerts does not fabricate Flightradar24 flight IDs.

## Photography and spotting guidance

Plane Alerts provides deterministic spotting guidance for camera settings, framing, sun position, atmospheric conditions, upper-air conditions, contrail probability and shooting-window timing. Optional external enrichment must not control trajectory, CPA, ETA, confidence, qualification, cancellation or alert timing.

## Telegram commands

Core user commands include:

```text
/start        Initial setup
/profiles     Manage alert profiles
/status       Show monitoring status
/next60       Next 60 Minutes forecast
/forecast     Alias for /next60
/location     Set monitoring / shooting location
/preferences  Edit the active alert profile
/camera       Set camera body
/lens         Set aircraft lens
/photo        Get live shooting guidance
/conditions   Show weather / sun / haze conditions
/spotting     Open Spotting Mode
/help         Show help
```

Profile and setup flows include explicit navigation and recovery behavior so stale or interrupted Telegram callbacks do not trap users.

## Storage and Prediction Lab

MongoDB remains durable application persistence for users, Telegram identity, locations, profiles, preferences and bounded configuration/state. High-volume route history, notification lifecycle telemetry and Prediction Lab evidence use bounded persistent-volume storage.

Prediction Lab evidence is synchronized through the authenticated bounded HTTP bridge and is acknowledged for deletion only after the exact bytes have been validated and pushed to the repository evidence branch. Invalid or sensitive evidence is preserved rather than silently discarded.

## Self-hosting

See [`docs/self-hosting.md`](docs/self-hosting.md) for supported installation, configuration, database, update and rollback procedures.

At minimum, self-hosting requires a Telegram bot token and persistent storage. Public ADS-B providers are supported, and an optional local readsb/dump1090/ultrafeeder receiver can be configured through `LOCAL_ADSB_URL`.

Typical Docker Compose flow:

```bash
cp .env.example .env
# edit TELEGRAM_BOT_TOKEN and any optional provider settings
docker compose build plane-alerts
docker compose run --rm plane-alerts planealerts doctor --offline
docker compose up -d
```

Never commit `.env` or expose provider credentials in logs or issue reports.

## Testing and release safety

Production CI compiles the application, rebuilds and verifies airport reference data, runs the full pytest suite, replays Error Museum/provider/arrival/storage regressions, runs deterministic performance checks and validates dependency consistency. Production deployment uses the exact successful current `main` commit.

Hosted releases and community/self-host stable releases are verified through automated CI, while Windows ARM64, Linux ARM64, Raspberry Pi, installer, updater and rollback matrices are validated by the Community Release workflow.

## Documentation

- [`CHANGELOG.md`](CHANGELOG.md) — release summary
- [`docs/releases/`](docs/releases/) — version-specific release notes
- [`docs/self-hosting.md`](docs/self-hosting.md) — installation, upgrade and rollback
- [`docs/prediction-lab-pipeline.md`](docs/prediction-lab-pipeline.md) — evidence pipeline
- [`docs/error_museum/`](docs/error_museum/) — reproducible prediction regressions

## Security and privacy

Do not expose Telegram tokens, MongoDB credentials, provider keys, admin passwords, webhook secrets or exact private observer coordinates. Admin APIs fail closed when `ADMIN_PASSWORD` is blank. Runtime AI is optional and never controls physical alert decisions.

## License

Plane Alerts is licensed under the MIT License. See [`LICENSE`](LICENSE).
