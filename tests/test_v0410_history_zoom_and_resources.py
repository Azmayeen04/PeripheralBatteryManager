from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.performance import ProcessPerformanceSampler
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel


class _HistoryApp:
    def __init__(self, database):
        self.settings = AppSettings()
        self.database = database
        self.service = SimpleNamespace(manager=SimpleNamespace())
        self._sidebar_user_override = False
        self.ui_font_family = None
        self.ui_errors = []

    def _asset_path(self, name):
        return Path(__file__).parents[1] / "assets" / name

    def _save_settings(self):
        return True

    def refresh_now(self):
        return None

    def __getattr__(self, name):
        # Settings and tray callbacks are wired during shell construction but
        # are not exercised by this History zoom test.
        if name.startswith(("apply_", "reset_", "save_", "_mode_", "_offline_", "_set_")):
            return lambda *_args, **_kwargs: None
        raise AttributeError(name)

    def charge_status(self, _snapshot):
        return None

    def record_ui_error(self, message):
        self.ui_errors.append(str(message))

    def record_ui_operation(self, *_args):
        return None


class HistoryZoomInitializationTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_zoom_out_is_enabled_on_first_history_open_at_default_one_x(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(_HistoryApp(database), root)
                panel.show_page("history")
                root.update_idletasks()

                self.assertEqual(panel.history_zoom_label.cget("text"), "1×")
                self.assertEqual(panel.history_zoom_out_button.cget("state"), "normal")
                self.assertEqual(panel.history_zoom_in_button.cget("state"), "normal")

                # The very first click must work; no Reset or zoom-in action
                # should be needed to initialize the controls.
                panel.history_zoom_out_button.invoke()
                self.assertEqual(panel._history_zoom, 0.5)
                self.assertEqual(panel.history_zoom_label.cget("text"), "0.5×")
                self.assertEqual(panel.history_zoom_out_button.cget("state"), "normal")

                panel.reset_history_zoom()
                self.assertEqual(panel._history_zoom, 1.0)
                self.assertEqual(panel.history_zoom_out_button.cget("state"), "normal")
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


class ResourceDiagnosticTests(unittest.TestCase):
    def test_process_io_summary_reports_bytes_rates_and_scope(self):
        summary = ProcessPerformanceSampler.summarize_io_samples([
            {"interval_seconds": 10.0, "read_bytes": 1024, "write_bytes": 2048,
             "read_operations": 2, "write_operations": 3},
            {"interval_seconds": 10.0, "read_bytes": 512, "write_bytes": 1024,
             "read_operations": 1, "write_operations": 1},
        ])
        self.assertEqual(summary["measured_seconds"], 20.0)
        self.assertEqual(summary["read_bytes"], 1536)
        self.assertEqual(summary["write_bytes"], 3072)
        self.assertEqual(summary["read_bytes_per_second"], 76.8)
        self.assertEqual(summary["write_operations"], 4)

    def test_cpu_and_memory_samples_can_be_grouped_by_active_page_and_state(self):
        samples = [
            {"active_page": "history", "state": "foreground_active", "interval_seconds": 10,
             "process_cpu_seconds": 0.5, "ui_thread_cpu_seconds": 0.4,
             "working_set_mb": 90, "private_memory_mb": 70},
            {"active_page": "history", "state": "foreground_active", "interval_seconds": 10,
             "process_cpu_seconds": 0.3, "ui_thread_cpu_seconds": 0.2,
             "working_set_mb": 92, "private_memory_mb": 71},
            {"active_page": "devices", "state": "hidden_or_minimized", "interval_seconds": 10,
             "process_cpu_seconds": 0.02, "ui_thread_cpu_seconds": 0.01,
             "working_set_mb": 80, "private_memory_mb": 60},
        ]
        grouped = ProcessPerformanceSampler.summarize_activity_by_page_and_state(samples)
        history = grouped["history|foreground_active"]
        self.assertEqual(history["samples"], 2)
        self.assertEqual(history["process_cpu_average_percent"], 4.0)
        self.assertEqual(history["ui_thread_cpu_average_percent"], 3.0)
        devices = grouped["devices|hidden_or_minimized"]
        self.assertEqual(devices["process_cpu_average_percent"], 0.2)


if __name__ == "__main__":
    unittest.main()
