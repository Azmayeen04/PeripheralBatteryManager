from __future__ import annotations

import ast
import unittest
from pathlib import Path

from peripheral_battery_manager.ui.dashboard import LIGHT


ROOT = Path(__file__).parents[1]
DASHBOARD = ROOT / "peripheral_battery_manager" / "ui" / "dashboard.py"
TRAY = ROOT / "peripheral_battery_manager" / "ui" / "tray_app.py"


def source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def functions(path: Path):
    tree = ast.parse(source(path))
    return {node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


class V032RegressionTests(unittest.TestCase):
    def test_light_theme_has_separated_layered_surfaces(self):
        self.assertNotEqual(LIGHT["window"], LIGHT["sidebar"])
        self.assertNotEqual(LIGHT["window"], LIGHT["surface"])
        self.assertNotEqual(LIGHT["surface"], LIGHT["card"])
        self.assertNotEqual(LIGHT["card"], LIGHT["card_hover"])

    def test_every_notification_spinbox_uses_pbms_theme(self):
        tree = ast.parse(source(DASHBOARD))
        spinboxes = [node for node in ast.walk(tree)
                     if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute)
                     and node.func.attr == "Spinbox"]
        self.assertGreaterEqual(len(spinboxes), 3)
        for call in spinboxes:
            style = next((keyword.value for keyword in call.keywords if keyword.arg == "style"), None)
            self.assertIsInstance(style, ast.Constant)
            self.assertEqual(style.value, "PBM.TSpinbox")

    def test_settings_action_bar_is_reserved_before_expanding_content(self):
        text = source(DASHBOARD)
        footer_pack = text.index('footer.pack(side="bottom", fill="x", pady=(8, 0))')
        body_pack = text.index('settings_layout.pack(side="top", fill="both", expand=True)', footer_pack)
        self.assertLess(footer_pack, body_pack)

    def test_about_page_uses_scrollable_responsive_container(self):
        method = functions(DASHBOARD)["_build_about_page"]
        call_names = [node.func.attr for node in ast.walk(method)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
        self.assertIn("Scrollbar", call_names)
        self.assertIn("create_window", call_names)
        scroll = functions(DASHBOARD)["scroll_from_mousewheel"]
        scroll_text = ast.unparse(scroll)
        self.assertIn("about_canvas", scroll_text)
        self.assertIn("yview_scroll", scroll_text)
        self.assertIn('canvas.itemconfigure(window_id, width=event.width)', source(DASHBOARD))

    def test_support_exposes_view_export_and_open_diagnostic_log_actions(self):
        text = source(DASHBOARD)
        self.assertIn('"Application diagnostics & local data"', text)
        self.assertIn('"View diagnostic log"', text)
        self.assertIn('"Export log"', text)
        self.assertIn('"Open data folder"', text)
        methods = functions(DASHBOARD)
        self.assertIn("_support_view_diagnostic_log", methods)
        self.assertIn("_support_export_diagnostic_log", methods)
        self.assertIn("read_diagnostic_log", ast.unparse(methods["_support_view_diagnostic_log"]))
        export_method = ast.unparse(methods["_support_export_diagnostic_log"])
        self.assertIn("_redact_crash_log", export_method)

    def test_tray_command_pump_is_separate_and_fast(self):
        methods = functions(TRAY)
        pump = methods["_schedule_command_pump"]
        default = pump.args.defaults[0]
        self.assertIsInstance(default, ast.Constant)
        self.assertEqual(default.value, 100)
        open_panel = methods["open_panel"]
        calls = [node.func.attr for node in ast.walk(open_panel)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
        self.assertNotIn("refresh_view", calls)
        self.assertIn('self.root.after(60, self._refresh_panel_from_cache)', source(TRAY))
        panel_refresh = ast.unparse(functions(TRAY)["_refresh_panel_from_cache"])
        self.assertIn("self.refresh_view(force=False)", panel_refresh)
        self.assertNotIn("force=True", panel_refresh)

    def test_tray_icon_images_are_only_rendered_after_signature_changes(self):
        method = functions(TRAY)["sync"]
        call_names = [node.func.id if isinstance(node.func, ast.Name)
                      else node.func.attr if isinstance(node.func, ast.Attribute) else ""
                      for node in ast.walk(method) if isinstance(node, ast.Call)]
        self.assertIn("render_image", call_names)
        text = source(TRAY)
        self.assertIn('if existing is not None and self.icon_signatures.get(key) == signature:', text)
        self.assertNotIn('thread.join(timeout=1.0)', text)

    def test_windhawk_owns_frame_and_backdrop_apis(self):
        text = source(TRAY)
        dashboard = source(DASHBOARD)
        self.assertNotIn("WS_EX_LAYERED", text)
        self.assertNotIn("SetWindowRgn", text)
        self.assertNotIn("DwmExtendFrameIntoClientArea", text)
        self.assertNotIn("MARGINS(-1, -1, -1, -1)", text)
        self.assertNotIn("backdrop_type = ctypes.c_int(2)", text)
        self.assertIn("_native_titlebar_palette_signature", text)
        self.assertNotIn('self.root.bind("<FocusIn>"', text)
        self.assertNotIn("external_backdrop_var", dashboard)

    def test_tray_only_refresh_does_not_force_dashboard_rerender(self):
        method = ast.unparse(functions(TRAY)["_refresh_view_impl"])
        self.assertIn("tray_signature", method)
        self.assertIn("dashboard_signature", method)
        self.assertIn("dashboard_signature != self._dashboard_signature", method)
        self.assertIn("force or tray_changed", method)
        self.assertNotIn("if force or dashboard_signature", method)
        self.assertIn("self.settings.tray_display_mode", method)
        self.assertIn("self.settings.font_size", method)

    def test_tray_uses_one_native_menu_for_right_click_and_default_open_for_left_click(self):
        text = source(TRAY)
        self.assertIn('p.MenuItem("Open PBM", lambda icon, item: self._post("open"), default=True)', text)
        self.assertNotIn("_show_left_click_menu", text)
        self.assertNotIn("CreatePopupMenu", text)
        self.assertNotIn("TrackPopupMenuEx", text)

    def test_background_history_results_use_bounded_polling(self):
        method = ast.unparse(functions(DASHBOARD)["_schedule_background_ui_poll"])
        self.assertIn("after(30, self._drain_background_ui_results)", method)

    def test_history_has_no_loading_or_long_estimator_copy(self):
        text = source(DASHBOARD)
        self.assertNotIn("Loading battery history", text)
        self.assertIn('self.history_stat_labels["runtime"].configure', text)
        self.assertNotIn('Empty in {remaining}', text)
        self.assertNotIn("recency-weighted robust trend", text)
        self.assertNotIn("Drag the timeline bar or Shift + mouse wheel", text)

    def test_creator_link_does_not_require_webbrowser_in_the_frozen_windows_build(self):
        dashboard = source(DASHBOARD)
        build = (ROOT / "build" / "Build_PBM_Windows.ps1").read_text(encoding="utf-8")
        self.assertIn("os.startfile(url)", dashboard)
        self.assertNotIn("import webbrowser", dashboard.split("def _open_creator_page", 1)[0])
        self.assertNotIn("'--hidden-import', 'webbrowser'", build)

    def test_native_titlebar_theme_is_cached_and_reapplied_after_theme_switch(self):
        text = source(TRAY)
        self.assertIn('hwnd, 20, ctypes.byref(dark_mode)', text)
        self.assertIn('hwnd, 19, ctypes.byref(dark_mode)', text)
        self.assertIn('if palette_signature == self._native_titlebar_palette_signature:', text)
        self.assertNotIn('self.root.after(180, self._apply_native_titlebar_theme)', text)

    def test_page_navigation_raises_cached_page_and_defers_data_refresh(self):
        method = ast.unparse(functions(DASHBOARD)["show_page"])
        self.assertIn("target.place", method)
        self.assertIn("target.tkraise()", method)
        self.assertIn("self.root.after(16", method)
        self.assertIn("page == self.active_page", method)
        self.assertNotIn("for frame in self.pages.values()", method)

    def test_history_switcher_uses_wider_cards_and_minimal_overview(self):
        text = source(DASHBOARD)
        self.assertIn("width=300, height=58", text)
        self.assertIn('_label(device_picker, "DEVICES"', text)
        self.assertIn('text=f"{sample.level}%"', text)
        self.assertIn('self.history_overview_connection.configure(text=f"System battery · {ac_text}")', text)
        self.assertIn('self.history_overview_level_note.configure', text)
        overview = ast.unparse(functions(DASHBOARD)["_render_history_device_overview"])
        self.assertNotIn("endpoint_count", overview)

    def test_small_window_size_is_allowed(self):
        self.assertIn('self.root.minsize(760, 440)', source(TRAY))
        self.assertIn('self._sidebar_expanded_width = 380', source(DASHBOARD))
        self.assertIn('self._sidebar_collapsed_width = 108', source(DASHBOARD))

    def test_sidebar_keeps_full_width_until_user_toggles_and_brand_order_is_fixed(self):
        text = source(DASHBOARD)
        self.assertNotIn("def apply_responsive_sidebar", text)
        method = ast.unparse(functions(DASHBOARD)["_apply_sidebar_layout"])
        self.assertIn("self.sidebar_brand_tile.grid_configure", method)
        self.assertIn("self.sidebar_brand_text.grid_remove()", method)
        self.assertIn('self._sidebar_collapsed = False', text)

    def test_light_theme_selected_tile_uses_stronger_accent_blend(self):
        method = functions(DASHBOARD)["_refresh_theme_choice_buttons"]
        text = ast.unparse(method)
        self.assertIn('_mix_hex(self.c[\'accent\'], self.c[\'card\'], 0.18)', text)
        self.assertIn('highlightthickness=2 if active else 1', text)

    def test_support_page_reflows_text_and_stacks_utility_action(self):
        method = functions(DASHBOARD)["_build_support_page"]
        text = ast.unparse(method)
        self.assertIn('self.support_discovery_text.configure(wraplength=text_width)', text)
        self.assertIn('if width < 520', text)
        self.assertIn("for button in (self.support_view_log_button, self.support_export_log_button, self.support_data_folder_button)", text)
        self.assertIn("button.pack(anchor='w', fill='x', pady=(0, 6))", text)

    def test_settings_and_about_copy_are_minimal_and_aligned(self):
        text = source(DASHBOARD)
        self.assertNotIn("Windhawk controls its own translucent frame", text)
        self.assertNotIn("Extend effects into entire window", text)
        self.assertIn('kwargs.setdefault("anchor", "w")', text)
        self.assertIn('kwargs.setdefault("justify", "left")', text)
        self.assertIn('"Dashboard", size=25, bold=True', text)
        self.assertIn('self.page_title.configure(text=titles[page][0])', text)
        self.assertIn('"Battery monitoring for wireless peripherals and this laptop."', text)
        self.assertIn('"PROJECT PRIORITIES"', text)
        self.assertIn('"PERFORMANCE TARGETS"', text)
        self.assertNotIn('"Battery history", "Charts, drain rate', text)

    def test_clicking_current_page_is_a_noop(self):
        method = ast.unparse(functions(DASHBOARD)["show_page"])
        self.assertIn('if page == self.active_page and page in self.pages:', method)
        self.assertIn('self.refresh_view(force=False)', ast.unparse(functions(TRAY)["_refresh_panel_from_cache"]))


if __name__ == "__main__":
    unittest.main()
