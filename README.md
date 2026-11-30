# Samtec EV Charger Monitor

Live status board for the Samtec EV chargers. A poller reads each station's page in the
ChargePoint **admin portal** (port status, live sessions, waitlist) and writes it to a Firebase
Realtime Database (RTDB). A static page (`index.html`) subscribes to the database and shows
each stall as Available / Charging / Complete, with a co-op charging-time limit (default 120 min)
and overdue highlighting.

Add `?kiosk=1` to the page URL for TV/wall display.

## How it works

```
na.chargepoint.com ──► poller.py ──► Firebase RTDB (/stations) ──► index.html (browser)
 station_info_view/<id>  (admin_sessions.py)
 (org-admin cookies)
```

- `admin_sessions.py` – reads `https://na.chargepoint.com/index.php/station_info_view/<id>`
  (read-only) and parses it: station name, number of ports, the status of every port
  (`AVAILABLE` / `OCCUPIED` / …), network reachability, and for each occupied port the real
  session start time, amps / kWh and the driver's initials. Also reads each station's waitlist.
- `poller.py` – one poll per run: reads every station in `CHARGEPOINT_STATION_IDS`, tracks
  per-port session start times, computes policy-deadline state, writes `/stations`.
- `index.html` – the UI (Tailwind via CDN, Firebase JS SDK). Static, served locally.
- `RPI/` – the deployment: a Raspberry Pi kiosk running a local RTDB emulator, the poller
  loop, and Chromium full-screen.
- `run-local.sh`, `run-emulator.sh`, `run-poller.sh` – local development against the Firebase emulator.
- `database.rules.json`, `firebase.json` – RTDB rules and emulator config.

How port status is shown:

| Portal says | Dashboard label |
| --- | --- |
| `AVAILABLE` | Available (or Charging if the port has a session drawing ≥ 7 A) |
| `OCCUPIED` | Charging; the dashboard then uses the amps and the time limit to show Over time / Done |
| Network Status not `REACHABLE` | every port Unavailable (a port with a live session is still shown occupied) |
| a port listed in *Number of Ports* but missing from *Port Status* | Unknown |
| any other word | shown as-is, and logged as `unrecognised portal status` |

There is no driver (driver.chargepoint.com / `coulomb_sess`) login, and Home Flex chargers are
not supported.

## Authentication: admin-portal cookies

Use a ChargePoint **org admin** login (read-only is enough). The poller sends the browser's
cookies for `na.chargepoint.com`. The portal re-issues `auth-session` (2 h lifetime) on every
response; the poller saves the rotated cookies after each successful run
(`CHARGEPOINT_ADMIN_STATE_PATH`) and prefers them next run, falling back to the seed cookies.
So the session stays alive as long as it polls more often than every ~2 hours (verified on the
Pi: one seed lasted from 2026-11-23 to 2026-11-30 and was still working).

Re-capture the cookies only when polling has been interrupted for longer than that, or
ChargePoint ends the session. Symptoms: the poller logs `Admin portal session expired`, the Pi
status says `FAILED`, or the page's "last updated" time stops advancing.

- **Privacy:** only initials are stored; the driver's name, username and email are never written.
  Note `/stations` is world-readable under `database.rules.json`, so anyone who can reach the
  database (on the Pi, its local network) can read the initials, amps and kWh.
- **Fragility:** this scrapes HTML, so a portal redesign makes polls fail until
  `admin_sessions.py` is updated; `python -m unittest test_admin_sessions` covers the parser.
- **Try it:** `./venv/bin/python admin_sessions.py <station_id> ...` (prints status and initials only).

## Updating the admin cookies

### 1. Capture them

1. Log in at <https://na.chargepoint.com> in a normal browser and open a station page
   (e.g. `.../index.php/station_info_view/99037`).
2. DevTools → **Network** → reload → right-click the `station_info_view/...` request →
   **Copy as cURL** (bash). This carries the cookies and the browser's User-Agent, which the
   bot protection ties them to.

Treat it like a password – anyone with it has your admin portal session.

### 2a. Raspberry Pi kiosk

Either of these; the Pi notices the new cookies within ~5 seconds and polls immediately.

- **Paste page** (easiest): open `http://SamtecEVMonitor.local:8081/`, paste, Save. The page
  also shows when a poll last refreshed the cookies, and the last poll status.
- **From your computer over SSH**: save the paste to `admin_curl.txt` (git-ignored), then
  ```bash
  SSH=cssh ./RPI/push-admin-cookie.sh          # reads ./admin_curl.txt
  cat file | ./RPI/push-admin-cookie.sh -
  ```
  and delete `admin_curl.txt` afterwards.

Both write `/var/lib/chargepoint/admin_cookie` and delete `admin_cookie_state` (the old rotated copy).

### 2b. Local development

Save the paste to a file and set `CHARGEPOINT_ADMIN_COOKIE_FILE` in `.env` to its path (or put
the cookie string in `CHARGEPOINT_ADMIN_COOKIE`), then re-run `./run-local.sh`.

## Configuration

Environment variables (see `.env.example`; `.env` and `firebase-key.json` are git-ignored):

| Variable | Purpose |
| --- | --- |
| `CHARGEPOINT_STATION_IDS` | Comma-separated ChargePoint device IDs (required) |
| `CHARGEPOINT_ADMIN_COOKIE_FILE` | Admin-portal cookies file: a "Copy as cURL" paste or a bare cookie string (this or the next one is required) |
| `CHARGEPOINT_ADMIN_COOKIE` | Same, as a value; wins over the file |
| `CHARGEPOINT_ADMIN_STATE_PATH` | Where rotated admin cookies are persisted (default `~/.chargepoint_admin_cookie_state`) |
| `CHARGEPOINT_ALIAS_TABLE_PATH` | Waitlist username → initials table (default `~/.chargepoint_alias_initials.json`) |
| `FIREBASE_DATABASE_URL` | RTDB URL (required) |
| `FIREBASE_KEY` | Service-account JSON as a string (alternative to the key file) |
| `FIREBASE_CREDENTIALS_PATH` | Service-account file path (default `firebase-key.json`) |
| `CHARGING_LIMIT_MINUTES` | Co-op charging window, default `120` |

`CHARGEPOINT_USER`, `CHARGEPOINT_PASS`, `CHARGEPOINT_SESSION_TOKEN` and
`CHARGEPOINT_TOKEN_STATE_PATH` are no longer used and can be removed from `.env`.

## Running locally

Requires Python 3.11+, Node.js, and Java (for the Firebase emulator).

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
(cd tools/firebase && npm ci)
cp .env.example .env        # fill in values, including the admin cookie file
./run-local.sh              # emulator + first poll + web UI at http://127.0.0.1:8080 + poll loop
```

Other helpers: `./run-emulator.sh` (emulator only, UI at <http://127.0.0.1:4000>) and
`./run-poller.sh` (one poll against the emulator). Emulator data persists in `emulator-data/`.

## Raspberry Pi kiosk

Self-contained: the Pi runs the RTDB emulator, the poll loop, a local web server and a
full-screen Chromium, so it needs no Firebase credentials (a throwaway service-account key is generated).

1. Flash Raspberry Pi OS (with cloud-init) to an SD card and leave the boot partition mounted.
2. Make sure `.env` exists in the repo, then run `./RPI/flash-payload.sh`
   (`BOOT=` overrides the mount path, `HDMI_VIDEO=` the HDMI port). It copies the app to the
   boot partition and hooks `RPI/payload/install.sh` into cloud-init.
3. Boot the Pi with internet access. First boot installs everything, removes the copied `.env`
   from the boot partition, and reboots into the kiosk.
4. Push admin cookies (see [Updating the admin cookies](#updating-the-admin-cookies)). Until
   they arrive the UI is up and the Pi reports "waiting for admin cookies".

Services: `chargepoint` (emulator + poller + web, port 8080), `chargepoint-token` (admin cookie paste page,
port 8081), `chargepoint-screen.timer` (HDMI off 18:00–07:00, TV put in standby / woken over HDMI-CEC; requires
**AQUOS LINK** enabled in the TV menu, otherwise the TV will not wake). Logs: `/var/log/chargepoint-install.log`,
`journalctl -u chargepoint`. Status: `/var/lib/chargepoint/status`.
