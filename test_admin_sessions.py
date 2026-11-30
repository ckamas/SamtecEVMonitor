import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import admin_sessions as a


def _box(label, value):
    return (
        '<div class="propSheetDisplayBox"><div class="leftColumnItem">'
        f"<label>{label} </label></div>"
        f'<div class="rightColumnItem"><span class="propertyValue">{value}</span>'
        "</div></div>"
    )


def _port(num, name="Jane Q Public", start="2026-11-20 14:32:43 (PST)",
          elapsed="02:15:11", kwh="6.572640", kw="0.000000", v="211.784000",
          amps="0.000000"):
    return (
        f'<h3 class="childH3"><span> Port {num}</span></h3>'
        '<div class="generalPropSheetCategoryContainer" id="chargingDetailsContainer">'
        '<div class="generalLeftContainer">'
        + _box("Driver Name", f"{name} ")
        + _box("EVatar Name", "jqpublic ")
        + "</div><div class=\"generalRightContainer\">"
        + _box("Start Time", start)
        + _box("Elapsed Time", elapsed)
        + _box("Total Energy", f"\n {kwh}&nbsp;kWh ")
        + _box("Power", f"\n {kw}&nbsp;kW ")
        + _box("Voltage", f"\n {v}&nbsp;V ")
        + _box("Current", f"\n {amps}&nbsp;A ")
        + "<!--</div>-->"
    )


def _page(body):
    return (
        "<html><body>"
        '<div id="sessionsContainer" class="stationInfoClosed propSheetTabSection nc">'
        f'<div class="mainPropSheetContainer"><!-- csr actions -->{body}'
        "<script>$('#x').change(function(){ /* No active sessions. is not here */ });"
        "</script></body></html>"
    )


# Status / Actions markup copied from a real station_info_view page (values replaced).
def _status(ports=("OCCUPIED", "AVAILABLE"), station="OCCUPIED", network="REACHABLE",
            count=2, name="SAMTEC / SAMTEC 01"):
    port_rows = "".join(
        f"<p>as of 2026-11-30 13:01:52 (PST)</p> <p> Port {i}: </p><p>{st}</p> <p></p> "
        for i, st in enumerate(ports, 1)
    )
    return (
        f'<span class="provision_now_text"> <p><b>Station</b> {name} </p> </span>'
        '<dl class="show-grid-table"> <dt class="noTextTransform">Number of Ports</dt>'
        f" <dd> {count} </dd> <dt>Port 1</dt> <dd>240V / 30A</dd> </dl>"
        "<dl><dt>Station Status</dt> <dd>Active</dd></dl>"  # General tab: no <label>, ignored
        '<div id="statusContainer" class="stationInfoClosed propSheetTabSection">'
        '<dl class="show-grid-table"> <dt> <label>Station Status </label> </dt> <dd>'
        '<div class="statusValue statusInAlarm"></div> <div id="statusValueDescription">'
        f"<p>{station}</p> <p>as of 2026-11-30 13:01:52 (PST)</p> </div> </dd>"
        ' <dt> <label>Port Status </label> </dt> <dd> <div id="statusValueDescription">'
        f"{port_rows}</div> </dd>"
        ' <dt> <label>Load Shed Port 1 </label> </dt> <dd> <div id="statusValueDescription"> No </div> </dd>'
        ' <dt> <label>Network Status </label> </dt> <dd> <div id="statusValueDescription">'
        f"<!-- default value comment --> <p> {network} </p> </div> </dd> </dl></div>"
    )


STATUS = _status()


class ParseTests(unittest.TestCase):
    def test_single_active_port(self):
        got = a.parse_station_sessions(_page(_port(2)))
        self.assertEqual(list(got), ["2"])
        s = got["2"]
        self.assertEqual(s["driver_initials"], "JQP")
        self.assertEqual(s["started_at"], "2026-11-20T22:32:43+00:00")
        self.assertEqual(s["elapsed_seconds"], 2 * 3600 + 15 * 60 + 11)
        self.assertEqual(s["energy_kwh"], 6.57264)
        self.assertEqual(s["power_kw"], 0.0)
        self.assertEqual(s["voltage_v"], 211.784)
        self.assertEqual(s["current_a"], 0.0)

    def test_name_username_email_never_returned(self):
        s = a.parse_station_sessions(_page(_port(1)))["1"]
        blob = repr(s)
        for secret in ("Jane", "Public", "jqpublic"):
            self.assertNotIn(secret, blob)

    def test_two_active_ports_are_separated(self):
        page = _page(_port(1, name="Ann Lee", amps="30.5", kw="7.2")
                     + _port(2, name="Bo Chen", amps="0.0"))
        got = a.parse_station_sessions(page)
        self.assertEqual(sorted(got), ["1", "2"])
        self.assertEqual(got["1"]["driver_initials"], "AL")
        self.assertEqual(got["1"]["current_a"], 30.5)
        self.assertEqual(got["1"]["power_kw"], 7.2)
        self.assertEqual(got["2"]["driver_initials"], "BC")
        self.assertEqual(got["2"]["current_a"], 0.0)

    def test_no_active_sessions_is_empty_dict(self):
        page = (
            '<div id="sessionsContainer" class="x"> No active sessions. '
            "<script>var a=1;</script>"
        )
        self.assertEqual(a.parse_station_sessions(page), {})

    def test_changed_page_raises_instead_of_looking_idle(self):
        with self.assertRaises(a.AdminParseError):
            a.parse_station_sessions("<html>login</html>")
        with self.assertRaises(a.AdminParseError):
            a.parse_station_sessions(
                '<div id="sessionsContainer">something new<script></script>'
            )
        with self.assertRaises(a.AdminParseError):
            a.parse_station_sessions(_page(
                '<h3 class="childH3"><span> Port 1</span></h3><p>redesigned</p>'
            ))

    def test_no_active_text_after_script_is_not_trusted(self):
        # "No active sessions" appearing only inside the script must not count.
        page = _page("")  # script contains the phrase; section itself is empty
        with self.assertRaises(a.AdminParseError):
            a.parse_station_sessions(page)

    def test_garbage_values_become_none_not_crash(self):
        page = _page(_port(1, start="n/a", elapsed="--", kwh="?", kw="", v="x", amps="-"))
        s = a.parse_station_sessions(page)["1"]
        self.assertIsNone(s["started_at"])
        self.assertIsNone(s["elapsed_seconds"])
        self.assertIsNone(s["energy_kwh"])
        self.assertIsNone(s["power_kw"])
        self.assertIsNone(s["current_a"])


class StatusParseTests(unittest.TestCase):
    def test_real_markup(self):
        got = a.parse_station_status(STATUS)
        self.assertEqual(got, {
            "name": ["SAMTEC", "SAMTEC 01"],
            "port_count": 2,
            "station_status": "OCCUPIED",
            "network_status": "REACHABLE",
            "ports": {"1": "OCCUPIED", "2": "AVAILABLE"},
        })

    def test_live_server_markup(self):
        # As the server actually sends it (captured 2026-11-30): nested <p>, no </p> after "Port N:".
        page = """<div id="statusContainer"><dl>
            <dt>
                <label>Port Status </label>
            </dt>
            <dd>
                <div id="statusValueDescription">
                    <p>as of  2026-11-30 13:23:51 (PST)</p>
                    <p>
                        Port 1: <p>AVAILABLE</p>                </p>
                    <p>as of  2026-11-30 13:23:51 (PST)</p>
                    <p>
                        Port 2: <p>OCCUPIED</p>                </p>
                </div>
            </dd></dl></div>"""
        self.assertEqual(a.parse_station_status(page)["ports"], {"1": "AVAILABLE", "2": "OCCUPIED"})

    def test_general_tab_station_status_is_not_used(self):
        # Without the Status / Actions row, the General tab's "Active" must not leak in.
        page = '<dt class="noTextTransform">Number of Ports</dt> <dd> 2 </dd>' \
               "<dl><dt>Station Status</dt> <dd>Active</dd></dl>"
        got = a.parse_station_status(page)
        self.assertIsNone(got["station_status"])
        self.assertEqual((got["port_count"], got["ports"]), (2, {}))

    def test_other_status_words_are_kept_upper_case(self):
        got = a.parse_station_status(_status(ports=("faulted", "Available"), network="Unreachable"))
        self.assertEqual(got["ports"], {"1": "FAULTED", "2": "AVAILABLE"})
        self.assertEqual(got["network_status"], "UNREACHABLE")

    def test_changed_page_raises(self):
        for page in ("<html>login</html>", '<div id="statusContainer"><p>new layout</p></div>'):
            with self.assertRaises(a.AdminParseError):
                a.parse_station_status(page)

    def test_read_station_returns_status_and_sessions(self):
        class R:
            status_code = 200
            cookies = []
            text = STATUS + _page(_port(1))
        with patch("requests.get", return_value=R()):
            got = a.read_station(5, {"cookie": "a=1", "user_agent": "UA"})
        self.assertEqual(got["status"]["ports"]["1"], "OCCUPIED")
        self.assertEqual(list(got["sessions"]), ["1"])


class HelperTests(unittest.TestCase):
    def test_initials(self):
        self.assertEqual(a.initials("chuck kamas"), "CK")
        self.assertEqual(a.initials("  Mary-Jane  O'Neil "), "MJO")
        self.assertEqual(a.initials("a b c d e"), "ABC")
        self.assertEqual(a.initials(""), "")
        self.assertEqual(a.initials("1234"), "")

    def test_time_zones(self):
        self.assertEqual(
            a.parse_local_time("2026-07-01 08:00:00 (PDT)").isoformat(),
            "2026-07-01T15:00:00+00:00",
        )
        self.assertEqual(
            a.parse_local_time("2026-11-20 14:32:43 (EST)").isoformat(),
            "2026-11-20T19:32:43+00:00",
        )
        self.assertIsNone(a.parse_local_time("2026-11-20 14:32:43 (XYZ)"))
        self.assertIsNone(a.parse_local_time(""))

    def test_elapsed(self):
        self.assertEqual(a.parse_elapsed("02:15:11"), 8111)
        self.assertEqual(a.parse_elapsed("15:11"), 911)
        self.assertEqual(a.parse_elapsed("26:00:00"), 93600)
        self.assertIsNone(a.parse_elapsed("soon"))


class CookieFileTests(unittest.TestCase):
    def _write(self, text):
        d = tempfile.mkdtemp()
        p = Path(d) / "c.txt"
        p.write_text(text)
        return str(p)

    def test_bare_cookie_header(self):
        got = a.load_cookie_header(self._write("a=1; b=2\n"))
        self.assertEqual(got["cookie"], "a=1; b=2")

    def test_curl_command_b_flag(self):
        txt = ("curl --url 'https://x/y' \\\n  -H 'user-agent: UA/1' \\\n"
               "  -b 'a=1; b=2' \\\n  -H 'origin: z'")
        got = a.load_cookie_header(self._write(txt))
        self.assertEqual(got["cookie"], "a=1; b=2")
        self.assertEqual(got["user_agent"], "UA/1")

    def test_curl_cookie_header(self):
        txt = "curl --url 'https://x/y' -H 'cookie: a=1; b=2'"
        self.assertEqual(a.load_cookie_header(self._write(txt))["cookie"], "a=1; b=2")

    def test_empty_or_cookieless_raises(self):
        with self.assertRaises(a.AdminPortalError):
            a.load_cookie_header(self._write(""))
        with self.assertRaises(a.AdminPortalError):
            a.load_cookie_header(self._write("curl --url 'https://x/y'"))


class FetchTests(unittest.TestCase):
    AUTH = {"cookie": "a=1", "user_agent": "UA"}

    def _resp(self, status, text=""):
        class R:
            status_code = status
        r = R()
        r.text = text
        return r

    def test_redirect_means_session_expired(self):
        with patch("requests.get", return_value=self._resp(302)):
            with self.assertRaises(a.AdminSessionExpired):
                a.fetch_station_page(1, self.AUTH)

    def test_200_without_station_markup_means_expired(self):
        with patch("requests.get", return_value=self._resp(200, "<html>captcha</html>")):
            with self.assertRaises(a.AdminSessionExpired):
                a.fetch_station_page(1, self.AUTH)

    def test_500_is_generic_error(self):
        with patch("requests.get", return_value=self._resp(500)):
            with self.assertRaises(a.AdminPortalError) as cm:
                a.fetch_station_page(1, self.AUTH)
            self.assertNotIsInstance(cm.exception, a.AdminSessionExpired)

    def test_success_returns_text(self):
        html = '<div id="sessionsContainer">x'
        with patch("requests.get", return_value=self._resp(200, html)) as g:
            self.assertEqual(a.fetch_station_page(7, self.AUTH), html)
            self.assertIn("/index.php/station_info_view/7", g.call_args[0][0])



def _sessions(out):
    """fetch_stations() result reduced to {station: sessions}."""
    return {sid: st["sessions"] for sid, st in out.items()}


class RotationTests(unittest.TestCase):
    """Cookie rotation, persisted state, and seed fallback."""

    PAGE = STATUS + '<div id="sessionsContainer"> No active sessions. <script></script>'

    @staticmethod
    def _resp(status, text="", cookies=None):
        class C:
            def __init__(self, n, v):
                self.name, self.value = n, v

        class R:
            pass

        r = R()
        r.status_code, r.text = status, text
        r.cookies = [C(n, v) for n, v in (cookies or {}).items()]
        return r

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.state = self.dir / "state"
        self.seed = {"cookie": "auth-session=seed; keep=1", "user_agent": "UA/seed"}

    def test_rotated_cookies_are_merged_and_saved(self):
        seen = []

        def fake_get(url, headers, **kw):
            seen.append(headers["Cookie"])
            return self._resp(200, self.PAGE, {"auth-session": "rot1", "new": "x"})

        with patch("requests.get", side_effect=fake_get):
            out = a.fetch_stations([1, 2], self.seed, self.state)
        self.assertEqual(_sessions(out), {"1": {}, "2": {}})
        # 2nd station already uses the rotated cookie from the 1st response
        self.assertEqual(seen[0], "auth-session=seed; keep=1")
        self.assertIn("auth-session=rot1", seen[1])
        saved = self.state.read_text()
        self.assertIn("auth-session=rot1", saved)
        self.assertIn("keep=1", saved)
        self.assertIn("new=x", saved)
        self.assertEqual(oct(self.state.stat().st_mode & 0o777), "0o600")

    def test_saved_state_preferred_then_seed_fallback(self):
        self.state.write_text("auth-session=old")
        calls = []

        def fake_get(url, headers, **kw):
            calls.append((headers["Cookie"], headers["User-Agent"]))
            if headers["Cookie"] == "auth-session=old":
                return self._resp(302)  # saved cookies died
            return self._resp(200, self.PAGE, {"auth-session": "fresh"})

        with patch("requests.get", side_effect=fake_get):
            out = a.fetch_stations([1], self.seed, self.state)
        self.assertEqual(_sessions(out), {"1": {}})
        self.assertEqual(calls[0], ("auth-session=old", "UA/seed"))  # seed's UA reused
        self.assertEqual(calls[1][0], self.seed["cookie"])
        self.assertIn("auth-session=fresh", self.state.read_text())

    def test_all_credentials_rejected_raises_and_keeps_state_untouched(self):
        self.state.write_text("auth-session=old")
        with patch("requests.get", return_value=self._resp(403)):
            with self.assertRaises(a.AdminSessionExpired):
                a.fetch_stations([1], self.seed, self.state)
        self.assertEqual(self.state.read_text(), "auth-session=old")

    def test_one_bad_station_does_not_lose_the_others(self):
        def fake_get(url, headers, **kw):
            if url.endswith("/2"):
                return self._resp(500)
            return self._resp(200, self.PAGE)

        with patch("requests.get", side_effect=fake_get):
            out = a.fetch_stations([1, 2, 3], self.seed, self.state)
        self.assertEqual(sorted(out), ["1", "3"])  # 2 left out, not reported idle

    def test_no_stations_makes_no_requests(self):
        with patch("requests.get") as g:
            self.assertEqual(a.fetch_stations([], self.seed, self.state), {})
        g.assert_not_called()

    def test_env_seed_precedence_and_disabled_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(a.load_seed_auth_from_env())
        f = self.dir / "c.txt"
        f.write_text("file=1")
        with patch.dict("os.environ", {"CHARGEPOINT_ADMIN_COOKIE_FILE": str(f)}, clear=True):
            self.assertEqual(a.load_seed_auth_from_env()["cookie"], "file=1")
        with patch.dict("os.environ", {"CHARGEPOINT_ADMIN_COOKIE": "env=1",
                                       "CHARGEPOINT_ADMIN_COOKIE_FILE": str(f)}, clear=True):
            self.assertEqual(a.load_seed_auth_from_env()["cookie"], "env=1")


class WaitlistTests(unittest.TestCase):
    """Waitlist parsing/fetching: initials only, and failures never look like 'empty'."""

    AUTH = {"cookie": "a=1", "user_agent": "UA"}
    PAGE = STATUS + '<div id="sessionsContainer"> No active sessions. <script></script>'

    @staticmethod
    def _reply(users):
        return {"status": 1, "response": {"message": {"queueUsers": users, "chargingUsers": []}}}

    @staticmethod
    def _post_resp(status, body=None, cookies=None):
        class C:
            def __init__(self, n, v):
                self.name, self.value = n, v

        class R:
            pass

        r = R()
        r.status_code = status
        r.cookies = [C(n, v) for n, v in (cookies or {}).items()]
        if body is None:
            def bad():
                raise ValueError("not json")
            r.json = bad
        else:
            r.json = lambda: body
        return r

    def test_parse_orders_by_position_and_keeps_alias(self):
        out = a.parse_waitlist(self._reply([
            {"subscriberId": 9, "subscriberEvatarName": "second", "position": 1, "portQueueState": "WAITING"},
            {"subscriberId": 7, "subscriberEvatarName": "first", "position": 0, "portQueueState": "WAITING"},
        ]))
        self.assertEqual(out["count"], 2)
        self.assertEqual([d["name"] for d in out["drivers"]], ["first", "second"])
        self.assertEqual(set(out["drivers"][0]), {"name", "state", "_id"})

    def test_parse_reports_charging_aliases_by_port(self):
        reply = self._reply([])
        reply["response"]["message"]["chargingUsers"] = [
            {"subscriberEvatarName": "louislec", "outletNumber": "2", "subscriberId": 5},
            {"subscriberEvatarName": "", "outletNumber": "1"},
            {"subscriberEvatarName": "nopart"},
        ]
        self.assertEqual(a.parse_waitlist(reply)["_charging"], [{"name": "louislec", "port": "2"}])

    def test_empty_queue_is_count_zero(self):
        self.assertEqual(a.parse_waitlist(self._reply([])), {"count": 0, "drivers": [], "_charging": []})

    def test_unrecognised_shape_raises_not_empty(self):
        for bad in (None, {}, {"status": 0}, {"status": 1, "response": {}},
                    {"status": 1, "response": {"message": {"queueUsers": "x"}}}):
            with self.assertRaises(a.AdminParseError):
                a.parse_waitlist(bad)

    def test_fetch_posts_device_id_and_merges_cookies(self):
        auth = dict(self.AUTH)
        with patch("requests.post", return_value=self._post_resp(200, self._reply([]), {"s": "r"})) as p:
            out = a.fetch_waitlist(5, auth)
        self.assertEqual(out["count"], 0)
        self.assertTrue(p.call_args[0][0].endswith("/community/getStationQueueDetail"))
        self.assertEqual(p.call_args[1]["data"]["deviceId"], "5")
        self.assertIn("s=r", auth["cookie"])

    def test_fetch_errors(self):
        with patch("requests.post", return_value=self._post_resp(302)):
            with self.assertRaises(a.AdminSessionExpired):
                a.fetch_waitlist(5, dict(self.AUTH))
        with patch("requests.post", return_value=self._post_resp(500)):
            with self.assertRaises(a.AdminPortalError):
                a.fetch_waitlist(5, dict(self.AUTH))
        with patch("requests.post", return_value=self._post_resp(200, None)):
            with self.assertRaises(a.AdminParseError):
                a.fetch_waitlist(5, dict(self.AUTH))

    def _page(self):
        class R:
            status_code = 200
            text = WaitlistTests.PAGE
            cookies = []
        return R()

    def test_collected_only_when_requested_and_failure_keeps_sessions(self):
        with patch("requests.get", return_value=self._page()), \
             patch("requests.post") as post:
            out = a.fetch_stations([1], dict(self.AUTH), Path(tempfile.mkdtemp()) / "s")
        post.assert_not_called()
        self.assertEqual(_sessions(out), {"1": {}})

        wl = {}
        replies = {"1": self._post_resp(200, self._reply([{"subscriberEvatarName": "aliasone", "position": 0}])),
                   "2": self._post_resp(500)}

        def fake_post(url, data, **kw):
            return replies[data["deviceId"]]

        with patch("requests.get", return_value=self._page()), \
             patch("requests.post", side_effect=fake_post):
            out = a.fetch_stations(
                [1, 2], dict(self.AUTH), Path(tempfile.mkdtemp()) / "s", waitlists=wl)
        self.assertEqual(_sessions(out), {"1": {}, "2": {}})  # sessions unaffected by waitlist failure
        self.assertEqual(sorted(wl), ["1"])  # 2's waitlist left out, not reported as empty
        self.assertEqual(wl["1"]["drivers"][0]["name"], "aliasone")

    def test_alias_learned_from_charging_user_and_session_port(self):
        reply = self._reply([])
        reply["response"]["message"]["chargingUsers"] = [
            {"subscriberEvatarName": "louislec", "outletNumber": "2"},
            {"subscriberEvatarName": "otherone", "outletNumber": "1"},
        ]
        sessions = {"2": {"driver_initials": "LL"}, "1": {"driver_initials": ""}}
        wl = {}
        with patch("requests.post", return_value=self._post_resp(200, reply)):
            a._collect_waitlist(5, dict(self.AUTH), wl, sessions)
        self.assertEqual(wl["5"]["_learned"], {"louislec": "LL"})  # blank initials not learned
        self.assertNotIn("_charging", wl["5"])


if __name__ == "__main__":
    unittest.main()
