import unittest
from unittest.mock import MagicMock, patch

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

    def test_admin_portal_words(self):
        self.assertEqual(poller._normalize_port_status("OCCUPIED", ""), "Charging")
        self.assertEqual(poller._normalize_port_status("AVAILABLE", ""), "Available")
        for word in ("UNREACHABLE", "FAULTED", "OUT OF SERVICE", "OUT_OF_SERVICE"):
            self.assertEqual(poller._normalize_port_status(word, ""), "Unavailable", word)
        self.assertEqual(poller._normalize_port_status("", ""), "Unknown")

    def test_not_charging_and_inactive_avoid_substring_false_positives(self):
        self.assertEqual(poller._normalize_port_status("NOT_CHARGING", ""), "Available")
        self.assertEqual(poller._normalize_port_status("INACTIVE", ""), "Inactive")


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
                "source": "admin",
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
        nxt = {"99037": {"source": "admin", "ports": {"1": "Available", "2": "Charging"}}}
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


class StaleOccupiedTests(unittest.TestCase):
    @staticmethod
    def _st(ports=None):
        return {"9": {"source": "admin", "ports": ports or {"1": "Charging", "2": "Charging"}}}

    def _poll(self, prev, sessions):
        st = self._st()
        n = poller.clear_stale_occupied_ports(prev, st, {"9": sessions})
        return st["9"], n

    def test_clears_on_third_consecutive_poll(self):
        prev = {}
        for expect_label in ("Charging", "Charging", "Available"):
            entry, _ = self._poll(prev, {"2": {}})
            self.assertEqual(entry["ports"]["1"], expect_label)
            self.assertEqual(entry["ports"]["2"], "Charging")
            prev = {"9": entry}
        self.assertEqual(entry["orphan_polls"], {"1": 3})

    def test_session_resets_count(self):
        entry, _ = self._poll({"9": {"orphan_polls": {"1": 2}}}, {"1": {}, "2": {}})
        self.assertEqual(entry["ports"]["1"], "Charging")
        self.assertNotIn("orphan_polls", entry)

    def test_unread_station_untouched(self):
        st = self._st()
        self.assertEqual(poller.clear_stale_occupied_ports({}, st, {}), 0)
        self.assertEqual(st["9"]["ports"]["1"], "Charging")

    def test_complete_and_unavailable_not_counted(self):
        st = self._st({"1": "Complete", "2": "Unavailable"})
        poller.clear_stale_occupied_ports({"9": {"orphan_polls": {"1": 5}}}, st, {"9": {}})
        self.assertEqual(st["9"]["ports"], {"1": "Complete", "2": "Unavailable"})
        self.assertNotIn("orphan_polls", st["9"])


class AdminReconcileTests(unittest.TestCase):
    def _st(self, label, source="admin"):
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

    def test_skips_other_sources_errors_and_missing_stations(self):
        for st in (self._st("Unreachable", source="other"),
                   {"1": {"error": "x", "ports": {"1": "Unreachable"}}}):
            self.assertEqual(poller.reconcile_ports_with_admin(st, {"1": {"1": {"current_a": 20.0}}}), 0)
        self.assertEqual(poller.reconcile_ports_with_admin(self._st("Unreachable"), {"7": {"1": {}}}), 0)
        self.assertEqual(poller.reconcile_ports_with_admin(self._st("Unreachable"), None), 0)


class StationEntryTests(unittest.TestCase):
    NOW = "2026-11-30T21:00:00+00:00"

    @staticmethod
    def _portal(ports, count=2, network="REACHABLE", sessions=None):
        return {"status": {"name": ["SAMTEC", "SAMTEC 01"], "port_count": count,
                           "station_status": "OCCUPIED", "network_status": network,
                           "ports": ports},
                "sessions": sessions or {}}

    def test_entry_shape_and_labels(self):
        e = poller.build_station_entry("99037", self._portal({"1": "OCCUPIED", "2": "AVAILABLE"}), self.NOW)
        self.assertEqual(e, {
            "device_id": 99037, "name": ["SAMTEC", "SAMTEC 01"], "station_status": "OCCUPIED",
            "network_status": "REACHABLE", "ports": {"1": "Charging", "2": "Available"},
            "source": "admin", "updated_at": self.NOW,
        })

    def test_missing_port_padded_from_count_as_unknown(self):
        e = poller.build_station_entry("1", self._portal({"1": "AVAILABLE"}, count=2), self.NOW)
        self.assertEqual(e["ports"], {"1": "Available", "2": "Unknown"})

    def test_unreachable_station_marks_every_port_unavailable(self):
        e = poller.build_station_entry("1", self._portal({"1": "AVAILABLE", "2": "OCCUPIED"},
                                                         network="UNREACHABLE"), self.NOW)
        self.assertEqual(e["ports"], {"1": "Unavailable", "2": "Unavailable"})

    def test_unknown_word_is_logged_and_passed_through(self):
        with self.assertLogs(poller.logger, "WARNING"):
            e = poller.build_station_entry("1", self._portal({"1": "RESERVED"}, count=1), self.NOW)
        self.assertEqual(e["ports"], {"1": "Reserved"})

    def test_none_fields_are_left_out(self):
        e = poller.build_station_entry("1", {"status": {"ports": {"1": "AVAILABLE"}}}, self.NOW)
        self.assertNotIn("station_status", e)
        self.assertNotIn("network_status", e)
        self.assertEqual(e["name"], [])

    def test_unread_station_gets_error_entry(self):
        out = poller.stations_from_portal([1, 2], {"1": self._portal({"1": "AVAILABLE"})}, self.NOW)
        self.assertEqual(out["1"]["ports"]["1"], "Available")
        self.assertEqual(out["2"], {"error": "admin portal page unreadable", "updated_at": self.NOW})


class MainTests(unittest.TestCase):
    ENV = {"CHARGEPOINT_STATION_IDS": "99037,1958701",
           "FIREBASE_DATABASE_URL": "http://127.0.0.1:9000/?ns=x",
           "CHARGEPOINT_ADMIN_COOKIE": "auth-session=a"}

    PORTAL = {
        "99037": {"status": {"name": ["SAMTEC", "SAMTEC 01"], "port_count": 2,
                             "network_status": "REACHABLE",
                             "ports": {"1": "OCCUPIED", "2": "AVAILABLE"}},
                  "sessions": {"1": {"driver_initials": "CK", "current_a": 30.0,
                                     "started_at": "2026-11-30T19:00:00+00:00"}}},
    }

    def _run(self, fetch):
        ref = MagicMock()
        ref.get.return_value = {}
        with patch.dict("os.environ", self.ENV, clear=True), \
             patch.object(poller, "init_firebase"), \
             patch.object(poller.db, "reference", return_value=ref), \
             patch.object(poller, "load_alias_table", return_value={}), \
             patch.object(poller, "save_alias_table"), \
             patch.object(poller.admin_sessions, "fetch_stations", side_effect=fetch) as f:
            poller.main()
        return ref, f

    def test_writes_portal_data_without_any_driver_login(self):
        ref, f = self._run(lambda *a, **k: self.PORTAL)
        self.assertEqual(f.call_args[0][0], [99037, 1958701])
        root = ref.set.call_args[0][0]
        self.assertNotIn("admin_status", root)
        st = root["99037"]
        self.assertEqual(st["ports"], {"1": "Charging", "2": "Available"})
        self.assertEqual(st["port_sessions"]["1"]["driver_initials"], "CK")
        self.assertEqual(st["port_sessions"]["1"]["started_at"], "2026-11-30T19:00:00+00:00")
        self.assertIn("error", root["1958701"])

    def test_expired_cookies_exit_without_writing(self):
        def boom(*a, **k):
            raise poller.admin_sessions.AdminSessionExpired("HTTP 302")
        with self.assertRaises(SystemExit) as cm:
            self._run(boom)
        self.assertEqual(cm.exception.code, 1)

    def test_missing_cookie_config_exits(self):
        env = {k: v for k, v in self.ENV.items() if k != "CHARGEPOINT_ADMIN_COOKIE"}
        with patch.dict("os.environ", env, clear=True), self.assertRaises(SystemExit):
            poller.main()
