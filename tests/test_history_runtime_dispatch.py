from __future__ import annotations

import tempfile
import time
import tkinter as tk
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.config import AppSettings
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState, ConnectionType,
    Device, DeviceEndpoint, DeviceKind, DeviceSnapshot,
)
from peripheral_battery_manager.services.windows_system_battery import normalize_power_status
from peripheral_battery_manager.storage.database import BatteryDatabase
from peripheral_battery_manager.ui.dashboard import DashboardPanel, draw_device_outline


ROOT = Path(__file__).parents[1]


class _FakeApp:
    def __init__(self, database):
        self.settings = AppSettings()
        self.database = database
        self.service = SimpleNamespace(
            system_battery_source=object(), source_ids=("windows-system-battery",),
            source_health={}, errors=(), runtime_diagnostics=lambda: {}, snapshots=lambda **_kw: (),
        )
        self._sidebar_user_override = False
        self.ui_font_family = None
        self.ui_errors = []
        self.read_diagnostic_log = lambda: "TEST TRACEBACK\nRuntimeError: diagnostic viewer test"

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


class HistoryRuntimeDispatchTests(unittest.TestCase):
    def test_history_y_axis_title_and_percent_ticks_do_not_overlap_at_high_dpi(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history-dpi.db")
            app = _FakeApp(database)
            dashboard = None
            try:
                root.tk.call("tk", "scaling", 2.35)
                root.geometry("900x650")
                dashboard = DashboardPanel(app, root)
                root.update()
                dashboard.show_page("history")
                root.update()
                canvas = dashboard.history_chart
                # Force one deterministic render after Tk's Configure events settle.
                dashboard._history_chart_render_signature = None
                dashboard._draw_history_chart_impl()
                texts = {
                    canvas.itemcget(item, "text"): item
                    for item in canvas.find_all()
                    if canvas.type(item) == "text"
                }
                axis_box = canvas.bbox(texts["Battery level (%)"])
                tick_box = canvas.bbox(texts["100%"])
                self.assertIsNotNone(axis_box)
                self.assertIsNotNone(tick_box)
                self.assertLess(axis_box[2] + 1, tick_box[0])
                self.assertEqual(app.ui_errors, [])
            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()

    def test_history_page_loads_without_worker_thread_touching_tk(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _FakeApp(database)
            dashboard = None
            try:
                reading = normalize_power_status(0, 0x01, 72, 5400, observed_at=datetime.now(timezone.utc))
                database.record_system_battery_sample(reading)
                root.geometry("1100x760")
                dashboard = DashboardPanel(app, root)
                root.update()
                dashboard.show_page("history")

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not dashboard._history_samples:
                    root.update()
                    time.sleep(0.01)
                root.update()

                self.assertEqual(dashboard.active_page, "history")
                self.assertEqual(dashboard._history_device_id, "windows-system-battery")
                self.assertEqual(len(dashboard._history_samples), 1)
                self.assertEqual(dashboard.history_overview_level.cget("text"), "72%")
                self.assertEqual(dashboard.history_overview_level_note.cget("text"), "Current reading")
                self.assertEqual(set(dashboard.history_stat_labels), {"change", "range", "drain", "runtime"})
                self.assertEqual(len(dashboard.history_metric_cards), 4)
                self.assertNotIn("current", dashboard.history_stat_labels)
                self.assertEqual(app.ui_errors, [])
                self.assertEqual(set(dashboard.history_period_buttons), {24, 168, 720, 8760})
                chart_text = [
                    dashboard.history_chart.itemcget(item, "text")
                    for item in dashboard.history_chart.find_all()
                    if dashboard.history_chart.type(item) == "text"
                ]
                self.assertIn("Battery level (%)", chart_text)
                self.assertIn("100%", chart_text)
                for period in (720, 8760, 24):
                    dashboard.set_history_period(period)
                    self.assertEqual(dashboard._history_period_hours, period)
                    root.update()

                # The selector's Configure handler can fire repeatedly as the
                # frame settles. It must converge instead of reconfiguring the
                # same grid on every event.
                layout_signature = dashboard._history_device_layout_signature
                for _ in range(3):
                    root.update()
                self.assertEqual(dashboard._history_device_layout_signature, layout_signature)
            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()

    def test_history_selector_restores_names_icons_groups_and_sidebar_geometry(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            connected = Device(id="connected-mouse", name="VXE R1 NK", kind=DeviceKind.MOUSE)
            offline = Device(id="offline-keyboard", name="AJAZZ AK820 Pro", kind=DeviceKind.KEYBOARD)
            database.save_devices((connected, offline))
            app = _FakeApp(database)
            dashboard = None
            try:
                dashboard = DashboardPanel(app, root)
                root.geometry("820x640")
                root.update()
                # Resize alone must not collapse the navigation rail.
                self.assertEqual(dashboard.sidebar.cget("width"), 380)
                self.assertEqual(dashboard.sidebar_brand_tile.grid_info()["column"], 0)
                self.assertEqual(dashboard.sidebar_brand_text.grid_info()["column"], 1)

                history_nav_icon = dashboard.nav_buttons["history"][1]
                nav_items_before = tuple(history_nav_icon.find_all())
                nav_coords_before = tuple(
                    tuple(history_nav_icon.coords(item)) for item in nav_items_before
                )
                dashboard.show_page("history")
                root.update()
                dashboard.show_page("settings")
                root.update()
                dashboard.show_page("history")
                root.update()
                self.assertEqual(tuple(history_nav_icon.find_all()), nav_items_before)
                self.assertEqual(
                    tuple(tuple(history_nav_icon.coords(item)) for item in history_nav_icon.find_all()),
                    nav_coords_before,
                )
                dashboard.snapshots = (SimpleNamespace(
                    device=connected, connection_state=ConnectionState.CONNECTED,
                ),)
                dashboard._refresh_history_devices()
                root.update()
                self.assertEqual(dashboard._history_device_groups["connected"], [connected.id])
                self.assertEqual(dashboard._history_device_groups["offline"], [offline.id])
                self.assertEqual(dashboard._history_device_buttons[connected.id][2].cget("text"), "VXE R1 NK")
                self.assertEqual(dashboard._history_device_buttons[offline.id][2].cget("text"), "AJAZZ AK820 Pro")
                self.assertGreater(len(dashboard._history_device_buttons[connected.id][1].find_all()), 0)
                self.assertGreater(len(dashboard._history_device_buttons[offline.id][1].find_all()), 0)
                connected_chip = dashboard._history_device_buttons[connected.id][0]
                self.assertEqual(connected_chip.cget("width"), 300)

                # Switching only restyles the two affected tiles; it does not
                # invoke a full selector re-layout or redraw every icon.
                calls = {"layout": 0}
                original_layout = dashboard._layout_history_device_switcher
                def counted_layout(*args, **kwargs):
                    calls["layout"] += 1
                    return original_layout(*args, **kwargs)
                dashboard._layout_history_device_switcher = counted_layout
                offline_icon = dashboard._history_device_buttons[offline.id][1]
                icon_items_before = tuple(offline_icon.find_all())
                icon_coords_before = tuple(
                    tuple(offline_icon.coords(item)) for item in icon_items_before
                )
                icon_position_before = (offline_icon.winfo_rootx(), offline_icon.winfo_rooty())
                dashboard._history_device_changed(offline.id)
                root.update_idletasks()
                self.assertEqual(calls["layout"], 0)
                self.assertEqual(dashboard._history_device_id, offline.id)
                # Selection changes only the outline/text tint; the icon widget,
                # position and neutral tile surface remain fixed.
                self.assertEqual(
                    dashboard._history_device_buttons[offline.id][0].cget("bg"),
                    dashboard._history_device_buttons[connected.id][0].cget("bg"),
                )
                self.assertNotEqual(
                    dashboard._history_device_buttons[offline.id][0].cget("highlightbackground"),
                    dashboard._history_device_buttons[connected.id][0].cget("highlightbackground"),
                )
                self.assertEqual(tuple(offline_icon.find_all()), icon_items_before)
                self.assertEqual(
                    tuple(tuple(offline_icon.coords(item)) for item in offline_icon.find_all()),
                    icon_coords_before,
                )
                self.assertEqual(
                    (offline_icon.winfo_rootx(), offline_icon.winfo_rooty()), icon_position_before,
                )

                # A connection-group transition moves the same tile; it must
                # not destroy and recreate its icon Canvas.
                connected_icon = dashboard._history_device_buttons[connected.id][1]
                dashboard.snapshots = (SimpleNamespace(
                    device=connected, connection_state=ConnectionState.DISCONNECTED,
                ),)
                dashboard._refresh_history_devices()
                root.update_idletasks()
                self.assertIs(dashboard._history_device_buttons[connected.id][1], connected_icon)
                self.assertTrue(connected_icon.winfo_exists())
                self.assertIn(connected.id, dashboard._history_device_groups["offline"])

                # User-controlled compact mode still works and is reversible.
                dashboard.toggle_sidebar()
                root.update()
                self.assertEqual(dashboard.sidebar.cget("width"), 108)
                dashboard.toggle_sidebar()
                root.update()
                self.assertEqual(dashboard.sidebar.cget("width"), 380)
            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()


    def test_dashboard_refresh_rebuilds_only_the_card_with_changed_battery_data(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _FakeApp(database)
            dashboard = None
            try:
                dashboard = DashboardPanel(app, root)
                root.geometry("1200x800")
                root.update()
                now = datetime.now(timezone.utc)

                def make_snapshot(device_id, display_name, level):
                    device = Device(id=device_id, name=display_name, kind=DeviceKind.MOUSE)
                    endpoint = DeviceEndpoint(
                        id=f"{device_id}-receiver", device_id=device_id,
                        connection_type=ConnectionType.WIRELESS_2_4_GHZ,
                        hardware_id=f"test-{device_id}",
                        connection_state=ConnectionState.CONNECTED,
                    )
                    observation = BatteryObservation(
                        device_id=device_id, endpoint_id=endpoint.id, level=level,
                        charging_state=ChargingState.DISCHARGING, source="test",
                        quality=BatteryQuality.VERIFIED, observed_at=now,
                    )
                    return DeviceSnapshot(
                        device=device, endpoints=(endpoint,),
                        connection_state=ConnectionState.CONNECTED,
                        connection_evidence="test", latest_observation=observation,
                        last_active_at=now, battery_age_seconds=1.0,
                        is_battery_stale=False, within_display_retention=True,
                    )

                first = make_snapshot("mouse-a", "Mouse A", 80)
                second = make_snapshot("mouse-b", "Mouse B", 60)
                dashboard.snapshots = (first, second)
                dashboard._render_device_cards()
                root.update()
                first_card = dashboard._card_frames[first.device.id]
                second_card = dashboard._card_frames[second.device.id]

                changed_second = make_snapshot("mouse-b", "Mouse B", 59)
                dashboard.snapshots = (first, changed_second)
                dashboard._render_device_cards()
                root.update()

                self.assertIs(dashboard._card_frames[first.device.id], first_card)
                self.assertTrue(first_card.winfo_exists())
                self.assertIsNot(dashboard._card_frames[second.device.id], second_card)
                self.assertFalse(second_card.winfo_exists())
            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()

    def test_support_diagnostic_log_opens_a_read_only_viewer(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _FakeApp(database)
            dashboard = None
            try:
                dashboard = DashboardPanel(app, root)
                root.geometry("1000x700")
                root.update()
                dashboard._support_view_diagnostic_log()
                root.update()
                dialogs = [child for child in root.winfo_children()
                           if isinstance(child, tk.Toplevel) and child.title() == "PBM diagnostic log"]
                self.assertEqual(len(dialogs), 1)
                dialog = dialogs[0]
                stack = list(dialog.winfo_children())
                text_widgets = []
                while stack:
                    widget = stack.pop()
                    if isinstance(widget, tk.Text):
                        text_widgets.append(widget)
                    try:
                        stack.extend(widget.winfo_children())
                    except tk.TclError:
                        pass
                self.assertEqual(len(text_widgets), 1)
                self.assertIn("RuntimeError: diagnostic viewer test", text_widgets[0].get("1.0", "end"))
                self.assertEqual(str(text_widgets[0].cget("state")), "disabled")
                dialog.destroy()
            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()

    def test_laptop_history_selector_uses_a_distinct_laptop_glyph(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        try:
            canvas = tk.Canvas(root, width=26, height=26, bg="#FFFFFF", highlightthickness=0)
            draw_device_outline(canvas, "laptop", "#333333", 22)
            self.assertGreaterEqual(len(canvas.find_all()), 4)
        finally:
            root.destroy()

    def test_global_scroll_router_handles_history_canvas_and_mouse_buttons(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            app = _FakeApp(database)
            dashboard = None
            try:
                dashboard = DashboardPanel(app, root)
                root.geometry("1000x700")
                root.update()
                dashboard.show_page("history")
                root.update()
                canvas = dashboard.history_scroll_canvas
                canvas.configure(scrollregion=(0, 0, 500, 5000))
                canvas.yview_moveto(0)
                event = SimpleNamespace(widget=dashboard.history_body, state=0, delta=-120, num=0)
                self.assertTrue(dashboard.scroll_from_mousewheel(event))
                root.update_idletasks()
                self.assertGreater(canvas.yview()[0], 0.0)

                canvas.yview_moveto(0)
                event = SimpleNamespace(widget=dashboard.history_body, state=0, delta=0, num=5)
                self.assertTrue(dashboard.scroll_from_mousewheel(event))
                root.update_idletasks()
                self.assertGreater(canvas.yview()[0], 0.0)

            finally:
                if dashboard is not None:
                    try:
                        dashboard.destroy()
                    except tk.TclError:
                        pass
                try:
                    root.destroy()
                except tk.TclError:
                    pass
                database.close()


if __name__ == "__main__":
    unittest.main()
