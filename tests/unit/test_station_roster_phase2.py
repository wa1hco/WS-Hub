# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for Phase 2 station roster, reconciliation, opt-in LAN remote
cover, local-to-central skim-v1 event forwarding, and remote roster proxy."""

from __future__ import annotations

import json
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from wims.integrations.cluster.skim_forwarder import HEADER_FORWARDED, SkimForwarder
from wims.integrations.cluster.skimmer_launcher import SkimmerSupervisor
from wims.integrations.cluster.station_roster import (
    StationRoster,
    default_roster_path,
    is_private_lan_ip,
)
from wims.server.app import LiveFleet, make_handler


def _write_fake_skimmer(tmp_path: Path, name: str = "fake_skim.py", *, exit_code: int | None = None, err_line: str = "") -> Path:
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


def _write_manifest(skimmers_dir: Path, manifest_id: str, script: Path, *, modes: list[str], bands: list[str], multi: bool = True, protocol: str = "skim-v1") -> Path:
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


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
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


class TestStationRosterPersistenceAndReconcile:
    def test_persistence_save_and_reload(self, tmp_path: Path, monkeypatch):
        roster_file = tmp_path / "station_roster.json"
        monkeypatch.setenv("WIMS_STATION_ROSTER", str(roster_file))
        assert default_roster_path() == roster_file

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
        assert roster_file.exists()
        assert snap["allow_remote_control"] is True
        assert snap["central_hub_url"] == "http://192.168.1.50:8787"
        assert len(snap["slots"]) == 1
        assert snap["slots"][0]["modes"] == ["CW", "FT8"]

        reloaded = StationRoster(roster_file)
        rsnap = reloaded.snapshot()
        assert rsnap["allow_remote_control"] is True
        assert rsnap["central_hub_url"] == "http://192.168.1.50:8787"
        assert rsnap["slots"][0]["slot_id"] == "6m-main"
        assert rsnap["slots"][0]["sample_rate_hz"] == 192000
        assert rsnap["slots"][0]["ui_port"] == 0

        # Duplicate slot_id rejected
        with pytest.raises(ValueError, match="duplicate slot_id"):
            reloaded.update({
                "slots": [
                    {"slot_id": "dup", "band": "6m", "modes": ["CW"]},
                    {"slot_id": "dup", "band": "2m", "modes": ["CW"]},
                ]
            })

    def test_reconcile_matches_groups_stops_and_preserves_adhoc(self, tmp_path: Path):
        skimmers_dir = tmp_path / "skimmers"
        ok_script = _write_fake_skimmer(tmp_path, "ok_skim.py")
        _write_manifest(skimmers_dir, "cw-skim", ok_script, modes=["CW"], bands=["6m", "2m"])
        _write_manifest(skimmers_dir, "ws-skim", ok_script, modes=["FT8", "MSK144"], bands=["*"], protocol="wsjtx-udp")

        sup = SkimmerSupervisor(skimmers_dir=skimmers_dir, host="shack1", hub_url="http://127.0.0.1:8787")
        roster = StationRoster(tmp_path / "roster.json")
        try:
            # Start an ad-hoc manual instance first; reconcile must NEVER stop it.
            manual = sup.start("cw-skim", "2m", source_id="manual-2m-cw")
            assert manual["status"] == "running"

            # Configure a slot wanting CW + FT8 + MSK144 on 6m.
            # ws-skim handles both FT8 and MSK144 -> grouped into ONE ws-skim instance!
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
            assert len(r1["started"]) == 2
            assert len(r1["stopped"]) == 0
            assert len(r1["errors"]) == 0
            by_sid = {i["source_id"]: i for i in r1["started"]}
            assert "shack1-6m-main-cw-skim" in by_sid
            assert "shack1-6m-main-ws-skim" in by_sid
            assert by_sid["shack1-6m-main-ws-skim"]["modes"] == ["FT8", "MSK144"]

            # Reconciling again with no changes is a no-op.
            r2 = roster.reconcile(sup)
            assert r2["started"] == []
            assert r2["stopped"] == []

            # Uncheck CW -> cw-skim stops, ws-skim stays running, manual stays running!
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
            assert [i["source_id"] for i in r3["stopped"]] == ["shack1-6m-main-cw-skim"]
            assert r3["started"] == []

            # Disable the slot -> ws-skim stops, manual STILL running!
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
            assert [i["source_id"] for i in r4["stopped"]] == ["shack1-6m-main-ws-skim"]

            snap = sup.snapshot()
            running_sids = {i["source_id"] for i in snap["instances"] if i["status"] == "running"}
            assert running_sids == {"manual-2m-cw"}
        finally:
            sup.stop_all()

    def test_reconcile_skips_permanent_exit_78_no_restart_loop(self, tmp_path: Path):
        skimmers_dir = tmp_path / "skimmers"
        bad_script = _write_fake_skimmer(
            tmp_path,
            "bad_skim.py",
            exit_code=78,
            err_line="WS_HUB_ERROR: Flex max panadapters reached",
        )
        _write_manifest(skimmers_dir, "cw-skim", bad_script, modes=["CW"], bands=["6m"])

        sup = SkimmerSupervisor(skimmers_dir=skimmers_dir, host="shack1", hub_url="http://127.0.0.1:8787")
        roster = StationRoster(tmp_path / "roster.json")
        try:
            roster.update({
                "slots": [{"slot_id": "6m-main", "band": "6m", "modes": ["CW"], "enabled": True}]
            })
            r1 = roster.reconcile(sup)
            assert len(r1["started"]) == 1

            # Wait for child to exit with code 78
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                insts = sup.snapshot()["instances"]
                if insts and insts[0]["status"] == "failed":
                    break
                time.sleep(0.05)
            inst0 = sup.snapshot()["instances"][0]
            assert inst0["status"] == "failed"
            assert inst0["permanent_error"] is True
            assert "Flex max panadapters" in (inst0["last_error"] or "")

            # Second reconcile must NOT restart-loop it!
            r2 = roster.reconcile(sup)
            assert r2["started"] == []
            assert len(r2["skipped_permanent_error"]) == 1
            assert r2["skipped_permanent_error"][0]["source_id"] == "shack1-6m-main-cw-skim"

            # Explicit clear_permanent_errors retries once
            r3 = roster.reconcile(sup, clear_permanent_errors=True)
            assert len(r3["started"]) == 1
        finally:
            sup.stop_all()


class TestRemoteControlGuard:
    def test_private_lan_ip_classifier(self):
        for ok in ("127.0.0.1", "10.0.0.5", "172.16.4.2", "172.31.255.1", "192.168.1.50", "::1", "fc00::1", "fd12:3456::1", "fe80::1%eth0", "::ffff:192.168.1.10"):
            assert is_private_lan_ip(ok) is True, ok
        for bad in ("8.8.8.8", "1.1.1.1", "172.15.0.1", "172.32.0.1", "203.0.113.5", "2606:4700::1", "", "not-an-ip"):
            assert is_private_lan_ip(bad) is False, bad

    def test_station_control_allowed_rules(self):
        live = LiveFleet()
        # Default: allow_remote_control is False
        assert live.station_control_allowed("127.0.0.1") is True
        assert live.station_control_allowed("::1") is True
        assert live.station_control_allowed("192.168.1.42") is False
        assert live.station_control_allowed("10.1.2.3") is False
        assert live.station_control_allowed("8.8.8.8") is False

        # Enable LAN remote cover
        status, _ = live.station_slots_update({"allow_remote_control": True})
        assert status == 200
        assert live.station_control_allowed("127.0.0.1") is True
        assert live.station_control_allowed("192.168.1.42") is True
        assert live.station_control_allowed("10.1.2.3") is True
        assert live.station_control_allowed("172.20.0.5") is True
        # Public IP is ALWAYS rejected
        assert live.station_control_allowed("8.8.8.8") is False
        assert live.station_control_allowed("203.0.113.9") is False

    def test_http_endpoints_enforce_remote_control_guard(self, monkeypatch):
        live = LiveFleet()
        srv, base, _ = _start_test_server(live)
        try:
            # Simulate a LAN peer IP calling PUT /api/station/v1/slots while allow_remote_control=False
            orig_allowed = live.station_control_allowed

            # Patch Handler client_address via station_control_allowed check:
            # First test via direct simulated client addresses on the HTTP handler
            monkeypatch.setattr(live, "station_control_allowed", lambda _addr: orig_allowed("192.168.1.42"))
            code, resp = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
            assert code == 403
            assert resp["ok"] is False

            code, _ = _http_json(f"{base}/api/station/v1/slots/reconcile", method="POST", body={})
            assert code == 403

            # Now enable allow_remote_control on the server; 192.168.1.42 should be allowed (200)
            live._station_roster.update({"allow_remote_control": True})
            code, resp = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
            assert code == 200
            assert resp["ok"] is True

            # Public IP 8.8.8.8 must STILL get 403 even with allow_remote_control=True
            monkeypatch.setattr(live, "station_control_allowed", lambda _addr: orig_allowed("8.8.8.8"))
            code, _ = _http_json(f"{base}/api/station/v1/slots", method="PUT", body={"slots": []})
            assert code == 403
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()


class TestSkimEventForwarding:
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
            # Configure central_hub_url via PUT /api/station/v1/slots
            code, resp = _http_json(
                f"{base}/api/station/v1/slots",
                method="PUT",
                body={"central_hub_url": central_url},
            )
            assert code == 200
            assert resp["forwarder"]["enabled"] is True

            batch = {
                "v": 1,
                "source_id": "cw-1",
                "events": [{"type": "heartbeat", "name": "CW Skim", "kind": "cw", "ts": time.time()}],
            }
            # 1. Normal local event -> forwarded with X-WSHub-Forwarded: 1
            code, _ = _http_json(f"{base}/api/skim/v1/events", method="POST", body=batch)
            assert code == 200
            assert got_event.wait(timeout=3.0), "central exchange did not receive forwarded batch"
            assert len(received) == 1
            assert received[0][1] == "1"
            assert received[0][0]["source_id"] == "cw-1"

            # Wait briefly for forwarder counter update
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                _, roster = _http_json(f"{base}/api/station/v1/roster")
                if roster["forwarder"]["forwarded_count"] >= 1:
                    break
                time.sleep(0.05)
            assert roster["forwarder"]["forwarded_count"] == 1

            # 2. Event arriving WITH X-WSHub-Forwarded: 1 -> accepted locally, NOT re-forwarded!
            got_event.clear()
            code, _ = _http_json(
                f"{base}/api/skim/v1/events",
                method="POST",
                body=batch,
                headers={HEADER_FORWARDED: "1"},
            )
            assert code == 200
            assert not got_event.wait(timeout=0.35), "forwarded event must not be re-forwarded"
            assert len(received) == 1
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()
            central.shutdown()
            central.server_close()

    def test_forwarder_self_target_and_bounded_overflow(self):
        fwd = SkimForwarder(max_queue=3, timeout_s=0.2)
        try:
            # Self-target on same loopback port must disable forwarding
            fwd.set_target("http://127.0.0.1:8787", local_port=8787)
            st = fwd.status()
            assert st["enabled"] is False
            assert "loop" in (st["last_error"] or "").lower()

            # Bounded overflow drops oldest without blocking
            fwd._enabled = True
            fwd._target_url = "http://127.0.0.1:1"
            fwd._stop_flag = False
            for i in range(5):
                assert fwd.enqueue({"n": i}) is True
            assert fwd.status()["dropped_count"] == 2
            assert list(fwd._queue) == [{"n": 2}, {"n": 3}, {"n": 4}]
        finally:
            fwd.stop()


class TestRemoteRosterProxy:
    def test_remote_proxy_ssrf_guard_and_happy_path(self):
        # Mock private-LAN peer returning a roster JSON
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
            # Missing url -> 400
            code, _ = _http_json(f"{base}/api/station/v1/remote")
            assert code == 400

            # Bad scheme -> 400
            q = urllib.parse.urlencode({"url": "file:///etc/passwd"})
            code, _ = _http_json(f"{base}/api/station/v1/remote?{q}")
            assert code == 400

            # Userinfo in URL -> 400
            q = urllib.parse.urlencode({"url": "http://user:pass@127.0.0.1:8787"})
            code, _ = _http_json(f"{base}/api/station/v1/remote?{q}")
            assert code == 400

            # Public IP -> 403
            q = urllib.parse.urlencode({"url": "http://8.8.8.8:8787"})
            code, resp = _http_json(f"{base}/api/station/v1/remote?{q}")
            assert code == 403
            assert resp["ok"] is False

            # Valid private-LAN / loopback peer -> 200
            q = urllib.parse.urlencode({"url": peer_url})
            code, resp = _http_json(f"{base}/api/station/v1/remote?{q}")
            assert code == 200
            assert resp["ok"] is True
            assert resp["peer_url"] == peer_url
            assert resp["roster"]["host"] == "peer-2m"
        finally:
            live._skim_forwarder.stop()
            srv.shutdown()
            srv.server_close()
            peer.shutdown()
            peer.server_close()
