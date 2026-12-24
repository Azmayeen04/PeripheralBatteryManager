from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from peripheral_battery_manager.config import AppSettings, load_settings, save_settings
from peripheral_battery_manager.device_manager import DeviceManager
from peripheral_battery_manager.services.polling import PollingService
from peripheral_battery_manager.models import ChargingState
from peripheral_battery_manager.services.windows_system_battery import normalize_power_status
from peripheral_battery_manager.storage.database import BatteryDatabase


class WindowsSystemBatteryTests(unittest.TestCase):
    def test_no_battery_flag_is_distinct_from_unknown_flags(self):
        self.assertIsNone(normalize_power_status(0, 0x80, 55))
        reading = normalize_power_status(255, 0xFF, 55)
        self.assertIsNotNone(reading)
        self.assertEqual(reading.charging_state, ChargingState.UNKNOWN)

    def test_charge_state_and_windows_time_estimates_are_normalized(self):
        now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        charging = normalize_power_status(1, 0x08, 76, 0xFFFFFFFF, 1800, observed_at=now)
        self.assertEqual(charging.charging_state, ChargingState.CHARGING)
        self.assertIsNone(charging.remaining_seconds)
        self.assertEqual(charging.full_seconds, 1800)

        full = normalize_power_status(1, 0x01, 100, observed_at=now)
        self.assertEqual(full.charging_state, ChargingState.FULL)

        discharging = normalize_power_status(0, 0x01, 72, 3600, observed_at=now)
        self.assertEqual(discharging.charging_state, ChargingState.DISCHARGING)
        self.assertEqual(discharging.remaining_seconds, 3600)

    def test_system_battery_history_is_separate_from_peripheral_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "battery.db")
            try:
                now = datetime.now(timezone.utc)
                first = normalize_power_status(0, 0x01, 82, 9000, observed_at=now)
                second_same = normalize_power_status(0, 0x01, 82, 8900, observed_at=now + timedelta(minutes=1))
                second_changed = normalize_power_status(0, 0x01, 81, 8500, observed_at=now + timedelta(minutes=2))
                third = normalize_power_status(1, 0x08, 82, 0xFFFFFFFF, 7200, observed_at=now + timedelta(minutes=3))

                self.assertIsNotNone(database.record_system_battery_sample(first))
                self.assertIsNone(database.record_system_battery_sample(second_same))
                self.assertIsNotNone(database.record_system_battery_sample(second_changed))
                self.assertIsNotNone(database.record_system_battery_sample(third))

                history = database.system_battery_history(limit=20, newest=True)
                self.assertEqual([item.level for item in history], [82, 81, 82])
                self.assertEqual(history[-1].charging_state, "charging")
                self.assertEqual(database.list_devices(), [])
                diagnostics = database.diagnostics()
                self.assertEqual(diagnostics["schema_version"], 8)
                self.assertEqual(diagnostics["table_counts"]["system_battery_samples"], 3)
            finally:
                database.close()

    def test_legacy_backdrop_toggle_is_ignored_so_windhawk_owns_frame_extension(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"config_version": 6, "allow_external_backdrop_effects": false}', encoding="utf-8")
            restored, warnings = load_settings(path)
            self.assertFalse(hasattr(restored, "allow_external_backdrop_effects"))
            self.assertEqual(warnings, [])

    def test_system_battery_source_runs_as_an_independent_worker(self):
        class FakeSystemSource:
            source_id = "windows-system-battery"
            interval_seconds = 5

            def read(self):
                return normalize_power_status(0, 0x01, 61, 3600)

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "battery.db")
            service = PollingService(
                DeviceManager(), database, (), system_battery_source=FakeSystemSource(),
            )
            try:
                self.assertEqual(service.source_ids, ("windows-system-battery",))
                service.start()
                deadline = datetime.now(timezone.utc) + timedelta(seconds=2)
                while database.latest_system_battery_sample() is None and datetime.now(timezone.utc) < deadline:
                    import time
                    time.sleep(0.01)
                self.assertIsNotNone(database.latest_system_battery_sample())
                runtime = service.runtime_diagnostics()
                self.assertEqual(runtime["worker_count"], 1)
                self.assertEqual(runtime["sources"][0]["source_id"], "windows-system-battery")
            finally:
                service.stop()
                database.close()


if __name__ == "__main__":
    unittest.main()
