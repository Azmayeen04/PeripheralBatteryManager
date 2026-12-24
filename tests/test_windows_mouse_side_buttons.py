from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
TRAY = ROOT / "peripheral_battery_manager" / "ui" / "tray_app.py"
DASHBOARD = ROOT / "peripheral_battery_manager" / "ui" / "dashboard.py"


class WindowsMouseSideButtonTests(unittest.TestCase):
    def test_side_buttons_are_not_intercepted_by_global_hook(self):
        tray = TRAY.read_text(encoding="utf-8")
        self.assertNotIn("SetWindowsHookExW", tray)
        self.assertNotIn("WH_MOUSE_LL", tray)
        self.assertNotIn("wm_xbuttondown", tray)
        self.assertNotIn("_install_mouse_side_button_hook", tray)
        self.assertNotIn('bind_all("<Button-8>"', tray)
        self.assertNotIn('bind_all("<Button-9>"', tray)

    def test_no_mouse_backstack_can_close_or_navigate_the_app(self):
        tray = TRAY.read_text(encoding="utf-8")
        dashboard = DASHBOARD.read_text(encoding="utf-8")
        self.assertNotIn('command == "navigate"', tray)
        self.assertNotIn("_navigate_mouse_side_button", tray)
        self.assertNotIn("navigate_history", dashboard)
        self.assertNotIn("_navigation_history", dashboard)

    def test_normal_mousewheel_router_is_retained(self):
        tray = TRAY.read_text(encoding="utf-8")
        self.assertIn('bind_all("<MouseWheel>"', tray)
        self.assertIn('bind_all("<Button-4>"', tray)
        self.assertIn('bind_all("<Button-5>"', tray)


if __name__ == "__main__":
    unittest.main()
