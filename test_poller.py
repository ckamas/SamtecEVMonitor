import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import poller


class NormalizePortStatusTests(unittest.TestCase):
    def test_unavailable_is_not_misclassified_as_available(self):
        for status, status_v2 in (
            ("UNAVAILABLE", ""),
            ("unavailable", ""),
            ("", "UNAVAILABLE"),
            ("FAULT", ""),
            ("OFFLINE", ""),
        ):
            with self.subTest(status=status, status_v2=status_v2):
                self.assertEqual(
                    poller._normalize_port_status(status, status_v2),
                    "Unavailable",
                )

    def test_available_and_charging_still_map_correctly(self):
        self.assertEqual(poller._normalize_port_status("AVAILABLE", ""), "Available")
        self.assertEqual(poller._normalize_port_status("CHARGING", ""), "Charging")
        self.assertEqual(poller._normalize_port_status("IN_USE", ""), "Charging")
        self.assertEqual(poller._normalize_port_status("fully_charged", ""), "Complete")

    def test_not_charging_and_inactive_avoid_substring_false_positives(self):
        self.assertEqual(poller._normalize_port_status("NOT_CHARGING", ""), "Available")
        self.assertEqual(poller._normalize_port_status("INACTIVE", ""), "Inactive")


class HomeChargerStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_not_charging_while_plugged_in_is_complete(self):
        client = SimpleNamespace(
            get_home_charger_status=AsyncMock(
                return_value=SimpleNamespace(
                    charging_status="NOT_CHARGING",
                    is_plugged_in=True,
                    brand="ChargePoint",
                    model="Home Flex",
                )
            )
        )

        payload = await poller.fetch_home_charger_status(client, 99)

        self.assertEqual(payload["ports"]["1"], "Complete")

    async def test_not_charging_while_unplugged_is_available(self):
        client = SimpleNamespace(
            get_home_charger_status=AsyncMock(
                return_value=SimpleNamespace(
                    charging_status="NOT_CHARGING",
                    is_plugged_in=False,
                    brand="ChargePoint",
                    model="Home Flex",
                )
            )
        )

        payload = await poller.fetch_home_charger_status(client, 99)

        self.assertEqual(payload["ports"]["1"], "Available")


class OccupancyClearingTests(unittest.TestCase):
    def test_unavailable_port_does_not_clear_like_available(self):
        """Unavailable must stay occupied-bucket-adjacent: not 'available'."""
        self.assertEqual(
            poller._session_occupancy_bucket(
                poller._normalize_port_status("UNAVAILABLE", "")
            ),
            "occupied",
        )
        self.assertEqual(
            poller._session_occupancy_bucket(
                poller._normalize_port_status("AVAILABLE", "")
            ),
            "available",
        )

    def test_unavailable_status_preserves_session(self):
        prev_root = {
            "123": {
                "ports": {"1": "Charging"},
                "port_sessions": {"1": {"started_at": "2026-07-25T10:00:00+00:00"}},
            }
        }
        stations = {
            "123": {
                "ports": {
                    "1": poller._normalize_port_status("UNAVAILABLE", ""),
                }
            }
        }

        poller.enrich_stations_with_port_sessions(prev_root, stations)

        self.assertEqual(
            stations["123"]["port_sessions"]["1"]["started_at"],
            "2026-07-25T10:00:00+00:00",
        )


class AdminSessionMergeTests(unittest.TestCase):
    NOW = poller.datetime(2026, 11, 20, 23, 0, 0, tzinfo=poller.timezone.utc)
    ADMIN = {
        "99037": {
            "2": {
                "driver_initials": "CK",
                "started_at": "2026-11-20T22:32:43+00:00",
                "elapsed_seconds": 1637,
                "energy_kwh": 6.57,
                "power_kw": 7.2,
                "voltage_v": 211.8,
                "current_a": 30.5,
            }
        }
    }

    def _stations(self, port2="Charging"):
        return {
            "99037": {
                "source": "public",
                "ports": {"1": "Available", "2": port2},
                # as produced by enrich_stations_with_port_sessions (first-seen guess)
                "port_sessions": {"2": {"started_at": "2026-11-20T22:50:00+00:00"}}
                if port2 != "Available"
                else {},
            }
        }

    def test_admin_start_time_and_details_replace_first_seen_guess(self):
        st = self._stations()
        poller.enrich_stations_with_admin_sessions(st, self.ADMIN, self.NOW)
        sub = st["99037"]["port_sessions"]["2"]
        self.assertEqual(sub["started_at"], "2026-11-20T22:32:43+00:00")
        self.assertEqual(sub["started_source"], "admin")
        self.assertEqual(sub["driver_initials"], "CK")
        self.assertEqual(sub["current_a"], 30.5)
        self.assertEqual(sub["power_kw"], 7.2)
        self.assertEqual(sub["admin_observed_at"], self.NOW.isoformat())

    def test_never_exposes_name_like_fields(self):
        st = self._stations()
        poller.enrich_stations_with_admin_sessions(st, self.ADMIN, self.NOW)
        self.assertEqual(
            set(st["99037"]["port_sessions"]["2"]),
            {"started_at", "started_source", "driver_initials", "energy_kwh",
             "power_kw", "voltage_v", "current_a", "admin_observed_at"},
        )

    def test_available_port_ignores_stale_admin_row(self):
        st = self._stations(port2="Available")
        poller.enrich_stations_with_admin_sessions(st, self.ADMIN, self.NOW)
        self.assertEqual(st["99037"]["port_sessions"], {})

    def test_future_or_bad_start_time_keeps_first_seen(self):
        for bad in ("2026-11-21T23:00:00+00:00", "not-a-date", None):
            with self.subTest(bad=bad):
                st = self._stations()
                admin = {"99037": {"2": {**self.ADMIN["99037"]["2"], "started_at": bad}}}
                poller.enrich_stations_with_admin_sessions(st, admin, self.NOW)
                sub = st["99037"]["port_sessions"]["2"]
                self.assertEqual(sub["started_at"], "2026-11-20T22:50:00+00:00")
                self.assertNotIn("started_source", sub)
                self.assertEqual(sub["current_a"], 30.5)  # details still merged

    def test_none_values_are_omitted(self):
        st = self._stations()
        admin = {"99037": {"2": {"started_at": None, "current_a": None,
                                 "driver_initials": "", "power_kw": 0.0}}}
        poller.enrich_stations_with_admin_sessions(st, admin, self.NOW)
        sub = st["99037"]["port_sessions"]["2"]
        self.assertNotIn("current_a", sub)
        self.assertNotIn("driver_initials", sub)
        self.assertEqual(sub["power_kw"], 0.0)  # zero is a real value

    def test_errored_unknown_and_empty_inputs_are_safe(self):
        st = {"1": {"error": "boom"}, "2": {"ports": {"1": "Charging"}}}
        poller.enrich_stations_with_admin_sessions(
            st, {"1": {"1": {"current_a": 1}}, "2": {"1": {"current_a": 1}}, "9": {}}, self.NOW
        )
        self.assertNotIn("port_sessions", st["1"])
        self.assertNotIn("port_sessions", st["2"])
        poller.enrich_stations_with_admin_sessions(st, {}, self.NOW)
        poller.enrich_stations_with_admin_sessions(st, None, self.NOW)

    def test_real_start_survives_policy_and_next_poll(self):
        # Admin outage on the next poll: prior real start is carried by first-seen logic.
        st = self._stations()
        poller.enrich_stations_with_admin_sessions(st, self.ADMIN, self.NOW)
        prev_root = {"99037": dict(st["99037"])}
        nxt = {"99037": {"source": "public", "ports": {"1": "Available", "2": "Charging"}}}
        poller.enrich_stations_with_port_sessions(prev_root, nxt)
        self.assertEqual(
            nxt["99037"]["port_sessions"]["2"]["started_at"], "2026-11-20T22:32:43+00:00"
        )


class WaitlistMergeTests(unittest.TestCase):
    @staticmethod
    def _d(name, ident=None):
        d = {"name": name, "state": "WAITING"}
        if ident is not None:
            d["_id"] = ident
        return d

    def test_attached_to_good_stations_only(self):
        st = {"1": {"ports": {"1": "Available"}}, "2": {"error": "boom"}}
        wl = {"1": {"count": 1, "drivers": [self._d("louislec")]},
              "2": {"count": 0, "drivers": []}, "3": {"count": 0, "drivers": []}}
        poller.enrich_stations_with_waitlists(st, wl)
        self.assertEqual(st["1"]["waitlist"],
                         {"count": 1, "drivers": [{"label": "louislec", "state": "WAITING"}]})
        self.assertNotIn("waitlist", st["2"])
        self.assertNotIn("3", st)

    def test_known_alias_shows_initials_unknown_shows_username(self):
        st = {"1": {"ports": {}}}
        wl = {"1": {"count": 2, "drivers": [self._d("LouisLec"), self._d("stranger")]}}
        poller.enrich_stations_with_waitlists(st, wl, {"louislec": "LL"})  # case-insensitive
        self.assertEqual([d["label"] for d in st["1"]["waitlist"]["drivers"]], ["LL", "stranger"])

    def test_learning_updates_table_and_reports_change(self):
        st = {"1": {"ports": {}}}
        wl = {"1": {"count": 1, "drivers": [self._d("louislec")], "_learned": {"LouisLec": "LL"}}}
        table = {}
        self.assertTrue(poller.enrich_stations_with_waitlists(st, wl, table))
        self.assertEqual(table, {"louislec": "LL"})
        self.assertEqual(st["1"]["waitlist"]["drivers"][0]["label"], "LL")  # applied same poll
        self.assertFalse(poller.enrich_stations_with_waitlists(st, wl, table))  # no change

    def test_shared_waitlist_counted_once_and_private_keys_stripped(self):
        st = {"1": {"ports": {}}, "2": {"ports": {}}}
        wl = {"1": {"count": 1, "drivers": [self._d("a", "7")], "_learned": {"a": "AA"}},
              "2": {"count": 2, "drivers": [self._d("a", "7"), self._d("b", "8")]}}
        poller.enrich_stations_with_waitlists(st, wl, {})
        self.assertEqual(st["1"]["waitlist"]["count"], 1)
        self.assertEqual(st["2"]["waitlist"], {"count": 1, "drivers": [{"label": "b", "state": "WAITING"}]})
        self.assertNotIn("_id", str(st))
        self.assertNotIn("_learned", str(st))

    def test_none_and_empty_are_noops(self):
        st = {"1": {"ports": {}}}
        self.assertFalse(poller.enrich_stations_with_waitlists(st, {}))
        self.assertFalse(poller.enrich_stations_with_waitlists(st, None))
        self.assertNotIn("waitlist", st["1"])


class AliasTableTests(unittest.TestCase):
    def test_round_trip_private_file_and_bad_files(self):
        import tempfile
        from pathlib import Path
        d = Path(tempfile.mkdtemp())
        path = d / "alias.json"
        self.assertEqual(poller.load_alias_table(path), {})  # missing
        poller.save_alias_table({"louislec": "LL"}, path)
        self.assertEqual(poller.load_alias_table(path), {"louislec": "LL"})
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual([p.name for p in d.iterdir()], ["alias.json"])  # no temp litter
        path.write_text("not json")
        self.assertEqual(poller.load_alias_table(path), {})
        path.write_text("[1,2]")
        self.assertEqual(poller.load_alias_table(path), {})


class AdminReconcileTests(unittest.TestCase):
    def _st(self, label, source="public"):
        return {"1": {"source": source, "ports": {"1": label, "2": "Available"}}}

    def test_unreachable_with_live_current_becomes_charging(self):
        st = self._st("Unreachable")
        n = poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 15.7}}})
        self.assertEqual((n, st["1"]["ports"]["1"]), (1, "Charging"))

    def test_unreachable_idle_session_becomes_complete(self):
        for amps in (0.0, 3.0, None):
            st = self._st("Unreachable")
            poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": amps}}})
            self.assertEqual(st["1"]["ports"]["1"], "Complete", amps)

    def test_available_only_overridden_when_drawing_current(self):
        st = self._st("Available")
        poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 0.0}}})
        self.assertEqual(st["1"]["ports"]["1"], "Available")  # ambiguous: leave alone
        poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 20.0}}})
        self.assertEqual(st["1"]["ports"]["1"], "Charging")

    def test_public_charging_and_complete_are_kept(self):
        for label in ("Charging", "Complete"):
            st = self._st(label)
            n = poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 0.0}}})
            self.assertEqual((n, st["1"]["ports"]["1"]), (0, label))

    def test_never_clears_or_invents(self):
        st = self._st("Charging")
        poller.reconcile_ports_with_admin(st, {"1": {}})  # portal: no sessions
        self.assertEqual(st["1"]["ports"]["1"], "Charging")
        poller.reconcile_ports_with_admin(st, {"1": {"9": {"current_a": 30.0}}})  # unknown port
        self.assertEqual(sorted(st["1"]["ports"]), ["1", "2"])
        self.assertEqual(st["1"]["ports"]["2"], "Available")

    def test_skips_home_error_and_missing_stations(self):
        for st in (self._st("Unreachable", source="home_charger"),
                   {"1": {"error": "x", "ports": {"1": "Unreachable"}}}):
            self.assertEqual(poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 20.0}}}), 0)
        self.assertEqual(poller.reconcile_ports_with_admin(self._st("Unreachable"), {"7": {"1": {}}}), 0)
        self.assertEqual(poller.reconcile_ports_with_admin(self._st("Unreachable"), None), 0)


class AdminPortalStateTests(unittest.TestCase):
    PUB = {"1": {"source": "public", "ports": {}}, "h": {"source": "home_charger", "ports": {}}}

    def _state(self, env, admin, stations=None):
        from unittest.mock import patch
        with patch.dict("os.environ", env, clear=True):
            return poller.admin_portal_state(admin, stations if stations is not None else self.PUB)

    def test_off_when_not_configured_or_no_public_stations(self):
        self.assertEqual(self._state({}, {}), "off")
        self.assertEqual(self._state({"CHARGEPOINT_ADMIN_COOKIE": "a=1"}, {}, {"h": {"source": "home_charger"}}), "off")

    def test_ok_when_a_public_station_was_read_else_fallback(self):
        env = {"CHARGEPOINT_ADMIN_COOKIE": "a=1"}
        self.assertEqual(self._state(env, {"1": {}}), "ok")  # empty sessions still means read OK
        self.assertEqual(self._state(env, {}), "fallback")
        self.assertEqual(self._state(env, {"h": {}}), "fallback")
