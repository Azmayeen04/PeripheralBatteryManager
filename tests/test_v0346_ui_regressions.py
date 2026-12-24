from __future__ import annotations

import tempfile
import time
import tkinter as tk
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.device_manager import DeviceManager
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState, ConnectionType,
    Device, DeviceEndpoint, DeviceKind, DeviceSnapshot,
)
from peripheral_battery_manager.services.contracts import PollBatch
from peripheral_battery_manager.services.polling import PollingService
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel

ROOT = Path(__file__).parents[1]


class _FakeApp:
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
        return ROOT / "assets" / name

    def charge_status(self, _snapshot):
        return None


def _snapshot(device_id: str, name: str, state: ConnectionState = ConnectionState.CONNECTED):
    now = datetime.now(timezone.utc)
    device = Device(id=device_id, name=name, kind=DeviceKind.MOUSE)
    endpoint = DeviceEndpoint(
        id=f"{device_id}-endpoint", device_id=device_id,
        connection_type=ConnectionType.WIRELESS_2_4_GHZ,
        hardware_id=f"test-{device_id}", connection_state=state,
    )
    observation = BatteryObservation(
        device_id=device_id, endpoint_id=endpoint.id, level=67,
        charging_state=ChargingState.DISCHARGING, source="test",
        quality=BatteryQuality.VERIFIED, observed_at=now,
    )
    return DeviceSnapshot(
        device=device, endpoints=(endpoint,), connection_state=state,
        connection_evidence="test", latest_observation=observation,
        last_active_at=now, battery_age_seconds=3.0,
        is_battery_stale=False, within_display_retention=True,
    )


class PBM0346UIRegressionTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_dashboard_is_mounted_and_refreshed_on_first_open(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            dashboard = None
            try:
                root.geometry("980x700")
                dashboard = DashboardPanel(_FakeApp(database), root)
                self.assertEqual(dashboard.active_page, "devices")
                self.assertEqual(dashboard.pages["devices"].winfo_manager(), "place")
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and dashboard._page_refresh_counts.get("devices", 0) == 0:
                    root.update()
                    time.sleep(0.01)
                root.update()
                self.assertGreater(dashboard._page_refresh_counts.get("devices", 0), 0)
                self.assertIsNotNone(dashboard._empty_device_card)
            finally:
                if dashboard is not None:
                    dashboard.destroy()
                root.destroy()
                database.close()

    def test_long_dashboard_card_text_is_fitted_at_narrow_widths(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            dashboard = None
            try:
                root.geometry("800x620")
                dashboard = DashboardPanel(_FakeApp(database), root)
                root.update()
                dashboard.set_snapshots((_snapshot(
                    "long-mouse", "A Very Long Peripheral Device Display Name That Must Not Overflow", 
                ),))
                root.update()
                diagnostics = dashboard.ui_layout_diagnostics()["dashboard"]
                self.assertGreaterEqual(diagnostics["checked_card_labels"], 2)
                self.assertGreaterEqual(diagnostics["truncated_card_labels"], 1)
                self.assertEqual(diagnostics["overflowing_card_labels"], 0)
                self.assertGreaterEqual(diagnostics["measured_device_card_count"], 1)
                self.assertGreater(diagnostics["card_width_min_px"], 0)
                self.assertGreater(diagnostics["grid_columns"], 0)
            finally:
                if dashboard is not None:
                    dashboard.destroy()
                root.destroy()
                database.close()

    def test_support_diagnostics_explain_active_dashboard_quick_filter(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _FakeApp(database)
            app.settings.show_offline_devices = True
            dashboard = None
            try:
                root.geometry("1000x760")
                dashboard = DashboardPanel(app, root)
                root.update()
                connected = _snapshot("connected-filter", "Connected device", ConnectionState.CONNECTED)
                offline = _snapshot("offline-filter", "Offline device", ConnectionState.DISCONNECTED)
                dashboard.set_snapshots((connected, offline))
                dashboard._set_dashboard_filter("connected")
                root.update()
                diagnostics = dashboard.ui_layout_diagnostics()["dashboard"]
                self.assertEqual(diagnostics["active_quick_filter"], "connected")
                self.assertEqual(diagnostics["base_visible_device_count"], 2)
                self.assertEqual(diagnostics["quick_filter_result_count"], 1)
                self.assertEqual(diagnostics["device_card_count"], 1)
            finally:
                if dashboard is not None:
                    dashboard.destroy()
                root.destroy()
                database.close()

    def test_history_groups_are_collapsible_and_offline_starts_collapsed(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            connected = _snapshot("connected-mouse", "Connected mouse")
            offline = _snapshot("offline-mouse", "Offline mouse", ConnectionState.DISCONNECTED)
            database.save_devices((connected.device, offline.device))
            dashboard = None
            try:
                root.geometry("1000x760")
                dashboard = DashboardPanel(_FakeApp(database), root)
                root.update()
                dashboard.show_page("history")
                root.update()
                dashboard.snapshots = (connected,)
                dashboard._refresh_history_devices()
                root.update()

                connected_chip = dashboard._history_device_buttons[connected.device.id][0]
                offline_chip = dashboard._history_device_buttons[offline.device.id][0]
                self.assertTrue(connected_chip.winfo_ismapped())
                self.assertFalse(offline_chip.winfo_ismapped())
                self.assertTrue(dashboard._history_device_collapsed["offline"])

                dashboard._toggle_history_device_group("offline")
                root.update_idletasks()
                self.assertTrue(offline_chip.winfo_ismapped())
                dashboard._toggle_history_device_group("connected")
                root.update_idletasks()
                self.assertFalse(connected_chip.winfo_ismapped())
                dashboard._toggle_history_device_group("connected")
                root.update_idletasks()
                self.assertTrue(connected_chip.winfo_ismapped())
            finally:
                if dashboard is not None:
                    dashboard.destroy()
                root.destroy()
                database.close()

    def test_history_and_detail_charts_have_expandable_vertical_heights(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            dashboard = None
            try:
                root.geometry("1000x760")
                dashboard = DashboardPanel(_FakeApp(database), root)
                root.update()
                dashboard.show_page("history")
                root.update()
                self.assertEqual(int(dashboard.history_chart.cget("height")), 400)
                dashboard._toggle_history_chart_expansion()
                self.assertEqual(int(dashboard.history_chart.cget("height")), 620)
                self.assertEqual(dashboard.history_chart_expand_button.cget("text"), "Reduce")
                dashboard._toggle_history_chart_expansion()
                self.assertEqual(int(dashboard.history_chart.cget("height")), 400)

                dashboard._build_device_details_page()
                self.assertEqual(int(dashboard.detail_chart.cget("height")), 220)
                dashboard._toggle_detail_chart_expansion()
                self.assertEqual(int(dashboard.detail_chart.cget("height")), 420)
                self.assertEqual(dashboard.detail_chart_expand_button.cget("text"), "Reduce")
            finally:
                if dashboard is not None:
                    dashboard.destroy()
                root.destroy()
                database.close()


class PollingDiagnosticClassificationTests(unittest.TestCase):
    def test_metadata_only_reader_diagnostics_are_not_counted_as_failures(self):
        class Source:
            source_id = "windows-hid"
            interval_seconds = 60

            def scan(self):
                return PollBatch(
                    source_id=self.source_id, results=(), complete=False,
                    diagnostics=("Unqueried HID candidates: 7 interface signatures; metadata only",),
                )

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            service = PollingService(DeviceManager(), database, (Source(),))
            try:
                self.assertEqual(service.scan_once(), ())
                self.assertEqual(service.errors, ())
                self.assertEqual(len(service.diagnostics), 1)
                self.assertIn("metadata only", service.diagnostics[0])
                health = service.source_health["windows-hid"]
                self.assertEqual(health["failures"], 0)
                self.assertEqual(health["diagnostics"], 1)
            finally:
                service.close()
                database.close()


class SupportLayoutDiagnosticsTests(unittest.TestCase):
    def test_support_report_includes_layout_metrics_and_redacted_reader_diagnostics(self):
        from peripheral_battery_manager.support import build_support_report

        report = build_support_report(
            AppSettings(), (),
            ui_diagnostics={
                "active_page": "devices",
                "window": {"width_px": 980, "height_px": 700},
                "dashboard": {
                    "mounted": True,
                    "checked_card_labels": 4,
                    "truncated_card_labels": 2,
                    "overflowing_card_labels": 0,
                },
            },
            reader_diagnostics=(
                "Unqueried HID candidates: metadata only; no reports read",
                r"Unexpected local path C:\Users\Example\private.txt",
            ),
        )
        self.assertEqual(report["ui_diagnostics"]["active_page"], "devices")
        self.assertEqual(report["ui_diagnostics"]["window"]["width_px"], 980)
        self.assertEqual(report["ui_diagnostics"]["dashboard"]["overflowing_card_labels"], 0)
        self.assertEqual(len(report["reader_diagnostics"]), 2)
        self.assertIn("[local path redacted]", report["reader_diagnostics"][1])
        self.assertNotIn(r"C:\Users\Example", report["reader_diagnostics"][1])
        self.assertEqual(report["reader_errors"], [])


if __name__ == "__main__":
    unittest.main()
