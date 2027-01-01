# Changelog

Plane Alerts uses separate production releases. Detailed notes live under `docs/releases/`.

## v9.8.1 — The Check Shows Up

- **The captcha shows up at once:** Cloudflare's check at sign-in did not appear in the browser, and only after 15 seconds Google's check took its place. It now appears right away.

## v9.8.0 — Take It Back

- **Take a video back:** The Videos tab has an Unpublish button. The video becomes private on YouTube, and one press makes it public again. YouTube has to be connected once more for this.
- **Subscribers:** The Videos tab shows how many people follow the channel, refreshed every few minutes.
- **Why a video was rejected:** Rejecting asks what should be better and keeps the answer.
- **Here today:** The admin page counts everybody who used the site since midnight in the administrator's time zone. Before, it counted sign-ins of the last 24 hours and went down during the day.
- **Limits accept 0:** 0 now means no limit for users, profiles, devices and stations, and numbers above 100 work. Before, the server turned a 0 into its own standard.
- **Small messages stay small:** The short message after saving can no longer be stretched over the screen by some browsers.

## v9.7.0 — Clear Terms

- **Legal and contact pages:** Privacy, terms, cookies, KVKK, deleting your data and contact have pages of their own, linked at the bottom of the front page and when signing up.
- **A second check at sign-in:** Where Cloudflare's captcha does not load or does not pass, Google reCAPTCHA takes over by itself, if its keys are set.
- **Readable in dark mode:** Messages on the sign-in page no longer show white text on a light box.
- **Deleted means deleted:** Deleting an account also removes the name and address from the mail log and the admin log.
- **Rules for browsers:** Every answer of the server now says that file types must not be guessed and that its pages must not be shown inside other websites.
- **Flight recorder:** A server can keep the flight data it receives anyway, for checking arrival times against real flights. It is off unless `FLIGHT_RECORD_DIR` is set, and asks no data source anything.

## v9.6.0 — The Right Plane

- **The right plane:** A flight whose aircraft is not known yet no longer opens the aircraft that flew it on an earlier day on adsb.fi and adsb.lol, and an aircraft no longer opens its earlier flight on Flightradar24.
- **Captcha:** The check before signing in is always visible. Where it does not load, the page says so and offers to try again.
- **Icon:** The icon has its own address, `/icon`, and shows in the tab of browsers that need a PNG.
- **No AI Ops at night:** The server no longer starts the old AI triage by itself.
- **Next 60 mistake log:** A plane that lands inside the circle counts as one that came.

## v9.5.0 — A calmer Next 60

- **Next 60, calmer times:** The expected time of a flight that is still far away no longer goes back and forth from minute to minute. Every new estimate is joined with the ones before. Close by, the newest position still counts at once.
- **Next 60, no more gaps:** A flight that is turning, or that nobody receives for a moment, stays on the list until it is known to go elsewhere.
- **Checked on recorded traffic:** In three replays of 25 minutes, jumps of more than two minutes fell from 6.1 to 2.9 % of all steps, and rows that vanished and came back from 58 to 19. As many flights came true as before, and the times are about as exact.
- **Videos:** Two loops that start at the same moment no longer send the same upload together.

## v9.4.0 — Videos for the Channel

- **Videos:** The owner's admin page has a new tab. Connect a YouTube channel with one button, watch and approve videos, and they are published by themselves, one a day. Nothing is uploaded without an approval, and never twice. The tab is off on home servers unless `V7_VIDEOS=on` is set.

## v9.3.0 — It Gets Up Again by Itself

- **Recovery:** A part of the server that stops or hangs is started again by itself, without restarting the rest. After five failures in half an hour it stops trying and the owner is told. A server that is completely frozen is restarted by the system.
- **Uptime:** A new admin page shows how long the server was up, every outage with its cause, and memory, processor, answer times and more for up to 90 days.
- **When the server is away:** The page says so instead of failing, shows the last known flights with their age, tells whether it is your own connection, and comes back by itself.
- **Next 60 checks itself:** The server compares its lists with what really flew past and writes every mistake to the Prediction Lab.

## v9.2.0 — The Website at Cloudflare, and Pages That Know at Once

- **Website on Cloudflare:** The official site can be served by Cloudflare Pages while the server at home only answers questions. Pages arrive from a place near the visitor. Home servers keep one address and need nothing.
- **Live page:** An open page is told at once when something changed, instead of asking every 30 seconds. Without that line it asks as before.
- **Captcha:** Sign-in, sign-up and "forgot password" can be protected with Cloudflare Turnstile. It is off unless both keys are set.
- **Personal answers** are marked so that no cache may keep them, and only the site's own address can use a sign-in.

## v9.1.0 — One Picture of the World, Your Own Keys, and Requests

- **Requests:** What users ask for reaches the owner on one page, with approve, decline, reminders and an archive. The user gets one email and one notification.
- **API keys:** Up to three keys for each account, with their use today and a way to ask for higher limits. The public API still works without a key.
- **Your own keys:** Keys for OpenSky, adsb.lol, Gemini, OpenRouter, Groq and Mistral under "Advanced settings", with your own interval. They are stored encrypted and used only for you.
- **One picture of the world:** With an OpenSky account the server takes one picture for everybody every 90 seconds. It answers the public API and shows early which aircraft could come to whom; exact positions still come from adsb.fi.
- **Use my receiver:** A home server with an ADS-B receiver shows this choice on each profile.
- **Front page:** The buttons above the station list are gone, they only sorted.

## v9.0.0 — A First Sign-in That Works on Every Phone, and One Look for Every Email

- **Home Screen First (`frontend/src/app/Onboarding.tsx`, `homescreen.ts`, `HomeScreen.tsx`):** Setup starts with drawn steps for the detected phone and browser. On an iPhone or iPad, going on without the Home Screen takes a second yes, because no alerts arrive there. Android can install with one button where the browser offers it. A computer shows a QR code.
- **Every Upcoming Flight Once (`frontend/src/app/Overview.tsx`, `app/bot/next60.py`):** The time buttons no longer overlap, and an aircraft without a known callsign is not listed twice.
- **One Email Design (`app/v7/email/layout.py`):** Daily summary, codes and test emails share one white and black layout with dark mode. A code is never in the subject, so a locked phone does not show it.
- **Old Pages Replaced (`app/bot/next60_web.py`, `app/front_door.py`, `app/admin/routes.py`):** Next 60 inside Telegram and the page for a full server are new. `/admin` leads to the admin pages of the website; its API is unchanged.
- **Installer (`scripts/community_installer_v55.py`):** Shorter questions in plain words. Details: `docs/releases/v9.0.0.md`.

## v8.8.0 — Ready for Many Users

- **Security fixes. Please update soon.**
- **Alerts That Do Not Wait (`app/worker/lookout.py`, `app/worker/v36.py`, `app/worker/alert_delivery.py`):** Flight data is fetched in the background, every person is matched separately, and failed messages are tried again until the aircraft has passed. With 100 users in 30 places the slowest rounds fall from 62 s to 0.3 s.
- **No Alerts for Aircraft on the Ground (`app/worker/monitor.py`, `app/intelligence/prediction_v46.py`):** Parked, taxiing and rolling aircraft are not announced; after take-off they are.
- **Next 60 Lists Fewer Flights That Do Not Come (`app/intelligence/next60_likelihood.py`, `app/intelligence/next60_engine_v61.py`):** 68% of the listed flights came on recorded traffic, 64% before, and a forecast takes a third of the time.
- **iPad Windows, Late Notifications and Written Rules (`frontend/`, `app/v7/ai_profile_builder.py`):** Windows show all of their text in Safari 18, a notification opened late no longer counts down from the start, and "Describe it in words" can change a saved profile.
- **Accounts, Storage and Memory (`app/v7/`, `app/storage_space.py`, `app/spare_memory.py`):** Emails for codes come first, saving goes on after a full disk, and memory has limits.
- **Safer Updates (`scripts/community_installer_v55.py`, `docker-compose.yml`):** The updater survives power cuts and goes back without internet. Docker users: save the accounts first, see the notes. Details: `docs/releases/v8.8.0.md`.

## v8.7.0 — New Web Interface, Forecasts from Recorded Traffic & Estimated Paths

- **New Web Interface (`frontend/`, `app/v7/static_dist/`):** New landing page, sign-in, three-step setup, dashboard, admin and live API page (`/developers`) in black and white with light and dark mode, and a new logo.
- **Forecasts Follow Recorded Traffic (`app/intelligence/traffic_flow.py`, `app/intelligence/route_point_index.py`, `app/worker/monitor.py`):** Turns are foreseen from how earlier flights continued. On recorded flights 83% of announced passes really happened, up from 43%, and 73% of real passes were announced, up from 33%.
- **Better Next 60 Times (`app/intelligence/next60_engine_v61.py`, `app/intelligence/flight_positions.py`):** The middle time error falls from 7.7 to 3.1 minutes.
- **Tracker Warning and Estimated Path (`app/intelligence/estimated_path.py`, `app/v7/user_routes.py`):** Tracker links of Next 60 flights first say that the flight may not be in the air and offer its estimated path on a map.
- **Light and Weather in Flight Details (`app/intelligence/pass_sky.py`):** For example "After sunset" and "Rain". Details: `docs/releases/v8.7.0.md`.

## v8.6.0 — Believable Next 60, Better Arrival Times & Clean Restarts

- **Next 60 Lists Flights That Really Come (`app/intelligence/pass_likelihood.py`, `app/intelligence/next60_engine_v61.py`, `app/bot/next60.py`, `app/route_oracle/oracle_engine.py`):** Rows are rated by how often a flight came and by what similar flights did in the last three hours. Flights that already passed, fly away or are too far to arrive are removed. On recorded traffic 63% of listed flights came within the hour, up from 18%, with more real passes listed.
- **Better Arrival Times for Climbing and Descending Aircraft (`app/intelligence/trajectory.py`, `app/intelligence/midpoint_scale_v53.py`):** The projection follows how real speed changes with height. The middle error drops by about a quarter from 2 to 7 minutes out.
- **Clean Restarts (`app/task_shutdown.py`, `app/main.py`, `app/intelligence/route_oracle_client_v68.py`):** A stop signal during a route check is no longer lost, so the server stops in seconds instead of being killed after 90.
- **Privacy and Wording (`app/v7/public_api_v1.py`, `frontend/`):** Coordinate examples are `0, 0`, and the web interface drops technical sales text. Details: `docs/releases/v8.6.0.md`.

## v8.5.0 — Alert Reliability, Account Privacy & Patched Dependencies

- **One Bad Profile No Longer Stops Everyone's Alerts (`app/v7/profile_rules.py`, `app/v7/live_bridge.py`, `app/v7/user_routes.py`):** Malformed profile `rules` are refused with `422`, and a stored bad row skips only that user. A failed database read keeps the last good user list.
- **Much Less Work Per Alert and Per `/next60` Request (`app/local_database_v55.py`, `app/intelligence/route_point_index.py`, `app/v7/public_api_v1.py`):** Records are found by key instead of decoding the whole collection, stored tracks are kept in a compact in-memory index, and public forecasts for the same place share one result for 30 seconds.
- **Account and API Hardening (`app/v7/auth_routes.py`, `app/v7/security.py`, `app/v7/node_routes.py`):** Password reset gives the same answer for known and unknown addresses, forwarding headers count only when a proxy sent them, and pairing codes allow 10 tries in 15 minutes.
- **Correct Summaries, Passes and Labels (`app/v7/daily_summary.py`, `app/v7/rarity.py`, `app/aircraft/categories.py`):** Undelivered daily summaries are retried, a pass is stored once, and ordinary airliners are no longer labelled VIP or Cargo.
- **Patched Dependencies (`requirements.lock`):** Updates FastAPI, Starlette, Pillow, cryptography, PyMongo and eight other packages with published security advisories. Details: `docs/releases/v8.5.0.md`.

## v8.4.0 — Prediction Lab Fixes: `/next60` Shadow Link Guard, Route-Guard Backoff & Audit Timeout Hardening

- **Prevent Cross-Continent `adsb.fi` Links on Shadow `/next60` Rows (`app/bot/next60.py`, `tests/test_v84_prediction_lab_fixes.py`):** `_tracker_url()` now suppresses `?find_callsign=` links for historical/seasonal/cadence shadow forecasts (`history`, `seasonal_pattern`, `route_oracle_cadence`) that lack a verified 6-hex `icao24`, preventing recycled/colliding callsigns from jumping Turkey observers to active US flights.
- **Route-Guard Backoff & Audit Timeout Hardening (`app/intelligence/route_guard.py`, `app/prediction_lab_audit.py`):** Raised `adsb.lol` / `adsb.lol-single` default cooldown on `429/503` and `201/204/empty_body` from `180 s` to `600 s`, and raised `audit_work` timeout from `3.0 s` to `10.0 s` to eliminate recurring `optional_enrichment_failed kind=outcome TimeoutError` errors during SQLite flushing. Details: `docs/releases/v8.4.0.md`.

## v8.3.0 — Eliminate False v7 `delivery_failure` Storms & Harden Telemetry Timeouts

- **Eliminate False `ALERT_TELEGRAM_DELIVERY_FAILED` Storms (`app/worker/notifications.py`, `app/v7/live_bridge.py`, `app/worker/monitor.py`, `tests/test_v83_delivery_and_telemetry.py`):** Added async-safe `ContextVar` suppression classification (`poor_conditions`, `no_active_channel`, `non_live_stage`) plus a bounded `_suppressed_push_keys` cooldown cache so synthetic v7 web users without an active push channel or under poor-conditions suppression no longer trigger `4,024` false `delivery_failure` diagnostics or 5-second retry loops, while preserving `delivery_failure` for real transport errors (`total_failed > 0`).
- **Decoupled Notification Telemetry Timeouts (`app/worker/notification_telemetry.py`):** Raised `_WORK_TIMEOUT_S` from `4.0 s` to `10.0 s` and isolated `auxiliary()` (`_photo_snapshot`) behind its own non-fatal `6.0 s` timeout so brief SQLite contention or slow snapshots never drop core notification telemetry writes. Details: `docs/releases/v8.3.0.md`.

## v8.2.0 — Complete Jules & Gemini CLI Obsidian UI Rebuild, Animated CLI Hero & Setup Guide Replay

- **Complete UI Rebuild & Animations (`frontend/src/pages/landing-page.tsx`, `frontend/src/styles/app.css`, `frontend/src/pages/dashboard-page.tsx`, `frontend/src/pages/auth-page.tsx`):** Rebuilt the Landing Page and unified the Dashboard/Auth surfaces in the precision Google Jules & Gemini CLI obsidian/violet/cyan aesthetic (human-authored `@untitledui/icons` + `react-aria-components`), adding an animated live CLI terminal hero, gradient headline, scanning radar glow, copyable Public API v1 `curl` block (with HTTP fallback), and smooth GPU-composited horizontal ScrollCraft panning.
- **Setup Guide Replay:** Added a visible **Setup Guide** button in the Dashboard header so any user can launch the animated word-by-word Onboarding Wizard anytime. Details: `docs/releases/v8.2.0.md`.

## v8.1.0 — Turn-Stability & Terminal Commitment-Horizon Gating (80-Airport Turning-Alert Fix)

- **Eliminate Premature Turning-Alert Cancellations (`app/intelligence/lifecycle.py`, `app/worker/monitor.py`, `tests/test_turning_arrival_v81_fixes.py`):** Added an active-turn stability gate (`|turn_rate_deg_s| >= 0.45°/s` outside `alert_radius_km`) and terminal commitment-horizon gates (`ETA <= 150 s` for descending arrivals `vr <= -2.0 m/s`; `ETA <= 120 s` for climbing departures `vr >= +2.5 m/s`) in `resolve_initial_alert_confirmation()`. Verified across 80+ randomized real commercial airports (reducing false cancellations from **54/80 → 0/80**, while keeping **20/20** genuine straight-in passes alerting with ~137 s lead time and immediate in-radius bypass).
- **Accurate Prediction Lab Attribution (`app/prediction_lab_v66.py`):** Fixed `attribute_pre_change_mistake()` so climbing departure turns (e.g., `THY38H`) are tagged `departure_turn_during_climb`, descending STAR turns before radius (`route_suppressed=False`, e.g., `FDB3VG`) are tagged `star_arrival_turn_before_radius`, and actual route vetoes are tagged `route_veto_late_arrival` instead of lumping everything under `arrival_turn_late_detection`. Details: `docs/releases/v8.1.0.md`.

## v8.0.0 — Master Plan Flagship Release: Cancellation-Safe SQLite Transactions & Full Smart Spotting Suite

- **Cancellation-Safe SQLite Transactions (`app/local_database_v55.py`, `tests/test_v80_release.py`):** Added a thread-level `RLock` inside `SQLiteDatabase._run()` plus `_begin_immediate_sync()` / `_rollback_if_active_sync()` guards and explicit TTL purge commits, permanently eliminating live `OperationalError: cannot start a transaction within a transaction` errors surfaced during `notification_telemetry` `asyncio.wait_for` cancellations.
- **Flagship v8 Platform Milestone:** Ships the complete master-plan suite (Jules/Gemini CLI UI theme, smooth ScrollCraft horizontal rail, animated onboarding + Leaflet dark map, airline-on-plane exclusions, solar+cloud visibility modes, AI natural-language Profile Builder, Smart `r = 15 km` location mode, and Public No-Auth API `/api/v1/*`). Details: `docs/releases/v8.0.0.md`.

## v7.9.0 — Core Bug Fixes, Smart Alerting Engines, AI Profile Builder, Smart 15 km Location & Public API v1

- **Critical Live & Data Bug Fixes (`app/intelligence/terrain_visibility_v6.py`, `app/bot/next60.py`, `app/v7/user_routes.py`, `app/v7/node_routes.py`):** Fixed the `NameError: name 'time' is not defined` cache-read crash in `terrain_visibility_v6.py`, fixed Next 60 passed-plane pruning across Web and Telegram (including automatic Telegram message pruning as flights pass), added live `max_age_minutes` feed expiration on `/api/v7/me/passes`, and aggregated main-server `spotted_passes` into `/api/v7/leaderboard` rare catch totals.
- **Smart Alerting, AI Profile Compiler, Smart `r = 15 km` Location & Public API v1 (`app/aircraft/filtering.py`, `app/aircraft/airframe_age.py`, `app/intelligence/solar_conditions.py`, `app/v7/ai_profile_builder.py`, `app/v7/smart_location.py`, `app/v7/public_api_v1.py`, `app/v7/migrations/004_onboarding_smart_profiles.sql`):** Added per-aircraft airline exclusions, deterministic custom predicate rules (including cached airframe age checks), local NOAA solar + cloud poor-visibility suppress/warn controls, AI natural-language profile drafting with clarification & honest refusal, Smart `r = 15 km` corridor threat checking, onboarding state & Prediction Lab setting-request persistence, and a generous no-auth per-IP rate-limited `/api/v1/*` Public API. Details: `docs/releases/v7.9.0.md`.

## v7.8.0 — Prediction Lab Fix: Eliminate Live `v35` Provider Starvation & Sentinel Contention

- **Live `v35` vs. Shadow Sentinel Provider Pacing & Contention Fix (`app/aircraft/providers.py`, `app/sentinel_network.py`, `app/worker/v35.py`, `tests/test_prediction_lab_v78_fixes.py`):** Added `AircraftDataProvider.time_until_ready_s()`, updated shadow-only `sentinel_network` to deprioritize providers pinned as sticky by active live `v35` user regions and re-check `can_request_now()` immediately before each query, and updated `v35.SharedRegionPoller.poll()` to briefly await a healthy closed-circuit provider's remaining `_min_interval` (`<= 2.1s`) instead of dropping out to stale `v35_region_continuity` data (`909`/24h) or emitting `adsb_no_provider_available` (`128`/24h). Details: `docs/releases/v7.8.0.md`.

## v7.7.0 — Interactive Push Plane Info Drawer, Next 60 in Flight Feed, FR24 App / ADSB.fi / ADSB.lol Links & Prediction Lab Fixes

- **Clickable Push Notifications & Plane Info Drawer (`app/v7/live_bridge.py`, `frontend/public/sw.js`, `app/v7/user_routes.py`, `frontend/src/components/application/plane-info-drawer.tsx`, `app/bot/flight_links.py`):** Live Web Push notifications now deep-link straight into the **Plane Info Drawer** (`/app?plane=1&pass_id=...&icao=...&callsign=...`) backed by `GET /api/v7/me/plane-info`, featuring a distinct amber/yellow **Open in Flightradar24** button (with FR24 radar icon + external arrow, opening the Flightradar24 mobile app via Universal Link) alongside **ADSB.fi** and **ADSB.lol** web tracking buttons.
- **Next 60 Minutes in Flight Feed & Per-Plane Info Buttons (`app/v7/user_routes.py`, `app/intelligence/next60_engine_v61.py`, `frontend/src/pages/dashboard-page.tsx`):** Added `GET /api/v7/me/next60` and the **Next 60 Minutes** forecast card (`All`, `0–15m`, `15–30m`, `30–60m`) directly on the Flight Feed page, with a **Plane Info** button next to every Next 60 and Recent Spotted Pass plane box.
- **v7 Observer Elevation Persistence & 3D Terrain LOS (`app/v7/migrations/003_profile_observer_elevation.sql`, `app/v7/live_bridge.py`, `app/v7/user_routes.py`, `app/intelligence/elevation_v51.py`):** Persisted resolved terrain `elevation_m` on v7 `user_profiles` (with coordinate guard and automatic reset on location change) and exposed it in `load_active_v7_monitor_users()`, eliminating 100% `TERRAIN_UNKNOWN_OBSERVER_ELEVATION` (`10,154/10,154` live records) and enabling full 3D CPA & terrain line-of-sight horizon masking for all v7 Web Push users.
- **Multi-Pass Encounter State Reset (`app/worker/monitor.py`):** Reset `observed_closest_km` and `stable_previous_cpa` when transitioning out of a prior terminal (`passed`/`cancelled`) encounter so circling, calibration, or turnaround aircraft within 30 minutes never inherit stale prior-pass minimums or falsely finalize a new pass.
- **Route-Guard Per-Source Cooldown & Empty-Body 201 Guard (`app/intelligence/route_guard.py`):** Added bounded per-source cooldowns (respecting `Retry-After`) and clean empty-body `201`/`204` handling in `DestinationResolver` so HTTP `429`/`503` or empty-body `201` responses from `adsb.lol` never trigger repeated `JSONDecodeError` hammering or stall `adsbdb` resolution. Details: `docs/releases/v7.7.0.md`.

## v7.6.0 — Fix Live Web Push `NotificationDispatcher` Delivery Ack & 5-Second Repeat Spam

- **Fix Web Push Deduplication Return-Contract Mismatch (`app/v7/channels/dispatcher.py`, `app/v7/live_bridge.py`, `tests/test_v7_full_ui_and_api_regressions.py`):** Added `"ok": total_delivered > 0` to `NotificationDispatcher.dispatch_to_user()` and checked `total_delivered > 0 or ok` in `app/v7/live_bridge.py` so successful `HTTP 201` Web Push deliveries always populate the per-pass deduplication / 10-minute cooldown cache and return a synthetic `message_id` (eliminating 5-second retry spam while an aircraft is inside radius). Upgraded the regression test to exercise the real `NotificationDispatcher`. Details: `docs/releases/v7.6.0.md`.

## v7.5.0 — Apple & Android Web Push Compliance (1 Alert Per Pass, 60s TTL & `renotify: false`)

- **Strict 1-Push-Per-Pass & Apple/Android Web Push Compliance (`app/v7/live_bridge.py`, `app/v7/channels/base.py`, `frontend/public/sw.js`):** Stopped forwarding Telegram 5-second live-countdown edits (`message_id is not None`) and `passed`/`cancelled` stages as separate Web Push alerts, added a 10-minute per-aircraft `(user_id, icao_hex)` push cooldown, reduced live flight alert `TTL` to `60s` with `Urgency: high` so phones never receive stale delayed passes, shortened lock-screen titles, and updated `sw.js` (`plane-alerts-v7-shell-v2`) to default `renotify: false` with event `timestamp`. Details: `docs/releases/v7.5.0.md`.

## v7.4.0 — Apple iOS/Safari Web Push `BadWebPushTopic` Fix & Subscription Auto-Disable Protection

- **Apple Web Push `Topic` Fix & HTTP 400 Protection (`app/v7/channels/webpush.py`, `tests/test_v7_full_ui_and_api_regressions.py`):** Omitted the optional HTTP `Topic` header on `push.apple.com` endpoints (eliminating `HTTP 400 BadWebPushTopic` on `len % 4 == 1` tags such as `plane-pass-XXXXXX` and `pa-summary-YYYY-MM-DD` while preserving client-side `sw.js` `tag` collapsing), enforced valid base64url length on non-Apple endpoints, and stopped HTTP `400` errors from auto-deactivating valid push subscriptions. Details: `docs/releases/v7.4.0.md`.

## v7.3.0 — Production `storage_guard_v48` Coherent Loader Bridge for Live v7 Web Push Polling

- **Coherent Loader v7 Merge (`app/worker/storage_guard_v48.py`, `tests/test_v7_full_ui_and_api_regressions.py`):** Merged `load_active_v7_monitor_users()` inside `_load_active_users_coherent()` (the runtime hook installed by `install_storage_guard_v48()` on startup) even when zero legacy Telegram users exist, ensuring every active v7 Web Push profile is actively polled in live 5-second `v4_cycle` passes. Details: `docs/releases/v7.3.0.md`.

## v7.2.0 — Full End-to-End Playtest Bug Fixes, Viewport-Fixed Save Feedback & Live v7 Monitor Pipeline Fix

- **Viewport-Fixed Toasts & Instant Per-Button Save Feedback (`frontend/src/components/base/ui-primitives.tsx`, `frontend/src/pages/dashboard-page.tsx`, `frontend/src/pages/admin-page.tsx`, `frontend/src/components/application/push-guide-modal.tsx`):** Replaced off-screen top-of-page toast bars with a fixed bottom-right `ToastBanner` (with proper timeout cleanup), added per-button loading/inline `"Saved"` badges beside `Save Daily Schedule`, `Save Rarity Rules`, `Save Plane Alerts`, and `Save Encrypted Email Provider`, added inline feedback inside `<dialog>` modals, added `Use Browser TZ` + IANA timezone suggestions + `novelty_window_days` slider, and switched Dashboard/Admin loaders to `Promise.allSettled`.
- **Live v7 Web Push Monitor Pipeline & SQLite Startup Fix (`app/storage_runtime_v48.py`, `app/worker/cadence_guard_v423.py`, `app/v7/live_bridge.py`, `app/aircraft/filtering.py`, `app/worker/notifications.py`, `app/local_database_v55.py`):** Merged `load_active_v7_monitor_users()` into `StorageRuntimeV48._load_active_users()` and `cadence_guard_v423._get_active_users_batched()` (even with zero legacy Telegram users) with immediate cache invalidation on v7 edits, enforced `excluded_types` under `All Aircraft`, guarded fallback notifications for synthetic v7 IDs, and added `limit` support to `SQLiteCollection.count_documents()`.
- **API, Routing, Validation & Admin Performance Fixes (`frontend/src/utils/api-client.ts`, `frontend/src/pages/auth-page.tsx`, `frontend/src/pages/landing-page.tsx`, `app/v7/user_routes.py`, `app/v7/admin_routes.py`):** Normalized `HH:MM:SS` → `HH:MM`, formatted FastAPI `422` error arrays cleanly, wrapped all 22+ async handlers in `try/catch`, eliminated the Admin search keystroke API flood, fixed `/summaries` & `/settings/*` deep routes, `/#leaderboard` hash scrolling, Owner bootstrap redirect race, dynamic version badges, and `Button` `aria-label` forwarding. Details: `docs/releases/v7.2.0.md`.

## v7.1.0 — ScrollCraft & Mobile Scrolling Fixes, Per-Profile Plane Alert Selection & Live Web Push Monitor Bridge

- **Fixed ScrollCraft & Responsive Scrolling GUIs (`frontend/src/pages/landing-page.tsx`, `frontend/src/styles/app.css`, `frontend/src/pages/dashboard-page.tsx`):** Fixed ScrollCraft runtime mount (`window.ScrollCraft.mount`), layered `scrollcraft.css` cleanly inside Tailwind v4 `@layer base`, offset desktop sticky stages cleanly below the 64px header (`calc(100svh - 64px)`), widened Act 2's horizontal capability rail to a full-bleed 6-card pan on desktop with touch-swipe + arrow controls on mobile, throttled radar rAF state updates, and added `min-w-0` to Dashboard grid columns to eliminate mobile horizontal page overflow.
- **Per-Profile "Which Planes You Want Alerted" Editor (`frontend/src/pages/dashboard-page.tsx`, `app/v7/user_routes.py`):** Added a full aircraft filter card directly below Location Selection in `Locations & Profiles` featuring one-click presets, all 9 canonical aircraft categories with sample ICAO badges (`category_catalog`), custom ICAO type chips, excluded/muted types, altitude & sky-elevation bounds, and per-profile alerts toggle.
- **Live Monitor Bridge for v7 Native Web Push Profiles (`app/v7/live_bridge.py`, `app/worker/monitor.py`, `app/worker/notifications.py`):** Wired active v7 profiles directly into the live deterministic 3D CPA & Route Oracle monitor loop honoring per-profile categories, custom ICAO types, excluded types (even under `All Aircraft`), and altitude/elevation bounds while recording live passes into `spotted_passes`. Details: `docs/releases/v7.1.0.md`.

## v7.0.0 — Native Android/iPhone Web Push PWA, Unified TypeScript GUI, Daily AI Rarity Summaries, Zero-Port-Forwarding Relay & Combined Admin

- **Native Android, iPhone & Desktop Push Notifications Without Telegram (`app/v7/channels/`, `app/v7/push_routes.py`, `frontend/public/sw.js`):** Pure-cryptography RFC 8291 (`aes128gcm`) + RFC 8292 (VAPID ES256) W3C Web Push PWA with zero paid push vendors, interactive **"Help — how do I do this?" / "Guide me through"** native `<dialog>` browser setup modal (Safari/Chrome/Google iOS, Android, Desktop), and Telegram (`@PlaneSpotterXYZBot`) cleanly demoted to an opt-in Legacy channel via `NotificationDispatcher`.
- **Unified TypeScript + React 19 + Tailwind v4 + Untitled UI GUI & Scrollcraft Landing (`frontend/`, `app/v7/static_dist/`, `app/v7/frontend_routes.py`):** Prebuilt SPA (zero Node.js required at community runtime) featuring the Scrollcraft (`nateherkai/scroll-craft`) scroll-synced radar CPA landing page, live **Top Local Hosters Leaderboard** (`GET /api/v7/leaderboard`), Auth + 6-digit email verification, User Dashboard, and Supercharged Searchable Admin + Combined Legacy Telegram Owner Dashboard (`app/v7/admin_routes.py`).
- **Hardened Relational SQLite + Argon2id + AES-256-GCM SecretVault (`app/v7/db.py`, `app/v7/security.py`, `app/v7/auth_routes.py`, `app/v7/migrations/`):** WAL-mode SQLite schema (`chmod 600`), Argon2id passwords (never stored in frontend), `HttpOnly; SameSite=Lax` auto-HTTPS cookies, CSRF & rate limiting, 6-digit email verification & password reset, and non-destructive v6 profile migration.
- **Per-User Rarity Engine, Daily AI Rare-Planes Summary & Pluggable Multi-Provider Email (`app/v7/rarity.py`, `app/v7/daily_summary.py`, `app/v7/email/`):** Per-user rarity presets/rules, timezone-aware DST-safe local-time AI summaries (push + HTML email from `planealerts-summary@mail.xtenrore.com`), and pluggable Resend API / Custom SMTP (`587`/`465`/`2525`/`25`) / Brevo / Cloudflare Worker delivery with quota failover, user-selectable own SMTP vs. provided free email, and live DNS/port/root-MX diagnostics.
- **Community Installer `0.0.0.0` GUI/Terminal Setup & Zero-Port-Forwarding Cloud Relay (`scripts/community_installer_v55.py`, `app/v7/setup_routes.py`, `app/v7/relay.py`, `app/v7/relay_client.py`, `app/v7/node_routes.py`):** Headless Raspberry Pi `0.0.0.0:8000` binding with Static DHCP IP guidance, `--terminal` & `--browser-setup` (`/setup`), optional Legacy Telegram, LAN-only vs. LAN+Cloud 6-digit pairing + outbound WebSocket relay, and `planealerts_v7.db` update backup/rollback. Details: `docs/releases/v7.0.0.md`.

## v6.8.0 — ADSB.lol Cloud-Streamed Route History & Trajectory Branching Oracle

- **ADSB.lol Cloud-Streamed Route History & Trajectory Branching Oracle (`app/route_oracle/`, `app/intelligence/route_oracle_client_v68.py`, `app/intelligence/route_oracle_fallback_v68.py`):** Dynamically discovers `adsb.lol` yearly repositories (`globe_history` redirect + `orgs/adsblol/repos` year rollover), streams split `.tar.aa`/`.tar.ab` archives straight through memory with zero raw `.tar` files saved on disk, segments callsign-keyed flight legs with UTC-midnight stitching and go-around/holding anomaly detection, and solves multi-branch route futures across a 7d → 30d → rolling 365d waterfall (callsign-first with O→D corridor fallback), timezone-aware active-flight exclusion, Last Turn Point (`T_last`) holding, live ETA fusion, dynamic ETA-aware timeout, radius-entry override, immediate trajectory-change cancellation, `/next60` curved-path projection, and automatic community local regional fallback (450 km bbox, 30d / 500 MB default cap, opt-in up to 365d via `app/settings_cli.py`).
- Prediction Lab v6.7.0 evidence triage (84,078 raw files, 0 flagged feedback cases, 127 passed / 48 cancelled outcomes), 12/12 randomized real-airport replays, and full CI & documentation sync for `v6.8.0`. Details: `docs/releases/v6.8.0.md`.

## v6.7.0 — Community Telemetry, Terminal Settings CLI, Auto-Update Controls & EULA

- **Fail-Silent Instant Community Telemetry (`app/telemetry_v67.py`):** Enabled by default with zero PII (anonymous random `install_uuid`, coordinates/Telegram IDs/IPs/secrets stripped). Performs non-blocking instant pushes for `trajectory_cancelled`, `trajectory_updated` (with `pre_change_mistake` attribution), and `👎` unhelpful reports (respecting the 3-wrong-markings-in-3-days -> 30-day unhelpful mute while keeping `trajectory_changed` active), plus a 15-minute aggregate summary heartbeat. Uses exponential backoff (`5m -> 15m -> 1h -> 6h -> 24h`) and a bounded FIFO retry outbox (`<= 500` events / `20 MiB`) so an unreachable collector never throws errors or spams logs.
- **Interactive Terminal Settings CLI & Overnight Auto-Update Controls (`app/settings_cli.py`, `scripts/plane-alerts-settings.sh`, `scripts/community_installer_v55.py`):** Configure `TELEMETRY_ENABLED`, `TELEMETRY_ENDPOINT`, `PLANE_ALERTS_AUTO_UPDATE`, `PLANE_ALERTS_UPDATE_INTERVAL_DAYS` (`1`/`3`/`7`), `PLANE_ALERTS_UPDATE_HOUR`, and `PREDICTION_LAB_MAX_GB` via interactive menu, CLI flags, or `.env` without touching Telegram `/settings`. Scheduled `--update --non-interactive` checks now honor both enable/disable policy and multi-day intervals.
- **EULA / Terms Disclosure & `/terms` Command (`app/bot/messages.py`, `app/bot/handlers.py`, `app/main.py`):** Added `/terms` with a clear, concise notice of anonymous default telemetry and opt-out instructions. Details: `docs/releases/v6.7.0.md`.

## v6.6.0 — Deep Engine Weak-Points Audit & Prediction Lab Expansion

- **Permanent root-cause fixes** across ETA/CPA/trajectory/turn/3D/geo/history, `v35` failover livelock, custom radii, alert lifecycle, airport go-around/analytic rollout CPA, terrain 429/horizon rings, weather, and Next-60 weak points, plus `app/prediction_lab_v66.py` (pre-change trajectory mistake attribution, immediate `👎` logging with current-engine replay side-clue & 3-strike/3-day -> 30-day unhelpful mute, hourly `.ndjson.gz` compaction + oldest-first FIFO storage governor, and community end-of-day repeated-issue clustering). Details: `docs/releases/v6.6.0.md`.

## v6.5.0 — Prediction Lab Triage Bug Fixes & Resilience Update

- **12 root-cause fixes** across Sentinel Network provider/region lockstep and fallback, v35 ADS-B polling, data freshness/jitter, `alt_baro="ground"`, trajectory CPA/slant/reasons/confidence, airport runway heading recovery / landing-threshold containment / high-QNH negative baro AGL / `StatisticsError` guard, terrain horizon mask profiles, weather MSL-to-AGL conversion, pending-route confirmation preservation, and camera zero-slant safety. Details: `docs/releases/v6.5.0.md`.
- Verified with 297/297 randomized real-airport geographic replays, 100/100 `short_final_arrival` scan, `791 passed, 1 skipped`, and all 16 benchmarks.

## v6.4.0 — Private AI Ops Bug Fixes Update

- **Live `/100` Prediction Lab Queue Directly Inside `/ai-ops` (`app/admin/ai_ops_routes_v63.py`, `app/admin/static/ai_ops.html`):** Automatically merges Main Admin's live `build_triage_queue()` items (with their `XX / 100` priority rating, occurrence count, and priority reasons) directly into `/ai-ops` on page load — no "Start Triage" click required before clicking **Assign AI**.
- **Zero-Failure Button Execution & GitHub API Diagnostics (`app/admin/ai_ops_routes_v63.py`, `app/admin/static/ai_ops.html`):** Added `X-GitHub-Api-Version: 2022-11-28`, exact GitHub error surfacing, a **Test** button (`POST /ai-ops/api/test-github`) for instant repo/workflow/branch diagnostics, and automatic Railway background execution (`_spawn_railway_background_job`) using Railway's `ALL_KEYS` whenever GitHub Actions dispatch fails or for live Railway `iss-*` issues.
- **Filtered Prediction Lab GitHub Sync (`.github/workflows/prediction-lab-sync.yml`) + Data Branch Prune:** Updated `prediction-lab-sync.yml` so routine no-error passes are acknowledged & cleared on Railway without being pushed to GitHub — only `unhelpful` and `trajectory_changed` / error-bearing evidence is committed to `prediction-lab-data`, and pruned existing no-error files from `prediction-lab-data`.
- **AI Legit-Issue Review + Non-Blocking Same-Condition Side Clue (`app/private_ai_ops_v63/replay_simulator.py`, `app/private_ai_ops_v63/task_runner.py`):** Added `replicate_same_conditions_clue()` (`advisory_only=True`) and a `legit_issue_review` step before fix generation so AI reviews whether each report is a genuine issue vs. false user mark while treating same-condition false-alert replication strictly as a non-blocking side clue.

## v6.3.0 — Private AI Ops v2

- **Data-Only `prediction-lab-data` Branch:** Stripped all legacy `main` application source files from `prediction-lab-data` so the branch exclusively stores Prediction Lab evidence, `to_be_reviewed/{high,medium,low}/`, `fixed/`, `false_reports/`, `ai_ops/`, and daily portable `backups/`.
- **`ALL_KEYS` Multi-Provider Key Pool & Zero-Context-Lost Router (`app/private_ai_ops_v63/key_router.py`, `app/ai_keys.py`):** Parses the multiline `ALL_KEYS` GitHub Secret (OpenRouter ×29, Mistral ×9, Gemini ×8, Groq ×5, Cloudflare ×2 paired with Account IDs, Z.ai ×1, Cohere ×1) and routes multi-turn AI tasks across all keys of a provider without losing conversation context on rate limits. Automatically syncs `ALL_KEYS` + `ADMIN_PASSWORD` to Railway during `deploy-railway.yml`.
- **Private AI Ops v2 Triage, False-Unhelpful Investigation & Folder Optimizer (`app/private_ai_ops_v63/triage_engine.py`):** Sorts `trajectory_changed` and `user_unhelpful` data, investigates potentially false/mistaken user unhelpful marks against telemetry (CPA, ETA error, cloud cover, terrain LOS), prioritizes candidates into High/Medium/Low using OpenRouter's smartest frontier models, deletes already-reviewed raw files, and writes structured queues to `prediction_lab/to_be_reviewed/` and `prediction_lab/false_reports/`.
- **Exact + True-Random Multi-Location Parallel-Geometry Replay Verifier (`app/private_ai_ops_v63/replay_simulator.py`):** Verifies fixes across exact-condition repeats (×3) and OS-CSPRNG (`secrets.SystemRandom`, outside AI control) randomized global locations & approach azimuths (×5) preserving parallel error geometry with real-world aviation altitude/speed sanity bounds.
- **Autonomous Execution, Double-Check, Auto-Resume & Daily GitHub Backup (`app/private_ai_ops_v63/task_runner.py`, `scripts/private_ai_ops_v2.py`, `.github/workflows/private-ai-ops-v2.yml`):** Runs fully autonomously in GitHub Actions so you can assign tasks and close your phone; pauses and auto-resumes when all keys of a provider hit rate limits; writes daily portable snapshots to `prediction_lab/backups/YYYY-MM-DD/`.
- **Private AI Ops v2 Dashboard (`/ai-ops`, `app/admin/ai_ops_routes_v63.py`, `app/admin/static/ai_ops.html`):** Built on Tabler (human-made open-source UI) with backend-only `ADMIN_PASSWORD` verification issuing an `HttpOnly; SameSite=Strict` signed session cookie (never stored in frontend storage or DevTools), smartest recommended model picker + custom write-in model input, one-click Assign to AI / Fix Myself / Replay Proof inspector, and Account-Transfer Manifest export.

## v6.2.0 — Bug Fixes Update

- Fixed `/conditions` and live weather reporting `n/a` / `weather HTTP 429` on shared cloud egress IPs by adding a process-wide Open-Meteo 429 circuit breaker (`app/intelligence/open_meteo_guard_v62.py`) with exponential backoff (`300s`–`1800s`, honoring `Retry-After`) and a keyless global fallback combining **MET Norway Locationforecast 2.0** and nearest **NOAA AviationWeather.gov METAR** (`app/photography/conditions.py`, `app/intelligence/weather_visibility_v61.py`).
- Deduplicated Open-Meteo weather/cloud requests: `get_current_conditions()` now fetches `weather_code` and `cloud_cover_low`/`mid`/`high` in the same call and seeds `weather_visibility_v61` via `seed_cell_sky_cache()`, eliminating duplicate per-cell calls and raising healthy cell cache TTL to `15 min` (`900s`) across `conditions.py`, `weather_visibility_v61.py`, and `app/worker/monitor.py`.
- Cut upper-air Open-Meteo weighted quota usage by >75% (`app/intelligence/upper_air.py`, `app/worker/monitor.py`): reduced hourly pressure levels from 13 levels × 5 variables (65 vars) to the 6 contrail-relevant levels (`400`–`150 hPa`) × 3 variables (18 vars) with `forecast_hours=2, past_hours=0`, coarsened the grid to `0.5°`, raised TTL to `3600s`, and wired both `upper_air.py` and `elevation_v51.py` into the shared 429 circuit breaker.
- Includes the v6.1 post-release fixes for `/next60` (`asyncio` import & exception-safe gathering) and removal of the `Best camera settings` inline button row from alerts.
- Zero new API keys or GitHub Secrets required.

## v6.1.0 — Spotting Intelligence, Seasonal `/next60`, Triage & Railway Storage Update

- Recalibrated deterministic camera exposure (`app/intelligence/camera.py`, `app/photography/service.py`) to eliminate `Auto ISO` sky blowouts: models scene `EV100` + `+0.8 EV` backlit-belly compensation around a `1/2000s` baseline shutter floor (Canon EOS R7 + RF 200–800mm reference) and solves explicit manual 1/3-stop ISO with per-user `shutter_floor`, `clean_iso_ceiling`, and `ev_bias`.
- Switched external aircraft tracking links from Flightradar24 to unfiltered `globe.adsb.fi/?icao=<hex>` (`app/bot/flight_links.py`) so LADD/PIA business jets (`GLEX`), military, and private frames resolve reliably.
- Added persistent 360° (`1°` step) observer terrain horizon masks (`app/intelligence/terrain_horizon_v61.py`) backed by keyless AWS Terrarium DEM tiles, enforcing the 2 km urban mobility rule and adding non-blocking `<4.0°` low-horizon building advisories.
- Added `0.1°`-cell cached multi-layer Open-Meteo cloud + NOAA `aviationweather.gov` METAR ceiling weather intelligence (`app/intelligence/weather_visibility_v61.py`), computing directional pass visibility % (accounting for aircraft below overcast ceilings) and rendering rain, fog, thunderstorm, cloud %, low-horizon, and low-light sensor-noise advisories inline directly underneath aircraft info without ever blocking alerts.
- Integrated `GOOGLE_CONTRAILS_API_KEY` (`contrails.googleapis.com/v2/regions`) with an analytical Schmidt–Appleman Criterion (SAC) + Ice Supersaturation (`RHi >= 100%`) local fallback, upper-air cell prefetching, and `<FL200` contrail clutter suppression (`app/intelligence/contrails_v61.py`).
- Added the **Your Advanced Settings** overview tab and explicit **Save Advanced Settings** persistence in `app/bot/profile_handlers.py`, plus optional free-text explanations with sanitized alert context snapshots on **Unsure** feedback reports (`app/bot/feedback.py`).
- Built a standalone free `/next60` engine (`app/intelligence/next60_engine_v61.py`) combining nearby-airport ground/climb departures, far-out inbound regional arrivals, and a 28-day pass store (`next60_passes.sqlite3`) conditioned on IATA summer/winter season, wind/runway regime, and 7-day exponential half-life decay (zero paid AeroDataBox dependency).
- Added code-driven deterministic Prediction Lab bug fingerprinting & priority scoring (`app/prediction_lab_triage_v61.py`, `app/admin/v36_routes.py`, `scripts/prediction_lab_pipeline.py`) that auto-promotes repeating bugs, `Unsure`/uncertain-reason reports, and solved-issue regressions to High/Critical Priority (`P1`/`P0`).
- Added Railway Storage Optimization & Tiered Low-Storage Plane-Data Eviction Protocol (`app/storage_protocol_v61.py`) with compact breadcrumb quantization, 14-day track TTL + SQLite `incremental_vacuum`/`wal_checkpoint(TRUNCATE)`, and a 4-tier plane-data eviction ladder that strictly protects durable user/profile/feedback data.

## v6.0.1 — Main-Based Live Diagnostic & Verified Prediction Fixes

- Pinned starting `main` (`d53535d95b910538341b724d0b1860d2eb049eef`) and verified concrete operational rollback (`1a7a88a733952cb30940503d7aa20672887b3c38`) and immutable community release rollback (`v5.5.3` / `9634344aaa81ec65fababe6c42842a55eafbed5b`).
- Wired Phase 1 privacy-safe live runtime decision diagnostics (`app/worker/diagnostics_runtime_v6.py`), `/stats` diagnostic summary, bounded Prediction Lab spooling, and 5-way Telegram inline feedback (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`) with `unknown_coverage` handling for missing/stale ADS-B data.
- Fixed Phase 3A airport/arrival detection (`app/intelligence/airport_repository.py`, `app/intelligence/airport_arrival_v6.py`, `app/intelligence/route_guard.py`, `src/lib/planeAlertsV6Engine.ts`): eliminated 0-runway heliport shadowing via spatial-cell-cached `nearby_runway_airports()` (`p95 = 2.83ms`), added unassisted short-final runway-threshold arrival suppression (`1.0°–6.2°` glidepath, `<= 1,250m` AGL) landing before the observer, added `runway_takeoff_roll` `DEPARTURE` classification (`BAW239` `EGLL` `27L`), and preserved genuine passes before thresholds, overflights, departures, and missed approaches.
- Fixed Phase 3B pass-level curvature-aware terrain visibility (`app/intelligence/terrain_visibility_v6.py`, `app/worker/monitor.py`): added dedicated `terrain_dem_cache` for `90m` Copernicus DEM profiles, evaluated CPA and in-radius pass anchors so foothill-then-clear passes are never suppressed, held at most 1 extra cycle when a prior anchor is verified `blocked` while a newly projected CPA DEM cell is pending (`WZZ535`/`WMT7388` Bergamo `LIME` Prealps), and suppressed verified ridge-blocked passes (`SUPPRESSED_TERRAIN_LINE_OF_SIGHT_BLOCKED`) while returning `unknown` on missing/coarse/uncertain DEM and keeping clouds/haze/buildings separate.
- Fixed Phase 3C ETA/CPA false alerts (`app/intelligence/trajectory_hotfix_v43.py`, `app/intelligence/lifecycle.py`, `app/intelligence/eta_cpa_v6.py`): prevented single-sample cold-start receding in-radius observations (`KQA100`, `RYR35VV`) from firing spurious `ETA=0s` `PHOTO NOW` alerts, wired sub-step `refine_age_aware_radius_entry_s()` interpolation, and preserved `PREDICTION_VERSION = "5.3-3d-proximity-age-aware"`.
- Added self-host `.env.example` blank-string override hardening (`app/config.py`), `v5.6.7` compacted `.ndjson` diagnostic bundle collection (`scripts/prediction_lab_pipeline.py`), and fail-closed read-only admin diagnostics (`GET /admin/api/v36/diagnostics-v6` in `app/admin/v36_routes.py`).
- Validated candidate against pinned `main` in `tests/test_phase4_release_validation.py` and `tests/test_live_field_replay_v601.py` (`731` Python tests + `6` TypeScript tests passing; `5 -> 0` confirmed false alerts, `0 / 5` missed visible passes, `0.62s` confirmed-pass ETA MAE with `40%` uncovered cases kept explicit as `inconclusive`).

## v6.0.0 — Main-Based Diagnostic and Fix Plan Release

- Executed the Main-Based Diagnostic and Fix Plan on current `main` (pinned baseline `e856aa3449d7f509af0b2f853b5c814ab28d0eb5`) with confirmed rollback targets `v5.8.8` and community stable `v5.5.3`, treating inherited Error Museum and old scheduled Prediction Lab outputs as unverified historical context.
- Added Phase 1 privacy-safe decision diagnostics (`app/intelligence/diagnostics_v6.py`) and 5-way structured user feedback (`saw_it`, `terrain_blocked`, `poor_visibility`, `wrong_timing_path`, `unsure`) without changing alert decisions when in diagnostic mode; missing or stale ADS-B coverage is strictly recorded as `unknown`.
- Added Phase 2 fresh failure triage across five distinct problem classes (`DATA_FRESHNESS`, `ETA_TRAJECTORY`, `AIRPORT_LOGIC`, `TERRAIN_VISIBILITY`, `NOTIFICATION_LIFECYCLE`).
- Added Phase 3A explainable runway-threshold and extended-centerline airport/arrival detection (`app/intelligence/airport_arrival_v6.py`), protecting genuine observer passes before the runway threshold and releasing suppression on missed approaches.
- Added Phase 3B curvature-aware geometric terrain line-of-sight visibility (`app/intelligence/terrain_visibility_v6.py`) returning `blocked` only on verified elevation profiles and `unknown` for missing/coarse DEM data while keeping terrain geometry distinct from clouds, haze, and buildings.
- Added Phase 3C age-aware sub-step radius-entry ETA refinement, root-cause attribution, and confirmed-pass ETA error scoring (`app/intelligence/eta_cpa_v6.py`) while preserving `PREDICTION_VERSION = "5.3-3d-proximity-age-aware"`.
- Added Phase 4 denominator-explicit release validation metrics and full unit test coverage in `tests/test_v6_diagnostic_and_fixes.py`.

## v5.8.8 — Community Self-Host Reliability

- Consolidated post-v5.8.7 trajectory/lifecycle/Next60/provider-handoff and terminal-arrival replay fixes into the next release identity.
- Recovered Prediction Lab backlog while preserving unsynchronized evidence and the persistent-volume storage boundary.
- Hardened the community stable updater to record exact installed tag/commit and restore code, `.env`, installation metadata, setup checkpoint and SQLite data after a failed update.
- Added exact-SHA application CI and community-matrix publication gates, native x64/ARM64 installer checks, Raspberry Pi ARM64 emulation, Docker Compose smoke validation and a real MongoDB migration/privacy integration.
- Kept optional GitHub maintenance and allowlisted Railway secret-sync workflows outside the self-host runtime and installer path.
- No new trajectory model or database schema version is introduced by this release; the cumulative upgrade from v5.5.3 still includes the documented v5.6.x operational-storage migrations.


Plane Alerts uses separate production releases. Detailed notes live under `docs/releases/`.

## v5.8.7 — Docker Monitoring Readiness

- Pointed the standalone Docker image health check at `/ready`, matching Compose and the existing Railway service configuration.
- Added regression coverage for degraded and ready responses and both Docker health-check definitions.
- Hardened the community updater to record the exact installed stable tag/commit and restore `.env`, installation metadata, setup checkpoint and SQLite snapshot after a failed update.
- Added installer regressions for update/rollback, dirty-tree refusal, Telegram/OpenSky/local receiver validation and support-bundle redaction, plus a real MongoDB migration integration gate.
- No live prediction, provider, storage-schema, dependency, configuration or five-second monitoring behavior change; the full cross-platform community matrix remains owned by the weekly Community Release workflow.

## v5.8.6 — Bounded ADS-B Diagnostics

- Limited repeated zero-jump outlier warnings to one per minute, reporting the suppressed count on the next emission.
- Kept nonzero-jump diagnostics, sample rejection and physical prediction behavior unchanged.
- Added exact filter and production-logger regressions; no dependency, configuration, schema or installer change.
- Railway-only release; community checks remain in the weekly workflow.

## v5.8.5 — Mongo Maintenance Truth Testing

- Removed boolean evaluation of dynamically resolved Motor collection attributes during background index maintenance, shutdown, backend labeling and local-database switching.
- Added a Motor-like regression that runs migration, indexes and schema in order and tests the shutdown and local-storage paths.
- No database schema, configuration, dependency, installer, provider or prediction behavior changes. Community storage checks remain in the weekly community workflow.

## v5.8.4 — Storage Maintenance Recovery

- Stopped background storage maintenance from retrying the retired Prediction Lab Mongo exporter once operational telemetry uses the persistent volume.
- Kept the previous migration path for installations where operational retirement has not been established, and kept SQLite behavior separate.
- Added regression coverage for both migration paths and SQLite; prediction version stays `5.3-3d-proximity-age-aware`.
- Railway-only release. Community storage and self-host validation remains in the weekly community workflow.

## v5.8.3 — Dead Workflow Cleanup

- Canonicalized the active Vercel v3.3 durable workflow implementation as `vercel_runtime/plane_workflows.py`.
- Updated Vercel ingress and `pyproject.toml` to use `plane_workflows` rather than the temporary-looking `plane_workflows_fixed` module.
- Removed the retired v3.2 workflow implementation and deleted the obsolete `plane_workflows_fixed.py` filename.
- Retargeted latency/shared-runtime regressions to the canonical workflow plus `plane_runtime_support.py`.
- Added architecture coverage preventing obsolete workflow references from returning and pinning the durable graph to the `planev33` namespace rather than retired `planev32`.
- Prediction version remains `5.3-3d-proximity-age-aware`; no Railway configuration, dependency, storage-schema, provider, installer, trajectory, CPA, ETA, qualification/cancellation threshold or alert-timing behavior changed.
- Railway-only maintenance release; community platform validation remains owned by the weekly community-release workflow.

## v5.8.2 — Route Guard Consolidation

- Consolidated the live provider-first destination/path authority into one canonical non-versioned `app/intelligence/route_guard.py` module.
- Removed obsolete v2/v4.2/v4.7 route-guard generations and retired requalification/arrival compatibility shims from the production codebase.
- Decoupled bounded route-history persistence and clustering from the removed guard modules while preserving persistent-volume storage and non-blocking queue behavior.
- Migrated live destination/path regressions to the canonical guard and added architecture checks preventing removed guard imports from returning.
- Preserved IST/LTFM and LTBA arrival protection, genuine pass-before-airport behavior, provider conflict/outage fail-open semantics, physical-radius override, late destination resolution, and go-around/diversion recovery.
- Prediction version remains `5.3-3d-proximity-age-aware`; no trajectory, CPA, ETA, qualification/cancellation threshold, alert timing, dependency, configuration, storage schema, or installer behavior changed.
- Railway-only architecture release; community platform validation remains owned by the weekly community-release workflow.

## v5.8.1 — Telegram Detail and Recovery Reliability

- Fixed `/next60` More Info crashing in the callback actually installed at startup; aircraft details now use the current Flightradar24 helper and label.
- Allowed failed/cancelled detail attempts to retry while preserving deduplication after confirmed success.
- Stopped untracked callback IDs accumulating in acknowledgement telemetry; retained first-receipt expiry order and excluded failed acknowledgements from success metrics.
- Added understandable recovery messages for unexpected Telegram errors and bounded module/function/line diagnostics without exception text or user content.
- Added regressions exercising production callback registration, aircraft details, retries, duplicate delivery, expiry, cancellation and diagnostic privacy.
- Railway-only patch; no dependency, configuration, storage schema, installer or physical prediction change.

## v5.8.0 — Flightradar24 Aircraft Links

- Standardized user-facing aircraft tracking links on Flightradar24 across live alert buttons, legacy alert text and `/next60`.
- Uses a sanitized callsign for direct Flightradar24 flight links when available.
- ICAO24-only observations fall back to Flightradar24's aircraft-data page rather than fabricating a live-flight URL.
- Flightradar24 remains an external user-facing link target only; no Flightradar24 API/runtime provider dependency was added.
- No trajectory, CPA, ETA, qualification, cancellation, destination-path or alert-timing behavior changed; prediction version remains `5.3-3d-proximity-age-aware`.

## v5.7.1 — Bug Fixes Update

- Promoted the verified v5.6.x storage and reliability recovery into the next release line without changing the physical prediction model.
- Preserved bounded persistent-volume route/notification/Prediction Lab storage, authenticated evidence synchronization, low-space backpressure and exact repository acknowledgement before evidence deletion.
- Kept MongoDB for durable user/account/location/profile/preferences/configuration state rather than high-volume operational telemetry.
- No trajectory, CPA, ETA, qualification, cancellation, destination-path or alert-timing behavior changed; prediction version remains `5.3-3d-proximity-age-aware`.

## v5.6 — Retired Integration Cleanup

- Removed remaining retired external-agent names and hand-off labels from active source comments, tests and historical documentation.
- Removed the final stale retired-agent production token from Railway and added a repository-wide regression preventing those names from returning.
- No live prediction, destination-path, provider, storage, Telegram or alert-timing behavior changed; prediction version remains `5.3-3d-proximity-age-aware`.

## v5.5.4 — Provider-First Destination Path Guard

- Replaced the stacked route-history, expected-turn and runway/terminal live alert-veto chain with one cached provider-first destination/path qualification layer.
- Uses existing ADSB.lol destination data plus ADSBDB as an independent additional/fallback source, with bounded background lookups that never block the five-second monitor path.
- Added deterministic airport-before-observer, landing-area-before-observer and destination/path conflict checks while preserving fresh physical entry as authoritative.
- Provider outages and genuinely ambiguous conflicts fail open to live trajectory; a disagreement can be resolved only when live terminal geometry clearly supports one nearby destination over a materially farther alternative. Sustained divergence and climbing go-around/diversion evidence release destination suppression.
- Route history and airport/runway inference remain available for Prediction Lab, analytics and diagnostics but are no longer live alert authorities.
- Added exact IST/LTFM, LTBA, genuine-pass, bad-destination, outage, slow-provider, physical-entry and go-around regressions plus a non-blocking destination-path benchmark.
- Separated Railway production validation from the long community/self-host matrix. That deferred matrix and community-stable publication are owned by the dedicated ChatGPT Weekly Community Release scheduled task and are exposed as manual GitHub workflows rather than running on ordinary Railway releases.
- Underlying trajectory/3D prediction version remains `5.3-3d-proximity-age-aware`.

## v5.5.3 — Startup Migration Isolation

- Fixed the v5.5.2 Railway readiness failure where historical Prediction Lab migration plus Mongo index/schema maintenance blocked FastAPI startup after MongoDB had already connected.
- Railway now runs that low-priority storage maintenance in a retrying background task so the live monitoring runtime can start without waiting for historical archive work.
- Preserved the existing verified export/count/SHA-256-before-drop migration semantics and normal application MongoDB data.
- Added startup-isolation and maintenance-retry regression coverage; physical prediction behavior remains unchanged at `5.3-3d-proximity-age-aware`.

## v5.5.2 — Railway Volume CLI Compatibility Patch

- Corrected Railway CLI target-selector ordering in the production deployment workflow so the persistent `/data/prediction_lab` volume can be discovered or created before deployment.
- Corrected the same selector ordering for Prediction Lab volume file list, download and acknowledgement/rename operations in the bounded Git sync workflow.
- Added regression coverage for the current Railway `volume` command grammar exposed by the failed v5.5.1 production rollout.
- No Prediction Lab evidence semantics or live physical prediction behavior changed; prediction version remains `5.3-3d-proximity-age-aware`.

## v5.5.1 — File-Backed Prediction Lab & Automated Evidence Pipeline

- Moved high-volume Prediction Lab audit, shadow-evaluation and sentinel evidence from MongoDB to an atomic persistent file spool.
- Added verified export/retirement of `prediction_lab_audit`, `prediction_shadow_evaluations` and `prediction_sentinel_routes` while preserving normal application MongoDB data.
- Added a dedicated `prediction-lab-data` branch and bounded Railway-volume-to-Git synchronization with acknowledgement only after a successful push.
- Added durable case/event IDs plus Collector, Investigator and Release checkpoints for idempotent external scheduled tasks.
- Preserved the eight established high-risk European sentinels and added privacy-safe dynamic sampling around current delegated-admin configured locations.
- Moved `/next60` historical shadow candidates to normal `flight_route_samples`; live deterministic approach state remains authoritative and 30–60 minute forecasts remain shadow-only.
- Added quota-full Atlas recovery narrowly for the verified Prediction Lab migration, plus restart/conflict/privacy/cadence/migration regressions and a persistence benchmark.
- Added persistent `prediction_lab_data` self-host storage and matching backup/rollback documentation.
- Physical prediction version remains `5.3-3d-proximity-age-aware`; trajectory, CPA, ETA, terminal, qualification, cancellation and alert timing are unchanged.

## v5.5.0 — Guided Community Self-Hosting

- Published the guided community self-hosting installer and stable cross-platform installer assets.
- Kept that public tag immutable; it was deliberately separate from the owner's Railway production deployment path.
- Physical prediction version remained `5.3-3d-proximity-age-aware`.

## v5.4.3 — retired external agent Removal

- Permanently removed the retired retired external agent/retired external agent Railway service and persistent state volume.
- Removed the `/retired_agent` Telegram command, command-menu entry and handler registration.
- Removed retired external agent runtime modules, Docker/dependency files, helper scripts, environment settings and retired external agent-only test suites.
- Preserved useful provider-age and stale-cancellation regressions under neutral prediction test names.
- Physical prediction version remained `5.3-3d-proximity-age-aware`.

## v5.4.2 — General Reliability Audit Fixes

- Fixed first-time setup, last-known-good monitoring configuration, optional admin configuration, Compose readiness, Telegram interaction wiring and several photography/enrichment correctness issues.
- Preserved absolute snapshot age and deterministic active-profile/configuration behavior.
- Added dedicated audit regressions without changing the physical prediction model.

## v5.4.1 — Reliability Hotfix

- Hardened the then-active external-agent quota/recovery and Mongo-context paths.
- Those retired integration paths were subsequently removed completely in v5.4.3.
- Physical prediction remained `5.3-3d-proximity-age-aware`.

## v5.4.0 — User Experience & Presets

- Added six editable profile presets and guided preset/custom profile creation.
- Improved `/profiles`, `/preferences` and setup navigation/recovery behavior.
- Updated Next 60 branding and added UX regressions/performance coverage.
- Physical prediction remained `5.3-3d-proximity-age-aware`.

## v5.3.0 — Multi-Location & Scale

- Added bounded observer-independent aircraft-motion reuse and exact spatial candidate filtering.
- Preserved observer-specific CPA, 3D relevance, confidence, terminal and lifecycle decisions.
- Corrected provider-age handling in the midpoint ETA/entry path and stale cancellation recovery semantics.
- Added multi-user isolation, production-chain and scale regressions.
- Physical prediction version became `5.3-3d-proximity-age-aware`.

## v5.2.1 — Release Documentation Truth Patch

- Corrected ETA-evaluation documentation so scoreable ETA truth requires a matched physical closest-observation timestamp.
- No live prediction behavior changed.

## v5.2.0 — Shadow Models & Automatic Evaluation

- Added deterministic production-control versus shadow-candidate evaluation without allowing shadow models to select live behavior.
- Added release/prediction identity to Prediction Lab evidence and explicit unresolved semantics for cancellations/missing coverage.
- Added release-to-release shadow metrics and conservative promotion evidence.
- Physical prediction remained `5.1-3d-proximity`.

## v5.1.3 — Complete Wrapper-Chain Compatibility Hotfix

- Completed compatibility across the installed v4.3/v4.4/v4.6/v5.1 deterministic predictor wrapper chain.
- Preserved 3D relevance and observed-pass semantics.

## v5.1.2 — Predictor Wrapper Compatibility Hotfix

- Restored v5.1 altitude-relevance arguments through the production v4.6 wrapper chain.
- No thresholds or alert-timing policy changed.

## v5.1.1 — Railway Deploy-Gate Compatibility Patch

- Moved exact-current-main verification into a GitHub-hosted gate before Railway deployment.
- Preserved same-repository successful-main-push trust checks and stale-SHA refusal.

## v5.1.0 — 3D Proximity & Advanced Geometry

- Added deterministic vertical separation and true 3D CPA with conservative horizontal fallback.
- Added observer terrain-elevation enrichment outside the critical path.
- Tightened observed-pass lifecycle semantics and added 3D regression/benchmark coverage.

## v5.0.0 — Observability, Explainability & Operator Insight

- Added operator diagnostics/metrics and bounded provider/storage/timing observability.
- Kept physical alert correctness independent of optional diagnostics.

## v4.9.0 — Project Maturity & Self-Hosting

- Added pinned dependencies, Docker Compose self-hosting, amd64/ARM64 validation, doctor diagnostics, public issue reporting and trusted exact-tested-commit release publishing.

## v4.8.1 — Mongo Storage Startup Compatibility

- Fixed Motor/PyMongo database truth-value evaluation while preserving v4.8 storage isolation.

## v4.8.0 — Storage, Database & Offline Resilience

- Separated alert-critical processing from non-critical MongoDB persistence.
- Added bounded storage queues, degraded operation, storage diagnostics, restart deduplication, migration and safe export/import tooling.

Earlier release details remain available under `docs/releases/` and the repository history.
