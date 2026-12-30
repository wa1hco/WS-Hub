# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Server output, resilient background listeners, and /healthz liveness."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wims.discovery import presence as P
from wims.integrations.cluster.client import ClusterService
from wims.integrations.cluster.psk import PskOpenings
from wims.server import app as server
from wims.server import output


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class BrokenStream(io.TextIOBase):
    def write(self, text):
        raise BrokenPipeError("launcher closed")

    def flush(self):
        raise BrokenPipeError("launcher closed")

    def close(self):
        try:
            super().close()
        except BrokenPipeError:
            pass


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "logs" / "server.log"


class ServerOutputTests(TempDirTest):
    def make_log(self, **kw):
        log = output.RotatingServerLog(self.path, **kw)
        self.addCleanup(log.close)
        return log

    def test_default_path_and_bounds(self):
        with mock.patch("wims.console.place.state_dir", return_value=self.dir):
            self.assertEqual(output.server_log_path(), self.dir / "server.log")
        self.assertEqual(output.MAX_BYTES, 2 * 1024 * 1024)
        self.assertEqual(output.BACKUP_COUNT, 3)

    def test_append_and_bounded_rotation(self):
        with output.open_server_log(self.path) as f:
            f.write(b"first\n")
        log = self.make_log(max_bytes=512, backups=3)
        log.write("second\n")
        self.assertEqual(self.path.read_text(), "first\nsecond\n")
        for i in range(60):
            log.write(f"line {i:03d} " + "x" * 90 + "\n")
        files = sorted(p.name for p in self.path.parent.iterdir())
        self.assertEqual(files, ["server.log", "server.log.1", "server.log.2", "server.log.3"])
        for p in self.path.parent.iterdir():
            self.assertLessEqual(p.stat().st_size, 512)
        self.assertIn("line 059", self.path.read_text())

    def test_oversized_write_and_disk_errors_do_not_raise(self):
        log = self.make_log(max_bytes=512)
        log.write("x" * 5000)
        self.assertLessEqual(self.path.stat().st_size, 512)
        with mock.patch.object(log, "_rotate", side_effect=OSError("disk")):
            for _ in range(20):
                log.write("y" * 200 + "\n")
        self.assertLessEqual(self.path.stat().st_size, 1024 + 256)
        with mock.patch("wims.server.output.os.write", side_effect=OSError("full")):
            log.write("ignored\n")
        log.close()
        log.write("after close\n")

    def test_concurrent_writers_keep_complete_lines(self):
        log = self.make_log()

        def writer(n):
            for i in range(50):
                log.write(f"{n}:{i}\n")

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = self.path.read_text().splitlines()
        self.assertEqual(len(lines), 200)
        self.assertEqual(len(set(lines)), 200)

    def test_tail_starts_at_end_and_handles_partial_lines(self):
        tail = output.ServerLogTail(self.path)
        self.assertEqual(tail.read_lines(), [])
        with output.open_server_log(self.path) as f:
            f.write(b"old\n")
        tail = output.ServerLogTail(self.path)
        self.assertEqual(tail.read_lines(), [])
        with output.open_server_log(self.path) as f:
            f.write("new \u2192\r\npart".encode("utf-8"))
        self.assertEqual(tail.read_lines(), ["new \u2192"])
        self.assertEqual(tail.read_lines(), [])
        with output.open_server_log(self.path) as f:
            f.write(b"ial\nlast")
        self.assertEqual(tail.read_lines(), ["partial"])
        self.assertEqual(tail.read_lines(final=True), ["last"])
        self.assertEqual(
            output.ServerLogTail(self.path, offset=0).read_lines(final=True)[0], "old")

    def test_tail_follows_rotation_without_losing_unread_lines(self):
        log = self.make_log(max_bytes=512)
        tail = output.ServerLogTail(self.path)
        log.write("a" * 200 + "\n")
        self.assertEqual(tail.read_lines(), ["a" * 200])
        log.write("b" * 200 + "\n")
        log.write("c" * 200 + "\n")
        lines = tail.read_lines()
        self.assertEqual(lines[0], "b" * 200)
        self.assertTrue(lines[1].startswith("--- WS Hub server log rotated"))
        self.assertEqual(lines[2], "c" * 200)
        self.assertEqual(tail.read_lines(), [])

    def test_safe_and_async_logging_survive_broken_stderr(self):
        broken = BrokenStream()
        with mock.patch.object(sys, "stderr", broken):
            output.safe_print("ignored")
            logger = output._AsyncLog()
            logger.write("first")
            logger.write("second")
            self.assertTrue(wait_for(lambda: logger.q.unfinished_tasks == 0))
            self.assertTrue(logger.thread.is_alive())

    def run_child(self, code, *, configured=True, pipe=False):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC)
        env["XDG_STATE_HOME"] = str(self.dir / "state")
        env["LOCALAPPDATA"] = str(self.dir / "state")
        env.pop(output.SERVER_LOG_ENV, None)
        if configured:
            env[output.SERVER_LOG_ENV] = str(self.path)
        if not pipe:
            with output.open_server_log(self.path) as f:
                return subprocess.run(
                    [sys.executable, "-c", code], env=env,
                    stdout=f, stderr=subprocess.STDOUT, timeout=15)
        return subprocess.Popen(
            [sys.executable, "-u", "-c", code], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)

    def test_detached_process_writes_file_and_records_tracebacks(self):
        code = (
            "import os, sys\n"
            "from wims.server.output import with_server_output\n"
            "@with_server_output\n"
            "def inner():\n"
            " print('inner', os.environ.get('WIMS_SERVER_LOG_FILE'))\n"
            " os.write(2, b'native\\n')\n"
            " raise RuntimeError('startup exploded')\n"
            "@with_server_output\n"
            "def outer():\n"
            " print('outer')\n"
            " inner()\n"
            "outer()\n"
        )
        result = self.run_child(code)
        self.assertEqual(result.returncode, 1)
        text = self.path.read_text()
        self.assertIn("outer", text)
        self.assertIn("inner None", text)
        self.assertIn("native", text)
        self.assertIn("RuntimeError: startup exploded", text)

    def test_foreground_output_falls_back_when_pipe_closes(self):
        code = (
            "import sys\n"
            "from wims.server.output import with_server_output\n"
            "@with_server_output\n"
            "def main():\n"
            " print('ready', flush=True)\n"
            " sys.stdin.readline()\n"
            " print('after close', flush=True)\n"
            " print('after close error', file=sys.stderr, flush=True)\n"
            "main()\n"
        )
        proc = self.run_child(code, configured=False, pipe=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            proc.stdout.close()
            proc.stdin.write("go\n")
            proc.stdin.flush()
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for f in (proc.stdin, proc.stdout):
                if f and not f.closed:
                    f.close()
        logs = list((self.dir / "state").rglob("server.log"))
        self.assertEqual(len(logs), 1)
        text = logs[0].read_text()
        self.assertIn("after close", text)
        self.assertIn("after close error", text)

    def test_unavailable_log_does_not_prevent_server_start(self):
        blocker = self.dir / "file"
        blocker.write_text("x")
        self.path = blocker / "server.log"
        code = (
            "from wims.server.output import with_server_output\n"
            "@with_server_output\n"
            "def main():\n"
            " print('still running')\n"
            " return 0\n"
            "raise SystemExit(main())\n"
        )
        env = os.environ.copy()
        env.update(PYTHONPATH=str(SRC), WIMS_SERVER_LOG_FILE=str(self.path))
        result = subprocess.run([sys.executable, "-c", code], env=env,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0)

    def test_server_entry_point_logs_argument_errors(self):
        env = os.environ.copy()
        env.update(PYTHONPATH=str(SRC), WIMS_SERVER_LOG_FILE=str(self.path))
        result = subprocess.run(
            [sys.executable, "-m", "wims.server.app", "--iface", "invalid"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid --iface", self.path.read_text())


class LauncherOutputTests(TempDirTest):
    def launch(self, role_id, *, fail_open=False, fail_spawn=False):
        try:
            from wims.launcher import app as launcher
        except ImportError as exc:
            self.skipTest(f"launcher unavailable: {exc}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("previous run\n")
        fake = types.SimpleNamespace(
            _procs={},
            _solo_port=types.SimpleNamespace(get=lambda: 2237),
            root=types.SimpleNamespace(after=lambda _ms, fn, *a: fn(*a)),
        )
        messages = []
        fake._append_log = messages.append
        fake._set_banner = mock.Mock()
        fake._update_card_state = mock.Mock()
        fake._reader = mock.Mock()
        fake._on_proc_exit = mock.Mock()
        fake._server_log_reader = types.MethodType(
            launcher.LauncherApp._server_log_reader, fake)
        role = types.SimpleNamespace(
            id=role_id, title=role_id, build_argv=lambda **kw: ["-m", "wims.server.app"])
        captured = {}
        proc = mock.Mock()
        proc.pid = 12345
        proc.poll.return_value = 0

        def popen(cmd, **kw):
            captured.update(kw)
            if fail_spawn:
                raise OSError("cannot spawn")
            if role_id in ("server", "solo") and not fail_open:
                kw["stdout"].write(b"server ready\n")
            return proc

        threads = []

        class ImmediateThread:
            def __init__(self, target, args=(), **kw):
                self.target, self.args = target, args

            def start(self):
                threads.append((self.target, self.args))

        patches = [
            mock.patch.object(launcher, "_python_cmd", return_value=[sys.executable]),
            mock.patch.object(launcher, "_role_env", return_value={}),
            mock.patch.object(launcher.subprocess, "Popen", side_effect=popen),
            mock.patch.object(launcher.threading, "Thread", ImmediateThread),
            mock.patch.object(launcher, "hide_console_windows_for_pids", return_value=0),
            mock.patch.object(output, "server_log_path", return_value=self.path),
        ]
        if fail_open:
            patches.append(mock.patch.object(
                output, "open_server_log", side_effect=PermissionError("denied")))
        for p in patches:
            p.start()
        try:
            launcher.LauncherApp._start_role(fake, role)
            for target, args in threads:
                target(*args)
        finally:
            for p in reversed(patches):
                p.stop()
        return captured, fake, messages

    def test_server_and_solo_use_file_and_tail_only_new_output(self):
        for role_id in ("server", "solo"):
            with self.subTest(role=role_id):
                kw, fake, messages = self.launch(role_id)
                self.assertNotEqual(kw["stdout"], subprocess.PIPE)
                self.assertEqual(kw["stderr"], subprocess.STDOUT)
                self.assertEqual(kw["env"][output.SERVER_LOG_ENV], str(self.path.absolute()))
                self.assertTrue(kw["stdout"].closed)  # parent closes its copy
                self.assertIn("server ready", messages)
                self.assertNotIn("previous run", messages)
                fake._reader.assert_not_called()
                fake._on_proc_exit.assert_called_once_with(role_id, 0)

    def test_unwritable_log_uses_devnull_not_pipe(self):
        kw, fake, messages = self.launch("server", fail_open=True)
        self.assertEqual(kw["stdout"], subprocess.DEVNULL)
        self.assertEqual(kw["env"][output.SERVER_LOG_ENV], str(self.path.absolute()))
        self.assertTrue(any("Could not open the server log" in m for m in messages))

    def test_spawn_failure_closes_log(self):
        kw, fake, messages = self.launch("server", fail_spawn=True)
        self.assertTrue(kw["stdout"].closed)
        self.assertTrue(any("cannot spawn" in m for m in messages))
        self.assertEqual(fake._procs, {})

    def test_other_roles_keep_existing_capture(self):
        kw, fake, _ = self.launch("wsjt_agent")
        self.assertEqual(kw["stdout"], subprocess.PIPE)
        self.assertNotIn(output.SERVER_LOG_ENV, kw["env"])
        fake._reader.assert_called_once()


class FakeSock:
    def __init__(self, packets=()):
        self.packets = list(packets)
        self.closed = False

    def fileno(self):
        return -1 if self.closed else 99

    def recvfrom(self, n):
        item = self.packets.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item, ("127.0.0.1", 9999)


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.live = server.LiveFleet()
        self.addCleanup(self.live._log.close)
        self.live._ingest_generation = 1
        self.addCleanup(self.stop_live)

    def stop_live(self):
        self.live._ingest_watchdog_stop.set()
        self.live._ingest_generation += 1
        for th in (self.live._ingest_watchdog_thread, self.live._ingest_thread):
            if th is not None:
                th.join(timeout=2)

    def close_socket(self, s):
        # Stop recovery before closing sockets, or the watchdog reopens them.
        self.stop_live()
        s.close()

    def udp(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.close_socket, s)
        s.bind(("127.0.0.1", 0))
        return s

    def test_bad_datagrams_and_broken_stderr_do_not_stop_ingest(self):
        live = self.live
        sock = FakeSock([b"bad", OSError("receive failed"), b"bad", b"good"])
        n1mm = FakeSock([b"<radio/>"])
        seen = []
        cycles = {"n": 0}

        def parse(data):
            if data == b"bad":
                raise ValueError("bad datagram")
            return "decoded"

        def select_(socks, w, x, timeout=0):
            cycles["n"] += 1
            if cycles["n"] == 1:
                raise OSError("transient select failure")
            if sock.packets:
                return [sock], [], []
            if n1mm.packets:
                return [n1mm], [], []
            live._ingest_generation += 1
            return [], [], []

        with mock.patch.object(sys, "stderr", BrokenStream()), \
             mock.patch("wims.server.app.select.select", side_effect=select_), \
             mock.patch("wims.server.app.M.parse", side_effect=parse), \
             mock.patch.object(live, "observe_skim", return_value=False), \
             mock.patch.object(live, "observe_wsjtx",
                               side_effect=lambda msg, *a: seen.append(msg)), \
             mock.patch.object(live, "observe_n1mm",
                               side_effect=lambda text, *a: seen.append(text)):
            server.ingest_loop(live, [sock], n1mm, generation=1)
            wait_for(lambda: output._async_log.q.unfinished_tasks == 0)
        self.assertEqual(seen, ["decoded", "<radio/>"])
        self.assertEqual(live.ingest_errors, 4)
        self.assertIn("bad datagram", live.ingest_last_error)

    def test_unexpected_loop_error_retries(self):
        live = self.live
        calls = []

        def inner(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise BrokenPipeError("unexpected")
            live._ingest_generation += 1

        with mock.patch.object(server, "_ingest_loop", side_effect=inner), \
             mock.patch.object(server, "listener_log"):
            server.ingest_loop(live, [FakeSock()], None, generation=1)
        self.assertEqual(len(calls), 2)
        self.assertIn("loop:", live.ingest_last_error)

    def test_closed_socket_does_not_stop_other_sockets(self):
        live = self.live
        closed = FakeSock()
        closed.closed = True
        good = FakeSock([b"<radio/>"])
        seen = []
        calls = {"n": 0}

        def select_(socks, w, x, timeout=0):
            calls["n"] += 1
            if closed in socks:
                raise ValueError("closed socket")
            if good.packets:
                return [good], [], []
            live._ingest_generation += 1
            return [], [], []

        with mock.patch("wims.server.app.select.select", side_effect=select_), \
             mock.patch.object(server, "listener_log"), \
             mock.patch.object(live, "observe_n1mm",
                               side_effect=lambda text, *a: seen.append(text)):
            server.ingest_loop(live, [closed], good, generation=1)
        self.assertEqual(seen, ["<radio/>"])

    def test_watchdog_recovers_dead_ingest_with_broken_stderr(self):
        live = self.live
        sock = self.udp()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        live._ingest_thread = dead
        with mock.patch.object(sys, "stderr", BrokenStream()):
            wd = server.start_ingest_watchdog(live, [sock], None, period_s=0.02)
            self.assertTrue(wait_for(
                lambda: live.ingest_restarts >= 1
                and live._ingest_thread is not dead
                and live._ingest_thread.is_alive()))
            self.assertTrue(wd.is_alive())
            live._ingest_watchdog_stop.set()
            wd.join(timeout=2)
            wait_for(lambda: output._async_log.q.unfinished_tasks == 0)

    def test_watchdog_survives_unexpected_errors_and_restarts_stalled_ingest(self):
        live = self.live
        sock = self.udp()
        release = threading.Event()
        self.addCleanup(release.set)
        stalled = threading.Thread(target=release.wait, daemon=True)
        stalled.start()
        live._ingest_thread = stalled
        live.ingest_heartbeat_mono = time.monotonic() - 100
        if live.ingest_heartbeat_mono <= 0:
            live.ingest_heartbeat_mono = 1e-6
        real_start = server.start_ingest
        calls = []

        def start(*a, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("first restart failed")
            return real_start(*a, **kw)

        checks = {"n": 0}
        real_time = time.monotonic

        def monotonic():
            if threading.current_thread().name == "wims-ingest-watchdog":
                checks["n"] += 1
                if checks["n"] == 1:
                    raise BrokenPipeError("watchdog iteration")
            return real_time()

        with mock.patch.object(server, "start_ingest", side_effect=start), \
             mock.patch.object(server.time, "monotonic", side_effect=monotonic), \
             mock.patch.object(sys, "stderr", BrokenStream()):
            wd = server.start_ingest_watchdog(
                live, [sock], None, period_s=0.02, stall_s=1.0)
            self.assertTrue(wait_for(
                lambda: len(calls) >= 2 and live._ingest_thread is not stalled
                and live._ingest_thread.is_alive()))
            self.assertTrue(wd.is_alive())
            live._ingest_watchdog_stop.set()
            wd.join(timeout=2)
        release.set()
        stalled.join(timeout=1)

    def test_watchdog_reopens_closed_receive_sockets(self):
        live = self.live
        wsjt = self.udp()
        n1mm = self.udp()
        wsjt_port = wsjt.getsockname()[1]
        n1mm_port = n1mm.getsockname()[1]
        socks = [wsjt]

        def reopen(host, port, group):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.bind(("127.0.0.1", port))
            except BaseException:
                s.close()
                raise
            self.addCleanup(self.close_socket, s)
            return s

        received = threading.Event()
        with mock.patch.object(server, "open_socket", side_effect=reopen), \
             mock.patch.object(server, "listener_log"), \
             mock.patch.object(live, "observe_n1mm",
                               side_effect=lambda *a: received.set()):
            server.start_ingest(live, socks, n1mm)
            server.start_ingest_watchdog(
                live, socks, n1mm, period_s=0.02, rejoin_s=999,
                group="239.255.13.37", host="127.0.0.1")
            wsjt.close()
            n1mm.close()
            self.assertTrue(wait_for(
                lambda: socks[0] is not wsjt and server._ingest_health(live)["alive"]))
            self.assertEqual(socks[0].getsockname()[1], wsjt_port)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
                def send():
                    tx.sendto(b"<radio/>", ("127.0.0.1", n1mm_port))
                    return received.wait(0.05)
                self.assertTrue(wait_for(send))
            self.stop_live()

    def test_watchdog_remembers_ports_before_thread_starts(self):
        live = self.live
        wsjt = self.udp()
        n1mm = self.udp()
        ports = [wsjt.getsockname()[1], n1mm.getsockname()[1]]
        socks = [wsjt]
        reopened = {}
        ready = threading.Event()
        real_start = threading.Thread.start

        def reopen(host, port, group):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.bind(("127.0.0.1", port))
            except BaseException:
                s.close()
                raise
            self.addCleanup(self.close_socket, s)
            reopened[port] = s
            return s

        def delayed_start(thread):
            if thread.name == "wims-ingest-watchdog":
                real_run = thread.run

                def run():
                    ready.wait(3)
                    real_run()

                thread.run = run
            return real_start(thread)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(server, "open_socket", side_effect=reopen))
            stack.enter_context(mock.patch.object(server, "listener_log"))
            try:
                server.start_ingest(live, socks, n1mm)
                with mock.patch.object(threading.Thread, "start", delayed_start):
                    server.start_ingest_watchdog(
                        live, socks, n1mm, period_s=0.02, rejoin_s=999,
                        group="239.255.13.37", host="127.0.0.1")
                wsjt.close()
                n1mm.close()
                ready.set()
                self.assertTrue(wait_for(
                    lambda: len(reopened) == 2
                    and live._ingest_sockets[1] is reopened.get(ports[1])
                    and server._ingest_health(live)["alive"]))
                self.assertIs(socks[0], reopened[ports[0]])
                self.assertEqual([reopened[p].getsockname()[1] for p in ports], ports)
            finally:
                ready.set()
                self.stop_live()


class BackgroundLoopTests(TempDirTest):
    def test_presence_retries_after_unexpected_error(self):
        logs = []
        ann = P.PresenceAnnouncer(
            iface="127.0.0.1", http_port=8787, interval_s=0.01, on_log=logs.append)
        calls = {"n": 0}

        def read(_listen):
            calls["n"] += 1
            if calls["n"] == 1:
                raise BrokenPipeError("presence failure")
            ann._stop.set()
            return {}

        real_wait = ann._stop.wait
        with mock.patch.object(P.random, "uniform", return_value=0), \
             mock.patch.object(P, "_primary_lan_ip", return_value="127.0.0.1"), \
             mock.patch.object(P, "list_lan_ipv4s", return_value=["127.0.0.1"]), \
             mock.patch.object(P, "open_listen_socket",
                               side_effect=lambda *a: mock.Mock()) as opened, \
             mock.patch.object(ann, "_read_peers", side_effect=read), \
             mock.patch.object(P, "send_beacon_all", return_value=1), \
             mock.patch.object(ann._stop, "wait",
                               side_effect=lambda timeout=None: real_wait(0)):
            ann._run()
        self.assertEqual(calls["n"], 2)
        self.assertEqual(opened.call_count, 2)
        self.assertIsNone(ann.stopped_error)
        self.assertTrue(any("presence failure" in line for line in logs))

    def test_presence_reopens_listener_after_initial_failure(self):
        ann = P.PresenceAnnouncer(iface="127.0.0.1", http_port=8787, interval_s=0)
        listener = mock.Mock()
        clock = {"n": 0.0}

        def monotonic():
            return clock["n"]

        seen = []

        def read(listen):
            seen.append(listen)
            if listen is not None or len(seen) >= 3:
                ann._stop.set()
            elif len(seen) == 1:
                clock["n"] = 9.0   # before the retry deadline
            else:
                clock["n"] = 10.0  # retry is due
            return {}

        with mock.patch.object(P.random, "uniform", return_value=0), \
             mock.patch.object(P, "_primary_lan_ip", return_value="127.0.0.1"), \
             mock.patch.object(P, "list_lan_ipv4s", return_value=["127.0.0.1"]), \
             mock.patch.object(P, "open_listen_socket",
                               side_effect=[OSError("busy"), listener]), \
             mock.patch.object(P.time, "monotonic", side_effect=monotonic), \
             mock.patch.object(ann, "_read_peers", side_effect=read), \
             mock.patch.object(P, "send_beacon_all", return_value=1):
            ann._run()
        self.assertEqual(seen, [None, None, listener])
        self.assertIsNone(ann.listen_error)
        listener.close.assert_called_once()

    def test_cluster_retries_and_stops_normally(self):
        cluster = ClusterService(path=self.dir / "cluster.json")
        calls = []

        def settings():
            calls.append(1)
            if len(calls) == 1:
                raise BrokenPipeError("cluster failure")
            cluster._stop.set()
            return {"enabled": False}

        with mock.patch.object(cluster, "settings", side_effect=settings), \
             mock.patch.object(cluster._stop, "wait",
                               side_effect=lambda timeout=None: cluster._stop.is_set()), \
             mock.patch.object(sys, "stderr", BrokenStream()):
            cluster._run()
            wait_for(lambda: output._async_log.q.unfinished_tasks == 0)
        self.assertEqual(len(calls), 2)

    def test_psk_retries_and_stops_normally(self):
        psk = PskOpenings(fetch=mock.Mock(side_effect=AssertionError("no network")))
        calls = []

        def fetch():
            calls.append(1)
            if len(calls) == 1:
                raise BrokenPipeError("psk failure")
            psk._stop.set()

        with mock.patch.object(psk, "maybe_fetch", side_effect=fetch), \
             mock.patch.object(psk._wake, "wait", return_value=True), \
             mock.patch.object(sys, "stderr", BrokenStream()):
            psk._run()
            wait_for(lambda: output._async_log.q.unfinished_tasks == 0)
        self.assertEqual(len(calls), 2)


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.live = server.LiveFleet()
        self.addCleanup(self.live._log.close)
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server.make_handler(self.live, 1.0))
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.live._ingest_watchdog_stop.set()
        self.live._ingest_generation += 1
        for th in (self.live._ingest_watchdog_thread, self.live._ingest_thread):
            if th is not None:
                th.join(timeout=2)
        self.sock.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def health(self):
        with urlopen(
            f"http://127.0.0.1:{self.httpd.server_address[1]}/healthz", timeout=2
        ) as resp:
            self.assertEqual(resp.status, 200)
            raw = resp.read()
        data = json.loads(raw)
        # Existing discovery clients still recognize this running server.
        self.assertTrue(data["ok"])
        self.assertEqual(data["role"], "wims-site-server")
        self.assertLessEqual(len(raw), 4096)
        return data

    def start(self):
        server.start_ingest(self.live, [self.sock], None)
        server.start_ingest_watchdog(self.live, [self.sock], None, period_s=0.05)

    def test_healthy_listener(self):
        self.start()
        data = self.health()
        self.assertTrue(data["healthy"])
        self.assertEqual(data["status"], "ok")
        ing = data["ingest"]
        self.assertTrue(ing["alive"])
        self.assertTrue(ing["watchdog_alive"])
        self.assertIsInstance(ing["heartbeat_age_s"], (int, float))
        self.assertEqual(ing["errors"], 0)
        self.assertEqual(ing["restarts"], 0)
        self.assertEqual(ing["last_error"], "")

    def test_dead_listener_is_reported_with_errors(self):
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        self.live._ingest_thread = dead
        with mock.patch.object(server, "listener_log"):
            server._record_ingest_error(self.live, "datagram", ValueError("bad packet"))
        self.live.ingest_restarts = 2
        data = self.health()
        self.assertFalse(data["healthy"])
        self.assertEqual(data["status"], "degraded")
        ing = data["ingest"]
        self.assertFalse(ing["alive"])
        self.assertEqual(ing["status"], "stopped")
        self.assertEqual(ing["errors"], 1)
        self.assertEqual(ing["restarts"], 2)
        self.assertIn("bad packet", ing["last_error"])

    def test_stalled_listener_and_closed_socket(self):
        server.start_ingest(self.live, [self.sock], None)
        # Use a separate live thread so the heartbeat cannot be refreshed.
        release = threading.Event()
        blocker = threading.Thread(target=release.wait, daemon=True)
        blocker.start()
        original = self.live._ingest_thread
        self.live._ingest_generation += 1
        original.join(timeout=2)
        self.live._ingest_thread = blocker
        try:
            self.live.ingest_heartbeat_mono = 1e-6
            with mock.patch.object(server.time, "monotonic", return_value=100.0):
                data = self.health()
            self.assertFalse(data["healthy"])
            self.assertEqual(data["ingest"]["status"], "stalled")
            self.live.ingest_heartbeat_mono = time.monotonic()
            self.sock.close()
            data = self.health()
            self.assertFalse(data["healthy"])
            self.assertEqual(data["ingest"]["status"], "socket_closed")
            self.assertEqual(data["ingest"]["closed_sockets"], 1)
        finally:
            release.set()
            blocker.join(timeout=1)

    def test_dead_watchdog_is_reported(self):
        server.start_ingest(self.live, [self.sock], None)
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        self.live._ingest_watchdog_thread = dead
        data = self.health()
        self.assertTrue(data["ingest"]["alive"])
        self.assertFalse(data["ingest"]["watchdog_alive"])
        self.assertFalse(data["healthy"])
        self.assertEqual(data["ingest"]["status"], "watchdog_stopped")

    def test_long_error_is_bounded(self):
        self.live.ingest_last_error = "\u2603" * 300
        data = self.health()
        self.assertLessEqual(len(data["ingest"]["last_error"]), 120)


if __name__ == "__main__":
    unittest.main()
