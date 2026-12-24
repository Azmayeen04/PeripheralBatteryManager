from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.device_manager import DeviceManager
from peripheral_battery_manager.drivers.base import DriverContext
from peripheral_battery_manager.drivers.known_hid import AjazzAk820ProDriver
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint, DeviceKind, DeviceSnapshot,
)
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel, history_statistics
from peripheral_battery_manager.ui.tray_app import TrayApplication, _level_for_icon, battery_label


ROOT = Path(__file__).parents[1]


class _App:
    def __init__(self, database):
        self.settings = AppSettings()
        self.database = database
        self.service = SimpleNamespace(
            system_battery_source=object(), source_ids=("windows-system-battery",),
            source_health={}, errors=(), diagnostics=(),
            runtime_diagnostics=lambda: {}, snapshots=lambda **_kwargs: (),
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
        return ""


def _snapshot(device_id="truth-device", *, stale=False, level=67):
    now = datetime.now(timezone.utc)
    observed_at = now.replace(microsecond=0)
    if stale:
        from datetime import timedelta
        observed_at -= timedelta(hours=2)
    device = Device(id=device_id, name="Test Peripheral", kind=DeviceKind.MOUSE)
    endpoint = DeviceEndpoint(
        id=f"{device_id}-endpoint", device_id=device_id,
        connection_type=ConnectionType.WIRELESS_2_4_GHZ,
        hardware_id=f"hardware-{device_id}", connection_state=ConnectionState.CONNECTED,
    )
    observation = BatteryObservation(
        device_id=device_id, endpoint_id=endpoint.id, level=level,
        charging_state=ChargingState.DISCHARGING, source="test-reader",
        quality=BatteryQuality.VERIFIED, observed_at=observed_at,
    )
    return DeviceSnapshot(
        device=device, endpoints=(endpoint,), connection_state=ConnectionState.CONNECTED,
        connection_evidence="valid test response", latest_observation=observation,
        last_active_at=now, battery_age_seconds=(now - observed_at).total_seconds(),
        is_battery_stale=stale, within_display_retention=True,
    )


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


class BatteryTruthAndCardInputTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

    def test_estimator_uses_last_real_sample_for_current_level_not_an_extrapolated_percent(self):
        from datetime import timedelta
        from types import SimpleNamespace
        start = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        samples = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=5 * index),
                level=level, charging_state="discharging",
                endpoint_id="endpoint-real", quality="verified",
            )
            for index, level in enumerate((91, 90, 89))
        )
        stats = history_statistics(samples)
        self.assertEqual(stats["current"], 89)
        self.assertEqual(stats["estimate_current_level"], 89)
        self.assertEqual(samples[-1].level, 89)  # Source observation is immutable.

    def test_stale_database_percentage_is_not_presented_as_live_dashboard_or_tray_level(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1000x700")
                stale = _snapshot(stale=True, level=67)
                panel = DashboardPanel(_App(database), root)
                panel.set_snapshots((stale,))
                root.update()

                self.assertEqual(panel._card_value_labels[stale.device.id].cget("text"), "—")
                self.assertIn("Last reported 67%", panel._card_status_labels[stale.device.id].cget("text"))
                age_snapshot, age_label = panel._card_age_labels[stale.device.id]
                self.assertIn("Last battery reading", age_label.cget("text"))
                self.assertNotIn("Last seen", age_label.cget("text"))
                self.assertIsNone(_level_for_icon(stale))

                fresh = replace(stale, is_battery_stale=False, battery_age_seconds=3.0)
                self.assertEqual(_level_for_icon(fresh), 67)

                # A recently disconnected device can have a young historical
                # sample, but it still cannot claim a current battery level.
                disconnected = replace(fresh, connection_state=ConnectionState.DISCONNECTED)
                self.assertIsNone(_level_for_icon(disconnected))
                self.assertEqual(battery_label(disconnected), "67% (last known)")
                self.assertEqual(TrayApplication.charge_status(object(), disconnected), "")
                previously_charging = replace(
                    disconnected,
                    latest_observation=replace(
                        disconnected.latest_observation, charging_state=ChargingState.CHARGING
                    ),
                )
                self.assertEqual(
                    battery_label(previously_charging), "67% (last known) · Was charging"
                )
                self.assertEqual(TrayApplication.charge_status(object(), previously_charging), "")
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_stale_detail_gauge_does_not_present_historical_level_as_current(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1100x760")
                snapshot = _snapshot(device_id="detail-stale", stale=True, level=73)
                database.save_devices((snapshot.device,))
                panel = DashboardPanel(_App(database), root)
                panel.snapshots = (snapshot,)
                panel.detail_device_id = snapshot.device.id
                panel._build_device_details_page()
                panel._render_device_details()
                root.update()

                self.assertEqual(panel.detail_status.cget("text"), "Connected")
                self.assertEqual(panel.detail_battery_heading.cget("text"), "Last reported: 73%")
                gauge_texts = [
                    panel.detail_battery_canvas.itemcget(item, "text")
                    for item in panel.detail_battery_canvas.find_all()
                    if panel.detail_battery_canvas.type(item) == "text"
                ]
                self.assertIn("—", gauge_texts)
                self.assertIn("Last battery reading", panel.detail_updated.cget("text"))

                # Even a very recent measurement is historical when the device
                # is not currently connected; it must not fill the live gauge.
                offline_but_recent = replace(
                    snapshot, connection_state=ConnectionState.DISCONNECTED,
                    is_battery_stale=False, battery_age_seconds=5.0,
                )
                panel.snapshots = (offline_but_recent,)
                panel._render_device_details()
                root.update()
                self.assertEqual(panel.detail_status.cget("text"), "Offline")
                self.assertEqual(panel.detail_battery_heading.cget("text"), "Last reported: 73%")
                gauge_texts = [
                    panel.detail_battery_canvas.itemcget(item, "text")
                    for item in panel.detail_battery_canvas.find_all()
                    if panel.detail_battery_canvas.type(item) == "text"
                ]
                self.assertIn("—", gauge_texts)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


    def test_restored_level_is_historical_until_current_session_reads_a_percentage(self):
        from datetime import timedelta

        now = datetime.now(timezone.utc)
        manager = DeviceManager(stale_retention_minutes=2)
        device = Device(id="session-device", name="Session Device", kind=DeviceKind.MOUSE)
        endpoint = DeviceEndpoint(
            id="session-endpoint", device_id=device.id,
            connection_type=ConnectionType.WIRELESS_2_4_GHZ,
            hardware_id="session-hardware", connection_state=ConnectionState.UNKNOWN,
        )
        manager.register_device(device)
        manager.register_endpoint(endpoint)
        restored = BatteryObservation(
            device.id, endpoint.id, 77, ChargingState.DISCHARGING,
            source="test-reader", quality=BatteryQuality.VERIFIED,
            observed_at=now - timedelta(seconds=30),
        )
        manager.restore_observation(restored)
        manager.set_endpoint_state(
            endpoint.id, ConnectionState.CONNECTED, "Windows confirms connected", observed_at=now,
        )

        startup_snapshot = manager.get_snapshot(device.id, now=now)
        self.assertTrue(startup_snapshot.is_battery_stale)
        self.assertEqual(startup_snapshot.latest_observation.level, 77)

        fresh_reading = BatteryObservation(
            device.id, endpoint.id, 76, ChargingState.DISCHARGING,
            source="test-reader", quality=BatteryQuality.VERIFIED,
            observed_at=now + timedelta(seconds=1),
        )
        self.assertTrue(manager.record_observation(fresh_reading))
        fresh_snapshot = manager.get_snapshot(device.id, now=now + timedelta(seconds=1))
        self.assertFalse(fresh_snapshot.is_battery_stale)
        self.assertEqual(fresh_snapshot.latest_observation.level, 76)

        # Losing the last connected path invalidates the live marker. A quick
        # reconnection or a status-only response cannot revive an old percentage.
        manager.set_endpoint_state(
            endpoint.id, ConnectionState.DISCONNECTED, "Device disconnected",
            observed_at=now + timedelta(seconds=2),
        )
        manager.set_endpoint_state(
            endpoint.id, ConnectionState.CONNECTED, "Device reappeared",
            observed_at=now + timedelta(seconds=3),
        )
        reconnected = manager.get_snapshot(device.id, now=now + timedelta(seconds=3))
        self.assertTrue(reconnected.is_battery_stale)
        no_percentage = BatteryObservation(
            device.id, endpoint.id, None, ChargingState.UNKNOWN,
            source="test-reader", quality=BatteryQuality.UNKNOWN,
            observed_at=now + timedelta(seconds=4),
        )
        self.assertTrue(manager.record_observation(no_percentage))
        still_no_percentage = manager.get_snapshot(device.id, now=now + timedelta(seconds=4))
        self.assertTrue(still_no_percentage.is_battery_stale)
        self.assertEqual(still_no_percentage.latest_observation.level, 76)

    def test_experimental_ajazz_byte_is_not_exposed_as_a_battery_percentage(self):
        endpoint = DeviceEndpoint(
            id="ajazz-endpoint", device_id="ajazz-device",
            connection_type=ConnectionType.WIRELESS_2_4_GHZ,
            hardware_id="ajazz-test", vendor_id=0x0C45, product_id=0xFDFD,
            interface_number=3, usage_page=0xFF60, usage=0x0061,
        )
        driver = AjazzAk820ProDriver()
        self.assertFalse(driver.capabilities.battery_percentage)
        # Simulate a syntactically valid SONiX response whose byte looks like 78.
        with patch(
            "peripheral_battery_manager.drivers.known_hid.transact_path",
            return_value=bytes((0x20, 0x01, 0x00, 78)),
        ):
            observation = driver.read_battery(
                endpoint, DriverContext(native_handles=("test-hid-path",)),
            )
        self.assertIsNotNone(observation)
        self.assertIsNone(observation.level)
        self.assertEqual(observation.raw_value, 78)
        self.assertIsNone(observation.raw_max)

    def test_every_passive_card_surface_selects_and_double_clicks_open_details(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            panel = None
            try:
                root.geometry("1100x760")
                panel = DashboardPanel(_App(database), root)
                snapshot = _snapshot(device_id="click-device")
                panel.set_snapshots((snapshot,))
                root.update()
                card = panel._card_frames[snapshot.device.id]
                transport = panel._card_transport_labels[snapshot.device.id]
                kind_label = next(
                    widget for widget in _walk(card)
                    if isinstance(widget, tk.Label) and widget.cget("text") == "Mouse"
                )

                self.assertTrue(transport.bind("<Button-1>"))
                self.assertTrue(kind_label.bind("<Double-Button-1>"))
                transport.event_generate("<Button-1>", x=5, y=5)
                root.update()
                self.assertEqual(panel.selected_device_id, snapshot.device.id)

                opened = []
                panel.open_device_details = lambda device_id: opened.append(device_id)
                # Tk synthesizes Double-Button-1 from two ordinary clicks;
                # event_generate does not accept the Double modifier directly.
                kind_label.event_generate("<Button-1>", x=5, y=5, time=1000)
                kind_label.event_generate("<Button-1>", x=5, y=5, time=1100)
                root.update()
                self.assertEqual(opened, [snapshot.device.id])

                buttons = [widget for widget in _walk(card) if isinstance(widget, tk.Button)]
                self.assertGreaterEqual(len(buttons), 2)
                for button in buttons:
                    self.assertFalse(button.bind("<Double-Button-1>"))
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


if __name__ == "__main__":
    unittest.main()
