# How the alert loop works

Three parts, each doing one thing.

- **`lookout.py` asks for flight data.** It runs in the background and always asks the most overdue question next.
  `areas.py` decides which circles cover all users; near neighbours share one. Every question passes the gate of its
  source in `app/aircraft/providers.py`: adsb.fi takes one a second for everything we do, alerts go first, the
  Prediction Lab last. Flights that are being confirmed or announced in several areas are followed together with one
  question by flight number. When adsb.fi is out of order the backups are asked, each within what it allows.
- **`sky.py` keeps the newest report of every aircraft**, whichever question it came from. No answer is never an empty
  sky: an aircraft without a new report stays known for 75 seconds and is moved forward along its track.
- **`v36.py` is the round.** Every five seconds it hands new reports to the people they may concern and matches them. It
  never waits for the network, every user is a task of their own, and only aircraft that can arrive in time are
  calculated. When time runs short the longest waiting go first, and people about to get an alert before them.

A first alert needs evidence, not rounds: three agreeing reports over nine seconds, or two that are twenty seconds
apart. An aircraft reported inside the radius is announced at once. The deterministic CPA/radius engine decides; AI is
not part of it.

Optional settings: `ADSB_LOL_API_KEY`, `ADSB_LOL_REQUESTS_PER_DAY` (500 without a key), `AIRPLANES_LIVE_ENABLED`
(off), `OPENSKY_1` to `OPENSKY_5` (one worldwide look every 90 s, which spares areas where nothing is coming).
