# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for the skimmer launch manager and station roster API (v1)."""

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
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wims.integrations.cluster import skimmer_launcher as sl  # noqa: E402
from wims.server.app import LiveFleet, make_handler  # noqa: E402

STUB = textwrap.dedent('''
    import json, os, signal, sys, threading, time
    keys = ["WS_HUB_URL", "WS_HUB_SOURCE_ID", "WS_HUB_BAND", "WS_HUB_MODES",
            "WS_HUB_HEADLESS", "WS_HUB_SKIMMER_ID", "WS_HUB_CENTER_HZ",
            "WS_HUB_SPAN_LO_HZ", "WS_HUB_SPAN_HI_HZ", "WS_HUB_RECEIVER",
            "WS_HUB_ANTENNA", "WS_HUB_STATION", "STUB_MARK"]
    out = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "normal"
    with open(out + "." + str(os.getpid()) + ".tmp", "w") as f:
        json.dump({k: os.environ.get(k) for k in keys}, f)
    os.replace(out + "." + str(os.getpid()) + ".tmp", out + "." + str(os.getpid()))
    stop = threading.Event()
    def on_term(*_):
        stop.set()
    signal.signal(signal.SIGTERM, on_term)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_term)
    def watch_stdin():
        try:
            sys.stdin.buffer.read()
        except Exception:
            pass
        stop.set()
    if mode != "ignore":
        threading.Thread(target=watch_stdin, daemon=True).start()
    else:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("stub started", file=sys.stderr, flush=True)
    while not stop.is_set():
        time.sleep(0.05)
    sys.exit(0)
''')


def _manifest(mid, stub, out, *, multi=False, protocol="skim-v1", mode="normal", **extra):
    d = {
        "v": 1, "id": mid, "name": mid.upper(), "kind": mid.split("-")[0],
        "modes": ["CW"], "bands": ["6m", "2m"],
        "exec": [sys.executable, str(stub), str(out), mode],
        "supports_multi_instance": multi, "protocol": protocol,
    }
    d.update(extra)
    return d


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Reaped children are gone; zombies would still answer. Popen.wait reaps.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except OSError:
        pass
    return True


class LauncherTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "skimmers"
        self.dir.mkdir()
        self.stub = Path(self.tmp.name) / "stub.py"
        self.stub.write_text(STUB)
        self.env_out = Path(self.tmp.name) / "env.json"
        self.sups: list[sl.SkimmerSupervisor] = []

    def tearDown(self):
        for s in self.sups:
            s.stop_all(timeout=2.0)
        self.tmp.cleanup()

    def supervisor(self, **kw):
        s = sl.SkimmerSupervisor(hub_url="http://127.0.0.1:18787", host="Test Host",
                                 skimmers_dir=self.dir, **kw)
        self.sups.append(s)
        return s

    def write(self, name, data):
        p = self.dir / name
        p.write_text(data if isinstance(data, str) else json.dumps(data))
        return p

    def stub_env(self, pid, timeout=5.0):
        p = Path(f"{self.env_out}.{pid}")
        end = time.time() + timeout
        while time.time() < end:
            if p.exists():
                return json.loads(p.read_text())
            time.sleep(0.05)
        self.fail(f"stub {pid} never wrote its env")


class TestManifestDiscovery(LauncherTestBase):
    def test_default_dir_override_and_platforms(self):
        old = {k: os.environ.get(k) for k in ("WIMS_SKIMMERS_DIR", "LOCALAPPDATA", "XDG_DATA_HOME")}
        old_platform = sys.platform
        try:
            os.environ["WIMS_SKIMMERS_DIR"] = str(self.dir)
            self.assertEqual(sl.default_skimmers_dir(), self.dir)
            os.environ.pop("WIMS_SKIMMERS_DIR")
            os.environ.pop("XDG_DATA_HOME", None)
            self.assertEqual(sl.default_skimmers_dir().parts[-3:], ("share", "ws-hub", "skimmers"))
            self.assertEqual(sl.default_skimmers_dir().name, "skimmers")
            sys.platform = "win32"
            os.environ["LOCALAPPDATA"] = str(Path(self.tmp.name) / "Local")
            d = sl.default_skimmers_dir()
            self.assertEqual(d, Path(self.tmp.name) / "Local" / "ws-hub" / "skimmers")
        finally:
            sys.platform = old_platform
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_valid_and_invalid_manifests(self):
        self.write("cw-skim.json", _manifest("cw-skim", self.stub, self.env_out, multi=True))
        self.write("ws-skim.json", _manifest("ws-skim", self.stub, self.env_out, protocol="wsjtx-udp"))
        self.write("broken.json", "{not json")
        bad_id = _manifest("Bad_ID", self.stub, self.env_out)
        self.write("Bad_ID.json", bad_id)
        no_exec = _manifest("noexec", self.stub, self.env_out)
        del no_exec["exec"]
        self.write("noexec.json", no_exec)
        empty_exec = _manifest("emptyexec", self.stub, self.env_out, exec=["ok", ""])
        self.write("emptyexec.json", empty_exec)
        self.write("future.json", _manifest("future", self.stub, self.env_out, v=2))
        self.write("proto.json", _manifest("proto", self.stub, self.env_out, protocol="carrier-pigeon"))
        self.write("modes.json", _manifest("modes", self.stub, self.env_out, modes="CW"))
        self.write("mismatch.json", _manifest("other", self.stub, self.env_out))
        self.write("notes.txt", "ignored")

        mans, errs = sl.discover_skimmer_manifests(self.dir)
        self.assertEqual([m.id for m in mans], ["cw-skim", "ws-skim"])
        self.assertTrue(mans[0].supports_multi_instance)
        self.assertEqual(mans[1].protocol, "wsjtx-udp")
        bad = {e["file"] for e in errs}
        self.assertEqual(bad, {"broken.json", "Bad_ID.json", "noexec.json", "emptyexec.json",
                               "future.json", "proto.json", "modes.json", "mismatch.json"})
        for e in errs:
            self.assertTrue(e["error"])

    def test_missing_dir_is_empty(self):
        self.assertEqual(sl.discover_skimmer_manifests(self.dir / "nope"), ([], []))


class TestSupervisorLifecycle(LauncherTestBase):
    def test_env_vars_and_stdin_eof_or_sigterm_stop(self):
        self.write("cw-skim.json", _manifest("cw-skim", self.stub, self.env_out,
                                             env={"STUB_MARK": "m", "WS_HUB_BAND": "hijack"}))
        sup = self.supervisor()
        rec = sup.start("cw-skim", "6m", modes=["CW"], receiver="RSPduo A", antenna="6m yagi",
                        station="A", span_lo_hz=50_030_000, span_hi_hz=50_150_000)
        self.assertEqual(rec["status"], "running")
        self.assertEqual(rec["source_id"], "test-host-6m-cw-1")
        env = self.stub_env(rec["pid"])
        self.assertEqual(env["WS_HUB_URL"], "http://127.0.0.1:18787")
        self.assertEqual(env["WS_HUB_SOURCE_ID"], "test-host-6m-cw-1")
        self.assertEqual(env["WS_HUB_BAND"], "6m")
        self.assertEqual(env["WS_HUB_MODES"], "CW")
        self.assertEqual(env["WS_HUB_HEADLESS"], "1")
        self.assertEqual(env["WS_HUB_SKIMMER_ID"], "cw-skim")
        self.assertEqual(env["WS_HUB_SPAN_LO_HZ"], "50030000")
        self.assertEqual(env["WS_HUB_SPAN_HI_HZ"], "50150000")
        self.assertIsNone(env["WS_HUB_CENTER_HZ"])
        self.assertEqual(env["WS_HUB_RECEIVER"], "RSPduo A")
        self.assertEqual(env["WS_HUB_ANTENNA"], "6m yagi")
        self.assertEqual(env["WS_HUB_STATION"], "A")
        self.assertEqual(env["STUB_MARK"], "m")

        t0 = time.time()
        stopped = sup.stop(rec["source_id"])
        self.assertLess(time.time() - t0, 3.5)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["returncode"], 0)
        self.assertIsNotNone(stopped["stopped_ts"])
        self.assertFalse(_alive(rec["pid"]))
        # Stopping again is harmless.
        self.assertEqual(sup.stop(rec["instance_id"])["status"], "stopped")

    def test_modes_default_to_manifest(self):
        self.write("fm-skim.json", _manifest("fm-skim", self.stub, self.env_out, modes=["FM", "DV"]))
        sup = self.supervisor()
        rec = sup.start("fm-skim", "2m")
        self.assertEqual(self.stub_env(rec["pid"])["WS_HUB_MODES"], "FM,DV")

    def test_stubborn_child_is_killed(self):
        self.write("stuck.json", _manifest("stuck", self.stub, self.env_out, mode="ignore"))
        sup = self.supervisor()
        rec = sup.start("stuck", "2m")
        self.stub_env(rec["pid"])
        if sys.platform.startswith("win"):
            self.skipTest("SIG_IGN stub is POSIX-specific")
        stopped = sup.stop(rec["instance_id"], timeout=0.5)
        self.assertEqual(stopped["status"], "stopped")
        self.assertNotEqual(stopped["returncode"], 0)
        self.assertFalse(_alive(rec["pid"]))

    def test_multi_instance_rules_and_slots(self):
        self.write("single.json", _manifest("single", self.stub, self.env_out))
        self.write("multi.json", _manifest("multi", self.stub, self.env_out, multi=True))
        sup = self.supervisor()
        a = sup.start("single", "6m")
        with self.assertRaises(sl.SkimmerLaunchError) as cm:
            sup.start("single", "2m")
        self.assertEqual(cm.exception.status, 409)
        m1 = sup.start("multi", "6m")
        m2 = sup.start("multi", "6m")
        self.assertEqual(m1["source_id"], "test-host-6m-multi-1")
        self.assertEqual(m2["source_id"], "test-host-6m-multi-2")
        with self.assertRaises(sl.SkimmerLaunchError) as cm:
            sup.start("multi", "2m", source_id=m1["source_id"])
        self.assertEqual(cm.exception.status, 409)
        sup.stop(a["instance_id"])
        # After stopping, a single-instance skimmer can start again.
        self.assertEqual(sup.start("single", "2m")["status"], "running")

    def test_errors(self):
        self.write("cw-skim.json", _manifest("cw-skim", self.stub, self.env_out))
        self.write("bad.json", "{")
        gone = _manifest("gone", self.stub, self.env_out, exec=["/nonexistent/skimmer-binary"])
        self.write("gone.json", gone)
        sup = self.supervisor()
        for args, kwargs, status in [
            (("nope", "6m"), {}, 404),
            (("bad", "6m"), {}, 404),
            (("", "6m"), {}, 400),
            (("cw-skim", ""), {}, 400),
            (("cw-skim", "6m"), {"modes": [1]}, 400),
            (("cw-skim", "6m"), {"span_lo_hz": 5, "span_hi_hz": 4}, 400),
            (("cw-skim", "6m"), {"center_hz": "abc"}, 400),
            (("cw-skim", "6m"), {"source_id": "bad id!"}, 400),
            (("gone", "6m"), {}, 500),
        ]:
            with self.assertRaises(sl.SkimmerLaunchError, msg=str(args)) as cm:
                sup.start(*args, **kwargs)
            self.assertEqual(cm.exception.status, status, str(args))
        with self.assertRaises(sl.SkimmerLaunchError) as cm:
            sup.stop("nothing")
        self.assertEqual(cm.exception.status, 404)

    def test_child_exit_on_its_own_is_exited(self):
        self.write("quick.json", _manifest("quick", self.stub, self.env_out,
                                           exec=[sys.executable, "-c", "raise SystemExit(3)"]))
        sup = self.supervisor()
        rec = sup.start("quick", "6m")
        end = time.time() + 5
        while time.time() < end:
            inst = sup.snapshot()["instances"][0]
            if inst["status"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(inst["status"], "exited")
        self.assertEqual(inst["returncode"], 3)
        self.assertEqual(rec["instance_id"], inst["instance_id"])

    def test_stop_all_leaves_no_orphans(self):
        self.write("multi.json", _manifest("multi", self.stub, self.env_out, multi=True))
        sup = self.supervisor()
        pids = [sup.start("multi", b)["pid"] for b in ("6m", "2m", "70cm")]
        for p in pids:
            self.stub_env(p)
        out = sup.stop_all()
        self.assertEqual(len(out), 3)
        self.assertTrue(all(i["status"] == "stopped" and i["returncode"] == 0 for i in out))
        self.assertEqual([p for p in pids if _alive(p)], [])
        self.assertEqual(sup.running_pids(), [])
        with self.assertRaises(sl.SkimmerLaunchError) as cm:
            sup.start("multi", "6m")
        self.assertEqual(cm.exception.status, 409)


class TestStationApi(LauncherTestBase):
    def setUp(self):
        super().setUp()
        self.old_dir = os.environ.get("WIMS_SKIMMERS_DIR")
        os.environ["WIMS_SKIMMERS_DIR"] = str(self.dir)
        self.live = LiveFleet()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.live, 1.0))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.live._skimmer_launcher.stop_all(timeout=2.0)
        self.server.shutdown()
        self.server.server_close()
        if self.old_dir is None:
            os.environ.pop("WIMS_SKIMMERS_DIR", None)
        else:
            os.environ["WIMS_SKIMMERS_DIR"] = self.old_dir
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return r.status, json.loads(r.read().decode())

    def post(self, path, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_roster_start_stop_happy_path_and_errors(self):
        self.write("cw-skim.json", _manifest("cw-skim", self.stub, self.env_out))
        self.write("multi.json", _manifest("multi", self.stub, self.env_out, multi=True))
        self.write("broken.json", "{oops")

        status, roster = self.get("/api/station/v1/roster")
        self.assertEqual(status, 200)
        self.assertEqual(roster["v"], 1)
        self.assertEqual(roster["hub_url"], f"http://127.0.0.1:{self.port}")
        self.assertEqual(sorted(m["id"] for m in roster["manifests"]), ["cw-skim", "multi"])
        self.assertEqual([e["file"] for e in roster["manifest_errors"]], ["broken.json"])
        self.assertEqual(roster["instances"], [])

        status, res = self.post("/api/station/v1/skimmers/start",
                                {"skimmer_id": "cw-skim", "band": "6m", "receiver": "Flex"})
        self.assertEqual(status, 200, res)
        inst = res["instance"]
        self.assertEqual(inst["status"], "running")
        env = self.stub_env(inst["pid"])
        self.assertEqual(env["WS_HUB_URL"], f"http://127.0.0.1:{self.port}")
        self.assertEqual(env["WS_HUB_RECEIVER"], "Flex")

        # Heartbeat from the launched source links into the roster.
        status, _ = self.post("/api/skim/v1/events", {
            "v": 1, "source_id": inst["source_id"],
            "events": [{"type": "heartbeat", "name": "CW-Skim", "kind": "cw"}]})
        self.assertEqual(status, 200)
        _, roster = self.get("/api/station/v1/roster")
        row = next(i for i in roster["instances"] if i["instance_id"] == inst["instance_id"])
        self.assertIsNotNone(row["heartbeat"])
        self.assertTrue(row["heartbeat"]["online"])

        # Errors
        self.assertEqual(self.post("/api/station/v1/skimmers/start",
                                   {"skimmer_id": "cw-skim", "band": "2m"})[0], 409)
        self.assertEqual(self.post("/api/station/v1/skimmers/start",
                                   {"skimmer_id": "ghost", "band": "2m"})[0], 404)
        self.assertEqual(self.post("/api/station/v1/skimmers/start", {"band": "2m"})[0], 400)
        self.assertEqual(self.post("/api/station/v1/skimmers/start",
                                   {"skimmer_id": "multi"})[0], 400)
        self.assertEqual(self.post("/api/station/v1/skimmers/start", b"{bad")[0], 400)
        self.assertEqual(self.post("/api/station/v1/skimmers/start", [1])[0], 400)
        self.assertEqual(self.post("/api/station/v1/skimmers/stop", {})[0], 400)
        self.assertEqual(self.post("/api/station/v1/skimmers/stop", {"instance_id": "nope"})[0], 404)
        self.assertEqual(self.post("/api/station/v1/skimmers/stop", b"{bad")[0], 400)

        status, res = self.post("/api/station/v1/skimmers/stop", {"source_id": inst["source_id"]})
        self.assertEqual(status, 200, res)
        self.assertEqual(res["instance"]["status"], "stopped")
        self.assertEqual(res["instance"]["returncode"], 0)
        self.assertFalse(_alive(inst["pid"]))

        status, res = self.post("/api/station/v1/skimmers/start",
                                {"skimmer_id": "multi", "band": "2m", "source_id": "custom-1"})
        self.assertEqual(status, 200)
        self.assertEqual(res["instance"]["source_id"], "custom-1")
        status, res = self.post("/api/station/v1/skimmers/stop",
                                {"instance_id": res["instance"]["instance_id"]})
        self.assertEqual(status, 200)


class TestLoopbackHelper(unittest.TestCase):
    def test_loopback(self):
        from wims.server.app import _is_loopback_client
        for a in ("127.0.0.1", "127.0.0.5", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(_is_loopback_client(a), a)
        for a in ("192.168.1.20", "10.0.0.2", "::ffff:192.168.1.2", ""):
            self.assertFalse(_is_loopback_client(a), a)


if __name__ == "__main__":
    unittest.main()
