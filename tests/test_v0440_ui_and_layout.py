from __future__ import annotations

import tempfile
import tkinter as tk
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.services.windows_system_battery import normalize_power_status
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import (
    DashboardPanel, DARK, battery_level_color, history_metric_columns,
)
from peripheral_battery_manager.ui.tray_app import should_collect_detailed_diagnostics

ROOT = Path(__file__).parents[1]


class _App:
    def __init__(self, database):
        self.settings = AppSettings()
        self.database = database
        self.service = SimpleNamespace(
            system_battery_source=object(), source_ids=("windows-system-battery",),
            source_health={}, errors=(), diagnostics=(),
            runtime_diagnostics=lambda: {}, snapshots=lambda **_kw: (),
        )
        self._sidebar_user_override = False
        self.ui_font_family = None
        self.ui_errors = []

    def refresh_now(self):
        return None

    def _mode_changed(self, *_args):
        return None

    def _offline_changed(self, *_args):
        return None

    def _save_settings(self):
        return True

    def record_ui_error(self, message):
        self.ui_errors.append(str(message))

    def _asset_path(self, name):
        return ROOT / "assets" / name

    def charge_status(self, _snapshot):
        return None


class BatteryPaletteTests(unittest.TestCase):
    def test_shared_palette_has_critical_low_and_normal_states(self):
        self.assertEqual(battery_level_color(10, DARK), DARK["red"])
        self.assertEqual(battery_level_color(15, DARK), DARK["red"])
        self.assertEqual(battery_level_color(25, DARK), DARK["amber"])
        self.assertEqual(battery_level_color(35, DARK), DARK["amber"])
        self.assertEqual(battery_level_color(36, DARK), DARK["success"])
        self.assertEqual(battery_level_color(100, DARK), DARK["success"])

    def test_stale_or_invalid_percentage_is_always_muted(self):
        self.assertEqual(battery_level_color(90, DARK, live=False), DARK["muted"])
        self.assertEqual(battery_level_color(None, DARK), DARK["muted"])
        self.assertEqual(battery_level_color(True, DARK), DARK["muted"])

    def test_history_metric_breakpoints_are_based_on_actual_content_width(self):
        self.assertEqual(history_metric_columns(1200), 4)
        self.assertEqual(history_metric_columns(880), 4)
        self.assertEqual(history_metric_columns(879), 2)
        self.assertEqual(history_metric_columns(420), 2)
        self.assertEqual(history_metric_columns(419), 1)
        self.assertEqual(history_metric_columns(100, card_count=3), 1)


class HistoryResponsiveLayoutTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_history_header_replaces_latest_reading_card_and_reflows_toolbar_and_metrics(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _App(database)
            panel = None
            try:
                reading = normalize_power_status(
                    0, 0x01, 72, 5400, observed_at=datetime.now(timezone.utc),
                )
                database.record_system_battery_sample(reading)
                root.geometry("760x640")
                panel = DashboardPanel(app, root)
                panel.show_page("history")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not dashboard_has_sample(panel):
                    root.update()
                    time.sleep(0.01)
                root.update()

                self.assertEqual(panel.history_overview_level.cget("text"), "72%")
                self.assertEqual(panel.history_overview_level_note.cget("text"), "Current reading")
                self.assertEqual(len(panel.history_metric_cards), 4)
                self.assertNotIn("current", panel.history_stat_labels)
                self.assertEqual(panel.history_zoom_label.grid_info().get("row"), 1)
                self.assertEqual(panel.history_24_button.grid_info().get("row"), 0)

                narrow_width = panel.history_metrics_frame.winfo_width()
                self.assertEqual(history_metric_columns(narrow_width), 1)
                self.assertEqual(len({card.grid_info().get("row") for card in panel.history_metric_cards}), 4)

                # At a wider content width, the same four cards spread across
                # one row and the toolbar returns to a single row.
                root.geometry("1600x900")
                root.update()
                panel._reflow_history_metrics()
                panel._reflow_history_toolbar()
                root.update_idletasks()
                wide_width = panel.history_metrics_frame.winfo_width()
                self.assertEqual(history_metric_columns(wide_width), 4)
                self.assertEqual({card.grid_info().get("row") for card in panel.history_metric_cards}, {0})
                self.assertEqual(panel.history_zoom_label.grid_info().get("row"), 0)
                metrics_right = panel.history_metrics_frame.winfo_rootx() + panel.history_metrics_frame.winfo_width()
                for card in panel.history_metric_cards:
                    self.assertLessEqual(card.winfo_rootx() + card.winfo_width(), metrics_right + 1)
                self.assertEqual(app.ui_errors, [])
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


def dashboard_has_sample(panel):
    return bool(getattr(panel, "_history_samples", ()))


class DiagnosticOverheadPolicyTests(unittest.TestCase):
    def test_full_diagnostic_grouping_is_opt_in_to_visible_support(self):
        self.assertFalse(should_collect_detailed_diagnostics("devices", True, False))
        self.assertFalse(should_collect_detailed_diagnostics("history", True, False))
        self.assertFalse(should_collect_detailed_diagnostics("support", False, False))
        self.assertTrue(should_collect_detailed_diagnostics("support", True, False))
        self.assertFalse(should_collect_detailed_diagnostics("support", True, True))


class SourcePackageHygieneTests(unittest.TestCase):
    def test_uninstaller_batch_is_a_template_not_a_root_level_build_utility(self):
        self.assertFalse((ROOT / "Uninstall_PBM.bat").exists())
        template = ROOT / "installer" / "templates" / "Uninstall_PBM.bat"
        self.assertTrue(template.is_file())
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("installer\\templates\\Uninstall_PBM.bat", builder)
        self.assertIn("$UninstallerBatchBytes", builder)
        batch_template = template.read_text(encoding="utf-8")
        self.assertNotIn("Uninstall_PBM_Standalone.ps1", batch_template)
        self.assertIn("not a standalone uninstaller", batch_template)


if __name__ == "__main__":
    unittest.main()
