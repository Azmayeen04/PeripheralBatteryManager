from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from peripheral_battery_manager.performance import (
    ProcessPerformanceSampler,
    summarize_event_loop_samples,
)
from peripheral_battery_manager.ui.dashboard import DashboardPanel
from peripheral_battery_manager.ui.tray_app import TrayApplication


class FakeCanvas:
    def __init__(self, width=800, height=400):
        self.width = width
        self.height = height
        self.delete_calls = 0
        self.items = 0
        self._pbm_points = ()

    def winfo_width(self):
        return self.width

    def winfo_height(self):
        return self.height

    def delete(self, *_args):
        self.delete_calls += 1

    def create_line(self, *_args, **_kwargs):
        self.items += 1

    def create_text(self, *_args, **_kwargs):
        self.items += 1

    def create_polygon(self, *_args, **_kwargs):
        self.items += 1

    def create_oval(self, *_args, **_kwargs):
        self.items += 1

    def create_rectangle(self, *_args, **_kwargs):
        self.items += 1

    def bind(self, *_args, **_kwargs):
        return None


class FakeRoot:
    def __init__(self, state="normal", visible=True, foreground=True):
        self._state = state
        self._visible = visible
        self._foreground = foreground

    def state(self):
        return self._state

    def winfo_viewable(self):
        return self._visible

    def focus_displayof(self):
        return object() if self._foreground else None


class PerformanceActivityTests(unittest.TestCase):
    def test_long_pause_is_not_counted_as_a_short_diagnostic_interval(self):
        interval, excluded_gap = ProcessPerformanceSampler._sample_interval(10_500.0, 72.8)
        self.assertIsNone(interval)
        self.assertAlmostEqual(excluded_gap, 10_427.2)

        interval, excluded_gap = ProcessPerformanceSampler._sample_interval(20.0, 10.0)
        self.assertEqual(interval, 10.0)
        self.assertIsNone(excluded_gap)

        interval, excluded_gap = ProcessPerformanceSampler._sample_interval(10.0, 10.0)
        self.assertIsNone(interval)
        self.assertIsNone(excluded_gap)

    def test_short_and_long_averages_require_real_elapsed_window_coverage(self):
        samples = [(float(second), 0.5) for second in (0, 10, 20)]
        recent = ProcessPerformanceSampler._samples_in_window(samples, 20.0, 60.0)
        self.assertEqual(len(recent), 3)
        self.assertEqual(ProcessPerformanceSampler._sample_window_span(recent), 20.0)
        self.assertIsNone(ProcessPerformanceSampler._sample_window_average(recent, 60.0))

        full_window = [(float(second), 0.5) for second in range(0, 601, 10)]
        recent = ProcessPerformanceSampler._samples_in_window(full_window, 600.0, 600.0)
        self.assertEqual(len(recent), 61)
        self.assertEqual(ProcessPerformanceSampler._sample_window_span(recent), 600.0)
        self.assertEqual(ProcessPerformanceSampler._sample_window_average(recent, 600.0), 0.5)

    def test_resuming_diagnostics_clears_pre_pause_rolling_samples(self):
        sampler = ProcessPerformanceSampler()
        sampler._cpu_samples.append((1.0, 0.25))
        sampler._ui_thread_cpu_samples.append((1.0, 0.2))
        sampler._working_set_samples.append((1.0, 55.0))
        sampler._private_memory_samples.append((1.0, 50.0))
        sampler._activity_samples.append({"state": "hidden_or_minimized", "interval_seconds": 10.0})
        sampler._io_samples.append({"interval_seconds": 10.0})

        sampler._clear_rolling_samples()

        self.assertFalse(sampler._cpu_samples)
        self.assertFalse(sampler._ui_thread_cpu_samples)
        self.assertFalse(sampler._working_set_samples)
        self.assertFalse(sampler._private_memory_samples)
        self.assertFalse(sampler._activity_samples)
        self.assertFalse(sampler._io_samples)

    def test_process_and_ui_cpu_are_aggregated_per_activity_state(self):
        samples = [
            {"state": "foreground_active", "interval_seconds": 10,
             "process_cpu_seconds": 0.04, "ui_thread_cpu_seconds": 0.02,
             "working_set_mb": 80, "private_memory_mb": 60},
            {"state": "foreground_active", "interval_seconds": 10,
             "process_cpu_seconds": 0.02, "ui_thread_cpu_seconds": 0.01,
             "working_set_mb": 82, "private_memory_mb": 61},
            {"state": "hidden_or_minimized", "interval_seconds": 20,
             "process_cpu_seconds": 0.02, "ui_thread_cpu_seconds": 0.004,
             "working_set_mb": 70, "private_memory_mb": 55},
        ]
        summary = ProcessPerformanceSampler.summarize_activity_samples(samples)
        active = summary["foreground_active"]
        self.assertEqual(active["samples"], 2)
        self.assertEqual(active["measured_wall_seconds"], 20.0)
        self.assertEqual(active["process_cpu_average_percent"], 0.3)
        self.assertEqual(active["ui_thread_cpu_average_percent"], 0.15)
        self.assertEqual(active["working_set_average_mb"], 81.0)
        hidden = summary["hidden_or_minimized"]
        self.assertEqual(hidden["process_cpu_average_percent"], 0.1)

    def test_event_loop_delay_summary_includes_percentiles_and_activity_states(self):
        summary = summarize_event_loop_samples([
            ("foreground_active", 10),
            ("foreground_active", 80),
            ("hidden_or_minimized", 3),
            ("foreground_active", 300),
        ])
        self.assertEqual(summary["overall"]["samples"], 4)
        self.assertEqual(summary["overall"]["over_50ms"], 2)
        self.assertEqual(summary["overall"]["over_250ms"], 1)
        self.assertEqual(summary["by_activity_state"]["foreground_active"]["samples"], 3)
        self.assertEqual(summary["by_activity_state"]["hidden_or_minimized"]["peak_delay_ms"], 3.0)

    def test_activity_context_distinguishes_foreground_use_idle_and_hidden(self):
        app = SimpleNamespace(
            root=FakeRoot(foreground=True),
            _last_ui_interaction_monotonic=time.monotonic() - 3,
        )
        with patch("peripheral_battery_manager.ui.tray_app.os.name", "posix"):
            active = TrayApplication._get_app_activity_context(app)
            self.assertEqual(active["state"], "foreground_active")
            app._last_ui_interaction_monotonic = None
            idle = TrayApplication._get_app_activity_context(app)
            self.assertEqual(idle["state"], "foreground_idle")
            app.root = FakeRoot(foreground=False)
            background = TrayApplication._get_app_activity_context(app)
            self.assertEqual(background["state"], "visible_background")
            app.root = FakeRoot(state="withdrawn", visible=False, foreground=False)
            hidden = TrayApplication._get_app_activity_context(app)
            self.assertEqual(hidden["state"], "hidden_or_minimized")

    def test_history_chart_skips_identical_redraw_and_invalidates_on_resize(self):
        canvas = FakeCanvas()
        fake = SimpleNamespace(
            history_chart=canvas,
            _history_samples=(), _history_events=(),
            _history_period_hours=24, _history_zoom=1.0,
            _history_scroll_fraction=1.0,
            _history_chart_render_signature=None,
            _history_total_span_seconds=0.0, _history_visible_fraction=1.0,
            c={"grid": "#1", "accent": "#2", "muted": "#3", "text": "#4", "card": "#5"},
            font_family="Segoe UI",
        )
        fake._chart_render_signature = lambda *args: DashboardPanel._chart_render_signature(fake, *args)
        fake._draw_history_chart_impl = lambda: DashboardPanel._draw_history_chart_impl(fake)
        fake.app = SimpleNamespace(record_ui_operation=lambda *_args: None)
        DashboardPanel._draw_history_chart(fake)
        self.assertEqual(canvas.delete_calls, 1)
        DashboardPanel._draw_history_chart(fake)
        self.assertEqual(canvas.delete_calls, 1)
        canvas.width += 20
        DashboardPanel._draw_history_chart(fake)
        self.assertEqual(canvas.delete_calls, 2)


    def test_page_timings_are_kept_separately_per_page_and_phase(self):
        fake_app = SimpleNamespace(ui_timing_metrics={})
        fake_panel = SimpleNamespace(
            app=fake_app,
            _page_metric_samples={},
        )
        DashboardPanel._record_page_timing(fake_panel, "history", "build", 180.0)
        DashboardPanel._record_page_timing(fake_panel, "history", "refresh", 40.0)
        DashboardPanel._record_page_timing(fake_panel, "devices", "refresh", 12.0)
        metrics = fake_app.ui_timing_metrics["page_timings_by_page"]
        self.assertEqual(metrics["history"]["build"]["peak_ms"], 180.0)
        self.assertEqual(metrics["history"]["refresh"]["average_ms"], 40.0)
        self.assertEqual(metrics["devices"]["refresh"]["last_ms"], 12.0)
        self.assertNotIn("build", metrics["devices"])

    def test_operation_timings_are_attributed_to_page_and_activity(self):
        fake = SimpleNamespace(
            _ui_operation_samples={},
            ui_timing_metrics={},
            dashboard=SimpleNamespace(active_page="history"),
            _last_activity_context={"state": "foreground_active"},
            performance_metrics={"available": False},
        )
        TrayApplication.record_ui_operation(fake, "history_chart_draw", 25.0)
        fake._last_activity_context = {"state": "hidden_or_minimized"}
        TrayApplication.record_ui_operation(fake, "history_chart_draw", 5.0)
        row = fake.ui_timing_metrics["operation_timings"]["history_chart_draw"]
        self.assertEqual(row["last_page"], "history")
        self.assertEqual(row["last_activity_state"], "hidden_or_minimized")
        self.assertEqual(row["by_activity_state"]["foreground_active"]["average_ms"], 25.0)
        self.assertEqual(row["by_activity_state"]["hidden_or_minimized"]["average_ms"], 5.0)

    def test_device_detail_chart_skips_unchanged_canvas_render(self):
        canvas = FakeCanvas()
        fake = SimpleNamespace(
            c={"grid": "#1", "accent": "#2", "muted": "#3", "text": "#4", "card": "#5"},
            font_family="Segoe UI", app=SimpleNamespace(settings=SimpleNamespace(history_retention_days=None)),
            _detail_total_span_seconds=0.0, _detail_visible_fraction=1.0,
        )
        fake._chart_render_signature = lambda *args: DashboardPanel._chart_render_signature(fake, *args)
        DashboardPanel._draw_chart(
            fake, canvas, (), (), 24, empty_title="No data", empty_subtitle="No data yet",
            zoom=1.0, scroll_fraction=1.0, detail=True,
        )
        self.assertEqual(canvas.delete_calls, 1)
        DashboardPanel._draw_chart(
            fake, canvas, (), (), 24, empty_title="No data", empty_subtitle="No data yet",
            zoom=1.0, scroll_fraction=1.0, detail=True,
        )
        self.assertEqual(canvas.delete_calls, 1)


if __name__ == "__main__":
    unittest.main()
