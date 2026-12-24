from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from peripheral_battery_manager.ui.dashboard import (
    aggregate_history_chart_buckets, downsample_history_segments, history_chart_time_domain,
    history_chart_bucket_granularity, history_chart_y_axis_layout,
)
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint, DeviceKind,
)
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.services.windows_system_battery import normalize_power_status
import tempfile


class HistoryScalingTests(unittest.TestCase):
    def test_history_y_axis_gutter_scales_to_large_windows_fonts_without_overlap(self):
        # Simulate the font metrics seen on high-DPI Windows displays. The
        # rotated title, percentage ticks and plot must each have their own lane.
        for title_width, tick_width in ((18, 34), (24, 52), (31, 68), (38, 82)):
            title_center, tick_right, plot_left = history_chart_y_axis_layout(
                title_width, tick_width,
            )
            title_right = title_center + title_width / 2
            tick_left = tick_right - tick_width
            self.assertGreaterEqual(tick_left - title_right, 9)
            self.assertGreaterEqual(plot_left - tick_right, 10)

    def test_long_history_uses_full_selected_period_even_when_data_is_recent(self):
        now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc).timestamp()
        for hours in (720, 8760):
            start, end = history_chart_time_domain(now, hours)
            self.assertAlmostEqual(end - start, hours * 3600.0)
            self.assertAlmostEqual(end, now)

    def test_sparse_long_history_fits_available_dates_and_uses_daily_detail(self):
        now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc).timestamp()
        oldest = datetime(2026, 11, 25, 8, tzinfo=timezone.utc).timestamp()
        start, end = history_chart_time_domain(
            now, 8760, now, oldest, fit_sparse_history=True,
        )
        self.assertLess(end - start, 30 * 86400)
        self.assertLess(start, oldest)
        self.assertEqual(history_chart_bucket_granularity(8760, oldest, now), "day")
        self.assertEqual(
            history_chart_bucket_granularity(8760, now - 100 * 86400, now), "month",
        )
        samples = [
            SimpleNamespace(observed_at=datetime(2026, 12, day, 8, tzinfo=timezone.utc), level=80-day)
            for day in (8, 9, 10, 11, 12)
        ]
        buckets = aggregate_history_chart_buckets(
            samples, 8760, start, end, granularity="day",
        )
        populated = [bucket for bucket in buckets if bucket["count"]]
        self.assertGreaterEqual(len(populated), 4)
        self.assertEqual(populated[0]["label"], "08 Dec")

    def test_long_history_buckets_keep_empty_periods_and_real_ranges(self):
        now = datetime(2026, 12, 12, 12, tzinfo=timezone.utc).timestamp()
        start, end = history_chart_time_domain(now, 8760)
        samples = [
            SimpleNamespace(observed_at=datetime(2026, 11, 25, 8, tzinfo=timezone.utc), level=82),
            SimpleNamespace(observed_at=datetime(2026, 11, 25, 12, tzinfo=timezone.utc), level=74),
            SimpleNamespace(observed_at=datetime(2026, 12, 10, 8, tzinfo=timezone.utc), level=68),
            SimpleNamespace(observed_at=datetime(2026, 12, 10, 12, tzinfo=timezone.utc), level=61),
        ]
        buckets = aggregate_history_chart_buckets(samples, 8760, start, end)
        populated = [bucket for bucket in buckets if bucket["count"]]
        self.assertGreaterEqual(len(buckets), 12)
        self.assertEqual(len(populated), 2)
        november = next(bucket for bucket in populated if bucket["label"] == "Nov 2026")
        december = next(bucket for bucket in populated if bucket["label"] == "Dec 2026")
        self.assertEqual((november["minimum"], november["maximum"], november["count"]), (74, 82, 2))
        self.assertEqual((december["minimum"], december["maximum"], december["count"]), (61, 68, 2))
        self.assertTrue(all(bucket["inspection"] is None for bucket in buckets if not bucket["count"]))

        month_start, month_end = history_chart_time_domain(now, 720)
        daily = aggregate_history_chart_buckets(samples, 720, month_start, month_end)
        self.assertGreaterEqual(len(daily), 30)
        self.assertEqual(sum(bool(bucket["count"]) for bucket in daily), 2)

    def test_downsampling_keeps_endpoints_and_respects_budget(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        samples = [
            SimpleNamespace(
                observed_at=start + timedelta(minutes=5 * i),
                endpoint_id="endpoint-a", level=100 - (i % 80),
            )
            for i in range(5000)
        ]
        segments = downsample_history_segments(samples, maximum=320)
        plotted = [sample for segment in segments for sample in segment]
        self.assertLessEqual(len(plotted), 320)
        self.assertEqual(plotted[0], samples[0])
        self.assertEqual(plotted[-1], samples[-1])

    def test_database_windowed_history_preserves_full_range_and_battery_extrema(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "windowed-history.db")
            device = Device(id="windowed-device", name="Windowed Device", kind=DeviceKind.MOUSE)
            endpoint = DeviceEndpoint(
                id="windowed-endpoint", device_id=device.id,
                connection_type=ConnectionType.BLUETOOTH, hardware_id="test-id",
                connection_state=ConnectionState.CONNECTED,
            )
            database.save_device(device)
            database.save_endpoint(endpoint)
            start = datetime(2025, 12, 1, tzinfo=timezone.utc)
            for index in range(1000):
                level = 10 if index == 500 else (100 if index % 17 == 0 else 80 - (index % 60))
                database.record_observation(BatteryObservation(
                    device_id=device.id, endpoint_id=endpoint.id, level=level,
                    charging_state=ChargingState.DISCHARGING, source="test",
                    quality=BatteryQuality.REPORTED,
                    observed_at=start + timedelta(hours=8 * index), raw_value=level, raw_max=100,
                ))
            rows = database.history_windowed(
                device.id, start, start + timedelta(hours=8 * 999), maximum=200,
            )
            self.assertLessEqual(len(rows), 205)
            self.assertEqual(rows[0].observed_at, start)
            self.assertEqual(rows[-1].observed_at, start + timedelta(hours=8 * 999))
            self.assertIn(10, [row.level for row in rows])
            self.assertIn(100, [row.level for row in rows])
            database.close()

    def test_system_battery_windowed_history_preserves_full_year_range(self):
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "system-windowed.db")
            start = datetime(2025, 12, 1, tzinfo=timezone.utc)
            for index in range(1200):
                level = 17 if index == 600 else (100 if index % 29 == 0 else 80 - (index % 55))
                reading = normalize_power_status(
                    0, 0x01, level, 5400,
                    observed_at=start + timedelta(hours=6 * index),
                )
                database.record_system_battery_sample(reading)
            rows = database.system_battery_history_windowed(
                start, start + timedelta(hours=6 * 1199), maximum=200,
            )
            self.assertGreater(len(rows), 0)
            self.assertLessEqual(len(rows), 205)
            self.assertEqual(rows[0].observed_at, start)
            self.assertEqual(rows[-1].observed_at, start + timedelta(hours=6 * 1199))
            self.assertIn(17, [row.level for row in rows])
            self.assertIn(100, [row.level for row in rows])
            database.close()

    def test_endpoint_change_is_never_bridged(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        samples = [
            SimpleNamespace(observed_at=start, endpoint_id="a", level=80),
            SimpleNamespace(observed_at=start + timedelta(minutes=5), endpoint_id="b", level=75),
        ]
        segments = downsample_history_segments(samples, maximum=320)
        self.assertEqual(len(segments), 2)

    def test_history_queries_are_bounded_and_run_in_worker_threads(self):
        source = Path(__file__).parents[1] / "peripheral_battery_manager" / "ui" / "dashboard.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        methods = {
            node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for method_name, expected_limits in (
            ("_render_history", {"history": 12000, "list_events": 5000}),
            ("_load_device_detail_history", {"history": 12000, "list_events": 5000}),
        ):
            method = methods[method_name]
            calls = {
                node.func.attr: node for node in ast.walk(method)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            }
            for function_name, expected in expected_limits.items():
                self.assertIn(function_name, calls)
                limit = next(
                    keyword.value.value for keyword in calls[function_name].keywords
                    if keyword.arg == "limit" and isinstance(keyword.value, ast.Constant)
                )
                self.assertEqual(limit, expected)
            self.assertTrue(any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_start_background_ui_task"
                for node in ast.walk(method)
            ))
            self.assertNotIn("root.after(0, apply_result)", ast.unparse(method))
        worker_dispatch = methods["_start_background_ui_task"]
        self.assertTrue(any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Thread"
            for node in ast.walk(worker_dispatch)
        ))
        self.assertTrue(any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "after"
            for node in ast.walk(methods["_schedule_background_ui_poll"])
        ))


if __name__ == "__main__":
    unittest.main()
