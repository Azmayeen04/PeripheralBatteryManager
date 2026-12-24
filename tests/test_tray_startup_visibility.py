from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from peripheral_battery_manager.ui import tray_app


ROOT = Path(__file__).parents[1]
TRAY_SOURCE = ROOT / "peripheral_battery_manager" / "ui" / "tray_app.py"


class FakeTrayIcon:
    def __init__(self):
        self.visible = False


class TrayStartupVisibilityTests(unittest.TestCase):
    def test_custom_windows_setup_explicitly_shows_icon_after_theming(self):
        icon = FakeTrayIcon()
        with patch.object(tray_app, "_apply_windows_system_menu_theme_to_icon", return_value=True):
            tray_app._setup_windows_tray_icon(icon)
        self.assertTrue(icon.visible)

    def test_icon_is_still_shown_when_optional_menu_theming_is_unavailable(self):
        icon = FakeTrayIcon()
        with patch.object(tray_app, "_apply_windows_system_menu_theme_to_icon", return_value=False):
            tray_app._setup_windows_tray_icon(icon)
        self.assertTrue(icon.visible)

    def test_icon_is_shown_even_if_theme_setup_raises(self):
        icon = FakeTrayIcon()
        with patch.object(tray_app, "_apply_windows_system_menu_theme_to_icon", side_effect=OSError("uxtheme unavailable")):
            with self.assertRaises(OSError):
                tray_app._setup_windows_tray_icon(icon)
        self.assertTrue(icon.visible)

    def test_windows_run_path_uses_visibility_aware_setup_callback(self):
        tree = ast.parse(TRAY_SOURCE.read_text(encoding="utf-8"))
        run_icon = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_run_icon"
        )
        source = ast.unparse(run_icon)
        self.assertIn("setup=_setup_windows_tray_icon", source)
        self.assertNotIn("setup=_apply_windows_system_menu_theme_to_icon", source)


if __name__ == "__main__":
    unittest.main()
