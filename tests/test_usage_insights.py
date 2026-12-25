from __future__ import annotations

import tempfile
import csv
import sqlite3
from contextlib import closing
import tkinter as tk
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.models import (
    ConnectionState, ConnectionType, Device, DeviceEndpoint, DeviceKind,
)
from peripheral_battery_manager.services.usage_tracking import UsageTracker
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel, calibrate_and_record_estimate, history_statistics

ROOT = Path(__file__).parents[1]


class UsageSettingsTests(unittest.TestCase):
    def test_old_settings_gain_enabled_local_usage_defaults(self):
        settings, warnings = AppSettings.from_dict({"config_version": 8})
        self.assertTrue(settings.usage_tracking_enabled)
        self.assertEqual(settings.usage_idle_minutes, 5)
        self.assertEqual(warnings, [])

    def test_usage_settings_are_validated_and_bounded(self):
        settings, warnings = AppSettings.from_dict({
            "config_version": 8,
            "usage_tracking_enabled": False,
            "usage_idle_minutes": 90,
        })
        self.assertFalse(settings.usage_tracking_enabled)
        self.assertEqual(settings.usage_idle_minutes, 60)
        self.assertTrue(any("usage_idle_minutes" in warning for warning in warnings))


class UsageDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = BatteryDatabase(Path(self.temp.name) / "pbm.db")
        self.start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def test_active_idle_intervals_are_coalesced_and_transitioned(self):
        self.database.record_usage_state("active", self.start)
        self.database.record_usage_state("active", self.start + timedelta(seconds=10))
        self.database.record_usage_state("idle", self.start + timedelta(seconds=20))
        self.database.record_usage_state("idle", self.start + timedelta(seconds=30))

        rows = self.database.usage_segments(self.start, self.start + timedelta(seconds=40))
        self.assertEqual([row["state"] for row in rows], ["active", "idle"])
        self.assertEqual([row["duration_seconds"] for row in rows], [20.0, 10.0])

    def test_long_unobserved_gap_is_not_backfilled(self):
        self.database.record_usage_state("active", self.start)
        self.database.record_usage_state("idle", self.start + timedelta(seconds=120))
        self.database.record_usage_state("idle", self.start + timedelta(seconds=130))
        rows = self.database.usage_segments(self.start, self.start + timedelta(seconds=140))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "idle")
        self.assertEqual(rows[0]["duration_seconds"], 10.0)

    def test_closing_tracker_ends_at_last_confirmed_sample(self):
        self.database.record_usage_state("active", self.start)
        self.database.record_usage_state("active", self.start + timedelta(seconds=10))
        self.database.close_usage_segment()
        rows = self.database.usage_segments(self.start, self.start + timedelta(hours=1))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["duration_seconds"], 10.0)

    def test_usage_storage_exposes_only_active_idle_and_sleep(self):
        self.database.record_usage_state("idle", self.start)
        self.database.record_usage_state("idle", self.start + timedelta(seconds=10))
        sleep_start = self.start + timedelta(minutes=1)
        sleep_end = sleep_start + timedelta(hours=2)
        self.database.close_usage_segment()
        self.database.record_usage_interval("sleep", sleep_start, sleep_end)
        rows = self.database.usage_segments(self.start, sleep_end + timedelta(minutes=1))
        self.assertEqual([row["state"] for row in rows], ["idle", "sleep"])
        self.assertEqual(rows[-1]["duration_seconds"], 7200.0)
        with self.assertRaises(ValueError):
            self.database.record_usage_state("locked", sleep_end + timedelta(minutes=1))

    def test_v7_migration_folds_locked_and_screen_off_history_into_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage-v7.db"
            database = BatteryDatabase(path)
            # Preserve one v1.0.6-style learned profile through the migration.
            database.save_device(Device(id="legacy-device", name="Legacy", kind=DeviceKind.EARBUDS))
            database.save_endpoint(DeviceEndpoint(
                id="legacy-endpoint", device_id="legacy-device",
                connection_type=ConnectionType.BLUETOOTH, hardware_id="legacy-hardware",
                connection_state=ConnectionState.CONNECTED,
            ))
            database.save_battery_rate_profile(
                device_id="legacy-device", endpoint_id="legacy-endpoint", direction="discharge",
                rate_per_hour=3.0, confidence="moderate trend", resolution_step=1,
                sample_count=12, last_observed_at=self.start, updated_at=self.start, reference_level=80,
            )
            database.close()
            first = self.start.isoformat()
            second = (self.start + timedelta(seconds=30)).isoformat()
            third = (self.start + timedelta(minutes=1)).isoformat()
            fourth = (self.start + timedelta(minutes=1, seconds=30)).isoformat()
            # Start from an actual v1.0.6-style schema: no reference_level
            # column exists on legacy rate profiles.
            with closing(sqlite3.connect(path)) as raw, raw:
                raw.execute("ALTER TABLE battery_rate_profiles DROP COLUMN reference_level")
                raw.execute("DROP INDEX IF EXISTS idx_usage_segments_time")
                raw.execute("DROP TABLE usage_segments")
                raw.execute(
                    "CREATE TABLE usage_segments ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "state TEXT NOT NULL CHECK(state IN ('active','idle','locked','screen_off','sleep')), "
                    "started_at TEXT NOT NULL, ended_at TEXT, last_seen_at TEXT NOT NULL, "
                    "CHECK(ended_at IS NULL OR ended_at >= started_at))"
                )
                raw.executemany(
                    "INSERT INTO usage_segments(state,started_at,ended_at,last_seen_at) VALUES (?,?,?,?)",
                    [("locked", first, second, second), ("screen_off", third, fourth, fourth)],
                )
                raw.execute("PRAGMA user_version=7")
                raw.commit()
            migrated = BatteryDatabase(path)
            try:
                rows = migrated.usage_segments(self.start, self.start + timedelta(minutes=2))
                self.assertEqual([row["state"] for row in rows], ["idle", "idle"])
                self.assertEqual([row["duration_seconds"] for row in rows], [30.0, 30.0])
                with closing(sqlite3.connect(path)) as raw, raw:
                    self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 8)
                    state_sql = raw.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name='usage_segments'"
                    ).fetchone()[0]
                    self.assertIn("'active','idle','sleep'", state_sql)
                    profile_columns = {row[1] for row in raw.execute("PRAGMA table_info(battery_rate_profiles)")}
                    self.assertIn("reference_level", profile_columns)
                legacy_profile = migrated.battery_rate_profile(
                    "legacy-device", "legacy-endpoint", "discharge",
                )
                self.assertIsNotNone(legacy_profile)
                # v1.0.6 stored no reference level; zero marks it as legacy and
                # prevents an unqualified profile from being reused for an ETA.
                self.assertEqual(legacy_profile["reference_level"], 0)
            finally:
                migrated.close()
            # A freshly migrated v8 database must reopen normally; the schema
            # guard must not mistake the new version for a downgrade.
            reopened = BatteryDatabase(path)
            try:
                self.assertEqual(reopened.diagnostics()["schema_version"], 8)
                rows = reopened.usage_segments(self.start, self.start + timedelta(minutes=2))
                self.assertEqual([row["state"] for row in rows], ["idle", "idle"])
            finally:
                reopened.close()

    def test_v7_migration_rolls_back_completely_if_usage_rebuild_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage-v7-rollback.db"
            database = BatteryDatabase(path)
            database.close()
            first = self.start.isoformat()
            second = (self.start + timedelta(seconds=30)).isoformat()
            with closing(sqlite3.connect(path)) as raw, raw:
                raw.execute("ALTER TABLE battery_rate_profiles DROP COLUMN reference_level")
                raw.execute("DROP INDEX IF EXISTS idx_usage_segments_time")
                raw.execute("DROP TABLE usage_segments")
                # Simulate a malformed legacy DB whose old table permits a value
                # that the v8 CHECK constraint intentionally rejects.
                raw.execute(
                    "CREATE TABLE usage_segments ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, state TEXT NOT NULL, "
                    "started_at TEXT NOT NULL, ended_at TEXT, last_seen_at TEXT NOT NULL)"
                )
                raw.execute(
                    "INSERT INTO usage_segments(state,started_at,ended_at,last_seen_at) "
                    "VALUES ('unexpected',?,?,?)", (first, second, second),
                )
                raw.execute("PRAGMA user_version=7")
                raw.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                BatteryDatabase(path)
            # The reference-level addition and table rename/rebuild must all be
            # rolled back; a subsequent start can retry against the intact v7 DB.
            with closing(sqlite3.connect(path)) as raw, raw:
                self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 7)
                tables = {row[0] for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
                self.assertIn("usage_segments", tables)
                self.assertNotIn("usage_segments_v7", tables)
                columns = {row[1] for row in raw.execute("PRAGMA table_info(battery_rate_profiles)")}
                self.assertNotIn("reference_level", columns)
                self.assertEqual(raw.execute("SELECT state FROM usage_segments").fetchone()[0], "unexpected")

    def test_usage_intervals_are_not_in_support_table_counts(self):
        self.database.record_usage_state("active", self.start)
        counts = self.database.diagnostics()["table_counts"]
        self.assertNotIn("usage_segments", counts)
        self.assertNotIn("usage_segments", counts.keys())

    def test_v6_database_migration_preserves_existing_usage_and_adds_new_states(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage-v6.db"
            database = BatteryDatabase(path)
            database.close()
            first = self.start.isoformat()
            second = (self.start + timedelta(minutes=1)).isoformat()
            with closing(sqlite3.connect(path)) as raw, raw:
                raw.execute("DROP INDEX IF EXISTS idx_usage_segments_time")
                raw.execute("DROP TABLE usage_segments")
                raw.execute(
                    "CREATE TABLE usage_segments ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "state TEXT NOT NULL CHECK(state IN ('active','idle')), "
                    "started_at TEXT NOT NULL, ended_at TEXT, last_seen_at TEXT NOT NULL, "
                    "CHECK(ended_at IS NULL OR ended_at >= started_at))"
                )
                raw.execute(
                    "INSERT INTO usage_segments(state,started_at,ended_at,last_seen_at) "
                    "VALUES ('active',?,?,?)", (first, second, second),
                )
                raw.execute("PRAGMA user_version=6")
                raw.commit()

            migrated = BatteryDatabase(path)
            try:
                rows = migrated.usage_segments(
                    self.start - timedelta(minutes=1), self.start + timedelta(minutes=5),
                )
                self.assertEqual([row["state"] for row in rows], ["active"])
                self.assertEqual(rows[0]["duration_seconds"], 60.0)
                migrated.record_usage_state("sleep", self.start + timedelta(minutes=2))
                with closing(sqlite3.connect(path)) as raw, raw:
                    self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], 8)
                    self.assertEqual(raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            finally:
                migrated.close()


    def test_low_state_charge_profile_reuses_speed_but_not_time_to_full(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "charge-profile.db")
            device_id, endpoint_id = "test-device", "test-endpoint"
            database.save_device(Device(id=device_id, name="Test device", kind=DeviceKind.HEADSET))
            database.save_endpoint(DeviceEndpoint(
                id=endpoint_id, device_id=device_id,
                connection_type=ConnectionType.BLUETOOTH, hardware_id="test-hardware",
                connection_state=ConnectionState.CONNECTED,
            ))
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            samples = tuple(SimpleNamespace(
                observed_at=start + timedelta(minutes=index * 5),
                level=65 + index, charging_state="charging", endpoint_id=endpoint_id,
                quality="reported",
            ) for index in range(2))
            database.save_battery_rate_profile(
                device_id=device_id, endpoint_id=endpoint_id, direction="charge",
                rate_per_hour=6.0, confidence="moderate trend", resolution_step=1,
                sample_count=12, last_observed_at=samples[-1].observed_at,
                updated_at=samples[-1].observed_at, reference_level=66,
            )
            result = calibrate_and_record_estimate(
                database, device_id,
                {"rate_direction":"charge", "rate_per_hour":None,
                 "charge_target_percent":100, "estimate_confidence":"insufficient data",
                 "charge_eta_ready":False, "hours_to_full":None},
                samples, now=samples[-1].observed_at + timedelta(minutes=1),
            )
            self.assertEqual(result["rate_per_hour"], 6.0)
            self.assertEqual(result["estimate_confidence"], "learned estimate")
            self.assertIsNone(result["hours_to_full"])
            self.assertFalse(result["charge_eta_ready"])
            database.close()


class UsageTrackerTests(unittest.TestCase):
    def test_last_input_tick_math_handles_32_bit_wrap(self):
        # 32 ms elapsed while the 32-bit GetLastInputInfo clock wraps.
        self.assertAlmostEqual(UsageTracker._input_idle_seconds(0x1_0000_0010, 0xFFFFFFF0), 0.032)

    def test_ambiguous_future_input_tick_is_not_misclassified_as_long_idle(self):
        # A small out-of-order/future GetLastInputInfo timestamp becomes a
        # nearly 49.7-day delta under modular arithmetic; treat it as unknown.
        self.assertIsNone(UsageTracker._input_idle_seconds(10_000, 10_100))

    def test_unavailable_input_clock_closes_the_previous_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "input-gap.db")
            tracker = UsageTracker(database, AppSettings(usage_tracking_enabled=True))
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 0.0
            tracker._session_locked = lambda: False
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            self.assertEqual(tracker.sample(start), "active")
            tracker._last_input_age_seconds = lambda: None
            self.assertIsNone(tracker.sample(start + timedelta(seconds=20)))
            rows = database.usage_segments(start, start + timedelta(minutes=1))
            self.assertEqual(len(rows), 0)  # A zero-length last sample is not a Usage interval.
            self.assertEqual(tracker.diagnostics()["last_sample_reason"], "input_timestamp_unavailable")
            tracker.close()
            database.close()

    def test_windows_media_dependency_pins_pywinrt_epoch_and_runtime(self):
        requirements = (ROOT / "build" / "requirements-windows.txt").read_text(encoding="utf-8")
        self.assertIn("winrt-runtime==4.2.1", requirements)
        self.assertIn("winrt-Windows.Media.Control==4!10.0.28000.2957", requirements)
        self.assertIn("winrt-Windows.Foundation==4!10.0.28000.2957", requirements)
        self.assertIn("winrt-Windows.Foundation.Collections==4!10.0.28000.2957", requirements)
        self.assertIn("winrt-Windows.Storage.Streams==4!10.0.28000.2957", requirements)
        self.assertNotIn("winrt-Windows.Media.Control>=4.0,<5", requirements)
        builder = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("pip check", builder)
        self.assertIn("4!10.0.28000.2957", builder)
        self.assertIn("Windows SMTC dependency is unavailable", builder)

    def test_media_api_failure_reason_remains_available_in_support_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "media-diagnostics.db")
            tracker = UsageTracker(database, AppSettings(usage_tracking_enabled=True))
            failure = ModuleNotFoundError("private environment detail", name="winrt.windows.media.control")
            tracker._set_media_status(False, False, error=failure)
            # Retry cooldown polling must not erase the last useful failure reason.
            tracker._set_media_status(False, False)
            diagnostics = tracker.diagnostics()
            self.assertFalse(diagnostics["media_api_available"])
            self.assertEqual(
                diagnostics["media_api_error"],
                "module unavailable: winrt.windows.media.control",
            )
            tracker._set_media_status(False, True)
            self.assertIsNone(tracker.diagnostics()["media_api_error"])
            tracker.close()
            database.close()

    def test_media_playback_counts_as_active_without_recent_input(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "pbm.db")
            settings = AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5)
            tracker = UsageTracker(database, settings)
            # Simulate the Windows APIs so the state classifier can be exercised on non-Windows CI.
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._session_locked = lambda: False
            tracker._display_state = "on"
            tracker._media_playing = True
            tracker._media_checked = True
            tracker._media_available = True
            now = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            self.assertEqual(tracker.sample(now), "active")

            tracker._media_playing = False
            self.assertEqual(tracker.sample(now + timedelta(seconds=10)), "idle")
            tracker.close()
            database.close()

    def test_media_api_unavailable_does_not_block_idle_classification(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "idle-status.db")
            tracker = UsageTracker(database, AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5))
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._session_locked = lambda: False
            tracker._display_state = "on"
            now = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)

            # SMTC is optional positive evidence. An unavailable, unchecked or
            # empty media session list must not prevent the five-minute idle rule.
            self.assertEqual(tracker.sample(now), "idle")
            self.assertEqual(tracker.diagnostics()["last_sample_reason"], "input_idle_threshold_reached")
            tracker._set_media_status(False, False)
            self.assertEqual(tracker.sample(now + timedelta(seconds=10)), "idle")
            self.assertEqual(tracker.diagnostics()["last_sample_state"], "idle")
            self.assertEqual(tracker.diagnostics()["sample_count"], 2)
            tracker.close()
            database.close()

    def test_wts_lock_state_is_used_when_input_desktop_query_is_temporarily_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "wts-lock.db")
            tracker = UsageTracker(database, AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5))
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._session_locked = lambda: None
            tracker._media_checked = True
            tracker._media_available = True
            tracker._display_state = "on"
            tracker._power_monitor = SimpleNamespace(
                session_notifications_available=True, stop=lambda **_kwargs: None,
            )
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)

            tracker._on_session_lock_state(True)
            self.assertEqual(tracker.sample(start), "idle")
            tracker._on_session_lock_state(False)
            self.assertEqual(tracker.sample(start + timedelta(seconds=10)), "idle")
            tracker.close()
            database.close()

    def test_recognized_media_after_resume_is_not_blocked_by_missing_display_broadcast(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "resume-media.db")
            tracker = UsageTracker(database, AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5))
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._session_locked = lambda: False
            tracker._media_checked = True
            tracker._media_available = True
            tracker._media_playing = True
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            tracker._on_sleep_start(start)
            tracker._on_sleep_end(start + timedelta(hours=1))
            # A positive SMTC playback signal is sufficient even if Windows
            # has not yet delivered the session-display notification.
            self.assertEqual(tracker.sample(start + timedelta(hours=1, seconds=10)), "active")
            tracker.close()
            database.close()

    def test_tracking_toggle_stops_collection_without_backfilling(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "pbm.db")
            settings = AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5)
            tracker = UsageTracker(database, settings)
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 0.0
            tracker._session_locked = lambda: False
            tracker._display_state = "on"
            tracker._media_checked = True
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            tracker.sample(start)
            settings.usage_tracking_enabled = False
            tracker.sample(start + timedelta(seconds=10))
            rows = database.usage_segments(start, start + timedelta(hours=1))
            self.assertEqual(rows, [])
            tracker.close()
            database.close()

    def test_locked_and_screen_off_are_normalized_to_idle_even_during_media_playback(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "usage-state.db")
            settings = AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5)
            tracker = UsageTracker(database, settings)
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._media_checked = True
            tracker._media_available = True
            tracker._media_playing = True
            tracker._session_locked = lambda: True
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            self.assertEqual(tracker.sample(start), "idle")

            tracker._session_locked = lambda: False
            tracker._display_state = "off"
            self.assertEqual(tracker.sample(start + timedelta(seconds=10)), "idle")

            tracker._display_state = "on"
            self.assertEqual(tracker.sample(start + timedelta(seconds=20)), "active")

            # Fresh input also counts as active while a screen-on broadcast is
            # still pending after the user wakes the display.
            tracker._media_playing = False
            tracker._last_input_age_seconds = lambda: 0.0
            self.assertEqual(tracker.sample(start + timedelta(seconds=30)), "active")
            tracker.close()
            database.close()

    def test_resume_records_sleep_then_resumes_as_idle_without_waiting_for_display_event(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "usage-resume.db")
            settings = AppSettings(usage_tracking_enabled=True, usage_idle_minutes=5)
            tracker = UsageTracker(database, settings)
            tracker._win32 = object()
            tracker.start = lambda: None
            tracker._last_input_age_seconds = lambda: 900.0
            tracker._session_locked = lambda: False
            tracker._media_checked = True
            tracker._media_available = True
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            tracker._on_sleep_start(start)
            tracker._on_sleep_end(start + timedelta(hours=2))
            self.assertEqual(tracker.sample(start + timedelta(hours=2, seconds=10)), "idle")
            tracker._on_display_state("on")
            self.assertEqual(tracker.sample(start + timedelta(hours=2, seconds=20)), "idle")
            self.assertEqual(tracker.sample(start + timedelta(hours=2, seconds=30)), "idle")
            rows = database.usage_segments(start, start + timedelta(hours=3))
            self.assertEqual([row["state"] for row in rows], ["sleep", "idle"])
            self.assertEqual(rows[0]["duration_seconds"], 7200.0)
            self.assertEqual(rows[1]["duration_seconds"], 20.0)
            tracker.close()
            database.close()


class LearnedBatteryRateProfileTests(unittest.TestCase):
    def test_recent_direction_profile_is_reused_during_sparse_live_readings(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "pbm.db")
            device_id, endpoint_id = "test-device", "test-endpoint"
            database.save_device(Device(id=device_id, name="Test device", kind=DeviceKind.EARBUDS))
            database.save_endpoint(DeviceEndpoint(
                id=endpoint_id, device_id=device_id,
                connection_type=ConnectionType.BLUETOOTH, hardware_id="test-hardware",
                connection_state=ConnectionState.CONNECTED,
            ))
            start = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
            samples = tuple(SimpleNamespace(
                observed_at=start + timedelta(minutes=index * 5),
                level=80 - index, charging_state="discharging", endpoint_id=endpoint_id,
                quality="reported",
            ) for index in range(2))
            database.save_battery_rate_profile(
                device_id=device_id, endpoint_id=endpoint_id, direction="discharge",
                rate_per_hour=3.5, confidence="moderate trend", resolution_step=1,
                sample_count=12, last_observed_at=samples[-1].observed_at,
                updated_at=samples[-1].observed_at, reference_level=79,
            )
            stats = history_statistics(samples)
            calibrated = calibrate_and_record_estimate(
                database, device_id, stats, samples,
                now=samples[-1].observed_at + timedelta(minutes=2), live_available=True,
            )
            self.assertEqual(calibrated["rate_direction"], "discharge")
            self.assertAlmostEqual(calibrated["rate_per_hour"], 3.5)
            self.assertTrue(calibrated.get("rate_profile_reused"))
            self.assertTrue(calibrated["metrics_available"])

            offline = calibrate_and_record_estimate(
                database, device_id, stats, samples,
                now=samples[-1].observed_at + timedelta(minutes=2), live_available=False,
            )
            self.assertFalse(offline["metrics_available"])

            unknown_samples = tuple(SimpleNamespace(
                observed_at=start + timedelta(minutes=index * 5),
                level=80 - index, charging_state="unknown", endpoint_id=endpoint_id,
                quality="reported",
            ) for index in range(2))
            unknown_stats = history_statistics(unknown_samples)
            unknown_result = calibrate_and_record_estimate(
                database, device_id, unknown_stats, unknown_samples,
                now=unknown_samples[-1].observed_at + timedelta(minutes=2), live_available=True,
            )
            self.assertIsNone(unknown_result.get("rate_per_hour"))
            database.close()


class _UsageUIApp:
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


class UsagePageUiTests(unittest.TestCase):
    def test_usage_page_exposes_four_periods_and_two_summary_metrics(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "usage-ui.db")
            now = datetime.now(timezone.utc)
            database.record_usage_state("active", now - timedelta(seconds=120))
            database.record_usage_state("idle", now - timedelta(seconds=60))
            database.record_usage_state("idle", now - timedelta(seconds=10))
            panel = None
            try:
                root.geometry("1100x760")
                panel = DashboardPanel(_UsageUIApp(database), root)
                panel.show_page("usage")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    root.update()
                    if hasattr(panel, "usage_metric_labels"):
                        break
                    time.sleep(0.01)
                root.update_idletasks()
                self.assertEqual(panel.active_page, "usage")
                self.assertEqual(set(panel.usage_metric_labels), {"active", "idle"})
                self.assertEqual(set(panel.usage_period_buttons), {"day", "week", "month", "year"})
                self.assertEqual(len(panel.usage_metric_cards), 2)
                self.assertIn("usage", panel.nav_buttons)
                root.update()
                panel.refresh_usage_page(force=True)
                root.update_idletasks()
                chart = panel.usage_chart_canvas
                chart_text = [chart.itemcget(item, "text") for item in chart.find_all() if chart.type(item) == "text"]
                self.assertIn("Duration", chart_text)
                self.assertIn("15 min", chart_text)
                self.assertIn("60 min", chart_text)
                self.assertNotIn("Minutes per hour", chart_text)
                self.assertEqual(panel.usage_export_button.cget("text"), "↓  Export CSV")
                self.assertTrue(panel.usage_export_button.winfo_ismapped())
                axis_item = next(
                    item for item in chart.find_all()
                    if chart.type(item) == "text" and chart.itemcget(item, "text") == "Duration"
                )
                axis_box = chart.bbox(axis_item)
                tick_boxes = [
                    chart.bbox(item) for item in chart.find_all()
                    if chart.type(item) == "text" and chart.itemcget(item, "text") in {
                        "0 min", "15 min", "30 min", "45 min", "60 min"
                    }
                ]
                self.assertTrue(axis_box)
                self.assertTrue(tick_boxes)
                self.assertTrue(all(box is not None and axis_box[2] < box[0] for box in tick_boxes))
                bounds = panel._usage_plot_bounds
                self.assertIsNotNone(bounds)
                left, top, right, bottom = bounds
                panel._usage_chart_pointer(SimpleNamespace(x=int((left + right) / 2), y=int((top + bottom) / 2)))
                tooltip_items = chart.find_withtag("usage_tooltip")
                self.assertTrue(tooltip_items)
                tooltip_text = "\n".join(
                    chart.itemcget(item, "text") for item in tooltip_items if chart.type(item) == "text"
                )
                for detail in ("Active:", "Idle:", "Sleep:", "Coverage:"):
                    self.assertIn(detail, tooltip_text)
                self.assertNotIn("Untracked:", tooltip_text)

                panel.set_usage_period("year")
                root.update_idletasks()
                year_text = [chart.itemcget(item, "text") for item in chart.find_all() if chart.type(item) == "text"]
                self.assertIn("Duration", year_text)
                self.assertIn("24 h", year_text)
            finally:
                try:
                    if panel is not None:
                        panel.destroy()
                except Exception:
                    pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()

    def test_usage_export_writes_selected_buckets_and_coverage_to_csv(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "usage-export.db")
            panel = None
            try:
                root.geometry("1000x700")
                panel = DashboardPanel(_UsageUIApp(database), root)
                panel.show_page("usage")
                root.update_idletasks()
                started = datetime(2026, 12, 12, 9, tzinfo=timezone.utc).astimezone()
                ended = started + timedelta(minutes=4)
                panel._usage_period = "day"
                panel._usage_bucket_labels = ["09"]
                panel._usage_bucket_bounds = [(started, ended)]
                panel._usage_bucket_seconds = [{
                    "elapsed": 240.0, "active": 60.0, "idle": 120.0,
                    "sleep": 30.0, "coverage_gap": 30.0, "coverage": 0.875,
                }]
                target = Path(directory) / "usage.csv"
                with patch("peripheral_battery_manager.ui.dashboard.filedialog.asksaveasfilename", return_value=str(target)):
                    panel.export_usage()
                with target.open("r", encoding="utf-8-sig", newline="") as handle:
                    rows = list(csv.DictReader(handle))
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["bucket"], "09")
                self.assertEqual(rows[0]["active_minutes"], "1.0")
                self.assertEqual(rows[0]["recorded_minutes"], "3.5")
                self.assertEqual(rows[0]["coverage_percent"], "87.5")
                self.assertEqual(rows[0]["coverage_gap_minutes"], "0.5")
                self.assertEqual(rows[1]["bucket"], "TOTAL")
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()


if __name__ == "__main__":
    unittest.main()
