# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for native WS Hub Skimmer Protocol v1."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wims.engine.gridcheck import BAD, GridCheck  # noqa: E402
from wims.integrations.cluster.skimmer_hub import (  # noqa: E402
    ACTIVITY_MAX_ROWS,
    ACTIVITY_RETAIN_S,
    ACTIVITY_STALE_S,
    MAX_PAYLOAD_BYTES,
    SOURCE_OFFLINE_S,
    SkimmerHub,
    hello_payload,
    is_tentative,
    safe_url,
)
from wims.integrations.cluster.view import SpotBook, build_list  # noqa: E402
from wims.rules.cty import CtyIndex  # noqa: E402
from wims.server.app import LiveFleet, make_handler  # noqa: E402

NOW = 1_766_000_000.0

CTY = """\
United States:           05:  08:  NA:   37.60:    91.87:     5.0:  K:
    AA,AB,AC,AD,AE,AF,AG,AI,AJ,AK,N,W;
"""


class _Needed:
    is_dupe = False
    is_new_mult = True
    chase = "needed"
    need_label = "grid"
    need_reason = "New grid"
    mult_reason = ""


class _Worked:
    is_dupe = True
    is_new_mult = False
    chase = ""
    need_label = ""
    need_reason = ""
    mult_reason = ""


def test_hello_payload_shape():
    h = hello_payload(site_id="desktop-jeff", version="1.0.40")
    assert h == {"v": 1, "app": "ws-hub", "site_id": "desktop-jeff", "version": "1.0.40"}


def test_safe_url_allows_only_http_and_https():
    assert safe_url("http://192.168.1.50:8085/clip.wav") == "http://192.168.1.50:8085/clip.wav"
    assert safe_url("https://example.com/ui") == "https://example.com/ui"
    assert safe_url("javascript:alert(1)") == ""
    assert safe_url("file:///etc/passwd") == ""
    assert safe_url("data:text/html,hi") == ""
    assert safe_url("http://bad host/x") == ""


def test_tentative_rules():
    assert is_tentative(0.69, 3) is True
    assert is_tentative(0.70, 1) is False
    assert is_tentative(0.95, None) is False
    assert is_tentative(None, 1) is True
    assert is_tentative(None, 2) is False
    assert is_tentative(None, None) is False


def test_heartbeat_hello_and_offline_timeout():
    hub = SkimmerHub()
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "fm-2m",
        "events": [{
            "type": "hello",
            "name": "FM-Skim 2m",
            "kind": "fm",
            "modes": ["fm"],
            "spans": [{"lo_hz": 144_000_000, "hi_hz": 148_000_000}],
            "receiver": "RSPduo",
            "antenna": "2m Vertical",
            "host": "sdr-box",
            "ui_url": "http://192.168.1.50:8085/",
            "version": "0.2.0",
            "seq": 1,
            "future_unknown_field": {"nested": True},
        }],
    }, now=NOW)
    assert code == 200
    assert resp == {"ok": True, "accepted": 1, "rejected": []}

    snaps = hub.skimmers_snapshot(NOW + 10)
    assert len(snaps) == 1
    s = snaps[0]
    assert s["source_id"] == "fm-2m"
    assert s["name"] == "FM-Skim 2m"
    assert s["kind"] == "fm"
    assert s["modes"] == ["FM"]
    assert s["online"] is True
    assert s["ui_url"] == "http://192.168.1.50:8085/"

    # Past 90s without heartbeat -> offline
    snaps_late = hub.skimmers_snapshot(NOW + SOURCE_OFFLINE_S + 1)
    assert snaps_late[0]["online"] is False

    # Explicit source_offline marks offline immediately and closes active activities
    hub.ingest({
        "v": 1, "source_id": "fm-2m",
        "events": [{"type": "activity", "activity_id": "a1", "state": "start", "freq_hz": 146_520_000, "mode": "FM"}],
    }, now=NOW + 20)
    assert hub.activity_snapshot(NOW + 25)[0]["active"] is True

    hub.ingest({
        "v": 1, "source_id": "fm-2m",
        "events": [{"type": "source_offline"}],
    }, now=NOW + 30)
    assert hub.skimmers_snapshot(NOW + 31)[0]["online"] is False
    acts = hub.activity_snapshot(NOW + 31)
    assert acts[0]["active"] is False
    assert acts[0]["state"] == "end"


def test_activity_lifecycle_stale_expiry_retention_and_cap():
    hub = SkimmerHub()
    # Start -> update -> end
    hub.ingest({
        "source_id": "fm-2m",
        "type": "activity",
        "activity_id": "ch1",
        "state": "start",
        "freq_hz": 146_520_000,
        "mode": "FM",
        "channel": "2m Calling",
        "repeater": "Simplex",
        "ctcss_hz": 100.0,
        "snr_db": 15.0,
        "listen_url": "http://192.168.1.50:8085/live/ch1",
        "ts": "2025-12-17T19:33:20Z",
    }, now=NOW)
    rows = hub.activity_snapshot(NOW + 5)
    assert len(rows) == 1
    assert rows[0]["active"] is True
    assert rows[0]["band"] == "2m"
    assert rows[0]["ctcss_hz"] == 100.0

    hub.ingest({
        "v": 1, "source_id": "fm-2m",
        "events": [{"type": "activity", "activity_id": "ch1", "state": "update", "snr_db": 20.0, "ts": NOW + 10}],
    }, now=NOW + 10)
    assert hub.activity_snapshot(NOW + 12)[0]["snr_db"] == 20.0

    # Stale active activity auto-closes after ACTIVITY_STALE_S (180 s)
    stale_rows = hub.activity_snapshot(NOW + 10 + ACTIVITY_STALE_S + 5)
    assert len(stale_rows) == 1
    assert stale_rows[0]["active"] is False
    assert stale_rows[0]["state"] == "end"

    # Ended activity dropped after ACTIVITY_RETAIN_S (15 min)
    after_retain = hub.activity_snapshot(NOW + 10 + ACTIVITY_STALE_S + ACTIVITY_RETAIN_S + 5)
    assert after_retain == []

    # Bounded cap (ACTIVITY_MAX_ROWS = 200)
    events = [
        {"type": "activity", "activity_id": f"bulk-{i}", "state": "end",
         "freq_hz": 146_520_000 + i * 1000, "mode": "FM", "ts": NOW + i}
        for i in range(ACTIVITY_MAX_ROWS + 30)
    ]
    hub.ingest({"v": 1, "source_id": "fm-2m", "events": events}, now=NOW + 500)
    assert len(hub.activity_snapshot(NOW + 500)) == ACTIVITY_MAX_ROWS


def test_spot_linking_spot_id_updates_and_spotbook_pipeline():
    hub = SkimmerHub()
    book = SpotBook()
    cty = CtyIndex.parse(CTY)
    gcheck = GridCheck(cty=lambda: cty)

    def _on_spot(spot):
        book.add_native_skim(spot, spot.ts)
        if spot.grid:
            gcheck.note(spot.call, spot.grid, spot.ts)

    # Register skimmer + start activity + tentative Whisper spot linked to activity_id
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "fm-2m",
        "events": [
            {"type": "heartbeat", "name": "FM-Skim 2m", "kind": "fm"},
            {"type": "activity", "activity_id": "act-1", "state": "start",
             "freq_hz": 146_520_000, "mode": "FM", "channel": "2m Calling", "ts": NOW},
            {"type": "spot", "spot_id": "sp-1", "activity_id": "act-1",
             "call": "k1whs", "freq_hz": 146_520_000, "mode": "FM", "grid": "FN43",
             "confidence": 0.55, "copies": 1, "role": "cq",
             "gist": "CQ 2m simplex", "transcript": "CQ 2m Kilo One Whiskey Hotel Sierra",
             "snr_db": 16.0, "audio_url": "http://192.168.1.50:8085/clip/1.wav", "ts": NOW + 2},
            # Explicit CW mode even on a phone frequency must NOT be guessed as SSB
            {"type": "spot", "call": "WS8JLP", "freq_hz": 50_150_000, "mode": "CW",
             "grid": "GM89PW", "wpm": 26, "snr_db": 12.0, "copies": 2, "ts": NOW + 3},
        ],
    }, now=NOW + 3, on_spot=_on_spot)
    assert code == 200 and resp["accepted"] == 4 and resp["rejected"] == []

    # Activity row now carries the linked callsign, transcript, gist, and audio_url
    acts = hub.activity_snapshot(NOW + 4)
    assert len(acts) == 1
    assert acts[0]["calls"][0]["call"] == "K1WHS"
    assert acts[0]["calls"][0]["tentative"] is True
    assert acts[0]["gist"] == "CQ 2m simplex"
    assert acts[0]["listen_url"] == ""
    assert acts[0]["audio_url"] == "http://192.168.1.50:8085/clip/1.wav"

    # Build Spotted list: skips range gate, preserves explicit mode, runs grid check
    rows, _drops = build_list(
        book.rows(), now=NOW + 5, ttl_s=900, our_grid="FN42",
        allowed=None, operations=[],
        classify=lambda call, band, grid, mode: _Needed(),
        grid_check=gcheck.check,
    )
    by_call = {r["call"]: r for r in rows}
    assert set(by_call) == {"K1WHS", "WS8JLP"}

    fm_row = by_call["K1WHS"]
    assert fm_row["mode"] == "FM"
    assert fm_row["band"] == "2m"
    assert fm_row["heard_here"] is True
    assert fm_row["native_skimmer"] is True
    assert fm_row["tentative"] is True
    assert fm_row["confidence"] == 0.55
    assert fm_row["copies"] == 1
    assert fm_row["gist"] == "CQ 2m simplex"
    assert fm_row["audio_url"] == "http://192.168.1.50:8085/clip/1.wav"
    assert fm_row["skimmer_name"] == "FM-Skim 2m"

    cw_row = by_call["WS8JLP"]
    assert cw_row["mode"] == "CW"  # explicit mode preserved on 50.150
    assert cw_row["wpm"] == 26
    assert cw_row["tentative"] is False
    assert cw_row["grid_check"] is not None
    assert cw_row["grid_check"]["level"] == BAD
    assert "open ocean" in cw_row["grid_check"]["tip"]

    # Worked station is still filtered out by classify()
    rows_worked, drops_worked = build_list(
        book.rows(), now=NOW + 5, ttl_s=900, our_grid="FN42",
        allowed=None, operations=[],
        classify=lambda call, band, grid, mode: _Worked() if call == "K1WHS" else _Needed(),
    )
    assert [r["call"] for r in rows_worked] == ["WS8JLP"]
    assert drops_worked["worked"] == 1

    # Updating same spot_id upgrades confidence and clears tentative flag
    hub.ingest({
        "v": 1, "source_id": "fm-2m",
        "events": [{
            "type": "spot", "spot_id": "sp-1", "activity_id": "act-1",
            "call": "K1WHS", "freq_hz": 146_520_000, "mode": "FM",
            "confidence": 0.92, "copies": 2, "ts": NOW + 6,
        }],
    }, now=NOW + 6, on_spot=_on_spot)
    rows2, _ = build_list(
        book.rows(), now=NOW + 7, ttl_s=900, our_grid="FN42",
        allowed=None, operations=[], classify=lambda *a: _Needed(),
    )
    fm_row2 = {r["call"]: r for r in rows2}["K1WHS"]
    assert fm_row2["tentative"] is False
    assert fm_row2["confidence"] == 0.92
    assert fm_row2["copies"] == 2
    assert fm_row2["gist"] == "CQ 2m simplex"  # preserved from prior spot_id
    assert hub.activity_snapshot(NOW + 7)[0]["calls"][0]["tentative"] is False


def test_activity_optional_fm_fields_and_spot_merge():
    hub = SkimmerHub()
    # 1. Start with live listen_url and subband alias; end with distinct audio_url,
    #    transcript, gist, and calls (no spot event needed for repeater chatter).
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "fm-2m",
        "events": [
            {
                "type": "activity",
                "activity_id": "rep-1",
                "state": "start",
                "freq_hz": 146_940_000,
                "mode": "FM",
                "channel": "146.94",
                "repeater": "W1KOO",
                "subband": "repeater",
                "listen_url": "http://192.168.1.50:8085/live/146940",
                "ts": NOW,
            },
            {
                "type": "activity",
                "activity_id": "rep-1",
                "state": "end",
                "duration_s": 12.4,
                "audio_url": "http://192.168.1.50:8085/api/clips/rep-1.wav",
                "gist": "Local ragchew about 6m opening",
                "transcript": "Yeah 6 meters is wide open into FN42 right now",
                "calls": ["w1ve", "K1WHS", "W1VE"],
                "ts": NOW + 12,
            },
        ],
    }, now=NOW + 12)
    assert code == 200 and resp["accepted"] == 2 and resp["rejected"] == []

    rows = hub.activity_snapshot(NOW + 13)
    assert len(rows) == 1
    r = rows[0]
    assert r["channel_type"] == "repeater"
    assert r["listen_url"] == "http://192.168.1.50:8085/live/146940"
    assert r["audio_url"] == "http://192.168.1.50:8085/api/clips/rep-1.wav"
    assert r["gist"] == "Local ragchew about 6m opening"
    assert r["transcript"] == "Yeah 6 meters is wide open into FN42 right now"
    assert [c["call"] for c in r["calls"]] == ["W1VE", "K1WHS"]

    # 2. Linked spot upgrades an existing call entry with confidence/tentative metadata;
    #    a subsequent activity update repeating calls must NOT downgrade that metadata.
    hub.ingest({
        "v": 1,
        "source_id": "fm-2m",
        "events": [
            {
                "type": "spot",
                "activity_id": "rep-1",
                "call": "K1WHS",
                "freq_hz": 146_940_000,
                "mode": "FM",
                "confidence": 0.62,
                "copies": 1,
                "role": "id",
                "ts": NOW + 14,
            },
            {
                "type": "activity",
                "activity_id": "rep-1",
                "state": "end",
                "channel_type": "simplex",
                "subband": "repeater",
                "calls": ["K1WHS", "N1MM"],
                "audio_url": "javascript:alert(1)",
                "gist": "",
                "ts": NOW + 15,
            },
        ],
    }, now=NOW + 15)

    r2 = hub.activity_snapshot(NOW + 16)[0]
    by_call = {c["call"]: c for c in r2["calls"]}
    assert set(by_call) == {"W1VE", "K1WHS", "N1MM"}
    assert by_call["K1WHS"]["confidence"] == 0.62
    assert by_call["K1WHS"]["tentative"] is True
    assert by_call["K1WHS"]["role"] == "id"
    # channel_type takes precedence over subband
    assert r2["channel_type"] == "simplex"
    # unsafe audio_url and empty gist do not overwrite valid values
    assert r2["audio_url"] == "http://192.168.1.50:8085/api/clips/rep-1.wav"
    assert r2["gist"] == "Local ragchew about 6m opening"


def test_validation_and_partial_rejection():
    hub = SkimmerHub()
    # Top-level 400 errors
    assert hub.ingest("not a dict", now=NOW)[0] == 400
    assert hub.ingest({"v": 2, "source_id": "x", "events": []}, now=NOW)[0] == 400
    assert hub.ingest({"v": 1, "source_id": "", "events": []}, now=NOW)[0] == 400
    assert hub.ingest({"v": 1, "source_id": "x", "events": "bad"}, now=NOW)[0] == 400
    assert hub.ingest({"v": 1, "source_id": "x"}, now=NOW)[0] == 400

    # Partial batch: valid + invalid events -> 200 with accepted/rejected counts
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "cw-1",
        "events": [
            {"type": "spot", "call": "W1VE", "freq_hz": 50_092_000, "mode": "CW", "extra_v2": 123},
            {"type": "spot", "call": "W1VE", "freq_hz": 50_092_000},  # missing mode
            {"type": "spot", "call": "", "freq_hz": 50_092_000, "mode": "CW"},  # missing call
            {"type": "spot", "call": "W1VE", "freq_hz": -10, "mode": "CW"},  # invalid freq
            {"type": "bogus_event"},
            "not-an-object",
        ],
    }, now=NOW)
    assert code == 200
    assert resp["ok"] is True
    assert resp["accepted"] == 1
    assert [r["index"] for r in resp["rejected"]] == [1, 2, 3, 4, 5]


def test_http_endpoints_and_snapshot_integration():
    live = LiveFleet()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(live, 1.0))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. GET /api/skim/v1/hello
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/skim/v1/hello", timeout=5) as r:
            assert r.status == 200
            hello = json.loads(r.read().decode("utf-8"))
        assert hello["v"] == 1
        assert hello["app"] == "ws-hub"
        assert isinstance(hello["site_id"], str) and hello["site_id"]
        assert isinstance(hello["version"], str) and hello["version"]

        # 2. POST /api/skim/v1/events
        body = json.dumps({
            "v": 1,
            "source_id": "ssb-6m",
            "events": [
                {"type": "heartbeat", "name": "SSB Whisper 6m", "kind": "ssb", "receiver": "Flex"},
                {"type": "activity", "activity_id": "s1", "state": "start",
                 "freq_hz": 50_125_000, "mode": "SSB", "snr_db": 11.0},
                {"type": "spot", "activity_id": "s1", "call": "W1RJC",
                 "freq_hz": 50_125_000, "mode": "SSB", "grid": "FN42",
                 "confidence": 0.65, "copies": 1, "gist": "CQ 6m"},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/skim/v1/events",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            res = json.loads(r.read().decode("utf-8"))
        assert res == {"ok": True, "accepted": 3, "rejected": []}

        # 3. Snapshot exposes skimmers and band_activity
        snap = live.snapshot(live._skimmer_hub.skimmers_snapshot()[0]["last_seen"] + 1)
        assert len(snap["skimmers"]) == 1
        assert snap["skimmers"][0]["name"] == "SSB Whisper 6m"
        assert snap["skimmers"][0]["online"] is True
        assert len(snap["band_activity"]) == 1
        assert snap["band_activity"][0]["calls"][0]["call"] == "W1RJC"
        assert snap["band_activity"][0]["calls"][0]["tentative"] is True

        # 4. Invalid JSON -> 400
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/skim/v1/events",
            data=b"{bad json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_req, timeout=5)
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # 5. Oversize payload (>256 KB) -> 413
        big_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/skim/v1/events",
            data=b" " * (MAX_PAYLOAD_BYTES + 10),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(big_req, timeout=5)
            raise AssertionError("expected 413")
        except urllib.error.HTTPError as exc:
            assert exc.code == 413
    finally:
        server.shutdown()
        server.server_close()


def test_kind_sdr_is_not_a_skimmer():
    """Layer 1 SDR managers (kind "sdr") are ignored; mode skimmers are kept."""
    hub = SkimmerHub()
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "fm-2m",
        "events": [{"type": "heartbeat", "name": "FM-Skim 2m", "kind": "fm",
                     "receiver": "RSPduo", "antenna": "2m Vertical"}],
    }, now=NOW)
    assert code == 200 and resp["accepted"] == 1

    # The retired SDR Hub heartbeat, as it was sent.
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "sdr-hub-dell",
        "events": [{"type": "heartbeat", "name": "SDR Hub", "kind": "sdr",
                     "modes": [], "host": "dell", "ui_url": "http://127.0.0.1:8789/"}],
    }, now=NOW)
    assert code == 200
    assert resp["accepted"] == 0
    assert len(resp["rejected"]) == 1 and "sdr" in resp["rejected"][0]["error"]

    # Later events from that source without a kind are ignored too.
    code, resp = hub.ingest({
        "v": 1,
        "source_id": "sdr-hub-dell",
        "events": [
            {"type": "activity", "activity_id": "a1", "state": "start",
             "freq_hz": 144_390_000, "mode": "FM"},
            {"type": "spot", "call": "W1AW", "freq_hz": 144_390_000, "mode": "FM"},
        ],
    }, now=NOW)
    assert resp["accepted"] == 0 and len(resp["rejected"]) == 2

    snaps = hub.skimmers_snapshot(NOW + 1)
    assert [s["source_id"] for s in snaps] == ["fm-2m"]
    assert snaps[0]["receiver"] == "RSPduo" and snaps[0]["antenna"] == "2m Vertical"
    assert hub.activity_snapshot(NOW + 1) == []

    # A source that was listed and then reports kind sdr is removed.
    hub.ingest({"v": 1, "source_id": "odd", "events": [
        {"type": "heartbeat", "name": "Odd", "kind": "cw"}]}, now=NOW)
    assert "odd" in {s["source_id"] for s in hub.skimmers_snapshot(NOW)}
    hub.ingest({"v": 1, "source_id": "odd", "events": [
        {"type": "heartbeat", "name": "Odd", "kind": "SDR"}]}, now=NOW)
    assert "odd" not in {s["source_id"] for s in hub.skimmers_snapshot(NOW)}

    # The same id later announcing a mode kind is accepted again.
    code, resp = hub.ingest({"v": 1, "source_id": "odd", "events": [
        {"type": "heartbeat", "name": "CW Skim", "kind": "cw"}]}, now=NOW)
    assert resp["accepted"] == 1
    assert "odd" in {s["source_id"] for s in hub.skimmers_snapshot(NOW)}


if __name__ == "__main__":
    passed = 0
    for _name, _fn in list(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            passed += 1
    print(f"PASS: {passed} skimmer v1 tests")
