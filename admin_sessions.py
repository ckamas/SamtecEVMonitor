"""
Station status and live charging sessions from the ChargePoint admin (Network
Management) portal. This is the poller's only ChargePoint data source.

The portal renders everything into the server-side HTML of
``/index.php/station_info_view/<station_id>``, so this module scrapes that page:
  - Status / Actions tab: station name, number of ports, station status, the status
    of every port (idle ones too) and whether the station is reachable.
  - Sessions tab: for every port with a car plugged in, start time, elapsed time,
    energy, power, voltage, current and the driver.

Nothing here writes to ChargePoint (reads only) and nothing here touches poller.py.

Privacy: the page contains the driver's full name. ``parse_station_sessions``
reduces it to initials and never returns the name, username or email.

Usage (prints a summary with initials only):
    python admin_sessions.py 99037 1958701
Seed cookies come from CHARGEPOINT_ADMIN_COOKIE (value) or CHARGEPOINT_ADMIN_COOKIE_FILE
(default ~/.chargepoint_admin_token.txt); either may be a bare ``Cookie:`` header value or
a "Copy as cURL" command. The portal rotates its cookies (2h) on every response, so the
latest values are saved to CHARGEPOINT_ADMIN_STATE_PATH (default
~/.chargepoint_admin_cookie_state) and preferred on the next run.
"""
from __future__ import annotations

import html as html_lib
import logging
import os
import re
import shlex
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

BASE_URL = "https://na.chargepoint.com"
DEFAULT_COOKIE_FILE = "~/.chargepoint_admin_token.txt"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

# The page prints local time with an abbreviation, e.g. "2026-11-20 14:32:43 (PST)".
_TZ_OFFSETS_H = {
    "UTC": 0, "GMT": 0,
    "EST": -5, "EDT": -4, "CST": -6, "CDT": -5,
    "MST": -7, "MDT": -6, "PST": -8, "PDT": -7,
}


class AdminPortalError(Exception):
    """Fetch failed or the page is not the expected station page."""


class AdminSessionExpired(AdminPortalError):
    """Cookies were rejected (login page / captcha instead of the station page)."""


class AdminParseError(AdminPortalError):
    """The page loaded but the status or Sessions section was not found or changed shape."""


# --------------------------------------------------------------------------- parsing

_SESSIONS_START = re.compile(r'id="sessionsContainer"')
_PORT_HEADING = re.compile(
    r'<h3[^>]*class="childH3"[^>]*>\s*<span>\s*Port\s*(\d+)\s*</span>', re.I
)
_PAIR = re.compile(
    r'<label>\s*([^<]*?)\s*</label>\s*</div>\s*'
    r'<div class="rightColumnItem">\s*(.*?)\s*</div>\s*</div>',
    re.S,
)


def _text(fragment: str) -> str:
    fragment = re.sub(r"<[^>]+>", "", fragment)
    fragment = html_lib.unescape(fragment).replace("\xa0", " ")
    return re.sub(r"\s+", " ", fragment).strip()


def _number(value: str) -> Optional[float]:
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)", value or "")
    return float(m.group(1)) if m else None


def initials(full_name: str) -> str:
    """'chuck kamas' -> 'CK'; max 3 letters; empty string if no usable letters."""
    words = re.findall(r"[^\W\d_]+", full_name or "", re.UNICODE)
    return "".join(w[0].upper() for w in words[:3])


def parse_local_time(value: str) -> Optional[datetime]:
    """'2026-11-20 14:32:43 (PST)' -> aware UTC datetime. None if unparseable."""
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*(?:\((\w+)\))?", value or "")
    if not m:
        return None
    abbr = (m.group(2) or "UTC").upper()
    if abbr not in _TZ_OFFSETS_H:
        return None  # unknown zone: better no time than a wrong time
    naive = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    return (naive - timedelta(hours=_TZ_OFFSETS_H[abbr])).replace(tzinfo=timezone.utc)


def parse_elapsed(value: str) -> Optional[int]:
    """'02:15:11' -> seconds. Also accepts 'MM:SS'."""
    parts = re.findall(r"\d+", value or "")
    if len(parts) == 3:
        h, m, s = map(int, parts)
    elif len(parts) == 2:
        h, (m, s) = 0, map(int, parts)
    else:
        return None
    return h * 3600 + m * 60 + s


def _session_from_pairs(pairs: Dict[str, str]) -> Dict[str, Any]:
    started = parse_local_time(pairs.get("Start Time", ""))
    return {
        "driver_initials": initials(pairs.get("Driver Name", "")),
        "started_at": started.isoformat() if started else None,
        "elapsed_seconds": parse_elapsed(pairs.get("Elapsed Time", "")),
        "energy_kwh": _number(pairs.get("Total Energy", "")),
        "power_kw": _number(pairs.get("Power", "")),
        "voltage_v": _number(pairs.get("Voltage", "")),
        "current_a": _number(pairs.get("Current", "")),
    }


def parse_station_sessions(page: str) -> Dict[str, Dict[str, Any]]:
    """
    Return {port_number_str: session_dict} for ports with an active session.
    An empty dict means "the portal says there are no active sessions".
    Raises AdminParseError if the Sessions section is missing or unrecognisable, so
    callers never mistake a changed page for an idle station.
    """
    m = _SESSIONS_START.search(page)
    if not m:
        raise AdminParseError("sessionsContainer not found in station page")

    # The section has no clean closing tag; it is followed by inline <script>.
    tail = page[m.end():]
    end = tail.find("<script")
    section = tail[: end if end != -1 else len(tail)]

    headings = list(_PORT_HEADING.finditer(section))
    if not headings:
        if re.search(r"No active sessions", section, re.I):
            return {}
        raise AdminParseError("no 'Port N' blocks and no 'No active sessions' text")

    out: Dict[str, Dict[str, Any]] = {}
    for i, h in enumerate(headings):
        chunk_end = headings[i + 1].start() if i + 1 < len(headings) else len(section)
        pairs = {
            _text(label): _text(value)
            for label, value in _PAIR.findall(section[h.end():chunk_end])
        }
        if "Start Time" not in pairs and "Power" not in pairs:
            raise AdminParseError(f"Port {h.group(1)} block has no session fields")
        out[h.group(1)] = _session_from_pairs(pairs)
    return out


_STATION_NAME = re.compile(r"<p>\s*<b>\s*Station\s*</b>(.*?)</p>", re.S | re.I)
_NUM_PORTS = re.compile(r"Number of Ports\s*</dt>\s*<dd>\s*(\d+)\s*</dd>", re.I)
# Status / Actions tab rows: <dt><label>Station Status </label></dt><dd> ... </dd>
_STATUS_ROW = re.compile(r"<label>\s*([^<]*?)\s*</label>\s*</dt>\s*<dd>(.*?)</dd>", re.S)
_P = re.compile(r"<p>(.*?)</p>", re.S)
# Live server sends "<p>Port 1: <p>AVAILABLE</p></p>" (nested); a browser-saved copy
# normalises it to "Port 1: </p><p>AVAILABLE</p>". Accept both.
_PORT_STATUS = re.compile(r"Port\s*(\d+)\s*:\s*(?:</p>\s*)?<p>(.*?)</p>", re.S | re.I)


def _status_values(dd: str) -> list:
    """Non-empty <p> texts of a status row, minus the 'as of <time>' stamps."""
    out = []
    for p in _P.findall(dd):
        t = _text(p)
        if t and not t.lower().startswith("as of"):
            out.append(t)
    return out


def parse_station_status(page: str) -> Dict[str, Any]:
    """
    Status / Actions tab of a station page:
      {"name": ["SAMTEC", "SAMTEC 01"], "port_count": 2,
       "station_status": "OCCUPIED", "network_status": "REACHABLE",
       "ports": {"1": "OCCUPIED", "2": "AVAILABLE"}}
    Status words are returned exactly as the portal prints them (upper case).
    name / port_count / station_status / network_status are None when absent.
    Raises AdminParseError when there is no Port Status row and no port count, so a
    changed page is never mistaken for a station with no ports.
    """
    m = _STATION_NAME.search(page)
    name = [p.strip() for p in _text(m.group(1)).split("/") if p.strip()] if m else []

    m = _NUM_PORTS.search(page)
    port_count = int(m.group(1)) if m else None

    # The General tab also has a "Station Status" (Active/Inactive) but without <label>;
    # start at the Status / Actions tab when it is marked, to be safe.
    start = page.find('id="statusContainer"')
    rows: Dict[str, str] = {}
    for label, dd in _STATUS_ROW.findall(page[start if start >= 0 else 0:]):
        rows.setdefault(_text(label), dd)

    if "Port Status" not in rows and port_count is None:
        raise AdminParseError("no Port Status row and no Number of Ports in station page")

    ports = {
        num: _text(val).upper()
        for num, val in _PORT_STATUS.findall(rows.get("Port Status", ""))
        if _text(val)
    }

    def first(label: str) -> Optional[str]:
        vals = _status_values(rows.get(label, ""))
        return vals[0].upper() if vals else None

    return {
        "name": name,
        "port_count": port_count,
        "station_status": first("Station Status"),
        "network_status": first("Network Status"),
        "ports": ports,
    }


def parse_waitlist(payload: Any) -> Dict[str, Any]:
    """
    Reduce a ``/community/getStationQueueDetail`` JSON reply to
    ``{"count": N, "drivers": [{"name": "alias", "state": "WAITING"}, ...]}`` in queue
    order. ``name`` is the portal's username/alias for the driver (its only waitlist
    identity; real names are not in this reply).

    Private keys (leading underscore) are for in-process use and must be stripped before
    anything is written out: per-driver ``_id`` (subscriber id, to de-duplicate stations
    sharing one waitlist) and ``_charging`` ([{"name", "port"}] of drivers currently
    charging, to learn alias -> initials). Raises AdminParseError on an unrecognised
    shape so a changed API is never mistaken for an empty waitlist.
    """
    message = None
    if isinstance(payload, dict) and payload.get("status") == 1:
        response = payload.get("response")
        message = response.get("message") if isinstance(response, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("queueUsers"), list):
        raise AdminParseError("unrecognised waitlist reply")
    users = [u for u in message["queueUsers"] if isinstance(u, dict)]

    def _pos(u: Dict[str, Any]) -> float:
        pos = u.get("position")
        return float(pos) if isinstance(pos, (int, float)) else float("inf")

    drivers = []
    for u in sorted(users, key=_pos):  # stable: ties keep portal order
        d = {
            "name": str(u.get("subscriberEvatarName") or "").strip(),
            "state": str(u.get("portQueueState") or ""),
        }
        if u.get("subscriberId") not in (None, ""):
            d["_id"] = str(u["subscriberId"])
        drivers.append(d)

    charging = []
    for u in message.get("chargingUsers") or []:
        if isinstance(u, dict) and u.get("subscriberEvatarName") and u.get("outletNumber") not in (None, ""):
            charging.append(
                {"name": str(u["subscriberEvatarName"]).strip(), "port": str(u["outletNumber"])}
            )
    return {"count": len(drivers), "drivers": drivers, "_charging": charging}


# --------------------------------------------------------------------------- fetching


def parse_cookie_text(raw: str) -> Dict[str, str]:
    """
    Return {'cookie': ..., 'user_agent': ...} from text holding either a bare
    Cookie header value or a pasted 'Copy as cURL' command (uses its -b/-H cookie).
    """
    raw = (raw or "").strip()
    if not raw:
        raise AdminPortalError("admin cookie text is empty")
    if not raw.startswith("curl"):
        return {"cookie": raw.replace("\n", "").strip(), "user_agent": DEFAULT_USER_AGENT}

    args = shlex.split(raw.replace("\\\n", " "))
    cookie, ua = "", DEFAULT_USER_AGENT
    for i, a in enumerate(args[:-1]):
        nxt = args[i + 1]
        if a in ("-b", "--cookie"):
            cookie = nxt
        elif a in ("-H", "--header"):
            name, _, val = nxt.partition(":")
            if name.strip().lower() == "cookie" and not cookie:
                cookie = val.strip()
            elif name.strip().lower() == "user-agent":
                ua = val.strip()
    if not cookie:
        raise AdminPortalError("no cookies found in curl command")
    return {"cookie": cookie, "user_agent": ua}


def load_cookie_header(path: str) -> Dict[str, str]:
    try:
        raw = Path(path).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise AdminPortalError(f"cannot read cookie file {path}: {exc}") from exc
    return parse_cookie_text(raw)


def load_seed_auth_from_env() -> Optional[Dict[str, str]]:
    """
    Seed credentials, or None when the admin integration is not configured.
    CHARGEPOINT_ADMIN_COOKIE (value) wins over
    CHARGEPOINT_ADMIN_COOKIE_FILE.
    """
    value = (os.environ.get("CHARGEPOINT_ADMIN_COOKIE") or "").strip()
    if value:
        return parse_cookie_text(value)
    path = (os.environ.get("CHARGEPOINT_ADMIN_COOKIE_FILE") or "").strip()
    if path:
        return load_cookie_header(path)
    return None


def _cookie_dict(header: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in header.split(";"):
        name, sep, val = part.strip().partition("=")
        if sep and name:
            out[name] = val
    return out


def _cookie_header(cookies: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def default_state_path() -> Path:
    return Path(
        os.environ.get("CHARGEPOINT_ADMIN_STATE_PATH") or "~/.chargepoint_admin_cookie_state"
    ).expanduser()


def _load_state(path: Path) -> Optional[Dict[str, str]]:
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return {"cookie": text, "user_agent": DEFAULT_USER_AGENT} if text else None


def _save_state(path: Path, cookie: str) -> None:
    """Atomically persist the rotated cookies (0600). Never raises."""
    tmp = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as fh:
            fh.write(cookie)
            tmp = fh.name
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = ""
    except OSError as exc:
        logger.warning("Could not persist refreshed admin cookies: %s", exc)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


def fetch_station_page(station_id: int, auth: Dict[str, str], timeout: int = 60) -> str:
    import requests  # local import: parsing/tests need no network library

    url = f"{BASE_URL}/index.php/station_info_view/{int(station_id)}"
    headers = {
        "Cookie": auth["cookie"],
        "User-Agent": auth["user_agent"],
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": BASE_URL + "/",
    }
    resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
    if resp.status_code in (301, 302, 303, 307, 308, 401, 403):
        raise AdminSessionExpired(
            f"station {station_id}: HTTP {resp.status_code} "
            "(cookies expired or blocked by bot protection)"
        )
    if resp.status_code != 200:
        raise AdminPortalError(f"station {station_id}: HTTP {resp.status_code}")
    if "sessionsContainer" not in resp.text:
        # 200 but not the station page: login form or captcha interstitial.
        raise AdminSessionExpired(f"station {station_id}: page is not the station view")
    # Portal re-issues auth-session / ci_ui_session (2h) on every response. Merge
    # them so the session stays alive as long as we keep polling.
    rotated = getattr(resp, "cookies", None)
    if rotated:
        jar = _cookie_dict(auth["cookie"])
        jar.update({c.name: c.value for c in rotated})
        auth["cookie"] = _cookie_header(jar)
    return resp.text


def fetch_waitlist(station_id: int, auth: Dict[str, str], timeout: int = 60) -> Dict[str, Any]:
    """
    Waitlist for one station (read-only POST, same call the portal's Waitlist tab makes).
    Merges any rotated cookies into ``auth`` like fetch_station_page does.
    """
    import requests  # local import: parsing/tests need no network library

    sid = int(station_id)
    headers = {
        "Cookie": auth["cookie"],
        "User-Agent": auth["user_agent"],
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{BASE_URL}/index.php/station_info_view/{sid}",
    }
    resp = requests.post(
        f"{BASE_URL}/community/getStationQueueDetail",
        data={"deviceDetailId": "x", "deviceId": str(sid)},
        headers=headers,
        timeout=timeout,
        allow_redirects=False,
    )
    if resp.status_code in (301, 302, 303, 307, 308, 401, 403):
        raise AdminSessionExpired(f"station {sid} waitlist: HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise AdminPortalError(f"station {sid} waitlist: HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise AdminParseError(f"station {sid} waitlist: reply is not JSON") from exc
    rotated = getattr(resp, "cookies", None)
    if rotated:
        jar = _cookie_dict(auth["cookie"])
        jar.update({c.name: c.value for c in rotated})
        auth["cookie"] = _cookie_header(jar)
    return parse_waitlist(body)


def _collect_waitlist(
    station_id: int,
    auth: Dict[str, str],
    waitlists: Optional[Dict[str, Dict[str, Any]]],
    sessions: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    if waitlists is None:
        return
    try:
        wl = fetch_waitlist(station_id, auth)
    except AdminPortalError as exc:  # includes expiry: the sessions already read are valid
        logger.warning("Admin station %s waitlist unreadable: %s", station_id, exc)
        return
    # Learn alias -> initials: the same car appears in the queue reply (alias, port) and
    # the Sessions section (full name -> initials, port).
    learned: Dict[str, str] = {}
    for c in wl.pop("_charging", []):
        ini = ((sessions or {}).get(c["port"]) or {}).get("driver_initials")
        if ini:
            learned[c["name"]] = ini
    wl["_learned"] = learned
    waitlists[str(station_id)] = wl


def read_station(station_id: int, auth: Dict[str, str]) -> Dict[str, Any]:
    """{"status": parse_station_status(...), "sessions": parse_station_sessions(...)}."""
    page = fetch_station_page(station_id, auth)
    return {"status": parse_station_status(page), "sessions": parse_station_sessions(page)}


def fetch_stations(
    station_ids: Iterable[int],
    seed_auth: Dict[str, str],
    state_path: Optional[Path] = None,
    waitlists: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    {station_id_str: {"status": {...}, "sessions": {port: session}}} for every station
    that could be read (see read_station).

    Credentials: the rotated cookies saved by the previous run are tried first,
    then the seed cookies. Raises AdminSessionExpired if none is accepted.
    A station that fails for another reason is logged and left out of the result,
    never reported as idle.

    If ``waitlists`` is a dict, each station's waitlist (see parse_waitlist) is also
    fetched with the same credentials and stored in it as ``waitlists[station_id_str]``.
    A waitlist that cannot be read is logged and left out; it never affects the rest.
    """
    state_path = state_path or default_state_path()
    ids = [int(i) for i in station_ids]
    if not ids:
        return {}

    saved = _load_state(state_path)
    if saved:
        saved["user_agent"] = seed_auth["user_agent"]  # bot protection ties cookie to UA
    candidates, seen = [], set()
    for auth in (saved, seed_auth):
        if auth and auth["cookie"] not in seen:
            seen.add(auth["cookie"])
            candidates.append(dict(auth))

    result: Dict[str, Dict[str, Any]] = {}
    last_expired: Optional[AdminSessionExpired] = None
    for auth in candidates:
        try:
            first = read_station(ids[0], auth)
        except AdminSessionExpired as exc:
            logger.warning("Admin cookies rejected (%s).", exc)
            last_expired = exc
            continue
        except AdminPortalError as exc:
            logger.warning("Admin station %s unreadable: %s", ids[0], exc)
            first = None
        if first is not None:
            result[str(ids[0])] = first
            _collect_waitlist(ids[0], auth, waitlists, first["sessions"])
        for sid in ids[1:]:
            try:
                station = read_station(sid, auth)
            except AdminSessionExpired:
                raise
            except AdminPortalError as exc:
                logger.warning("Admin station %s unreadable: %s", sid, exc)
                continue
            result[str(sid)] = station
            _collect_waitlist(sid, auth, waitlists, station["sessions"])
        _save_state(state_path, auth["cookie"])
        return result

    raise last_expired or AdminSessionExpired("no admin cookies available")


def _main(argv: list) -> int:
    if not argv:
        print(__doc__)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    seed = load_seed_auth_from_env() or load_cookie_header(DEFAULT_COOKIE_FILE)
    try:
        result = fetch_stations([int(x) for x in argv], seed)
    except AdminPortalError as exc:
        print(f"ERROR {type(exc).__name__}: {exc}")
        return 1
    for sid in argv:
        station = result.get(str(int(sid)))
        if station is None:
            print(f"station {sid}: unreadable (see warnings)")
            continue
        print(f"station {sid}: {station['status']}")
        if not station["sessions"]:
            print(f"station {sid}: no active sessions")
        for port, sess in sorted(station["sessions"].items()):
            print(f"station {sid} port {port}: {sess}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
