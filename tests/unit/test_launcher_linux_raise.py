# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Linux desktop shortcuts and activation of an already open launcher."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wims.launcher import handoff


class Window:
    def __init__(self):
        self.calls = []
        self.timers = []
        self.frame = "0x271d85e"

    def deiconify(self):
        self.calls.append("deiconify")

    def lift(self):
        self.calls.append("lift")

    def focus_force(self):
        self.calls.append("focus_force")

    def attributes(self, name, value):
        self.calls.append((name, value))

    def after(self, ms, fn):
        self.timers.append(fn)

    def update_idletasks(self):
        pass

    def wm_frame(self):
        return self.frame

    def winfo_id(self):
        return 0x4A00062

    def winfo_screen(self):
        return ":42.0"


class DesktopStartupNotifyTests(unittest.TestCase):
    def setUp(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux desktop entries")
        from wims.launcher import app

        self.app = app
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        home = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.desk = home / "Desktop"
        self.menu = home / ".local" / "share" / "applications"
        self.stack.enter_context(mock.patch.object(Path, "home", return_value=home))
        self.trust = self.stack.enter_context(
            mock.patch("wims.launcher.app.mark_linux_launcher_trusted")
        )
        self.stack.enter_context(mock.patch("wims.launcher.app._refresh_applications_menu"))

    def test_written_desktop_and_menu_shortcuts_disable_startup_notify(self):
        self.app.write_linux_desktop_shortcut()
        for folder in (self.desk, self.menu):
            lines = (folder / "WS Hub.desktop").read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                [line for line in lines if line.startswith("StartupNotify=")],
                ["StartupNotify=false"],
            )

    def test_existing_shortcuts_are_updated_once(self):
        current = self.app.linux_desktop_entry_text()
        for old in (
            current.replace("StartupNotify=false", "StartupNotify=true"),
            current.replace("StartupNotify=false\n", ""),
        ):
            for folder in (self.desk, self.menu):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "WS Hub.desktop").write_text(old, encoding="utf-8")
            self.trust.reset_mock()
            self.assertEqual(
                self.app.migrate_legacy_shortcut(), self.desk / "WS Hub.desktop"
            )
            for folder in (self.desk, self.menu):
                self.assertEqual(
                    (folder / "WS Hub.desktop").read_text(encoding="utf-8"), current
                )
            self.assertEqual(self.trust.call_count, 2)
            self.assertIsNone(self.app.migrate_legacy_shortcut())

    def test_other_install_shortcut_is_unchanged(self):
        self.desk.mkdir(parents=True)
        other = "[Desktop Entry]\nPath=/opt/other-ws-hub\nStartupWMClass=ws-hub\nStartupNotify=true\n"
        path = self.desk / "WS Hub.desktop"
        path.write_text(other, encoding="utf-8")
        self.assertIsNone(self.app.refresh_linux_desktop_entries())
        self.assertEqual(path.read_text(encoding="utf-8"), other)

    def test_installer_shortcut_disables_startup_notify(self):
        text = (ROOT / "scripts" / "Install WS Hub.desktop").read_text(encoding="utf-8")
        self.assertIn("StartupNotify=false", text.splitlines())


class LinuxWindowActivationTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(handoff.sys, "platform", "linux"))
        self.tools = {"wmctrl": "/usr/bin/wmctrl", "xdotool": "/usr/bin/xdotool"}
        self.stack.enter_context(
            mock.patch.object(handoff.shutil, "which", side_effect=lambda name: self.tools.get(name))
        )
        self.run = self.stack.enter_context(
            mock.patch.object(handoff.subprocess, "run", return_value=subprocess.CompletedProcess([], 0))
        )
        self.managed = self.stack.enter_context(
            mock.patch.object(handoff, "_managed_x11_window", return_value=0x4A001A4)
        )
        self.window = Window()

    def commands(self):
        return [call.args[0] for call in self.run.call_args_list]

    def test_raise_uses_tk_and_wmctrl_with_managed_window(self):
        handoff.present_launcher_window(self.window)
        self.assertEqual(
            self.window.calls,
            ["deiconify", "lift", "focus_force", ("-topmost", True)],
        )
        self.assertEqual(self.commands(), [["/usr/bin/wmctrl", "-i", "-a", "0x4a001a4"]])
        self.managed.assert_called_once_with(0x4A00062, ":42.0")
        kwargs = self.run.call_args.kwargs
        self.assertGreater(kwargs["timeout"], 0)
        self.assertLessEqual(kwargs["timeout"], 1)
        self.assertEqual(kwargs["env"]["DISPLAY"], ":42.0")
        self.window.timers[0]()
        self.assertIn(("-topmost", False), self.window.calls)
        self.assertEqual(self.run.call_count, 1)

    def test_xdotool_when_wmctrl_is_missing(self):
        del self.tools["wmctrl"]
        handoff.present_launcher_window(self.window)
        self.assertEqual(
            self.commands(),
            [["/usr/bin/xdotool", "windowactivate", str(0x4A001A4)]],
        )

    def test_xdotool_after_wmctrl_failure(self):
        failures = [
            subprocess.CompletedProcess([], 1),
            subprocess.TimeoutExpired("wmctrl", 0.75),
            OSError("cannot execute"),
        ]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                self.run.reset_mock()
                self.run.side_effect = [failure, subprocess.CompletedProcess([], 0)]
                self.assertTrue(handoff._activate_linux_window(self.window))
                self.assertEqual(
                    self.commands(),
                    [
                        ["/usr/bin/wmctrl", "-i", "-a", "0x4a001a4"],
                        ["/usr/bin/xdotool", "windowactivate", str(0x4A001A4)],
                    ],
                )

    def test_no_tools_keeps_tk_raise(self):
        self.tools.clear()
        handoff.present_launcher_window(self.window)
        self.window.timers[0]()
        self.run.assert_not_called()
        self.assertEqual(self.window.calls[:3], ["deiconify", "lift", "focus_force"])
        self.assertIn(("-topmost", False), self.window.calls)

    def test_all_command_errors_are_ignored(self):
        self.run.side_effect = OSError("cannot execute")
        handoff.present_launcher_window(self.window)
        self.window.timers[0]()
        self.assertIn(("-topmost", False), self.window.calls)

    def test_frame_and_inner_id_fallbacks(self):
        self.managed.side_effect = OSError("libX11 unavailable")
        self.run.return_value = subprocess.CompletedProcess([], 1)
        handoff._activate_linux_window(self.window)
        self.assertEqual(
            self.commands()[:2],
            [
                ["/usr/bin/wmctrl", "-i", "-a", "0x271d85e"],
                ["/usr/bin/xdotool", "windowactivate", str(0x271D85E)],
            ],
        )
        for bad in ("", "0x0", "invalid"):
            with self.subTest(frame=bad):
                self.run.reset_mock()
                self.window.frame = bad
                handoff._activate_linux_window(self.window)
                self.assertEqual(
                    self.commands(),
                    [
                        ["/usr/bin/wmctrl", "-i", "-a", "0x4a00062"],
                        ["/usr/bin/xdotool", "windowactivate", str(0x4A00062)],
                    ],
                )

    def test_retry_when_window_becomes_managed(self):
        del self.tools["xdotool"]
        self.managed.side_effect = [None, 0x4A001A4]
        handoff.present_launcher_window(self.window)
        self.run.reset_mock()
        self.window.timers[0]()
        self.assertEqual(self.commands(), [["/usr/bin/wmctrl", "-i", "-a", "0x4a001a4"]])

    def test_topmost_failure_still_activates(self):
        with mock.patch.object(self.window, "attributes", side_effect=RuntimeError("unsupported")):
            handoff.present_launcher_window(self.window)
        self.assertEqual(self.commands(), [["/usr/bin/wmctrl", "-i", "-a", "0x4a001a4"]])

    def test_other_platforms_do_not_run_linux_commands(self):
        for platform in ("win32", "darwin"):
            with self.subTest(platform=platform), mock.patch.object(handoff.sys, "platform", platform):
                window = Window()
                handoff.present_launcher_window(window)
                window.timers[0]()
        self.run.assert_not_called()
        self.managed.assert_not_called()


class StaleLauncherLockTests(unittest.TestCase):
    def test_leftover_files_do_not_prevent_a_new_launcher(self):
        from wims.launcher import singleton

        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "launcher.lock"
            lock.write_text("999999\n", encoding="utf-8")
            lock.with_name("launcher.raise").write_text("1 abcdef\n", encoding="ascii")
            with mock.patch.dict(os.environ, {"WIMS_LAUNCHER_LOCK": str(lock)}):
                singleton.release_launcher_lock()
                try:
                    self.assertTrue(singleton.try_acquire_launcher_lock())
                    self.assertEqual(lock.read_text(encoding="utf-8").strip(), str(os.getpid()))
                    self.assertTrue(handoff.start_raise_server())
                    endpoint = handoff.raise_endpoint_path().read_text(encoding="ascii")
                    self.assertNotEqual(endpoint, "1 abcdef\n")
                finally:
                    singleton.release_launcher_lock()


if __name__ == "__main__":
    unittest.main()
