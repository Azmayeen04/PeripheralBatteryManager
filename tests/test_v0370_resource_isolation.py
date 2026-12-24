from __future__ import annotations

import ast
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.services.notifications import BatteryAlert, NotificationEngine

ROOT = Path(__file__).parents[1]


class _CountingDatabase:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.lookups: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, datetime, int | None]] = []

    def last_notification_at(self, device_id, alert_type):
        self.lookups.append((device_id, alert_type))
        return self.values.get((device_id, alert_type))

    def record_notification(self, device_id, alert_type, notified_at, battery_level=None):
        self.writes.append((device_id, alert_type, notified_at, battery_level))
        self.values[(device_id, alert_type)] = notified_at
        return len(self.writes)


class NotificationLookupCacheTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(notification_cooldown_minutes=60)
        self.db = _CountingDatabase()
        self.engine = NotificationEngine(self.settings, self.db)
        self.now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

    def test_absent_low_battery_history_is_queried_once_per_cache_window(self):
        for _ in range(12):
            self.engine._record_low_recovery_if_needed("mouse", self.now, 80)
        self.assertEqual(self.db.lookups, [("mouse", "low_battery")])
        self.assertEqual(self.db.writes, [])

    def test_recovery_marker_is_written_once_and_then_cached(self):
        previous_low = self.now - timedelta(hours=2)
        self.db.values[("mouse", "low_battery")] = previous_low
        for _ in range(12):
            self.engine._record_low_recovery_if_needed("mouse", self.now, 80)
        self.assertEqual(self.db.lookups.count(("mouse", "low_battery")), 1)
        self.assertEqual(self.db.lookups.count(("mouse", "low_battery_recovered")), 1)
        self.assertEqual(len(self.db.writes), 1)
        self.assertEqual(self.db.writes[0][1], "low_battery_recovered")

    def test_successful_delivery_updates_cache_without_followup_sql_lookup(self):
        alert = BatteryAlert(
            "mouse", "low_battery", "Low battery", "Mouse is low", 10, self.now
        )
        self.engine.mark_delivered(alert)
        self.assertFalse(self.engine._low_cooldown_elapsed("mouse", self.now + timedelta(minutes=1)))
        self.assertEqual(self.db.lookups, [])
        self.assertEqual(len(self.db.writes), 1)

    def test_cache_refreshes_after_ttl_to_observe_external_database_changes(self):
        with patch("peripheral_battery_manager.services.notifications.time.monotonic", side_effect=(0.0, 31.0)):
            self.assertIsNone(self.engine._last_notification_at("mouse", "low_battery"))
            external_time = self.now - timedelta(minutes=5)
            self.db.values[("mouse", "low_battery")] = external_time
            self.assertEqual(self.engine._last_notification_at("mouse", "low_battery"), external_time)
        self.assertEqual(self.db.lookups, [("mouse", "low_battery"), ("mouse", "low_battery")])


class NavigationIconCacheTests(unittest.TestCase):
    def test_cache_is_bounded_and_visible_icon_keeps_a_live_reference(self):
        from peripheral_battery_manager.ui import dashboard

        dashboard._NAV_ICON_CACHE.clear()
        root = tk.Tk()
        root.withdraw()
        canvas = tk.Canvas(root, width=32, height=32, bg="#202020")
        canvas.pack()
        try:
            for index in range(48):
                color = f"#{index:02x}{(255-index):02x}{(index*3)%256:02x}"
                dashboard.draw_sidebar_icon(canvas, "dashboard", color, 32)
                self.assertIsNotNone(getattr(canvas, "_pbm_nav_photo_image", None))
                self.assertLessEqual(len(dashboard._NAV_ICON_CACHE), dashboard._NAV_ICON_CACHE_LIMIT)
            image_items = [item for item in canvas.find_all() if canvas.type(item) == "image"]
            self.assertEqual(len(image_items), 1)
            canvas.configure(width=54, height=54)
            dashboard.draw_sidebar_icon(canvas, "dashboard", "#e8e8e8", 40)
            root.update_idletasks()
            dashboard.DashboardPanel._recenter_sidebar_icon(
                canvas, SimpleNamespace(width=54, height=54),
            )
            image_items = [item for item in canvas.find_all() if canvas.type(item) == "image"]
            self.assertEqual(len(image_items), 1)
            x, y = canvas.coords(image_items[0])
            self.assertAlmostEqual(x, 27.0)
            self.assertAlmostEqual(y, 27.0)
            image_box = canvas.bbox(image_items[0])
            self.assertIsNotNone(image_box)
            self.assertGreaterEqual(image_box[0], 0)
            self.assertGreaterEqual(image_box[1], 0)
            self.assertLessEqual(image_box[2], 54)
            self.assertLessEqual(image_box[3], 54)
        finally:
            root.destroy()
            dashboard._NAV_ICON_CACHE.clear()


class IdleDispatchTests(unittest.TestCase):
    def test_idle_tray_dispatch_uses_reduced_poll_rate_and_fast_burst_path(self):
        source = (ROOT / "peripheral_battery_manager" / "ui" / "tray_app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        assignment = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "COMMAND_IDLE_POLL_INTERVAL_MS"
                    for target in node.targets)
        )
        self.assertEqual(ast.literal_eval(assignment.value), 100)
        pump = next(node for node in ast.walk(tree)
                     if isinstance(node, ast.FunctionDef) and node.name == "_pump_tray_commands")
        pump_source = ast.unparse(pump)
        self.assertIn("self.COMMAND_IDLE_POLL_INTERVAL_MS", pump_source)
        self.assertIn("delay = 8 if processed >= 32 or not self.commands.empty()", pump_source)


class PollingThreadCpuDiagnosticsTests(unittest.TestCase):
    def test_scan_once_records_worker_thread_cpu_separately_from_wall_time(self):
        from peripheral_battery_manager.device_manager import DeviceManager
        from peripheral_battery_manager.services.contracts import PollBatch
        from peripheral_battery_manager.services.polling import PollingService
        from peripheral_battery_manager.storage.database import BatteryDatabase
        import tempfile

        class Source:
            source_id = "test-source"
            interval_seconds = 60
            def scan(self):
                return PollBatch(self.source_id, (), True, ())

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            service = PollingService(DeviceManager(), database, (Source(),))
            try:
                self.assertEqual(service.scan_once(), ())
                health = service.source_health["test-source"]
                self.assertIsNotNone(health["last_scan_cpu_ms"])
                self.assertIsNotNone(health["last_apply_cpu_ms"])
                self.assertGreaterEqual(health["last_scan_cpu_ms"], 0.0)
                self.assertGreaterEqual(health["last_apply_cpu_ms"], 0.0)
                self.assertIsNotNone(health["average_scan_cpu_ms_20"])
            finally:
                service.close()
                database.close()


class InstallationIsolationTests(unittest.TestCase):
    def test_runtime_install_and_uninstall_are_scoped_to_current_user(self):
        installer = (ROOT / "installer" / "Install_PBM_Standalone.ps1").read_text(encoding="utf-8").casefold()
        uninstaller = (ROOT / "installer" / "Uninstall_PBM_Standalone.ps1").read_text(encoding="utf-8").casefold()
        startup = (ROOT / "peripheral_battery_manager" / "startup.py").read_text(encoding="utf-8").casefold()

        self.assertIn("hkcu:\\software\\microsoft\\windows\\currentversion\\run", installer)
        self.assertIn("hkcu:\\software\\microsoft\\windows\\currentversion\\uninstall\\peripheralbatterymanager", installer)
        self.assertIn("[microsoft.win32.registry]::currentuser.createsubkey", installer)
        self.assertIn("hkcu:\\software\\microsoft\\windows\\currentversion\\run", uninstaller)
        self.assertIn("-name 'peripheralbatterymanager'", uninstaller)
        self.assertIn("hkey_current_user", startup)

        forbidden = (
            "hk lm:", "hklm:", "hkey_local_machine", "registry.localmachine",
            "new-service", "register-scheduledtask", "unregister-scheduledtask",
            "schtasks.exe", "netsh advfirewall", "add-mppreference",
            "set-mppreference", "setenvironmentvariable", "stop-process", "taskkill.exe",
        )
        combined = "\n".join((installer, uninstaller, startup))
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, combined)

    def test_build_uses_a_user_local_virtual_environment(self):
        source = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8").casefold()
        self.assertIn("$env:localappdata", source)
        self.assertIn("peripheralbatterymanagerbuild", source)
        self.assertIn("& $basepython -m venv $buildenv", source)
        self.assertIn("& $buildpython -m pip install", source)
        self.assertNotIn("setx", source)
        self.assertNotIn("[environment]::setenvironmentvariable", source)


    def test_runtime_source_has_no_network_client_or_upload_call_sites(self):
        runtime_files = [ROOT / "main.py", *sorted((ROOT / "peripheral_battery_manager").rglob("*.py"))]
        combined = "\n".join(path.read_text(encoding="utf-8").casefold() for path in runtime_files)
        for token in ("import requests", "from requests", "urllib.request", "http.client", "socket.create_connection", "urlopen("):
            with self.subTest(token=token):
                self.assertNotIn(token, combined)

    def test_instance_mutex_is_local_not_global(self):
        source = (ROOT / "peripheral_battery_manager" / "ui" / "instance_guard.py").read_text(encoding="utf-8")
        self.assertIn('Local\\\\PeripheralBatteryManager_SingleInstance', source)
        self.assertNotIn('Global\\\\PeripheralBatteryManager_SingleInstance', source)


if __name__ == "__main__":
    unittest.main()
