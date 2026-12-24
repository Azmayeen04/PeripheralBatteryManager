from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from peripheral_battery_manager.support import write_support_bundle


class SupportCrashLogTests(unittest.TestCase):
    def test_support_bundle_includes_path_redacted_ui_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "support.zip"
            log = (
                'Unhandled Tkinter callback exception\n'
                '  File "C:\\Users\\SampleUser\\AppData\\Local\\PBM\\dashboard.py", line 42\n'
                'RuntimeError: main thread is not in main loop\n'
            )
            write_support_bundle(path, {"application": {"version": "0.33.3"}}, crash_log=log)
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
                self.assertIn("ui_crash_log.txt", names)
                crash_log = archive.read("ui_crash_log.txt").decode("utf-8")
                report = json.loads(archive.read("support_report.json"))
                self.assertIn("RuntimeError: main thread is not in main loop", crash_log)
                self.assertIn("[local path redacted]", crash_log)
                self.assertNotIn("C:\\Users\\SampleUser", crash_log)
                self.assertTrue(report["ui_crash_log_included"])

    def test_support_scalar_errors_redact_local_paths(self):
        from peripheral_battery_manager.support import build_support_report
        from peripheral_battery_manager.config import AppSettings
        report = build_support_report(
            AppSettings(), (), ui_errors=(r"Could not read C:\Users\SampleUser\private.db",),
        )
        self.assertIn("[local path redacted]", report["ui_errors"][0])
        self.assertNotIn("SampleUser", report["ui_errors"][0])

    def test_support_bundle_without_traceback_does_not_add_empty_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "support.zip"
            write_support_bundle(path, {}, crash_log="")
            with zipfile.ZipFile(path) as archive:
                self.assertNotIn("ui_crash_log.txt", archive.namelist())


    def test_support_report_includes_only_pbms_startup_presence_not_command(self):
        from types import SimpleNamespace
        from peripheral_battery_manager.support import build_support_report
        settings = SimpleNamespace(
            poll_interval_seconds=120, bluetooth_poll_interval_seconds=60,
            stale_retention_minutes=5, history_retention_days=30,
            tray_display_mode="combined", start_with_windows=True,
        )
        report = build_support_report(settings, ())
        self.assertTrue(report["configuration"]["start_with_windows_setting"])
        self.assertIn("pbm_run_value_present", report["startup_diagnostics"])
        self.assertNotIn("command", str(report["startup_diagnostics"]).casefold())

if __name__ == "__main__":
    unittest.main()
