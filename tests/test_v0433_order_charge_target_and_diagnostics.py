from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.models import ConnectionState
from peripheral_battery_manager.performance import ProcessPerformanceSampler
from peripheral_battery_manager.services.battery_history_insights import infer_system_charge_target
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel, history_statistics, estimate_metric_display
from peripheral_battery_manager.ui.device_preferences import connected_first_dashboard_snapshots
from peripheral_battery_manager.ui.tray_app import TrayApplication


class DashboardOrderTests(unittest.TestCase):
    def test_connected_first_is_stable_and_respects_user_order_inside_each_group(self):
        states = [
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTED,
            ConnectionState.CONNECTED,
            ConnectionState.UNKNOWN,
            ConnectionState.DISCONNECTED,
        ]
        snapshots = tuple(SimpleNamespace(connection_state=state, device=SimpleNamespace(id=str(index)))
                          for index, state in enumerate(states))
        result = connected_first_dashboard_snapshots(snapshots)
        self.assertEqual([item.device.id for item in result], ["1", "2", "0", "3", "4"])

    def test_dashboard_base_order_is_partitioned_after_visibility_filter(self):
        original = tuple(
            SimpleNamespace(
                connection_state=state,
                within_display_retention=True,
                device=SimpleNamespace(hidden=False, id=str(index)),
            )
            for index, state in enumerate((
                ConnectionState.DISCONNECTED, ConnectionState.CONNECTED,
                ConnectionState.UNKNOWN, ConnectionState.CONNECTED,
            ))
        )
        panel = SimpleNamespace(
            snapshots=original,
            app=SimpleNamespace(settings=AppSettings(show_offline_devices=True)),
            _displayable_snapshots=lambda: original,
        )
        result = DashboardPanel._dashboard_base_snapshots(panel)
        self.assertEqual([x.device.id for x in result], ["1", "3", "0", "2"])


class SystemChargeTargetTests(unittest.TestCase):
    @staticmethod
    def _sample(identifier, at, level, state, ac=1):
        return SimpleNamespace(
            id=identifier, observed_at=at, level=level,
            charging_state=state, ac_line_status=ac, battery_flag=0,
        )

    def _three_80_percent_sessions(self):
        start = datetime(2026, 11, 1, tzinfo=timezone.utc)
        rows = []
        identifier = 1
        for day in range(3):
            base = start + timedelta(days=day)
            rows.extend((
                self._sample(identifier, base, 40, "charging"),
                self._sample(identifier + 1, base + timedelta(minutes=15), 55, "charging"),
                self._sample(identifier + 2, base + timedelta(minutes=30), 72, "charging"),
                self._sample(identifier + 3, base + timedelta(minutes=45), 80, "not_charging"),
                self._sample(identifier + 4, base + timedelta(minutes=50), 80, "not_charging"),
                self._sample(identifier + 5, base + timedelta(minutes=60), 80, "not_charging"),
                self._sample(identifier + 6, base + timedelta(minutes=75), 79, "discharging", ac=0),
            ))
            identifier += 7
        return tuple(rows)

    def test_auto_detects_repeated_80_percent_laptop_charge_ceiling(self):
        result = infer_system_charge_target(self._three_80_percent_sessions())
        self.assertEqual(result["target_percent"], 80)
        self.assertEqual(result["source"], "history")
        self.assertGreaterEqual(result["evidence_sessions"], 3)

    def test_single_charge_plateau_is_not_enough_to_infer_a_cap(self):
        rows = self._three_80_percent_sessions()[:7]
        result = infer_system_charge_target(rows)
        self.assertEqual(result["target_percent"], 100)
        self.assertEqual(result["source"], "default")

    def test_configured_target_takes_priority_over_history(self):
        result = infer_system_charge_target(self._three_80_percent_sessions(), 85)
        self.assertEqual(result["target_percent"], 85)
        self.assertEqual(result["source"], "configured")

    def test_history_charge_eta_targets_80_but_peripheral_default_remains_100(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        samples = tuple(
            self._sample(index, start + timedelta(minutes=10 * index), level, "charging")
            for index, level in enumerate((60, 62, 64, 66, 68, 70, 72, 74))
        )
        laptop = history_statistics(samples, charge_target_percent=80)
        peripheral = history_statistics(samples)
        self.assertEqual(laptop["rate_direction"], "charge")
        self.assertAlmostEqual(laptop["hours_to_full"], 0.5, delta=0.02)
        self.assertIsNone(peripheral["hours_to_full"])  # far from 100% target; taper unknown
        self.assertIsNotNone(laptop["charge_per_hour"])

    def test_laptop_at_configured_limit_is_not_shown_as_still_charging(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        samples = tuple(
            self._sample(index, start + timedelta(minutes=5 * index), level, "not_charging")
            for index, level in enumerate((80, 80, 80))
        )
        stats = history_statistics(samples, charge_target_percent=80)
        self.assertEqual(stats["rate_direction"], "full")
        self.assertTrue(stats["charge_limit_reached"])
        self.assertEqual(estimate_metric_display(stats), ("80% reached", "—"))

    def test_config_v7_migrates_to_auto_and_does_not_apply_80_to_all_users(self):
        settings, warnings = AppSettings.from_dict({"config_version": 7})
        self.assertIsNone(settings.system_battery_charge_target_percent)
        self.assertEqual(warnings, [])


class ExtendedDiagnosticsTests(unittest.TestCase):
    def test_maintenance_tick_samples_base_resources_always_and_details_only_on_support(self):
        class Sampler:
            def __init__(self):
                self.calls = []
            def sample(self, **kwargs):
                self.calls.append(kwargs)
                return {"available": False}
            def consume_completed_extended_capture(self):
                return None

        def make_app(page):
            sampler = Sampler()
            app = SimpleNamespace(
                _closing=False,
                _get_app_activity_context=lambda: {
                    "state": "foreground_active", "window_visible": True,
                },
                dashboard=SimpleNamespace(active_page=page),
                _extended_diagnostic_capture_active=False,
                _extended_ui_tick_samples=None,
                _ui_tick_history=[],
                UI_REFRESH_INTERVAL_MS=10000,
                ui_timing_metrics={},
                performance_metrics={"available": False},
                _performance_sampler=sampler,
                refresh_view=lambda: None,
                record_ui_error=lambda _message: None,
                root=SimpleNamespace(after=lambda *_args: "next-tick"),
            )
            app._event_loop_timing_snapshot = lambda: {}
            app._tick = lambda: None
            return app, sampler

        app, sampler = make_app("devices")
        TrayApplication._tick(app)
        self.assertEqual(len(sampler.calls), 1)
        self.assertFalse(sampler.calls[0]["include_details"])

        app.dashboard.active_page = "support"
        TrayApplication._tick(app)
        self.assertEqual(len(sampler.calls), 2)
        self.assertTrue(sampler.calls[1]["include_details"])

    def test_event_loop_probe_remains_opt_in_but_process_sampling_is_continuous(self):
        from peripheral_battery_manager.ui.tray_app import (
            should_sample_process_resources, should_sample_runtime_diagnostics,
        )
        self.assertFalse(should_sample_runtime_diagnostics("devices", True, False))
        self.assertFalse(should_sample_runtime_diagnostics("history", False, False))
        self.assertTrue(should_sample_runtime_diagnostics("support", True, False))
        self.assertTrue(should_sample_runtime_diagnostics("devices", False, True))
        self.assertTrue(should_sample_process_resources("devices", True, False))
        self.assertTrue(should_sample_process_resources("history", False, False))
        self.assertTrue(should_sample_process_resources("support", True, False))

    def test_capture_is_bounded_opt_in_and_summarizes_without_windows_calls(self):
        sampler = ProcessPerformanceSampler()
        self.assertFalse(sampler.extended_capture_active)
        self.assertTrue(sampler.start_extended_capture(60))
        capture = sampler._extended_capture
        start = capture["started_monotonic"]
        activity = {
            "state": "foreground_active", "active_page": "devices",
            "interval_seconds": 10, "process_cpu_seconds": 0.1,
            "ui_thread_cpu_seconds": 0.05, "working_set_mb": 42,
            "private_memory_mb": 30,
        }
        for index in range(3):
            sampler._record_extended_capture_sample(
                now=start + (index + 1) * 30,
                cpu_percent=0.5 + index * 0.1,
                ui_cpu_percent=0.2 + index * 0.1,
                working_set_mb=42 + index,
                private_memory_mb=30 + index,
                activity_sample=activity,
                io_sample={"interval_seconds": 10, "read_bytes": 100, "write_bytes": 20,
                           "read_operations": 1, "write_operations": 1},
            )
        self.assertFalse(sampler.extended_capture_active)
        completed = sampler.consume_completed_extended_capture()
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["process_cpu"]["samples"], 2)
        self.assertEqual(completed["memory"]["working_set_peak_mb"], 43)
        self.assertEqual(completed["activity_by_state"]["foreground_active"]["samples"], 2)
        self.assertIsNone(sampler.consume_completed_extended_capture())


    def test_extended_capture_defers_full_event_loop_window_aggregation(self):
        calls = []
        fake = SimpleNamespace(
            _event_loop_probe_after_id=None,
            _closing=False,
            _event_loop_probe_due=0.0,
            _get_app_activity_context=lambda: {"state": "visible_background"},
            _last_activity_context={},
            _event_loop_lag_samples=deque((("visible_background", 1.0) for _ in range(3599)), maxlen=3600),
            performance_metrics={"available": True},
            _extended_diagnostic_capture_active=True,
            _event_loop_timing_snapshot=lambda: calls.append("aggregated") or {},
            _schedule_event_loop_probe=lambda: None,
        )
        TrayApplication._sample_event_loop_probe(fake)
        self.assertEqual(len(fake._event_loop_lag_samples), 3600)
        self.assertEqual(calls, [])
        self.assertNotIn("event_loop_timing", fake.performance_metrics)

    def test_capture_can_be_cancelled_without_exporting_partial_results(self):
        sampler = ProcessPerformanceSampler()
        self.assertTrue(sampler.start_extended_capture(3600))
        self.assertTrue(sampler.cancel_extended_capture())
        self.assertFalse(sampler.extended_capture_active)
        self.assertIsNone(sampler.consume_completed_extended_capture())


class _SettingsApp:
    def __init__(self, database):
        self.settings = AppSettings()
        self.database = database
        self.service = SimpleNamespace(manager=SimpleNamespace())
        self._sidebar_user_override = False
        self.ui_font_family = None
        self.status_label = SimpleNamespace(configure=lambda **_kwargs: None)
        self.saved = 0

    def _save_settings(self):
        self.saved += 1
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

    def record_ui_error(self, _message):
        return None

    def _asset_path(self, name):
        return Path(__file__).parents[1] / "assets" / name

    def charge_status(self, _snapshot):
        return ""


class SettingsDiscardTests(unittest.TestCase):
    def _root(self):
        try:
            return tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")

    def test_discard_restores_target_and_all_staged_values_without_saving(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _SettingsApp(database)
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(app, root)
                panel.show_page("settings")
                root.update()
                panel.theme_var.set("dark")
                panel.laptop_charge_target_var.set("80%")
                panel.history_days_var.set(14)
                panel._set_settings_dirty(True)
                self.assertTrue(panel._settings_dirty)
                panel.discard_settings_changes()
                self.assertEqual(panel.theme_var.get(), app.settings.theme)
                self.assertEqual(panel.laptop_charge_target_var.get(), "Auto")
                self.assertEqual(panel.history_days_var.get(), 30)
                self.assertFalse(panel._settings_dirty)
                self.assertEqual(app.saved, 0)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()

    def test_laptop_target_setting_persists_without_changing_peripheral_defaults(self):
        root = self._root()
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _SettingsApp(database)
            panel = None
            try:
                root.geometry("1180x780")
                panel = DashboardPanel(app, root)
                panel.show_page("settings")
                root.update()
                panel.laptop_charge_target_var.set("80%")
                self.assertTrue(panel.save_all_settings())
                self.assertEqual(app.settings.system_battery_charge_target_percent, 80)
                self.assertEqual(history_statistics(() )["charge_target_percent"], 100)
            finally:
                if panel is not None:
                    panel.destroy()
                root.destroy()
                database.close()
