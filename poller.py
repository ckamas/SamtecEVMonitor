#!/usr/bin/env python3
"""
Fetch ChargePoint station status once and push to Firebase Realtime Database (/stations).
Run in a loop on the Raspberry Pi (RPI/payload/run.sh) or locally by setting the same env vars.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp
import firebase_admin
from firebase_admin import credentials, db

import admin_sessions
from python_chargepoint import ChargePoint
from python_chargepoint.exceptions import (
    DatadomeCaptcha,
    InvalidSession,
    LoginError,
)

# Persisted on the runner's local disk (NOT inside the repo checkout, which
# actions/checkout wipes clean every run) so the coulomb_sess cookie can keep
# rotating across 5-minute polls instead of dying at ChargePoint's ~2hr cap.
TOKEN_STATE_PATH = Path(
    os.getenv("CHARGEPOINT_TOKEN_STATE_PATH") or os.path.expanduser("~/.chargepoint_session_token")
)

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
    Map ChargePoint API strings to: Available | Charging | Complete | Unavailable.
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

    if tokens & {"fault", "offline", "unavailable"} or tokens == {"unknown"}:
        return "Unavailable"

    # "not charging" is idle on the public mapcache path; home chargers handle
    # plugged-in NOT_CHARGING separately via is_plugged_in.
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


def _collect_ports_from_station_json(data: Dict[str, Any]) -> List[Tuple[int, str]]:
    """Extract (outlet_number, normalized_status) from mapcache station info JSON."""
    out: List[Tuple[int, str]] = []

    ports_info = data.get("portsInfo") or data.get("ports_info") or {}
    port_list = ports_info.get("ports") or []

    for p in port_list:
        num = int(p.get("outletNumber") or p.get("outlet_number") or 0)
        st = str(p.get("status") or "")
        st2 = str(p.get("statusV2") or p.get("status_v2") or "")
        label = _normalize_port_status(st, st2)
        key = num if num else len(out) + 1
        out.append((key, label))

    if not out:
        for p in data.get("ports") or []:
            num = int(p.get("outletNumber") or p.get("outlet_number") or 0)
            st = str(p.get("status") or "")
            st2 = str(p.get("statusV2") or p.get("status_v2") or "")
            label = _normalize_port_status(st, st2)
            key = num if num else len(out) + 1
            out.append((key, label))

    return out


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

    The public status stays authoritative for *whether* a port is occupied; admin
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
                continue  # port not occupied per public status: ignore stale admin row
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
    Let the admin portal correct public port status. Returns how many ports changed.

    The public map feed can report a working station as "Unreachable"/"Unknown", or lag
    behind, while the portal still shows a live session. For a port the portal has a
    session on, when the public label is not already Charging/Complete:
      - drawing >= ACTIVE_AMPS_MIN  -> "Charging"
      - otherwise, if the public label is not "Available" -> "Complete" (plugged in, idle)
      - "Available" with an idle session is ambiguous and left alone.
    This only ever adds occupancy; it never clears a car the public feed reports.
    Ports the public feed does not list are not invented.
    """
    changed = 0
    for sid, sessions in (admin or {}).items():
        entry = stations.get(str(sid))
        if not isinstance(entry, dict) or entry.get("error") or entry.get("source") != "public":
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
                "Station %s port %s: public status %r overridden to %r by admin portal "
                "(%s A).", sid, pk_s, label, new, amps,
            )
            ports[pk_s] = new
            changed += 1
    return changed


def admin_portal_state(admin: Dict[str, Any], stations: Dict[str, Any]) -> str:
    """
    "off" = portal not configured (or nothing it could cover), "ok" = read at least one
    public station this poll, "fallback" = configured but unreadable (expired cookies,
    bot protection, changed page): the dashboard is showing public status only.
    """
    try:
        configured = admin_sessions.load_seed_auth_from_env() is not None
    except admin_sessions.AdminPortalError:
        configured = True  # configured but broken
    public_ids = {
        str(sid)
        for sid, entry in stations.items()
        if isinstance(entry, dict) and not entry.get("error") and entry.get("source") == "public"
    }
    if not configured or not public_ids:
        return "off"
    return "ok" if public_ids & set(admin or {}) else "fallback"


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


async def fetch_public_station(
    client: ChargePoint, station_id: int
) -> Dict[str, Any]:
    """
    GET mapcache v3/station/info as raw JSON. Deliberately bypasses the
    library's get_station()/StationInfo model (reaches into client._request)
    because StationInfo doesn't expose the per-port outlet detail we need.
    """
    url = (
        client.global_config.endpoints.mapcache_endpoint / "v3/station/info"
    ).update_query({"deviceId": str(station_id), "use_cache": "false"})
    response = await client._request("GET", url)
    await client._raise_for_status(
        response, f"Station info failed for device {station_id}"
    )
    return await response.json()


async def fetch_home_charger_status(
    client: ChargePoint, device_id: int
) -> Dict[str, Any]:
    """Home Flex / Panda status — single logical port from charging_status."""
    hs = await client.get_home_charger_status(device_id)
    raw = hs.charging_status.upper()
    plugged_in = bool(getattr(hs, "is_plugged_in", False))
    if raw == "AVAILABLE":
        label = "Available"
    elif raw == "CHARGING":
        label = "Charging"
    elif raw == "NOT_CHARGING":
        # Finished / scheduled-off but still plugged in must stay occupied so
        # the co-op "move the car" timer and metadata are not wiped.
        label = "Complete" if plugged_in else "Available"
    else:
        label = _normalize_port_status(raw, "")
        if label == "Available" and plugged_in:
            label = "Complete"
    name_parts = [hs.brand or "", hs.model or ""]
    name = " ".join(x for x in name_parts if x).strip() or f"HomeCharger-{device_id}"
    return {
        "device_id": device_id,
        "name": [name],
        "source": "home_charger",
        "ports": {"1": label},
    }


async def build_station_payload(
    client: ChargePoint, station_id: int, home_ids: set
) -> Dict[str, Any]:
    # Home Flex chargers use the panda/mobile status API; public posts use mapcache.
    if station_id in home_ids:
        data = await fetch_home_charger_status(client, station_id)
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        return data

    raw = await fetch_public_station(client, station_id)

    ports_map: Dict[str, str] = {}
    for outlet_num, label in _collect_ports_from_station_json(raw):
        key = str(outlet_num if outlet_num else len(ports_map) + 1)
        ports_map[key] = label

    name = raw.get("name") or []
    if isinstance(name, str):
        name = [name]

    return {
        "device_id": station_id,
        "name": name,
        "station_status": raw.get("stationStatus") or raw.get("station_status"),
        "ports": ports_map,
        "source": "public",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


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


async def poll_once(client: ChargePoint, station_ids: List[int], home_ids: set) -> Dict[str, Any]:
    stations: Dict[str, Any] = {}
    for sid in station_ids:
        try:
            stations[str(sid)] = await build_station_payload(client, sid, home_ids)
        except Exception as exc:
            logger.exception("Failed to fetch station %s: %s", sid, exc)
            stations[str(sid)] = {
                "error": str(exc),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
    return stations


def _load_saved_token() -> str:
    try:
        return TOKEN_STATE_PATH.read_text().strip()
    except OSError:
        return ""


def _save_token(token: str) -> None:
    if not token:
        return
    temporary_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=TOKEN_STATE_PATH.parent,
            prefix=f".{TOKEN_STATE_PATH.name}.",
            delete=False,
        ) as temporary_file:
            temporary_file.write(token)
            temporary_path = temporary_file.name
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, TOKEN_STATE_PATH)
    except OSError as exc:
        logger.warning("Could not persist refreshed session token: %s", exc)
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


async def _create_client(username: str, token: str = "") -> ChargePoint:
    """Create a client without leaking its aiohttp session if setup fails."""
    session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar())
    try:
        client = await ChargePoint.create(
            username=username,
            coulomb_token=token,
            session=session,
        )
    except BaseException:
        await session.close()
        raise

    # ChargePoint does not own caller-supplied sessions. Transfer ownership so
    # the existing client.close() cleanup also closes this session.
    client._owns_session = True
    return client


async def get_client(username: str, password: str, session_token: str) -> ChargePoint:
    """
    Prefer the last coulomb_sess token this poller saved, using the environment
    token only to bootstrap or recover from invalid local state.
    ChargePoint reissues coulomb_sess with a fresh ~2hr Max-Age on every
    authenticated response, so as long as this poller keeps running on an
    interval shorter than that, persisting the rotated token keeps the
    session alive indefinitely without ever needing to re-login.
    """
    token_candidates = (
        ("persisted", _load_saved_token()),
        ("environment", session_token),
    )
    attempted_tokens = set()
    for source, token in token_candidates:
        if not token or token in attempted_tokens:
            continue
        attempted_tokens.add(token)
        try:
            client = await _create_client(username, token)
            logger.info("Logged in to ChargePoint using %s session token.", source)
            return client
        except InvalidSession as exc:
            logger.warning(
                "%s session token was rejected (%s).",
                source.capitalize(),
                exc,
            )

    if not password:
        raise SystemExit(
            "No valid session token available and CHARGEPOINT_PASS is not set. "
            "Capture a fresh coulomb_sess cookie from a logged-in browser and set "
            "CHARGEPOINT_SESSION_TOKEN (see .env.example)."
        )

    client = await _create_client(username)
    try:
        await client.login_with_password(password)
    except DatadomeCaptcha:
        logger.error(
            "ChargePoint blocked password login with a Datadome captcha. "
            "Set CHARGEPOINT_SESSION_TOKEN to a fresh coulomb_sess value captured "
            "from a browser (see .env.example); the poller uses it without hitting "
            "the login endpoint."
        )
        await client.close()
        raise
    except LoginError:
        logger.error("Failed to authenticate to ChargePoint with password.")
        await client.close()
        raise
    logger.info("Logged in to ChargePoint using password.")
    return client


async def fetch_admin_sessions(
    payload: Dict[str, Any],
    waitlists: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    Optional admin-portal detail (start time, amps, driver initials) for public
    stations. Returns {} when not configured or on any failure: the normal poll must
    never break because of this extra source.
    """
    try:
        seed = admin_sessions.load_seed_auth_from_env()
    except admin_sessions.AdminPortalError as exc:
        logger.warning("Admin portal cookies unusable: %s", exc)
        return {}
    if seed is None:
        return {}
    ids = [
        int(sid)
        for sid, entry in payload.items()
        if isinstance(entry, dict)
        and not entry.get("error")
        and entry.get("source") == "public"
        and str(sid).isdigit()
    ]
    try:
        result = await asyncio.to_thread(
            admin_sessions.fetch_sessions_for_stations,
            ids,
            seed,
            None,
            waitlists,
        )
    except admin_sessions.AdminSessionExpired as exc:
        logger.warning(
            "Admin portal session expired (%s). Capture fresh cookies from "
            "na.chargepoint.com and update CHARGEPOINT_ADMIN_COOKIE / "
            "CHARGEPOINT_ADMIN_COOKIE_FILE; continuing without admin details.",
            exc,
        )
        return {}
    except Exception as exc:  # parsing/network surprises must not kill the poll
        logger.warning("Admin portal fetch failed: %s", exc)
        return {}
    logger.info("Admin portal detail read for %d station(s).", len(result))
    return result


async def main() -> None:
    # Configuration from the environment (.env locally, the Pi's env files on the kiosk)
    username = (os.getenv("CHARGEPOINT_USER") or "").strip()
    password = os.getenv("CHARGEPOINT_PASS") or ""
    session_token = (os.getenv("CHARGEPOINT_SESSION_TOKEN") or "").strip()
    station_raw = (os.getenv("CHARGEPOINT_STATION_IDS") or "").strip()
    database_url = (os.getenv("FIREBASE_DATABASE_URL") or "").strip()

    if not username:
        logger.error("Set CHARGEPOINT_USER (ChargePoint login email or username).")
        sys.exit(1)
    if not password and not session_token and not TOKEN_STATE_PATH.exists():
        logger.error(
            "Set CHARGEPOINT_PASS and/or CHARGEPOINT_SESSION_TOKEN "
            "(session cookie if you use SSO / 2FA)."
        )
        sys.exit(1)
    if not station_raw:
        logger.error("Set CHARGEPOINT_STATION_IDS (comma-separated device IDs).")
        sys.exit(1)

    station_ids = _parse_station_ids(station_raw)
    init_firebase(database_url)

    logger.info("Logging in to ChargePoint…")
    client = await get_client(username, password, session_token)
    try:
        try:
            home_ids = set(await client.get_home_chargers())
        except Exception as exc:
            logger.warning("Could not list home chargers: %s", exc)
            home_ids = set()

        ref = db.reference("/stations")
        prev_root = ref.get() or {}
        payload = await poll_once(client, station_ids, home_ids)
        # Portal first: it corrects public status before sessions/timers are derived from it.
        waitlists: Dict[str, Dict[str, Any]] = {}
        admin = await fetch_admin_sessions(payload, waitlists)
        reconcile_ports_with_admin(payload, admin)
        enrich_stations_with_port_sessions(prev_root, payload)
        enrich_stations_with_admin_sessions(payload, admin)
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
            "admin_status": admin_portal_state(admin, payload),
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
    finally:
        try:
            # Authenticated responses rotate coulomb_sess. Persist the latest
            # value even when a downstream Firebase operation fails.
            _save_token(client.coulomb_token or "")
        finally:
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())
