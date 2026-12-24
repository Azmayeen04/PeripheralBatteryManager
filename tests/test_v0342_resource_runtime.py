from __future__ import annotations

import ast
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from peripheral_battery_manager.storage.database import HistorySample
from peripheral_battery_manager.support import filter_resolved_diagnostic_entries, write_support_bundle
from peripheral_battery_manager.ui.dashboard import history_statistics

ROOT = Path(__file__).parents[1]
DASHBOARD = ROOT / "peripheral_battery_manager" / "ui" / "dashboard.py"
TRAY = ROOT / "peripheral_battery_manager" / "ui" / "tray_app.py"
PERFORMANCE = ROOT / "peripheral_battery_manager" / "performance.py"


def _functions(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


class V0342ResourceRuntimeTests(unittest.TestCase):
    def test_history_statistics_produces_estimated_battery_life_from_stable_discharge(self):
        start = datetime(2026, 11, 29, 10, tzinfo=timezone.utc)
        samples = tuple(
            HistorySample(
                id=index + 1, device_id="mouse", endpoint_id="receiver",
                level=90 - index * 2, charging_state="discharging",
                source="verified", quality="verified",
                observed_at=start + timedelta(minutes=10 * index),
                raw_value=None, raw_max=None,
            )
            for index in range(8)
        )
        stats = history_statistics(samples)
        self.assertIsNotNone(stats["drain_per_hour"])
        self.assertIsNotNone(stats["hours_remaining"])
        self.assertAlmostEqual(stats["hours_remaining"], 76 / 12, delta=0.5)

    def test_history_eta_accepts_latest_unknown_state_when_decline_is_sustained(self):
        start = datetime(2026, 11, 29, 10, tzinfo=timezone.utc)
        samples = [
            HistorySample(
                id=index + 1, device_id="mouse", endpoint_id="receiver",
                level=90 - index * 2, charging_state="discharging",
                source="verified", quality="verified",
                observed_at=start + timedelta(minutes=10 * index),
                raw_value=None, raw_max=None,
            )
            for index in range(8)
        ]
        samples.append(HistorySample(
            id=9, device_id="mouse", endpoint_id="receiver", level=74,
            charging_state="unknown", source="windows", quality="reported",
            observed_at=start + timedelta(minutes=80), raw_value=None, raw_max=None,
        ))
        stats = history_statistics(tuple(samples))
        self.assertIsNotNone(stats["drain_per_hour"])
        self.assertIsNotNone(stats["hours_remaining"])

    def test_history_page_uses_four_responsive_metrics_and_header_latest_reading(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn('("runtime", "Estimated time remaining", self.c["success"])', source)
        self.assertIn('self.history_stat_labels["runtime"].configure', source)
        self.assertIn('self.history_overview_level.configure', source)
        self.assertIn('("change", "Change", self.c["text"])', source)
        self.assertEqual(source.count('self.history_metric_cards.append(card)'), 1)
        reflow = _functions(DASHBOARD)["_reflow_history_metrics"]
        self.assertIn("history_metric_columns(width, card_count=max(1, visible_count))", ast.unparse(reflow))
        columns = _functions(DASHBOARD)["history_metric_columns"]
        self.assertIn("if width >= 880", ast.unparse(columns))
        self.assertIn("if width >= 420", ast.unparse(columns))

    def test_history_tile_selection_does_not_touch_icon_widget_or_reflow_grid(self):
        style = ast.unparse(_functions(DASHBOARD)["_style_history_device_chip"])
        changed = ast.unparse(_functions(DASHBOARD)["_history_device_changed"])
        self.assertNotIn("icon.configure", style)
        self.assertNotIn("_layout_history_device_switcher", changed)
        self.assertIn('highlightbackground=border', style)
        self.assertNotIn('bg=bg', style)
        self.assertIn('width=28, height=28, bg=self.c["surface"]', source := DASHBOARD.read_text(encoding="utf-8"))

    def test_resolved_webbrowser_traceback_is_filtered_but_new_errors_remain(self):
        old = (
            "[2026-11-29T22:56:01+06:00] Unhandled Tkinter callback exception\n"
            "Traceback (most recent call last):\n"
            "ModuleNotFoundError: No module named 'webbrowser'\n"
            "[2026-11-29T22:56:01+06:00] UI ERROR: UI callback failed: ModuleNotFoundError: No module named 'webbrowser'\n"
        )
        new = (
            "[2026-11-30T01:00:00+06:00] Unhandled Tkinter callback exception\n"
            "RuntimeError: an unrelated new issue\n"
        )
        clean = filter_resolved_diagnostic_entries(old + new)
        self.assertNotIn("webbrowser", clean)
        self.assertIn("unrelated new issue", clean)

    def test_support_bundle_omits_only_resolved_historical_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "support.zip"
            old = (
                "[2026-11-29T22:56:01+06:00] Unhandled Tkinter callback exception\n"
                "ModuleNotFoundError: No module named 'webbrowser'\n"
            )
            write_support_bundle(path, {}, crash_log=old)
            with zipfile.ZipFile(path) as archive:
                self.assertNotIn("ui_crash_log.txt", archive.namelist())
                report = json.loads(archive.read("support_report.json"))
                self.assertFalse(report["ui_crash_log_included"])

    def test_performance_sampler_retains_ten_minute_resource_windows(self):
        text = PERFORMANCE.read_text(encoding="utf-8")
        self.assertIn("deque(maxlen=61)", text)
        self.assertIn("MAX_CONTIGUOUS_SAMPLE_GAP_SECONDS = 30.0", text)
        self.assertIn("_samples_in_window", text)
        self.assertIn("_sample_window_average", text)
        for key in (
            "cpu_one_core_600s_avg_percent", "working_set_mb_600s_avg",
            "working_set_mb_600s_peak", "private_memory_mb_600s_avg",
            "cpu_one_core_600s_peak_percent", "window_ready", "resource_targets",
        ):
            self.assertIn(key, text)

    def test_native_tray_menu_allows_dark_mode_to_follow_windows(self):
        text = TRAY.read_text(encoding="utf-8")
        helper = ast.unparse(_functions(TRAY)["_enable_windows_system_menu_theme"])
        self.assertIn("ctypes.c_void_p(135)", helper)
        self.assertIn("ctypes.c_void_p(136)", helper)
        self.assertIn("set_preferred_app_mode(1)", helper)
        self.assertNotIn("ForceDark", helper)
        self.assertIn("_enable_windows_system_menu_theme()", text)
        owner_helper = ast.unparse(_functions(TRAY)["_apply_windows_system_menu_theme_to_icon"])
        self.assertIn("ctypes.c_void_p(133)", owner_helper)
        self.assertIn("_hwnd", owner_helper)
        self.assertIn("_menu_hwnd", owner_helper)
        run_icon = ast.unparse(_functions(TRAY)["_run_icon"])
        self.assertIn("setup=_setup_windows_tray_icon", run_icon)

    def test_sidebar_navigation_redraws_one_visible_icon_in_current_state_color(self):
        style = ast.unparse(_functions(DASHBOARD)["_style_nav_button"])
        self.assertIn("draw_sidebar_icon", style)
        self.assertIn("foreground", style)
        self.assertIn("background", style)
        build = ast.unparse(_functions(DASHBOARD)["_build_sidebar_icon_layers"])
        self.assertEqual(build.count("draw_sidebar_icon"), 1)
        self.assertNotIn("addtag_withtag", build)
        draw = ast.unparse(_functions(DASHBOARD)["draw_sidebar_icon"])
        self.assertIn("canvas.cget('bg')", draw)
        self.assertIn("canvas.itemconfigure", draw)
        self.assertIn("canvas.type(item) == 'image'", draw)

    def test_settings_uses_shared_page_heading_without_oversized_icon(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        settings = ast.unparse(_functions(DASHBOARD)["_build_settings_page"])
        self.assertNotIn("intro_icon", settings)
        self.assertNotIn('text="⚙"', settings)
        switch = ast.unparse(_functions(DASHBOARD)["show_page"])
        self.assertNotIn('page in ("devices", "settings")', switch)
        self.assertIn("self.main_header.pack", switch)
        self.assertIn("self.refresh_button.pack_forget()", switch)
        self.assertIn("self.count_label.pack_forget()", switch)

    def test_dashboard_ignores_heartbeat_only_timestamp_changes(self):
        refresh = ast.unparse(_functions(TRAY)["_refresh_view_impl"])
        self.assertIn("dashboard_snapshot_signature = tuple((item[:-1] for item in snapshot_signature))", refresh)
        update_ages = ast.unparse(_functions(DASHBOARD)["update_ages"])
        self.assertIn("sidebar_last_update.configure", update_ages)

    def test_idle_tray_command_pump_backs_off(self):
        pump = ast.unparse(_functions(TRAY)["_pump_tray_commands"])
        self.assertIn("self.COMMAND_IDLE_POLL_INTERVAL_MS", pump)
        self.assertIn("COMMAND_IDLE_POLL_INTERVAL_MS = 100", TRAY.read_text(encoding="utf-8"))
        self.assertIn("self.commands.empty()", pump)

    def test_about_page_has_project_goal_priorities_and_resource_targets(self):
        about = ast.unparse(_functions(DASHBOARD)["_build_about_page"])
        for section in ("PROJECT GOAL", "PROJECT PRIORITIES", "PERFORMANCE TARGETS"):
            self.assertIn(section, about)
        self.assertIn("≤ 0.5% of one core", about)
        self.assertIn("≤ 60 MB", about)
        self.assertIn("≤ 100 ms", about)
        self.assertIn("Battery monitoring for wireless peripherals and this laptop.", about)
        self.assertIn("target_columns = 1 if width < 520 else 2 if width < 900 else 3", about)
        self.assertIn("cell.grid", about)

    def test_creator_link_has_no_webbrowser_dependency(self):
        self.assertNotIn("webbrowser", DASHBOARD.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()


class WindowsMediaBuildGateTests(unittest.TestCase):
    def test_windows_build_fails_early_when_smtc_dependency_is_missing(self):
        build = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        requirements = (ROOT / "build" / "requirements-windows.txt").read_text(encoding="utf-8")
        self.assertIn("winrt-Windows.Media.Control", requirements)
        self.assertIn("GlobalSystemMediaTransportControlsSessionManager", build)
        self.assertIn("Windows SMTC dependency is unavailable", build)
        self.assertIn("--collect-submodules', 'winrt'", build)
