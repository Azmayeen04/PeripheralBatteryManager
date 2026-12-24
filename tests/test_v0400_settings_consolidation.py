from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel


class _SettingsApp:
    def __init__(self, database: BatteryDatabase, settings: AppSettings | None = None):
        self.settings = settings or AppSettings()
        self.database = database
        self.service = SimpleNamespace(manager=SimpleNamespace())
        self._sidebar_user_override = False
        self.ui_font_family = None
        self.ui_errors = []
        self._saved = 0
        self.status_label = SimpleNamespace(configure=lambda **_kwargs: None)

    def _save_settings(self):
        self._saved += 1
        return True

    def _mode_changed(self, *_args):
        return None

    def _offline_changed(self, *_args):
        return None

    def _wired_changed(self, *_args):
        return None

    def _notifications_changed(self, *_args):
        return None

    def refresh_now(self):
        return None

    def record_ui_error(self, message):
        self.ui_errors.append(str(message))

    def _asset_path(self, name):
        return Path(__file__).parents[1] / "assets" / name

    def charge_status(self, _snapshot):
        return None


class SettingsConsolidationTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_settings_has_four_categories_and_no_tray_dashboard_page(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(_SettingsApp(database), root)
                panel.show_page("settings")
                root.update()

                expected = ("Appearance", "Devices", "Notifications", "Advanced")
                self.assertEqual(tuple(panel.settings_tab_buttons), expected)
                self.assertEqual(tuple(panel._settings_categories), expected)
                self.assertNotIn("Tray & Dashboard", panel.settings_tab_buttons)
                self.assertNotIn("tray", panel._settings_sections)
                self.assertEqual(len(panel.settings_tab_buttons), 4)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_tray_mode_is_in_appearance_and_offline_toggle_is_in_devices(self):
        settings = AppSettings(tray_display_mode="combined", show_offline_devices=True,
                               show_wired_devices=False)
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(_SettingsApp(database, settings), root)
                panel.show_page("settings")
                root.update()

                self.assertEqual(panel.settings_mode_var.get(), "combined")
                self.assertTrue(panel.settings_offline_var.get())
                self.assertFalse(panel.show_wired_var.get())
                self.assertIs(panel.settings_mode_box.master.master, panel.layout_controls)
                self.assertIs(panel.settings_offline_checkbox.master, panel.device_preferences_controls)

                panel._set_settings_category("Devices")
                root.update_idletasks()
                self.assertEqual(panel._settings_categories["Devices"], ["devices"])
                self.assertEqual(panel._settings_sections["devices"].winfo_manager(), "pack")
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_relocated_controls_save_to_the_original_settings_fields(self):
        settings = AppSettings(tray_display_mode="combined", show_offline_devices=False)
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _SettingsApp(database, settings)
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(app, root)
                panel.show_page("settings")
                root.update()

                panel.settings_mode_var.set("individual")
                panel.settings_offline_var.set(True)
                self.assertTrue(panel._settings_dirty)
                self.assertTrue(panel.save_all_settings())

                self.assertEqual(app.settings.tray_display_mode, "individual")
                self.assertTrue(app.settings.show_offline_devices)
                self.assertEqual(app._saved, 1)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_legacy_saved_tray_and_offline_values_load_without_migration_or_reset(self):
        loaded, warnings = AppSettings.from_dict({
            "config_version": 6,
            "tray_display_mode": "combined",
            "show_offline_devices": True,
            "show_wired_devices": False,
        })
        self.assertEqual(loaded.tray_display_mode, "combined")
        self.assertTrue(loaded.show_offline_devices)
        self.assertFalse(loaded.show_wired_devices)
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
