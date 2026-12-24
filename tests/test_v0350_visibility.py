from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.device_manager import DeviceManager
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint, DeviceKind, DeviceSnapshot,
)
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.support import build_support_report
from peripheral_battery_manager.ui.device_preferences import dashboard_visible_snapshots
from peripheral_battery_manager.ui.tray_app import TrayApplication, tray_visible_snapshots


def make_snapshot(device_id: str, *, dashboard: bool, tray: bool) -> DeviceSnapshot:
    now = datetime.now(timezone.utc)
    device = Device(
        id=device_id,
        name=f"Device {device_id}",
        kind=DeviceKind.MOUSE,
        hidden=not dashboard,
        show_in_tray=tray,
    )
    endpoint = DeviceEndpoint(
        id=f"{device_id}-endpoint",
        device_id=device_id,
        connection_type=ConnectionType.WIRELESS_2_4_GHZ,
        hardware_id=f"test-{device_id}",
        connection_state=ConnectionState.CONNECTED,
    )
    observation = BatteryObservation(
        device_id=device_id,
        endpoint_id=endpoint.id,
        level=75,
        charging_state=ChargingState.DISCHARGING,
        source="test",
        quality=BatteryQuality.VERIFIED,
        observed_at=now,
    )
    return DeviceSnapshot(
        device=device,
        endpoints=(endpoint,),
        connection_state=ConnectionState.CONNECTED,
        connection_evidence="test",
        latest_observation=observation,
        last_active_at=now,
        battery_age_seconds=0.0,
        is_battery_stale=False,
        within_display_retention=True,
    )


class IndependentDeviceVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.settings = AppSettings()
        self.both = make_snapshot("both", dashboard=True, tray=True)
        self.dashboard_only = make_snapshot("dashboard-only", dashboard=True, tray=False)
        self.tray_only = make_snapshot("tray-only", dashboard=False, tray=True)
        self.neither = make_snapshot("neither", dashboard=False, tray=False)
        self.snapshots = (self.both, self.dashboard_only, self.tray_only, self.neither)

    def test_dashboard_visibility_is_independent_of_tray_preference(self):
        visible = dashboard_visible_snapshots(self.snapshots, self.settings)
        self.assertEqual(
            {item.device.id for item in visible},
            {"both", "dashboard-only"},
        )

    def test_tray_visibility_is_independent_of_dashboard_hidden_flag(self):
        visible = tray_visible_snapshots(self.snapshots, self.settings)
        self.assertEqual(
            {item.device.id for item in visible},
            {"both", "tray-only"},
        )

    def test_all_four_visibility_combinations_are_represented(self):
        dashboard_ids = {item.device.id for item in dashboard_visible_snapshots(self.snapshots, self.settings)}
        tray_ids = {item.device.id for item in tray_visible_snapshots(self.snapshots, self.settings)}
        self.assertIn("both", dashboard_ids & tray_ids)
        self.assertIn("dashboard-only", dashboard_ids - tray_ids)
        self.assertIn("tray-only", tray_ids - dashboard_ids)
        self.assertNotIn("neither", dashboard_ids | tray_ids)

    def test_device_preference_save_persists_dashboard_and_tray_flags_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            original = Device(id="saved", name="Saved device", kind=DeviceKind.MOUSE)
            database.save_device(original)
            manager = DeviceManager()
            manager.register_device(original)
            app = SimpleNamespace(
                database=database,
                settings=AppSettings(),
                service=SimpleNamespace(manager=manager),
                _save_settings=lambda: True,
                refresh_view=lambda force=False: None,
                status_label=SimpleNamespace(configure=lambda **_kwargs: None),
                record_ui_error=lambda _message: None,
            )
            try:
                # A tray-only device must survive Dashboard hiding.
                self.assertTrue(TrayApplication.save_device_preferences(
                    app, ["saved"], {"saved": {
                        "name": "Saved device", "kind": "Mouse",
                        "show_dashboard": False, "show_tray": True,
                    }},
                ))
                saved = database.list_devices()[0]
                self.assertTrue(saved.hidden)
                self.assertTrue(saved.show_in_tray)

                # And the inverse combination must also persist unchanged.
                self.assertTrue(TrayApplication.save_device_preferences(
                    app, ["saved"], {"saved": {
                        "name": "Saved device", "kind": "Mouse",
                        "show_dashboard": True, "show_tray": False,
                    }},
                ))
                saved = database.list_devices()[0]
                self.assertFalse(saved.hidden)
                self.assertFalse(saved.show_in_tray)
            finally:
                database.close()

    def test_support_report_explains_visibility_and_deduplicates_repeated_diagnostics(self):
        report = build_support_report(
            self.settings,
            self.snapshots,
            reader_diagnostics=(
                "Unqueried HID candidates: metadata only",
                "Unqueried HID candidates: metadata only",
                r"Unexpected C:\Users\Example\private.txt",
            ),
        )
        self.assertEqual(report["schema_version"], 4)
        self.assertEqual(report["device_visibility"]["both_enabled"], 1)
        self.assertEqual(report["device_visibility"]["dashboard_only"], 1)
        self.assertEqual(report["device_visibility"]["tray_only"], 1)
        self.assertEqual(report["device_visibility"]["neither_enabled"], 1)
        devices = {item["display_name"]: item for item in report["devices"]}
        self.assertTrue(devices["Device tray-only"]["show_in_tray"])
        self.assertFalse(devices["Device tray-only"]["show_in_dashboard"])
        self.assertEqual(len(report["reader_diagnostics"]), 2)
        self.assertEqual(report["reader_diagnostic_frequency"][0]["occurrences"], 2)
        self.assertIn("[local path redacted]", report["reader_diagnostics"][1])


if __name__ == "__main__":
    unittest.main()
