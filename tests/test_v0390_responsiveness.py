from __future__ import annotations

import tempfile
import time
import tkinter as tk
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint, DeviceKind, DeviceSnapshot,
)
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.tray_app import (
    TrayApplication, should_sample_runtime_diagnostics,
)
from peripheral_battery_manager.ui.dashboard import (
    DASHBOARD_CARD_HORIZONTAL_GAP, DASHBOARD_MIN_CARD_WIDTH,
    DashboardPanel, dashboard_columns_for_width,
)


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
        self.read_diagnostic_log = lambda: ""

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
        return Path(__file__).parents[1] / "assets" / name

    def charge_status(self, _snapshot):
        return None


def _snapshot(device_id="test-mouse", name="Test Mouse", level=100):
    now = datetime.now(timezone.utc)
    device = Device(id=device_id, name=name, kind=DeviceKind.MOUSE)
    endpoint = DeviceEndpoint(
        id=f"{device_id}-endpoint", device_id=device_id,
        connection_type=ConnectionType.WIRELESS_2_4_GHZ,
        hardware_id=f"test-{device_id}", connection_state=ConnectionState.CONNECTED,
    )
    observation = BatteryObservation(
        device_id=device_id, endpoint_id=endpoint.id, level=level,
        charging_state=ChargingState.DISCHARGING, source="test",
        quality=BatteryQuality.VERIFIED, observed_at=now,
    )
    return DeviceSnapshot(
        device=device, endpoints=(endpoint,), connection_state=ConnectionState.CONNECTED,
        connection_evidence="test", latest_observation=observation,
        last_active_at=now, battery_age_seconds=1.0,
        is_battery_stale=False, within_display_retention=True,
    )


class ResponsiveDashboardPolicyTests(unittest.TestCase):

    def test_release_diagnostics_are_opt_in_and_keep_existing_capture_cadence(self):
        self.assertFalse(should_sample_runtime_diagnostics("devices", True, False))
        self.assertFalse(should_sample_runtime_diagnostics("support", False, False))
        self.assertTrue(should_sample_runtime_diagnostics("support", True, False))
        self.assertTrue(should_sample_runtime_diagnostics("devices", False, True))

        class Root:
            def __init__(self):
                self.delay = None
                self.cancelled = []
            def after(self, delay, callback):
                self.delay = delay
                return "after-id"
            def after_cancel(self, identifier):
                self.cancelled.append(identifier)

        fake = SimpleNamespace(
            _closing=False, root=Root(), dashboard=SimpleNamespace(active_page="devices"),
            _last_activity_context={"window_visible": False},
            _event_loop_probe_after_id=None, _event_loop_probe_due=None,
            _extended_diagnostic_capture_active=False,
            _get_app_activity_context=lambda: {"window_visible": False, "state": "hidden_or_minimized"},
            _sample_event_loop_probe=lambda: None,
        )
        TrayApplication._schedule_event_loop_probe(fake)
        self.assertIsNone(fake.root.delay)

        fake.dashboard.active_page = "support"
        fake._get_app_activity_context = lambda: {"window_visible": True, "state": "foreground_active"}
        TrayApplication._schedule_event_loop_probe(fake)
        self.assertEqual(fake.root.delay, 1000)
        self.assertAlmostEqual(fake._event_loop_probe_due - time.monotonic(), 1.0, delta=0.1)

        fake._event_loop_probe_after_id = "after-id"
        fake.dashboard.active_page = "devices"
        TrayApplication._schedule_event_loop_probe(fake)
        self.assertIn("after-id", fake.root.cancelled)
        self.assertIsNone(fake._event_loop_probe_after_id)

        fake._extended_diagnostic_capture_active = True
        fake._get_app_activity_context = lambda: {"window_visible": False, "state": "hidden_or_minimized"}
        TrayApplication._schedule_event_loop_probe(fake)
        self.assertEqual(fake.root.delay, 4000)

    def test_grid_breakpoints_reserve_minimum_card_width(self):
        expected = {
            700: 1,
            863: 1,
            864: 2,
            1295: 2,
            1296: 3,
            1727: 3,
            1728: 4,
            2200: 4,
        }
        for width, columns in expected.items():
            with self.subTest(width=width):
                self.assertEqual(dashboard_columns_for_width(width), columns)
                card_width = width / columns - DASHBOARD_CARD_HORIZONTAL_GAP
                self.assertGreaterEqual(card_width, DASHBOARD_MIN_CARD_WIDTH)

    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_settings_refresh_reuses_unchanged_device_preference_rows(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            snapshot = _snapshot()
            database.save_devices((snapshot.device,))
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(_App(database), root)
                panel.show_page("settings")
                root.update()
                rows_before = dict(panel._device_pref_row_widgets)
                children_before = tuple(panel.device_preferences_rows.winfo_children())
                rebuilds_before = panel._device_pref_rows_rebuild_count
                self.assertEqual(len(rows_before), 1)

                panel._refresh_device_preferences(force_values=True)
                root.update()

                self.assertEqual(panel._device_pref_row_widgets, rows_before)
                self.assertEqual(tuple(panel.device_preferences_rows.winfo_children()), children_before)
                self.assertEqual(panel._device_pref_rows_rebuild_count, rebuilds_before)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_same_settings_category_refresh_does_not_flush_tk_geometry(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(_App(database), root)
                panel.show_page("settings")
                root.update()
                active = panel.active_settings_category
                calls = []
                panel.settings_body.update_idletasks = lambda: calls.append("flush")
                panel._set_settings_category(active)
                self.assertEqual(calls, [])
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_dashboard_battery_percentage_keeps_right_side_priority_over_name(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1120x760")
                panel = DashboardPanel(_App(database), root)
                panel.set_snapshots((_snapshot(
                    name="AJAZZ AK820 Pro Wireless Mechanical Keyboard",
                    level=84,
                ),))
                root.update()
                card = panel._card_frames["test-mouse"]
                body = card.winfo_children()[1]
                top = body.winfo_children()[0]
                identity = next(child for child in top.winfo_children() if isinstance(child, tk.Frame))
                identity_labels = [child for child in identity.winfo_children()
                                   if isinstance(child, tk.Label)]
                value_label = panel._card_value_labels["test-mouse"]
                self.assertEqual(value_label.cget("text"), "84%")
                self.assertIs(value_label.master, top)
                self.assertEqual(identity_labels[0]._pbm_full_text, "AJAZZ AK820 Pro Wireless Mechanical Keyboard")
                self.assertEqual(value_label.grid_info().get("column"), 2)
                self.assertEqual(identity.grid_info().get("column"), 1)
                self.assertEqual(value_label.cget("fg"), panel.c["success"])
                root.update_idletasks()
                self.assertLessEqual(
                    identity.winfo_rootx() + identity.winfo_width(),
                    value_label.winfo_rootx(),
                )
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_battery_percentage_remains_unclipped_after_responsive_layout(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1120x760")
                panel = DashboardPanel(_App(database), root)
                root.update()
                panel.set_snapshots((_snapshot(level=100),))
                root.update_idletasks()
                diagnostics = panel.ui_layout_diagnostics()["dashboard"]
                self.assertEqual(diagnostics["checked_battery_values"], 1)
                self.assertEqual(diagnostics["clipped_battery_values"], 0)
                self.assertGreaterEqual(diagnostics["card_width_min_px"], 1)
                self.assertEqual(
                    diagnostics["grid_columns"],
                    dashboard_columns_for_width(diagnostics["device_canvas"]["width_px"]),
                )
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


if __name__ == "__main__":
    unittest.main()
