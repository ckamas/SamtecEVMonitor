#!/usr/bin/env python3
"""
Fetch ChargePoint station status once and push to Firebase Realtime Database (/stations).
Run in a loop on the Raspberry Pi (RPI/payload/run.sh) or locally by setting the same env vars.

Everything comes from the ChargePoint admin portal (admin_sessions.py): port status,
reachability, and live session detail. It needs org-admin cookies
(CHARGEPOINT_ADMIN_COOKIE or CHARGEPOINT_ADMIN_COOKIE_FILE); there is no driver login.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import firebase_admin
from firebase_admin import credentials, db

import admin_sessions

# alias (portal username) -> initials, learned automatically; see learn/apply below.
ALIAS_TABLE_PATH = Path(
    os.getenv("CHARGEPOINT_ALIAS_TABLE_PATH") or os.path.expanduser("~/.chargepoint_alias_initials.json")
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
)
logger = logging.getLogger(__name__)


def _parse_station_ids(raw: str) -> List[int]:
    ids: List[int] = []
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        ids.append(int(part))
    return ids


def _status_tokens(status: str, status_v2: str) -> Set[str]:
    """Split ChargePoint status strings into alphanumeric tokens."""
    raw = f"{status_v2 or ''} {status or ''}".strip().lower()
    return set(re.findall(r"[a-z0-9]+", raw))


def _normalize_port_status(status: str, status_v2: str) -> str:
    """
    Map ChargePoint status strings to: Available | Charging | Complete | Unavailable.
    The admin portal prints e.g. AVAILABLE / OCCUPIED (a car is plugged in, whether or
    not it is drawing current: that is decided from the session's amps).
    Unknown values are passed through in Title Case for visibility.

    Matching is token-based so substrings cannot false-positive: e.g.
    "unavailable" must not match "available", and "not_charging" must not
    match "charg"/"charging".
    """
    tokens = _status_tokens(status, status_v2)
    if not tokens:
        return "Unknown"

    if {"fully", "charged"} <= tokens or tokens & {
        "finish",
        "finished",
        "complete",
        "completed",
        "done",
        "stopped",
    }:
        return "Complete"

    if (
        tokens & {"fault", "faulted", "offline", "unavailable", "unreachable"}
        or {"out", "service"} <= tokens
        or tokens == {"unknown"}
    ):
        return "Unavailable"

    if "not" in tokens and "charging" in tokens:
        return "Available"

    if (
        tokens & {
            "charging",
            "occupied",
            "inuse",
            "preparing",
            "prepare",
            "prepared",
            "suspended",
            "suspend",
            "session",
            "active",
        }
        or {"in", "use"} <= tokens
    ):
        return "Charging"

    if tokens & {"available", "free", "idle", "ready"}:
        return "Available"

    return (status_v2 or status or "Unknown").replace("_", " ").title()


def _rtdb_map(obj: Any) -> Dict[str, Any]:
    """
    Firebase Realtime Database may return a list instead of a dict when keys look
    like a dense integer sequence. Normalize to string-keyed dict.

    If we write keys "1" and "2", RTDB can return [None, value1, value2].
    Preserve the actual array index as the key so previous port "1" still
    matches current port "1".
    """
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return {str(k): v for k, v in obj.items()}
    if isinstance(obj, list):
        out: Dict[str, Any] = {}
        for i, v in enumerate(obj):
            if v is not None:
                out[str(i)] = v
        return out
    return {}


def _session_occupancy_bucket(label: str) -> str:
    """available vs still plugged / in use (charging or CP-reported complete)."""
    n = (label or "").strip().lower()
    if n == "available":
        return "available"
    return "occupied"


def enrich_stations_with_port_sessions(
    prev_root: Dict[str, Any], stations: Dict[str, Any]
) -> None:
    """Attach port_sessions.started_at per port when occupied; clear when available."""
    prev_root = prev_root or {}
    prev_stations: Dict[str, Any] = {
        k: v
        for k, v in prev_root.items()
        if k not in ("last_updated", "charging_limit_minutes") and isinstance(v, dict)
    }
    now_iso = datetime.now(timezone.utc).isoformat()

    for sid, entry in list(stations.items()):
        if not isinstance(entry, dict) or entry.get("error"):
            continue
        prev_entry = prev_stations.get(sid) or {}
        if not isinstance(prev_entry, dict):
            prev_entry = {}
        prev_ports = _rtdb_map(prev_entry.get("ports"))
        prev_sess = _rtdb_map(prev_entry.get("port_sessions"))
        ports = _rtdb_map(entry.get("ports"))
        if not ports:
            continue

        new_sess: Dict[str, Dict[str, str]] = {}
        for pk, label in ports.items():
            pk_s = str(pk)
            label_s = str(label)
            prev_label = str(prev_ports.get(pk_s) or "")
            was_occ = _session_occupancy_bucket(prev_label) == "occupied"
            is_occ = _session_occupancy_bucket(label_s) == "occupied"

            if not is_occ:
                continue

            old_start = (prev_sess.get(pk_s) or {}).get("started_at")
            if not was_occ or not old_start:
                started_at = now_iso
            else:
                started_at = old_start

            new_sess[pk_s] = {"started_at": started_at}

        if new_sess:
            entry["port_sessions"] = new_sess
        elif "port_sessions" in entry:
            del entry["port_sessions"]


def enrich_stations_with_admin_sessions(
    stations: Dict[str, Any],
    admin: Dict[str, Dict[str, Dict[str, Any]]],
    now: datetime | None = None,
) -> None:
    """
    Merge admin-portal session details into stations[sid]["port_sessions"][port].

    The port status stays authoritative for *whether* a port is occupied; session
    data only adds detail to ports that already have a session entry. The portal's
    real start time replaces the poller's "first seen" guess (which is late for cars
    that were already plugged in when polling began).
    """
    now = now or datetime.now(timezone.utc)
    observed = now.isoformat()
    for sid, ports in (admin or {}).items():
        entry = stations.get(str(sid))
        if not isinstance(entry, dict) or entry.get("error"):
            continue
        psessions = entry.get("port_sessions")
        if not isinstance(psessions, dict):
            continue
        for pk, adm in (ports or {}).items():
            sub = psessions.get(str(pk))
            if not isinstance(sub, dict):
                continue  # port not occupied per its status: ignore stale session row
            started = adm.get("started_at")
            if started:
                try:
                    start_ms = _iso_to_utc_ms(started)
                except ValueError:
                    start_ms = 0
                # Reject unparseable or future start times (clock/zone mistakes).
                if 0 < start_ms <= int(now.timestamp() * 1000) + 5 * 60 * 1000:
                    sub["started_at"] = started
                    sub["started_source"] = "admin"
            for src, dst in (
                ("driver_initials", "driver_initials"),
                ("energy_kwh", "energy_kwh"),
                ("power_kw", "power_kw"),
                ("voltage_v", "voltage_v"),
                ("current_a", "current_a"),
            ):
                val = adm.get(src)
                if val not in (None, ""):
                    sub[dst] = val
            sub["admin_observed_at"] = observed


def load_alias_table(path: Path = None) -> Dict[str, str]:
    """{alias.casefold(): initials}. Missing/corrupt file -> {} (it is only a convenience)."""
    try:
        data = json.loads((path or ALIAS_TABLE_PATH).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if k and v}


def save_alias_table(table: Dict[str, str], path: Path = None) -> None:
    path = path or ALIAS_TABLE_PATH
    temporary_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary_path = handle.name
            os.fchmod(handle.fileno(), 0o600)
            json.dump(table, handle, indent=1, sort_keys=True)
        os.replace(temporary_path, path)
        temporary_path = ""
    except OSError as exc:
        logger.warning("Could not save alias table: %s", exc)
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


# Amps at/above which a car counts as actively charging. Mirrors ACTIVE_AMPS_MIN in index.html.
ACTIVE_AMPS_MIN = 7.0


def reconcile_ports_with_admin(
    stations: Dict[str, Any], admin: Dict[str, Dict[str, Dict[str, Any]]]
) -> int:
    """
    Let a port's live session correct its status label. Returns how many ports changed.

    The portal's port status can say "Unavailable"/"Unknown" (station unreachable) or
    lag behind while the Sessions tab still shows a live session. For a port with a
    session, when the label is not already Charging/Complete:
      - drawing >= ACTIVE_AMPS_MIN  -> "Charging"
      - otherwise, if the label is not "Available" -> "Complete" (plugged in, idle)
      - "Available" with an idle session is ambiguous and left alone.
    This only ever adds occupancy; it never clears a car the port status reports.
    Ports the station does not list are not invented.
    ``admin`` is {station_id: {port: session}}.
    """
    changed = 0
    for sid, sessions in (admin or {}).items():
        entry = stations.get(str(sid))
        if not isinstance(entry, dict) or entry.get("error") or entry.get("source") != "admin":
            continue
        ports = entry.get("ports")
        if not isinstance(ports, dict):
            continue
        for pk, sess in (sessions or {}).items():
            pk_s = str(pk)
            if pk_s not in ports or not isinstance(sess, dict):
                continue
            label = str(ports[pk_s])
            if label in ("Charging", "Complete"):
                continue
            amps = sess.get("current_a")
            if isinstance(amps, (int, float)) and amps >= ACTIVE_AMPS_MIN:
                new = "Charging"
            elif label != "Available":
                new = "Complete"
            else:
                continue
            logger.info(
                "Station %s port %s: status %r overridden to %r by its live session "
                "(%s A).", sid, pk_s, label, new, amps,
            )
            ports[pk_s] = new
            changed += 1
    return changed


def enrich_stations_with_waitlists(
    stations: Dict[str, Any],
    waitlists: Dict[str, Dict[str, Any]],
    aliases: Dict[str, str] = None,
) -> bool:
    """
    Attach stations[sid]["waitlist"] = {count, drivers:[{label, state}]}.

    ``label`` is the driver's initials when the alias table knows that username, else the
    whole username. ``aliases`` ({alias.casefold(): initials}) is updated in place with
    anything newly learned from charging drivers; returns True if it changed.

    The portal can report one shared waitlist from several stations, so a driver is
    listed under the first station that reports them and counted once overall. Private
    keys (``_id``, ``_learned``) are stripped and never written out.
    """
    aliases = {} if aliases is None else aliases
    changed = False
    for wl in (waitlists or {}).values():  # learn from every reply, even for skipped stations
        for name, initials in ((wl or {}).get("_learned") or {}).items():
            key = str(name).casefold()
            if key and initials and aliases.get(key) != initials:
                aliases[key] = str(initials)
                changed = True

    seen: Set[str] = set()
    for sid, wl in (waitlists or {}).items():
        entry = stations.get(str(sid))
        if not (isinstance(entry, dict) and not entry.get("error") and isinstance(wl, dict)):
            continue
        drivers = []
        for d in wl.get("drivers") or []:
            ident = d.get("_id")
            if ident is not None:
                if ident in seen:
                    continue
                seen.add(ident)
            name = str(d.get("name") or "")
            drivers.append(
                {"label": aliases.get(name.casefold()) or name or "?", "state": d.get("state", "")}
            )
        entry["waitlist"] = {"count": len(drivers), "drivers": drivers}
    return changed


def _iso_to_utc_ms(iso: str) -> int:
    if not iso:
        return 0
    s = str(iso).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _policy_deadline_ms(
    sid: str,
    pk_s: str,
    started_at: str,
    limit_minutes: int,
) -> int:
    start_ms = _iso_to_utc_ms(started_at)
    if start_ms <= 0:
        return 0
    return start_ms + limit_minutes * 60 * 1000


def enrich_policy_complete_since(
    prev_root: Dict[str, Any],
    stations: Dict[str, Any],
    limit_minutes: int,
) -> None:
    """
    Set port_sessions[p].policy_complete_since (UTC ISO) the first time the co-op
    deadline is passed while still occupied; clear when back inside the window.
    Survives page reloads for “Complete · Xm” display.
    """
    prev_stations: Dict[str, Any] = {
        k: v
        for k, v in (prev_root or {}).items()
        if k not in ("last_updated", "charging_limit_minutes") and isinstance(v, dict)
    }
    now_iso = datetime.now(timezone.utc).isoformat()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    for sid, entry in list(stations.items()):
        if not isinstance(entry, dict) or entry.get("error"):
            continue
        prev_entry = prev_stations.get(sid) or {}
        prev_ps = _rtdb_map(prev_entry.get("port_sessions"))
        ports = _rtdb_map(entry.get("ports"))
        psessions = entry.get("port_sessions")
        psessions = _rtdb_map(psessions) if psessions is not None else {}
        if not psessions:
            continue

        for pk_s, sub in list(psessions.items()):
            if not isinstance(sub, dict):
                continue
            started = sub.get("started_at")
            if not started:
                continue
            label_s = str(ports.get(pk_s, "") or "")
            if _session_occupancy_bucket(label_s) != "occupied":
                continue
            deadline = _policy_deadline_ms(
                str(sid), str(pk_s), str(started), limit_minutes
            )
            if deadline <= 0:
                continue
            prev_sub = prev_ps.get(pk_s) or {}
            if not isinstance(prev_sub, dict):
                prev_sub = {}
            if now_ms >= deadline:
                existing = prev_sub.get("policy_complete_since")
                sub = {**sub, "policy_complete_since": existing or now_iso}
            else:
                sub = {k: v for k, v in sub.items() if k != "policy_complete_since"}
            psessions[pk_s] = sub
        entry["port_sessions"] = psessions


KNOWN_PORT_LABELS = ("Available", "Charging", "Complete", "Unavailable")


ORPHAN_POLLS_TO_CLEAR = 3  # consecutive polls of OCCUPIED-with-no-session before "Available"


def clear_stale_occupied_ports(
    prev_root: Dict[str, Any],
    stations: Dict[str, Any],
    sessions: Dict[str, Dict[str, Any]],
    threshold: int = ORPHAN_POLLS_TO_CLEAR,
) -> int:
    """
    A port the portal calls OCCUPIED but whose Sessions tab has no session is usually a
    stale status after an unplug. Once that has held for ``threshold`` consecutive polls
    the port is shown "Available". The running count is stored in the station entry's
    ``orphan_polls`` ({port: n}) so it survives between runs. Returns ports cleared.
    Only stations whose sessions were actually read are considered.
    """
    prev_stations = _rtdb_map(prev_root)
    cleared = 0
    for sid, sess in (sessions or {}).items():
        entry = stations.get(str(sid))
        if not isinstance(entry, dict) or entry.get("error") or entry.get("source") != "admin":
            continue
        ports = entry.get("ports")
        if not isinstance(ports, dict):
            continue
        prev_entry = prev_stations.get(str(sid))
        prev_counts = _rtdb_map(prev_entry.get("orphan_polls")) if isinstance(prev_entry, dict) else {}
        counts: Dict[str, int] = {}
        for pk, label in ports.items():
            pk_s = str(pk)
            if label != "Charging" or pk_s in (sess or {}):
                continue
            try:
                n = int(prev_counts.get(pk_s) or 0) + 1
            except (TypeError, ValueError):
                n = 1
            if n >= threshold:
                logger.info(
                    "Station %s port %s: OCCUPIED with no session for %d polls; showing Available.",
                    sid, pk_s, n,
                )
                ports[pk_s] = "Available"
                cleared += 1
            counts[pk_s] = n  # keep counting so it stays Available while the portal stays stale
        if counts:
            entry["orphan_polls"] = counts
    return cleared


def build_station_entry(sid: str, station: Dict[str, Any], now_iso: str) -> Dict[str, Any]:
    """
    /stations/<sid> entry from admin_sessions.read_station() output.

    Every port the station has is listed (from Port Status, padded to Number of Ports),
    so idle ports show as Available. When the portal says the station is not
    REACHABLE, its port statuses are stale and every port is "Unavailable"
    (reconcile_ports_with_admin can still mark a port with a live session occupied).
    """
    status = station.get("status") or {}
    network = status.get("network_status")
    reachable = network is None or network == "REACHABLE"

    raw_ports: Dict[str, str] = {str(k): str(v) for k, v in (status.get("ports") or {}).items()}
    count = status.get("port_count")
    if isinstance(count, int):
        for n in range(1, count + 1):
            raw_ports.setdefault(str(n), "")

    ports: Dict[str, str] = {}
    for pk in sorted(raw_ports, key=lambda k: int(k) if k.isdigit() else 0):
        label = _normalize_port_status(raw_ports[pk], "") if reachable else "Unavailable"
        if label not in KNOWN_PORT_LABELS:
            logger.warning(
                "Station %s port %s: unrecognised portal status %r (shown as %r).",
                sid, pk, raw_ports[pk], label,
            )
        ports[pk] = label

    entry: Dict[str, Any] = {
        "device_id": int(sid) if str(sid).isdigit() else sid,
        "name": status.get("name") or [],
        "station_status": status.get("station_status"),
        "network_status": network,
        "ports": ports,
        "source": "admin",
        "updated_at": now_iso,
    }
    return {k: v for k, v in entry.items() if v is not None}


def stations_from_portal(
    station_ids: List[int], portal: Dict[str, Dict[str, Any]], now_iso: str
) -> Dict[str, Any]:
    """One entry per configured station; ones the portal could not read get an error entry."""
    stations: Dict[str, Any] = {}
    for sid in station_ids:
        key = str(sid)
        station = (portal or {}).get(key)
        if station is None:
            stations[key] = {"error": "admin portal page unreadable", "updated_at": now_iso}
        else:
            stations[key] = build_station_entry(key, station, now_iso)
    return stations


def init_firebase(database_url: str) -> None:
    if not database_url:
        raise SystemExit("FIREBASE_DATABASE_URL is required for Realtime Database.")

    if firebase_admin._apps:
        return

    key_raw = (os.getenv("FIREBASE_KEY") or "").strip()
    if key_raw:
        try:
            info = json.loads(key_raw)
        except json.JSONDecodeError as exc:
            raise SystemExit("FIREBASE_KEY must be valid JSON (service account).") from exc
        cred = credentials.Certificate(info)
    else:
        path = (os.getenv("FIREBASE_CREDENTIALS_PATH") or "firebase-key.json").strip()
        if not os.path.isfile(path):
            raise SystemExit(
                "Set FIREBASE_KEY to the service account JSON string, "
                "or set FIREBASE_CREDENTIALS_PATH to an existing key file."
            )
        cred = credentials.Certificate(path)

    firebase_admin.initialize_app(cred, {"databaseURL": database_url})


def main() -> None:
    # Configuration from the environment (.env locally, the Pi's env files on the kiosk)
    station_raw = (os.getenv("CHARGEPOINT_STATION_IDS") or "").strip()
    database_url = (os.getenv("FIREBASE_DATABASE_URL") or "").strip()

    if not station_raw:
        logger.error("Set CHARGEPOINT_STATION_IDS (comma-separated device IDs).")
        sys.exit(1)
    try:
        seed = admin_sessions.load_seed_auth_from_env()
    except admin_sessions.AdminPortalError as exc:
        logger.error("Admin portal cookies unusable: %s", exc)
        sys.exit(1)
    if seed is None:
        logger.error(
            "Set CHARGEPOINT_ADMIN_COOKIE_FILE (a 'Copy as cURL' of a na.chargepoint.com "
            "station_info_view request) or CHARGEPOINT_ADMIN_COOKIE."
        )
        sys.exit(1)

    station_ids = _parse_station_ids(station_raw)
    init_firebase(database_url)

    waitlists: Dict[str, Dict[str, Any]] = {}
    try:
        portal = admin_sessions.fetch_stations(station_ids, seed, None, waitlists)
    except admin_sessions.AdminSessionExpired as exc:
        logger.error(
            "Admin portal session expired (%s). Capture fresh cookies from "
            "na.chargepoint.com and push them (RPI/push-admin-cookie.sh or the :8081 page).",
            exc,
        )
        sys.exit(1)
    logger.info("Admin portal read %d of %d station(s).", len(portal), len(station_ids))

    ref = db.reference("/stations")
    prev_root = ref.get() or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = stations_from_portal(station_ids, portal, now_iso)
    sessions = {sid: st.get("sessions") or {} for sid, st in portal.items()}
    # Live sessions correct port labels before session clocks/timers are derived from them.
    reconcile_ports_with_admin(payload, sessions)
    clear_stale_occupied_ports(prev_root, payload, sessions)
    enrich_stations_with_port_sessions(prev_root, payload)
    enrich_stations_with_admin_sessions(payload, sessions)
    aliases = load_alias_table()
    if enrich_stations_with_waitlists(payload, waitlists, aliases):
        save_alias_table(aliases)
    limit_raw = (os.getenv("CHARGING_LIMIT_MINUTES") or "120").strip()
    try:
        charging_limit_minutes = max(1, int(limit_raw))
    except ValueError:
        charging_limit_minutes = 120

    enrich_policy_complete_since(prev_root, payload, charging_limit_minutes)

    last_updated = datetime.now(timezone.utc).isoformat()
    root_payload: Dict[str, Any] = {
        "last_updated": last_updated,
        "charging_limit_minutes": charging_limit_minutes,
        **payload,
    }
    logger.info("Writing %d station(s) to Firebase…", len(payload))
    ref.set(root_payload)

    logger.info(
        "Updated /stations (last_updated=%s): %s",
        last_updated,
        json.dumps(payload, default=str)[:500],
    )
    logger.info("Done.")


if __name__ == "__main__":
    main()
