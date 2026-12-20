# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for Phase 2 station roster, reconciliation, opt-in LAN remote
cover, local-to-central skim-v1 event forwarding, and remote roster proxy.

Pure standard library (unittest) so CI runs it with zero third-party deps.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wims.integrations.cluster.skim_forwarder import HEADER_FORWARDED, SkimForwarder  # noqa: E402
from wims.integrations.cluster.skimmer_launcher import SkimmerSupervisor  # noqa: E402
from wims.integrations.cluster.station_roster import (  # noqa: E402
    StationRoster,
    default_roster_path,
    is_private_lan_ip,
)
from wims.server.app import LiveFleet, make_handler  # noqa: E402


def _write_fake_skimmer(
    tmp_path: Path,
    name: str = "fake_skim.py",
    *,
    exit_code: int | None = None,
    err_line: str = "",
) -> Path:
    script = tmp_path / name
    if exit_code is not None:
        code = textwrap.dedent(f"""            import sys
            err = {err_line!r}
            if err:
                print(err, file=sys.stderr, flush=True)
            sys.exit({int(exit_code)})
        """)
    else:
        code = textwrap.dedent("""            import signal, sys
            def _bye(*_):
                sys.exit(0)
            signal.signal(signal.SIGTERM, _bye)
            signal.signal(signal.SIGINT, _bye)
            try:
                sys.stdin.read()
            except Exception:
                pass
            sys.exit(0)
        """)
    script.write_text(code, encoding="utf-8")
    return script


def _write_manifest(
    skimmers_dir: Path,
    manifest_id: str,
    script: Path,
    *,
    modes: list[str],
    bands: list[str],
    multi: bool = True,
    protocol: str = "skim-v1",
) -> Path:
    skimmers_dir.mkdir(parents=True, exist_ok=True)
    m = {
        "v": 1,
        "id": manifest_id,
        "name": f"Fake {manifest_id}",
        "kind": manifest_id.split("-")[0],
        "modes": modes,
        "bands": bands,
        "exec": [sys.executable, str(script)],
        "protocol": protocol,
        "supports_multi_instance": multi,
    }
    p = skimmers_dir / f"{manifest_id}.json"
    p.write_text(json.dumps(m), encoding="utf-8")
    return p


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def _start_test_server(live: LiveFleet) -> tuple[ThreadingHTTPServer, str, threading.Thread]:
    handler = make_handler(live, refresh=1.0)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}", t


class TestStationRosterPersistenceAndReconcile(unittest.TestCase):
    def test_persistence_save_and_reload(self):
        with tempfile.TemporaryDirectory() as td:
            roster_file = Path(td) / "station_roster.json"
            with mock.patch.dict(os.environ, {"WIMS_STATION_ROSTER": str(roster_file)}):
                self.assertEqual(default_roster_path(), roster_file)

            roster = StationRoster(roster_file)
            snap = roster.update({
                "allow_remote_control": True,
                "central_hub_url": "http://192.168.1.50:8787/",
                "slots": [
                    {
                        "slot_id": "6m-main",
                        "band": "6m",
                        "station": "6m-A",
                        "receiver": "flex://1234?daxiq=1",
                        "antenna": "5el Yagi",
                        "modes": ["CW", "FT8", "cw"],
                        "enabled": True,
                        "sample_rate_hz": 192000,
                        "ui_port": 0,
                    }
                ],
            })
            self.assertTrue(roster_file.exists())
            self.assertTrue(snap["allow_remote_control"])
            self.assertEqual(snap["central_hub_url"], "http://192.168.1.50:8787")
            self.assertEqual(len(snap["slots"]), 1)
            self.assertEqual(snap["slots"][0]["modes"], ["CW", "FT8"])

            reloaded = StationRoster(roster_file)
            rsnap = reloaded.snapshot()
            self.assertTrue(rsnap["allow_remote_control"])
            self.assertEqual(rsnap["central_hub_url"], "http://192.168.1.50:8787")
            self.assertEqual(rsnap["slots"][0]["slot_id"], "6m-main")
            self.assertEqual(rsnap["slots"][0]["sample_rate_hz"], 192000)
            self.assertEqual(rsnap["slots"][0]["ui_port"], 0)

            with self.assertRaisesRegex(ValueError, "duplicate slot_id"):
                reloaded.update({
                    "slots": [
                        {"slot_id": "dup", "band": "6m", "modes": ["CW"]},
                        {"slot_id": "dup", "band": "2m", "modes": ["CW"]},
                    ]
                })

    def test_reconcile_matches_groups_stops_and_preserves_adhoc(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skimmers_dir = tmp_path / "skimmers"
            ok_script = _write_fake_skimmer(tmp_path, "ok_skim.py")
            _write_manifest(skimmers_dir, "cw-skim", ok_script, modes=["CW"], bands=["6m", "2m"])
            _write_manifest(
                skimmers_dir,
                "ws-skim",
                ok_script,
                modes=["FT8", "MSK144"],
                bands=["*"],
                protocol="wsjtx-udp",
            )

            sup = SkimmerSupervisor(
                skimmers_dir=skimmers_dir, host="shack1", hub_url="http://127.0.0.1:8787"
            )
            roster = StationRoster(tmp_path / "roster.json")
            try:
                manual = sup.start("cw-skim", "2m", source_id="manual-2m-cw")
                self.assertEqual(manual["status"], "running")

                roster.update({
                    "slots": [
                        {
                            "slot_id": "6m-main",
                            "band": "6m",
                            "station": "6m-A",
                            "modes": ["CW", "FT8", "MSK144"],
                            "enabled": True,
                        }
                    ]
                })
                r1 = roster.reconcile(sup)
                self.assertEqual(len(r1["started"]), 2)
                self.assertEqual(len(r1["stopped"]), 0)
                self.assertEqual(len(r1["errors"]), 0)
                by_sid = {i["source_id"]: i for i in r1["started"]}
                self.assertIn("shack1-6m-main-cw-skim", by_sid)
                self.assertIn("shack1-6m-main-ws-skim", by_sid)
                self.assertEqual(by_sid["shack1-6m-main-ws-skim"]["modes"], ["FT8", "MSK144"])

                r2 = roster.reconcile(sup)
                self.assertEqual(r2["started"], [])
                self.assertEqual(r2["stopped"], [])

                roster.update({
                    "slots": [
                        {
                            "slot_id": "6m-main",
                            "band": "6m",
                            "station": "6m-A",
                            "modes": ["FT8", "MSK144"],
                            "enabled": True,
                        }
                    ]
                })
                r3 = roster.reconcile(sup)
                self.assertEqual([i["source_id"] for i in r3["stopped"]], ["shack1-6m-main-cw-skim"])
                self.assertEqual(r3["started"], [])

                roster.update({
                    "slots": [
                        {
                            "slot_id": "6m-main",
                            "band": "6m",
                            "modes": ["FT8", "MSK144"],
                            "enabled": False,
                        }
                    ]
                })
                r4 = roster.reconcile(sup)
                self.assertEqual([i["source_id"] for i in r4["stopped"]], ["shack1-6m-main-ws-skim"])

                snap = sup.snapshot()
                running_sids = {i["source_id"] for i in snap["instances"] if i["status"] == "running"}
                self.assertEqual(running_sids, {"manual-2m-cw"})
            finally:
                sup.stop_all()

    def test_reconcile_skips_permanent_exit_78_no_restart_loop(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skimmers_dir = tmp_path / "skimmers"
            bad_script = _write_fake_skimmer(
                tmp_path,
                "bad_skim.py",
                exit_code=78,
                err_line="WS_HUB_ERROR: Flex max panadapters reached",
            )
            _write_manifest(skimmers_dir, "cw-skim", bad_script, modes=["CW"], bands=["6m"])

            sup = SkimmerSupervisor(
                skimmers_dir=skimmers_dir, host="shack1", hub_url="http://127.0.0.1:8787"
            )
            roster = StationRoster(tmp_path / "roster.json")
            try:
                roster.update({
                    "slots": [{"slot_id": "6m-main", "band": "6m", "modes": ["CW"], "enabled": True}]
                })
                r1 = roster.reconcile(sup)
                self.assertEqual(len(r1["started"]), 1)

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    insts = sup.snapshot()["instances"]
                    if insts and insts[0]["status"] == "failed":
                        break
                    time.sleep(0.05)
                inst0 = sup.snapshot()["instances"][0]
                self.assertEqual(inst0["status"], "failed")
                self.assertTrue(inst0["permanent_error"])
                self.assertIn("Flex max panadapters", inst0["last_error"] or "")

                r2 = roster.reconcile(sup)
                self.assertEqual(r2["started"], [])
                self.assertEqual(len(r2["skipped_permanent_error"]), 1)
                self.assertEqual(
                    r2["skipped_permanent_error"][0]["source_id"], "shack1-6m-main-cw-skim"
                )

                r3 = roster.reconcile(sup, clear_permanent_errors=True)
                self.assertEqual(len(r3["started"]), 1)
            finally:
                sup.stop_all()


class TestRemoteControlGuard(unittest.TestCase):
    def test_private_lan_ip_classifier(self):
        for ok in (
            "127.0.0.1", "10.0.0.5", "172.16.4.2", "172.31.255.1", "192.168.1.50",
            "::1", "fc00::1", "fd12:3456::1", "fe80::1%eth0", "::ffff:192.168.1.10",
        ):
            self.assertTrue(is_private_lan_ip(ok), ok)
        for bad in (
            "8.8.8.8", "1.1.1.1", "172.15.0.1", "172.32.0.1", "203.0.113.5",
            "2606:4700::1", "", "not-an-ip",
        ):
            self.assertFalse(is_private_lan_ip(bad), bad)

    def test_station_control_allowed_rules(self):
        live = LiveFleet()
        self.assertTrue(live.station_control_allowed("127.0.0.1"))
        self.assertTrue(live.station_control_allowed("::1"))
        self.assertFalse(live.station_control_allowed("192.168.1.42"))
        self.assertFalse(live.station_control_allowed("10.1.2.3"))
        self.assertFalse(live.station_control_allowed("8.8.8.8"))

        status, _ = live.station_slots_update({"allow_remote_control": True})
        self.assertEqual(status, 200)
        self.assertTrue(live.station_control_allowed("127.0.0.1"))
        self.assertTrue(live.station_control_allowed("192.168.1.42"))
        self.assertTrue(live.station_control_allowed("10.1.2.3"))
        self.assertTrue(live.station_control_allowed("172.20.0.5"))
        self.assertFalse(live.station_control_allowed("8.8.8.8"))
        self.assertFalse(live.station_control_allowed("203.0.113.9"))

    def test_http_endpoints_enforce_remote_control_guard(self):
        live = LiveFleet()
        srv, base, _ = _start_test_server(live)
        try:
            orig_allowed = live.station_control_allowed

            with mock.patch.object(
                live, "station_control_allowed", side_effect=lambda _a: orig_allowed("192.168.1.42")
            ):
                code, resp = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
                self.assertEqual(code, 403)
                self.assertFalse(resp["ok"])

                code, _ = _http_json(f"{base}/api/station/v1/slots/reconcile", method="POST", body={})
                self.assertEqual(code, 403)

                live._station_roster.update({"allow_remote_control": True})
                code, resp = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])

            with mock.patch.object(
                live, "station_control_allowed", side_effect=lambda _a: orig_allowed("8.8.8.8")
            ):
                code, _ = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
                self.assertEqual(code, 403)
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()


class TestSkimEventForwarding(unittest.TestCase):
    def test_local_to_central_forwarding_and_loop_prevention(self):
        received: list[tuple[dict, str]] = []
        got_event = threading.Event()

        class MockCentral(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                fwd = self.headers.get(HEADER_FORWARDED, "")
                received.append((json.loads(raw.decode("utf-8")), fwd))
                got_event.set()
                body = json.dumps({"ok": True, "accepted": 1}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        central = ThreadingHTTPServer(("127.0.0.1", 0), MockCentral)
        central_url = f"http://127.0.0.1:{central.server_address[1]}"
        threading.Thread(target=central.serve_forever, daemon=True).start()

        live = LiveFleet()
        srv, base, _ = _start_test_server(live)
        try:
            code, resp = _http_json(
                f"{base}/api/station/v1/slots",
                method="PUT",
                body={"central_hub_url": central_url},
            )
            self.assertEqual(code, 200)
            self.assertTrue(resp["forwarder"]["enabled"])

            batch = {
                "v": 1,
                "source_id": "cw-1",
                "events": [{"type": "heartbeat", "name": "CW Skim", "kind": "cw", "ts": time.time()}],
            }
            code, _ = _http_json(f"{base}/api/skim/v1/events", method="POST", body=batch)
            self.assertEqual(code, 200)
            self.assertTrue(got_event.wait(timeout=3.0), "central exchange did not receive forwarded batch")
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][1], "1")
            self.assertEqual(received[0][0]["source_id"], "cw-1")

            deadline = time.monotonic() + 2.0
            roster = {}
            while time.monotonic() < deadline:
                _, roster = _http_json(f"{base}/api/station/v1/roster")
                if roster["forwarder"]["forwarded_count"] >= 1:
                    break
                time.sleep(0.05)
            self.assertEqual(roster["forwarder"]["forwarded_count"], 1)

            got_event.clear()
            code, _ = _http_json(
                f"{base}/api/skim/v1/events",
                method="POST",
                body=batch,
                headers={HEADER_FORWARDED: "1"},
            )
            self.assertEqual(code, 200)
            self.assertFalse(got_event.wait(timeout=0.35), "forwarded event must not be re-forwarded")
            self.assertEqual(len(received), 1)
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()
            central.shutdown()
            central.server_close()

    def test_forwarder_self_target_and_bounded_overflow(self):
        fwd = SkimForwarder(max_queue=3, timeout_s=0.2)
        try:
            fwd.set_target("http://127.0.0.1:8787", local_port=8787)
            st = fwd.status()
            self.assertFalse(st["enabled"])
            self.assertIn("loop", (st["last_error"] or "").lower())

            fwd._enabled = True
            fwd._target_url = "http://127.0.0.1:1"
            fwd._stop_flag = False
            for i in range(5):
                self.assertTrue(fwd.enqueue({"n": i}))
            self.assertEqual(fwd.status()["dropped_count"], 2)
            self.assertEqual(list(fwd._queue), [{"n": 2}, {"n": 3}, {"n": 4}])
        finally:
            fwd.stop()


class TestRemoteRosterProxy(unittest.TestCase):
    def test_remote_proxy_ssrf_guard_and_happy_path(self):
        class MockPeer(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/api/station/v1/roster":
                    payload = {"host": "peer-2m", "manifests": [], "instances": [], "slots": []}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(302)
                    self.send_header("Location", "http://8.8.8.8/")
                    self.end_headers()

        peer = ThreadingHTTPServer(("127.0.0.1", 0), MockPeer)
        peer_url = f"http://127.0.0.1:{peer.server_address[1]}"
        threading.Thread(target=peer.serve_forever, daemon=True).start()

        live = LiveFleet()
        srv, base, _ = _start_test_server(live)
        try:
            code, _ = _http_json(f"{base}/api/station/v1/remote")
            self.assertEqual(code, 400)

            q = urllib.parse.urlencode({"url": "file:///etc/passwd"})
            code, _ = _http_json(f"{base}/api/station/v1/remote?{q}")
            self.assertEqual(code, 400)

            q = urllib.parse.urlencode({"url": "http://user:pass@127.0.0.1:8787"})
            code, _ = _http_json(f"{base}/api/station/v1/remote?{q}")
            self.assertEqual(code, 400)

            q = urllib.parse.urlencode({"url": "http://8.8.8.8:8787"})
            code, resp = _http_json(f"{base}/api/station/v1/remote?{q}")
            self.assertEqual(code, 403)
            self.assertFalse(resp["ok"])

            q = urllib.parse.urlencode({"url": peer_url})
            code, resp = _http_json(f"{base}/api/station/v1/remote?{q}")
            self.assertEqual(code, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["peer_url"], peer_url)
            self.assertEqual(resp["roster"]["host"], "peer-2m")
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()
            peer.shutdown()
            peer.server_close()


if __name__ == "__main__":
    unittest.main()
