from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.battery_estimation import estimate_battery_rate
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint, DeviceKind,
)
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import (
    DashboardPanel, calibrate_and_record_estimate, estimate_metric_display, history_statistics,
)
from peripheral_battery_manager.services.charging_inference import rising_battery_indicates_charging


class AdaptiveBatteryRateTests(unittest.TestCase):
    @staticmethod
    def samples(levels, *, state="unknown", interval_minutes=15):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        return tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=interval_minutes * index),
                level=int(level), charging_state=state, endpoint_id="endpoint-a",
                quality="verified",
            )
            for index, level in enumerate(levels)
        )

    def test_coarse_ten_point_reporting_is_detected_without_fake_values(self):
        readings = self.samples([100, 90, 80, 70, 60])
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNotNone(result["rate_per_hour"])
        self.assertEqual(result["resolution_step"], 10)
        self.assertEqual([item.level for item in readings], [100, 90, 80, 70, 60])

    def test_five_point_reporting_is_detected(self):
        result = estimate_battery_rate(self.samples([100, 95, 90, 85, 80]), "discharge")
        self.assertIsNotNone(result["rate_per_hour"])
        self.assertEqual(result["resolution_step"], 5)

    def test_charging_rate_uses_increasing_readings(self):
        stats = history_statistics(self.samples([50, 55, 60, 65, 70, 75, 80, 85], state="charging"))
        self.assertEqual(stats["rate_direction"], "charge")
        self.assertIsNotNone(stats["charge_per_hour"])
        self.assertIsNone(stats["hours_to_full"])  # rate is useful; ETA waits for target-band data
        self.assertIsNone(stats["drain_per_hour"])
        self.assertIsNone(stats["hours_remaining"])

    def test_unknown_charging_state_can_infer_sustained_charge(self):
        stats = history_statistics(self.samples([50, 55, 60, 65, 70, 75, 80, 85], state="unknown"))
        self.assertEqual(stats["rate_direction"], "charge")
        self.assertTrue(stats["charging_inferred"])
        self.assertIsNotNone(stats["charge_per_hour"])
        self.assertIsNone(stats["hours_to_full"])  # no near-target evidence

    def test_full_state_does_not_show_time_to_full_or_discharge_eta(self):
        readings = list(self.samples([50, 60, 70, 80, 90], state="charging"))
        readings[-1] = SimpleNamespace(
            observed_at=readings[-1].observed_at, level=90, charging_state="full",
            endpoint_id="endpoint-a", quality="verified",
        )
        stats = history_statistics(readings)
        self.assertEqual(stats["rate_direction"], "full")
        self.assertEqual(stats["battery_state"], "full")
        self.assertIsNone(stats["rate_per_hour"])
        self.assertIsNone(stats["hours_to_full"])
        self.assertIsNone(stats["hours_remaining"])

    def test_one_large_jump_is_not_enough_to_estimate(self):
        result = estimate_battery_rate(self.samples([100, 90, 90, 90, 90]), "discharge")
        self.assertIsNone(result["rate_per_hour"])
        self.assertEqual(result["confidence"], "insufficient data")

    def test_three_readings_over_ten_minutes_do_not_produce_an_eta_rate(self):
        readings = self.samples([90, 89, 88], interval_minutes=5)
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNone(result["rate_per_hour"])
        self.assertEqual(result["confidence"], "insufficient data")

    def test_minimum_sustained_trend_can_show_rate_but_not_eta(self):
        readings = self.samples([90, 89, 88, 87, 86], interval_minutes=10)
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNotNone(result["rate_per_hour"])
        self.assertEqual(result["sample_count"], 5)
        self.assertEqual(result["span_minutes"], 40.0)
        self.assertEqual(result["confidence"], "early estimate")
        stats = history_statistics(readings)
        self.assertIsNone(stats["hours_remaining"])
        self.assertEqual(estimate_metric_display(stats)[1], "More readings needed")

    def test_quantized_ten_point_device_requires_two_transitions_and_time_span(self):
        too_short = estimate_battery_rate(self.samples([100, 90, 80], interval_minutes=10), "discharge")
        self.assertIsNone(too_short["rate_per_hour"])
        readings = self.samples([100, 90, 80, 70, 60], interval_minutes=10)
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNotNone(result["rate_per_hour"])
        self.assertEqual(result["resolution_step"], 10)
        self.assertEqual(result["net_change"], 30.0)  # robust edge medians, not raw endpoints

    def test_learned_coarse_resolution_does_not_allow_a_single_later_step(self):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        levels_and_minutes = ((100, -180), (90, -160), (80, -140), (80, -20), (70, -10), (70, 0))
        readings = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="discharging", endpoint_id="endpoint-a", quality="verified",
            )
            for level, minute in levels_and_minutes
        )
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNone(result["rate_per_hour"])  # one transition in the latest session is insufficient

    def test_resolution_learned_from_earlier_history_is_reused_for_new_session(self):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        previous = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="unknown", endpoint_id="endpoint-a", quality="verified",
            )
            for level, minute in ((100, 0), (90, 10), (80, 20))
        )
        current = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="unknown", endpoint_id="endpoint-a", quality="verified",
            )
            for level, minute in ((80, 180), (70, 195), (70, 210), (60, 225), (50, 240))
        )
        without_learning = estimate_battery_rate(current, "discharge")
        with_learning = estimate_battery_rate(
            current, "discharge", resolution_samples=previous + current,
        )
        self.assertIsNotNone(without_learning["rate_per_hour"])
        self.assertIsNotNone(with_learning["rate_per_hour"])
        self.assertEqual(with_learning["resolution_step"], 10)

    def test_history_uses_learned_coarse_resolution_after_sampling_gap(self):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        levels_and_minutes = ((100, 0), (90, 10), (80, 20),
                              (80, 180), (70, 195), (70, 210), (60, 225), (50, 240))
        readings = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="unknown", endpoint_id="endpoint-a", quality="verified",
            )
            for level, minute in levels_and_minutes
        )
        stats = history_statistics(readings)
        self.assertIsNotNone(stats["drain_per_hour"])
        self.assertEqual(stats["estimate_resolution_step"], 10)

    def test_early_estimator_rejects_opposing_or_too_fast_changes(self):
        opposing = estimate_battery_rate(self.samples([90, 88, 89], interval_minutes=10), "discharge")
        too_fast = estimate_battery_rate(self.samples([90, 89, 88], interval_minutes=2), "discharge")
        self.assertIsNone(opposing["rate_per_hour"])
        self.assertIsNone(too_fast["rate_per_hour"])

    def test_interleaved_endpoints_do_not_fragment_the_active_endpoint_history(self):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        readings = []
        for minute, level, endpoint in (
            (0, 90, "endpoint-a"),
            (5, 40, "endpoint-b"),
            (10, 89, "endpoint-a"),
            (15, 40, "endpoint-b"),
            (20, 88, "endpoint-a"),
            (25, 40, "endpoint-b"),
            (30, 87, "endpoint-a"),
        ):
            readings.append(SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="discharging", endpoint_id=endpoint, quality="verified",
            ))
        stats = history_statistics(readings)
        self.assertEqual(stats["rate_direction"], "discharge")
        self.assertIsNone(stats["drain_per_hour"])  # only four samples on the active endpoint
        self.assertEqual(stats["discharge_samples"], 4)

    def test_stale_discharge_flag_is_overridden_by_a_new_monotonic_charge_run(self):
        readings = list(self.samples([85, 84, 83, 84, 85, 86], state="discharging", interval_minutes=10))
        live_inferred = rising_battery_indicates_charging(
            readings, readings[-1], ConnectionState.CONNECTED, now=readings[-1].observed_at,
        )
        stats = history_statistics(readings)
        self.assertTrue(live_inferred)
        self.assertEqual(stats["rate_direction"], "charge")
        self.assertTrue(stats["charging_inferred"])
        self.assertIsNone(stats["charge_per_hour"])  # only three readings in the inferred charge run
        self.assertIsNone(stats["hours_to_full"])
        self.assertIsNone(stats["drain_per_hour"])
        self.assertIsNone(stats["hours_remaining"])

    def test_early_eta_has_only_one_approximation_marker(self):
        rate, eta = estimate_metric_display({
            "rate_direction": "discharge", "rate_per_hour": 2.0,
            "hours_remaining": 8.0, "estimate_confidence": "early estimate",
        })
        self.assertEqual(rate, "~2.0%/h")
        self.assertEqual(eta, "More readings needed")

    def test_full_state_replaces_existing_rate_field_with_battery_status(self):
        self.assertEqual(estimate_metric_display({"rate_direction": "full"}), ("Fully charged", "—"))

    def test_metric_titles_switch_only_the_two_existing_fields(self):
        class Label:
            def __init__(self):
                self.text = None
            def configure(self, *, text):
                self.text = text
        for direction, expected in (
            ("discharge", ("DRAIN RATE", "ESTIMATED TIME REMAINING")),
            ("charge", ("CHARGING SPEED", "TIME TO TARGET")),
            ("full", ("", "")),
        ):
            labels = {"drain": Label(), "runtime": Label()}
            DashboardPanel._set_estimate_metric_titles(
                object(), labels, {"rate_direction": direction},
            )
            self.assertEqual((labels["drain"].text, labels["runtime"].text), expected)

    def test_estimator_rejects_invalid_direction(self):
        with self.assertRaises(ValueError):
            estimate_battery_rate(self.samples([100, 90, 80, 70, 60]), "flat")

    def test_estimator_never_bridges_a_long_sampling_gap(self):
        start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        readings = tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=minute), level=level,
                charging_state="discharging", endpoint_id="endpoint-a", quality="verified",
            )
            for minute, level in ((0, 90), (10, 89), (20, 88), (120, 87), (130, 86), (140, 85))
        )
        result = estimate_battery_rate(readings, "discharge")
        self.assertIsNone(result["rate_per_hour"])
        self.assertEqual(result["sample_count"], 3)


class BatteryEstimatePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "battery.db"
        self.database = BatteryDatabase(self.path)
        self.device_id = "test-earbuds"
        self.endpoint_id = "test-earbuds-bt"
        self.start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        self.database.save_device(Device(id=self.device_id, name="Test Earbuds", kind=DeviceKind.EARBUDS))
        self.database.save_endpoint(DeviceEndpoint(
            id=self.endpoint_id, device_id=self.device_id,
            connection_type=ConnectionType.BLUETOOTH, hardware_id="test-hardware",
            connection_state=ConnectionState.CONNECTED,
        ))

    def tearDown(self):
        self.database.close()
        self.temp.cleanup()

    def record(self, level, at):
        return self.database.record_observation(BatteryObservation(
            device_id=self.device_id, endpoint_id=self.endpoint_id, level=level,
            charging_state=ChargingState.UNKNOWN, source="test",
            quality=BatteryQuality.REPORTED, observed_at=at,
        ))

    def test_forecast_checkpoints_are_verified_with_real_samples_without_double_counting(self):
        self.record(90, self.start)
        estimate_id = self.database.record_battery_estimate(
            device_id=self.device_id, endpoint_id=self.endpoint_id, direction="discharge",
            observed_at=self.start, created_at=self.start, starting_level=90,
            rate_per_hour=6.0, estimated_minutes=900, confidence="moderate trend",
            resolution_step=1,
        )
        self.assertIsNotNone(estimate_id)

        # The 30-minute reading is equally late for the 15-minute checkpoint's
        # grace boundary and exactly on the 30-minute checkpoint. It must count once.
        self.record(87, self.start + timedelta(minutes=30))
        diagnostics = self.database.estimate_accuracy_diagnostics()
        self.assertEqual(diagnostics["evaluated"], 1)
        self.assertEqual(diagnostics["missed"], 1)

        self.record(84, self.start + timedelta(minutes=60))
        self.record(78, self.start + timedelta(minutes=120))
        diagnostics = self.database.estimate_accuracy_diagnostics()
        self.assertEqual(diagnostics["evaluated"], 3)
        self.assertEqual(diagnostics["by_direction"]["discharge"]["forecast_count"], 1)
        self.assertIsNotNone(diagnostics["by_direction"]["discharge"]["mean_absolute_error_pp"])

    def test_charging_forecast_is_checked_against_real_rising_samples(self):
        self.record(50, self.start)
        estimate_id = self.database.record_battery_estimate(
            device_id=self.device_id, endpoint_id=self.endpoint_id, direction="charge",
            observed_at=self.start, created_at=self.start, starting_level=50,
            rate_per_hour=6.0, estimated_minutes=600, confidence="moderate trend",
            resolution_step=1,
        )
        self.assertIsNotNone(estimate_id)
        self.record(53, self.start + timedelta(minutes=30))
        self.record(56, self.start + timedelta(minutes=60))
        self.record(62, self.start + timedelta(minutes=120))
        diagnostics = self.database.estimate_accuracy_diagnostics()
        self.assertEqual(diagnostics["by_direction"]["charge"]["forecast_count"], 1)
        self.assertIsNotNone(diagnostics["by_direction"]["charge"]["mean_absolute_error_pp"])

    def test_repeated_refresh_reuses_calibration_without_resetting_rate_or_requerying(self):
        class CalibratedDatabase:
            def __init__(self):
                self.calibration_calls = 0
                self.record_calls = 0
                self._pbm_estimate_tracking_cache = {}

            def estimate_rate_calibration(self, device_id, direction, endpoint_id=None):
                self.calibration_calls += 1
                return {
                    "factor": 1.1, "checkpoint_count": 9,
                    "forecast_count": 3, "calibrated": True,
                }

            def record_battery_estimate(self, **kwargs):
                self.record_calls += 1
                return 1

        database = CalibratedDatabase()
        samples = tuple(
            SimpleNamespace(
                observed_at=self.start + timedelta(minutes=15 * index),
                level=level, endpoint_id=self.endpoint_id, quality="verified",
            )
            for index, level in enumerate((90, 89, 88, 87, 86))
        )
        stats = {
            "rate_direction": "discharge", "rate_per_hour": 4.0,
            "estimate_current_level": 86, "estimate_confidence": "moderate trend",
            "estimate_resolution_step": 1,
        }
        first = calibrate_and_record_estimate(database, "device-a", stats, samples, now=samples[-1].observed_at + timedelta(minutes=1))
        second = calibrate_and_record_estimate(database, "device-a", stats, samples, now=samples[-1].observed_at + timedelta(minutes=2))
        self.assertAlmostEqual(first["rate_per_hour"], 4.4)
        self.assertAlmostEqual(second["rate_per_hour"], 4.4)
        self.assertTrue(second["rate_calibration"]["calibrated"])
        self.assertEqual(database.calibration_calls, 1)
        self.assertEqual(database.record_calls, 1)

    def test_history_loader_records_forecasts_from_existing_samples(self):
        samples = []
        for index, level in enumerate((100, 95, 90, 85, 80, 75, 70, 65)):
            observed_at = self.start + timedelta(minutes=15 * index)
            self.record(level, observed_at)
        samples = self.database.history(self.device_id, limit=20)
        stats = history_statistics(samples)
        self.assertEqual(stats["rate_direction"], "discharge")
        result = calibrate_and_record_estimate(
            self.database, self.device_id, stats, samples,
            now=samples[-1].observed_at + timedelta(minutes=2),
        )
        self.assertGreater(result["rate_per_hour"], 0)
        diagnostics = self.database.estimate_accuracy_diagnostics()
        self.assertEqual(diagnostics["predictions"], 1)
        self.assertGreater(diagnostics["pending"], 0)

    def test_estimate_recording_is_throttled_and_requires_matching_latest_sample(self):
        self.record(90, self.start)
        args = dict(
            device_id=self.device_id, endpoint_id=self.endpoint_id, direction="discharge",
            observed_at=self.start, starting_level=90, rate_per_hour=6.0,
            estimated_minutes=900, confidence="early estimate", resolution_step=1,
        )
        first = self.database.record_battery_estimate(**args, created_at=self.start)
        second = self.database.record_battery_estimate(
            **args, created_at=self.start + timedelta(minutes=10),
        )
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        stale = self.database.record_battery_estimate(
            **{**args, "starting_level": 89}, created_at=self.start + timedelta(minutes=40),
        )
        self.assertIsNone(stale)

    def test_calibration_waits_for_multiple_forecasts_and_uses_real_outcomes(self):
        starts = (
            (self.start, 90),
            (self.start + timedelta(hours=4), 76),
            (self.start + timedelta(hours=8), 62),
        )
        for forecast_at, starting_level in starts:
            self.record(starting_level, forecast_at)
            estimate_id = self.database.record_battery_estimate(
                device_id=self.device_id, endpoint_id=self.endpoint_id, direction="discharge",
                observed_at=forecast_at, created_at=forecast_at, starting_level=starting_level,
                rate_per_hour=6.0, estimated_minutes=600, confidence="moderate trend",
                resolution_step=1,
            )
            self.assertIsNotNone(estimate_id)
            self.record(starting_level - 4, forecast_at + timedelta(minutes=30))
            self.record(starting_level - 7, forecast_at + timedelta(minutes=60))
            self.record(starting_level - 14, forecast_at + timedelta(minutes=120))

        calibration = self.database.estimate_rate_calibration(self.device_id, "discharge")
        self.assertTrue(calibration["calibrated"])
        self.assertEqual(calibration["forecast_count"], 3)
        self.assertGreaterEqual(calibration["checkpoint_count"], 8)
        self.assertGreater(calibration["factor"], 1.0)
        self.assertLessEqual(calibration["factor"], 1.2)

    def test_calibration_is_isolated_per_endpoint(self):
        other_endpoint = "test-earbuds-2.4g"
        self.database.save_endpoint(DeviceEndpoint(
            id=other_endpoint, device_id=self.device_id,
            connection_type=ConnectionType.WIRELESS_2_4_GHZ, hardware_id="test-hardware-2.4g",
            connection_state=ConnectionState.CONNECTED,
        ))
        endpoint_ratios = ((self.endpoint_id, 1.4, 0), (other_endpoint, 0.6, 3))
        for endpoint_id, ratio, group_offset in endpoint_ratios:
            for forecast_index, starting_level in enumerate((90, 80, 70)):
                observed_at = self.start + timedelta(hours=group_offset + forecast_index)
                self.database.record_observation(BatteryObservation(
                    device_id=self.device_id, endpoint_id=endpoint_id, level=starting_level,
                    charging_state=ChargingState.DISCHARGING, source="test",
                    quality=BatteryQuality.REPORTED, observed_at=observed_at,
                ))
                estimate_id = self.database.record_battery_estimate(
                    device_id=self.device_id, endpoint_id=endpoint_id, direction="discharge",
                    observed_at=observed_at, created_at=observed_at, starting_level=starting_level,
                    rate_per_hour=6.0, estimated_minutes=150, confidence="moderate trend",
                    resolution_step=1,
                )
                self.assertIsNotNone(estimate_id)
                with self.database._connection() as db:
                    checks = db.execute(
                        "SELECT id,predicted_level,checkpoint_minutes FROM battery_estimate_checks "
                        "WHERE estimate_id=?", (estimate_id,),
                    ).fetchall()
                    for check in checks:
                        predicted_delta = starting_level - float(check["predicted_level"])
                        actual_delta = max(2, int(round(predicted_delta * ratio)))
                        actual_level = starting_level - actual_delta
                        actual_at = observed_at + timedelta(minutes=int(check["checkpoint_minutes"]))
                        db.execute(
                            "UPDATE battery_estimate_checks SET actual_level=?,actual_at=?,absolute_error=?,status='evaluated' WHERE id=?",
                            (actual_level, actual_at.isoformat(), abs(actual_level - float(check["predicted_level"])), int(check["id"])),
                        )
        first = self.database.estimate_rate_calibration(
            self.device_id, "discharge", endpoint_id=self.endpoint_id,
        )
        second = self.database.estimate_rate_calibration(
            self.device_id, "discharge", endpoint_id=other_endpoint,
        )
        combined = self.database.estimate_rate_calibration(self.device_id, "discharge")
        self.assertGreater(first["factor"], 1.0)
        self.assertLess(second["factor"], 1.0)
        self.assertAlmostEqual(combined["factor"], 1.0, delta=0.05)

    def test_calibrated_forecast_saves_the_unadjusted_profile_rate(self):
        class CapturingDatabase:
            def __init__(self):
                self._pbm_estimate_tracking_cache = {}
                self.profile_rate = None
                self.forecast_rate = None

            def estimate_rate_calibration(self, device_id, direction, endpoint_id=None):
                return {"factor": 1.1, "checkpoint_count": 9, "forecast_count": 3, "calibrated": True}

            def save_battery_rate_profile(self, **kwargs):
                self.profile_rate = kwargs["rate_per_hour"]

            def record_battery_estimate(self, **kwargs):
                self.forecast_rate = kwargs["rate_per_hour"]
                return 1

        samples = tuple(SimpleNamespace(
            observed_at=self.start + timedelta(minutes=10 * index),
            level=80 - index, charging_state="discharging", endpoint_id=self.endpoint_id,
            quality="verified",
        ) for index in range(12))
        stats = {
            "rate_direction": "discharge", "rate_per_hour": 6.0,
            "estimate_current_level": 69, "estimate_confidence": "moderate trend",
            "estimate_resolution_step": 1, "discharge_samples": 12,
            "discharge_span_minutes": 110.0, "estimate_net_change": -11.0,
        }
        database = CapturingDatabase()
        result = calibrate_and_record_estimate(
            database, self.device_id, stats, samples,
            now=samples[-1].observed_at + timedelta(minutes=1),
        )
        self.assertAlmostEqual(result["rate_per_hour"], 6.6)
        self.assertAlmostEqual(database.forecast_rate, 6.6)
        # Calibration applies at reuse time; it must not be baked into the
        # underlying stored profile and multiplied again on the next reuse.
        self.assertAlmostEqual(database.profile_rate, 6.0)

    def test_reused_profile_continues_to_collect_real_forecast_outcomes(self):
        class CapturingDatabase:
            def __init__(self):
                self._pbm_estimate_tracking_cache = {}
                self.forecasts = []
                self.saved_profiles = []

            def battery_rate_profile(self, device_id, endpoint_id, direction):
                return {
                    "confidence": "stronger trend", "sample_count": 18,
                    "reference_level": 75, "rate_per_hour": 4.0,
                    "resolution_step": 1,
                    "last_observed_at": self.start,
                }

            def estimate_rate_calibration(self, device_id, direction, endpoint_id=None):
                return {"factor": 1.0, "checkpoint_count": 0, "forecast_count": 0, "calibrated": False}

            def save_battery_rate_profile(self, **kwargs):
                self.saved_profiles.append(kwargs)

            def record_battery_estimate(self, **kwargs):
                self.forecasts.append(kwargs)
                return 1

        samples = tuple(SimpleNamespace(
            observed_at=self.start + timedelta(minutes=5 * index),
            level=75 - index, charging_state="discharging", endpoint_id=self.endpoint_id,
            quality="reported",
        ) for index in range(2))
        stats = {
            "rate_direction": "discharge", "rate_per_hour": None,
            "estimate_current_level": 74, "estimate_confidence": "insufficient data",
            "estimate_resolution_step": 1, "discharge_samples": 0,
            "discharge_span_minutes": 0.0, "estimate_net_change": 0.0,
            "charging_inferred": False,
        }
        database = CapturingDatabase()
        database.start = self.start - timedelta(hours=1)
        result = calibrate_and_record_estimate(
            database, self.device_id, stats, samples,
            now=samples[-1].observed_at + timedelta(minutes=1),
        )
        self.assertTrue(result.get("rate_profile_reused"))
        self.assertEqual(result["estimate_confidence"], "learned estimate")
        self.assertEqual(len(database.forecasts), 1)
        self.assertEqual(database.forecasts[0]["confidence"], "learned estimate")
        self.assertEqual(database.saved_profiles, [])

    def test_schema_three_migration_preserves_existing_device_and_samples(self):
        self.record(77, self.start)
        self.database.close()
        raw = sqlite3.connect(self.path)
        try:
            raw.execute("DROP TABLE IF EXISTS battery_estimate_checks")
            raw.execute("DROP TABLE IF EXISTS battery_estimates")
            raw.execute("PRAGMA user_version = 3")
            raw.commit()
        finally:
            raw.close()
        migrated = BatteryDatabase(self.path)
        try:
            self.assertEqual(migrated.diagnostics()["schema_version"], 8)
            self.assertEqual(migrated.get_device(self.device_id).name, "Test Earbuds")
            history = migrated.history(self.device_id, limit=10)
            self.assertEqual([sample.level for sample in history], [77])
            self.assertEqual(migrated.diagnostics()["table_counts"]["battery_estimates"], 0)
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
