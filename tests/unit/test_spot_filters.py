# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""Spotted filters for PSK Reporter and DX cluster. No network."""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wims.integrations.cluster.client import ClusterService
from wims.integrations.cluster.filters import FILTER_DEFAULTS, clean_filters, filter_psk
from wims.integrations.cluster.psk import PskOpenings, Report, WINDOW_S
from wims.integrations.cluster.settings import load, sanitize

NOW = 1_700_000_000.0
HOME = "FN41VP"


def heard(call="DL1DX", grid="JO31", mode="FT8", age=60, snr=-10, receiver_grid="FN41"):
    return Report(call, grid, "N1RX", receiver_grid, 14_074_000, mode, NOW - age, snr)


def sent(call="W0DX", grid="DM78", mode="FT8", age=60, snr=-5):
    return Report("K1HOME", "FN41", call, grid, 14_074_000, mode, NOW - age, snr)


def verdict(call, band, grid, mode):
    return SimpleNamespace(is_dupe=False, is_new_mult=False, chase="needed",
                           need_label="grid", need_reason="", mult_reason="")


class SpotFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "cluster.json"
        self.svc = ClusterService(path=self.path)
        self.svc.update({"enabled": True, "station_call": "WA1HCO", "station_grid": HOME})
        self.clock = {"now": NOW}
        self.urls = []
        self.xml = "<receptionReports></receptionReports>"

        def fetch(url):
            self.urls.append(url)
            return 200, self.xml.encode(), ""

        self.svc._openings = PskOpenings(fetch=fetch, clock=lambda: self.clock["now"])

    def view(self, **kw):
        return self.svc.public(
            now=self.clock["now"], callsign="WA1HCO", our_grid=HOME,
            operations=[], classify=verdict, **kw,
        )

    def calls(self, source=None, **kw):
        return {
            r["call"] for r in self.view(**kw)["rows"]
            if source is None or r["source"] == source
        }

    def feed(self, reports):
        self.view()
        items = []
        for r in reports:
            snr = "" if r.snr is None else f' sNR="{r.snr}"'
            items.append(
                f'<receptionReport senderCallsign="{r.sender_call}" senderLocator="{r.sender_grid}" '
                f'receiverCallsign="{r.receiver_call}" receiverLocator="{r.receiver_grid}" '
                f'frequency="{r.freq_hz}" flowStartSeconds="{int(r.ts)}" mode="{r.mode}"'
                f' isSender="{int(r.sender_in_home)}" isReceiver="{int(r.receiver_in_home)}"{snr}/>'
            )
        self.xml = "<receptionReports>" + "".join(items) + "</receptionReports>"
        self.assertTrue(self.svc._openings.maybe_fetch())

    def spot(self, call, spotter="K1TTT", age=30, freq="14074.0", comment="FT8", grid="FN31"):
        self.assertTrue(self.svc.ingest(
            f"DX de {spotter}: {freq} {call} {grid} {comment} 1734Z", NOW - age,
        ))

    def test_legacy_settings_get_defaults_and_round_trip(self):
        self.path.write_text(json.dumps({
            "schema": 2, "enabled": True, "node": "k1ttt",
            "host": "k1ttt.net", "port": 7373, "station_grid": HOME,
        }))
        old = load(self.path)
        for key, value in FILTER_DEFAULTS.items():
            self.assertEqual(old[key], value)
        self.assertEqual(old["psk_window_min"], 15)
        self.assertEqual(WINDOW_S, 900)

        chosen = {
            "psk_direction": "heard", "psk_window_min": 30, "psk_mode": "CW",
            "psk_min_snr": -15, "psk_grid": "FN42", "dx_spotters": "nearby",
            "dx_mode": "Digital", "dx_window_min": 30, "dx_path": "hide_dimmed",
            "dx_max": 25,
        }
        svc = ClusterService(path=self.path)
        gen = svc._gen
        svc.update(chosen)
        self.assertEqual(svc._gen, gen)  # display filters do not reconnect
        again = ClusterService(path=self.path).settings()
        for key, value in chosen.items():
            self.assertEqual(again[key], value)
        svc.update({"show_skim": False})
        self.assertEqual(load(self.path)["psk_grid"], "FN42")
        bad = sanitize({"psk_window_min": 7, "psk_grid": "ZZ99", "dx_max": "many"})
        self.assertEqual(bad["psk_window_min"], 15)
        self.assertEqual(bad["psk_grid"], "")
        self.assertEqual(bad["dx_max"], 50)

    def test_api_accepts_and_publishes_filters(self):
        from wims.server.app import LiveFleet

        stub = SimpleNamespace(
            _lock=threading.Lock(), _cluster=self.svc,
            _operator_call_locked=lambda: "WA1HCO",
            _live_wsjtx_grid_locked=lambda: "FN42EV",
        )
        saved = LiveFleet.set_cluster(stub, {
            "psk_grid": "fn42", "psk_direction": "sent", "psk_min_snr": "-20",
            "dx_spotters": "any", "dx_max": 0,
        })
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["psk_grid"], "FN42")
        view = self.view()
        for key in FILTER_DEFAULTS:
            self.assertEqual(view[key], saved[key])
        self.assertEqual(view["station_grid"], HOME)
        self.assertEqual(view["psk_active_grid"], "FN42")
        self.assertEqual(view["psk_default_grid"], "FN41")
        before = self.path.read_text()
        for body in ({"psk_grid": "FN41VP"}, {"psk_grid": "ZZ99"},
                     {"psk_window_min": 1}, {"dx_mode": "bogus"}):
            rejected = LiveFleet.set_cluster(stub, body)
            self.assertFalse(rejected["ok"])
            self.assertTrue(rejected["message"])
        self.assertEqual(self.path.read_text(), before)
        cleared = LiveFleet.set_cluster(stub, {"psk_grid": ""})
        self.assertEqual(cleared["psk_grid"], "")
        self.assertEqual(self.view()["psk_active_grid"], "FN41")

    def test_psk_direction_mode_and_snr(self):
        self.feed([
            heard("DL1DX", mode="ft8", snr=-10),
            sent("W0DX", mode="CW", snr=-20),
            heard("G4ABC", mode="JS8CALL", snr=None),
            heard("F5ABC", mode="FT4", snr=0),
        ])
        self.assertEqual(self.calls("psk"), {"DL1DX", "W0DX", "G4ABC", "F5ABC"})
        self.svc.update({"psk_direction": "heard"})
        self.assertEqual(self.calls("psk"), {"DL1DX", "G4ABC", "F5ABC"})
        self.svc.update({"psk_direction": "sent"})
        self.assertEqual(self.calls("psk"), {"W0DX"})
        self.svc.update({"psk_direction": "both", "psk_mode": "FT8"})
        self.assertEqual(self.calls("psk"), {"DL1DX"})
        self.svc.update({"psk_mode": "JS8"})
        self.assertEqual(self.calls("psk"), {"G4ABC"})
        self.svc.update({"psk_mode": "all", "psk_min_snr": -10})
        self.assertEqual(self.calls("psk"), {"DL1DX", "F5ABC"})
        self.svc.update({"psk_min_snr": 0})
        self.assertEqual(self.calls("psk"), {"F5ABC"})
        self.svc.update({"psk_min_snr": None})
        self.assertEqual(len(self.calls("psk")), 4)
        self.assertEqual(len(self.urls), 1)
        for mode in ("CW", "MSK144"):
            reports = [heard(mode=mode.lower()), heard("G4ABC", mode="FT8")]
            kept = filter_psk(reports, clean_filters({"psk_mode": mode}), grid=HOME, now=NOW)
            self.assertEqual([r.sender_call for r in kept], ["DL1DX"])

    def test_psk_time_window_query_and_cached_reports(self):
        self.feed([
            heard("DL1DX", age=120),
            heard("G4ABC", age=600),
            heard("F5ABC", age=1200),
            heard("I1ABC", age=2400),
            heard("S1ABC", age=3700),
        ])
        query = parse_qs(urlparse(self.urls[0]).query)
        self.assertEqual(query["flowStartSeconds"], ["-900"])
        self.assertEqual(self.calls("psk"), {"DL1DX", "G4ABC"})
        expected = {
            5: {"DL1DX"},
            15: {"DL1DX", "G4ABC"},
            30: {"DL1DX", "G4ABC", "F5ABC"},
            60: {"DL1DX", "G4ABC", "F5ABC", "I1ABC"},
        }
        for minutes, calls in expected.items():
            self.svc.update({"psk_window_min": minutes})
            self.assertEqual(self.calls("psk"), calls)
            self.assertFalse(self.svc._openings.maybe_fetch())
        self.assertEqual(len(self.urls), 1)
        self.clock["now"] += 300
        self.assertTrue(self.svc._openings.maybe_fetch())
        query = parse_qs(urlparse(self.urls[-1]).query)
        self.assertEqual(query["flowStartSeconds"], ["-3600"])

    def test_psk_grid_override(self):
        flagged = Report("DL1DX", "JO31", "N1RX", "", 14_074_000, "FT8",
                         NOW - 60, -5, sender_in_home=False, receiver_in_home=True)
        other = heard("G4ABC", receiver_grid="FN42")
        self.feed([flagged, other])
        self.assertEqual(self.calls("psk"), {"DL1DX"})
        self.svc.update({"psk_grid": "fn42"})
        view = self.view()
        self.assertEqual({r["call"] for r in view["rows"]}, {"G4ABC"})
        self.assertEqual(view["station_grid"], HOME)
        self.assertEqual(view["psk_active_grid"], "FN42")
        self.assertFalse(self.svc._openings.maybe_fetch())
        self.clock["now"] += 300
        self.feed([other])
        query = parse_qs(urlparse(self.urls[-1]).query)
        self.assertEqual(query["callsign"], ["FN42"])
        self.assertEqual(self.calls("psk"), {"G4ABC"})
        self.svc.update({"psk_grid": ""})
        self.assertEqual(self.view()["psk_active_grid"], "FN41")

    def test_dx_spotter_region(self):
        self.spot("K2AAA", spotter="W1ABC-#")
        self.spot("K2BBB", spotter="W6ABC")
        self.spot("K2CCC", spotter="DL1ABC")
        self.spot("K2DDD", spotter="DL2ABC")
        self.spot("K2DDD", spotter="VE3ABC")
        self.spot("K2EEE", spotter="ZZZ")
        grids = {"W1ABC": "FN42", "W6ABC": "CM87", "DL1ABC": "JO31"}
        kw = {"spotter_grid": lambda call: grids.get(call, "")}
        self.assertEqual(self.calls("cluster", **kw), {"K2AAA", "K2BBB", "K2DDD"})
        self.svc.update({"dx_spotters": "nearby"})
        self.assertEqual(self.calls("cluster", **kw), {"K2AAA"})
        self.svc.update({"dx_spotters": "any"})
        self.assertEqual(len(self.calls("cluster", **kw)), 5)
        self.svc.update({"dx_spotters": "nearby"})
        # Unknown spotter grid: the country file centroid is the fallback.
        near = self.calls("cluster", entity_latlon=lambda call: (42.0, -71.0) if call == "K1TTT" or call == "W6ABC" else None)
        self.assertIn("K2BBB", near)

    def test_dx_modes(self):
        self.spot("K2AAA", freq="14025.0", comment="")
        self.spot("K2BBB", freq="14074.0", comment="")
        self.spot("K2CCC", freq="14250.0", comment="")
        self.spot("K2DDD", freq="14250.0", comment="CW")
        self.assertEqual(len(self.calls("cluster")), 4)
        for mode, expected in (
            ("CW", {"K2AAA", "K2DDD"}),
            ("Digital", {"K2BBB"}),
            ("Phone", {"K2CCC"}),
        ):
            self.svc.update({"dx_mode": mode})
            self.assertEqual(self.calls("cluster"), expected)

    def test_dx_age_retains_spots_for_longer_windows(self):
        self.spot("K2AAA", age=120)
        self.spot("K2BBB", age=480)
        self.spot("K2CCC", age=780)
        self.spot("K2DDD", age=1200)
        self.spot("K2EEE", age=1900)
        self.assertEqual(self.calls("cluster"), {"K2AAA", "K2BBB", "K2CCC"})
        self.svc.update({"dx_window_min": 5})
        self.assertEqual(self.calls("cluster"), {"K2AAA"})
        self.svc.update({"dx_window_min": 10})
        self.assertEqual(self.calls("cluster"), {"K2AAA", "K2BBB"})
        self.svc.update({"dx_window_min": 30})
        self.assertEqual(self.calls("cluster"), {"K2AAA", "K2BBB", "K2CCC", "K2DDD"})
        # An old nearby spotter does not make a newer distant spot nearby.
        self.spot("K2FFF", spotter="W1ABC", age=1200)
        self.spot("K2FFF", spotter="DL1ABC", age=60)
        self.svc.update({"dx_window_min": 15})
        self.assertNotIn("K2FFF", self.calls("cluster"))

    def test_dx_path_and_limit_leave_other_sources_alone(self):
        self.feed([heard("DL1DX", grid="JO31")])
        self.spot("K2AAA", grid="JO31")   # same direction as DL1DX
        self.spot("K2BBB", grid="EM12")   # southwest, no report
        rows = {r["call"]: r for r in self.view()["rows"]}
        self.assertTrue(rows["K2AAA"]["open_path"])
        self.assertTrue(rows["K2BBB"]["dim"])
        self.svc.update({"dx_path": "hide_dimmed"})
        self.assertEqual(self.calls("cluster"), {"K2AAA"})
        self.svc.update({"dx_path": "open"})
        self.assertEqual(self.calls("cluster"), {"K2AAA"})
        self.svc.update({"psk_rank": False})
        self.assertEqual(self.calls("cluster"), set())
        self.svc.update({"dx_path": "hide_dimmed"})
        self.assertEqual(self.calls("cluster"), {"K2AAA", "K2BBB"})
        self.svc.update({"psk_rank": True, "dx_path": "all"})

        for i in range(30):
            self.spot(f"K3A{chr(65 + i // 26)}{chr(65 + i % 26)}")
        self.svc._book.add_skim(
            call="N3SKIM", band="20m", mode="FT8", freq_hz=14_074_000,
            grid="FN31", receiver="FLEX", snr=-5, now=NOW,
        )
        self.svc.update({"dx_max": 25})
        view = self.view()
        self.assertEqual(view["cluster_count"], 25)
        self.assertEqual(view["psk_count"], 1)
        self.assertEqual(view["skim_count"], 1)
        self.assertEqual(view["rows"][0]["call"], "N3SKIM")
        self.svc.update({"dx_max": 0})
        self.assertEqual(self.view()["cluster_count"], 32)

    def test_operate_page_has_both_filter_sections(self):
        html = (ROOT / "src/wims/server/static/ops.html").read_text(encoding="utf-8")
        js = (ROOT / "src/wims/server/static/wims.js").read_text(encoding="utf-8")
        self.assertIn("PSKReporter filter", html)
        self.assertIn("DX Cluster filter", html)
        for key in FILTER_DEFAULTS:
            self.assertIn(f'data-spot-filter="{key}"', html)
            self.assertIn(key, js)


if __name__ == "__main__":
    unittest.main()
