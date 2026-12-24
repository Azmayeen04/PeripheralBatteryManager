from __future__ import annotations

import ast
import zipfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from peripheral_battery_manager.models import ConnectionState, Device, DeviceKind
from peripheral_battery_manager.ui.dashboard import (
    configure_combobox_theme, draw_device_outline, palette_for_theme,
    split_history_device_groups,
)


ROOT = Path(__file__).parents[1]
DASHBOARD = ROOT / "peripheral_battery_manager" / "ui" / "dashboard.py"


class HistorySelectorTests(unittest.TestCase):
    def test_connected_and_offline_groups_are_distinct_and_keep_history_devices(self):
        connected_device = Device(id="connected", name="Connected mouse", kind=DeviceKind.MOUSE)
        offline_device = Device(id="offline", name="Offline keyboard", kind=DeviceKind.KEYBOARD)
        missing_snapshot_device = Device(id="not-visible", name="Not visible", kind=DeviceKind.HEADSET)
        snapshots = (
            SimpleNamespace(device=connected_device, connection_state=ConnectionState.CONNECTED),
            SimpleNamespace(device=offline_device, connection_state=ConnectionState.DISCONNECTED),
        )

        connected, offline = split_history_device_groups(
            (connected_device, offline_device, missing_snapshot_device), snapshots,
        )

        self.assertEqual([device.id for device in connected], ["connected"])
        self.assertEqual([device.id for device in offline], ["offline", "not-visible"])

    def test_history_selector_has_non_wrapping_names_and_persistent_group_empty_states(self):
        tree = ast.parse(DASHBOARD.read_text(encoding="utf-8"))
        methods = {
            node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        refresh = methods["_refresh_history_devices"]
        label_calls = [
            node for node in ast.walk(refresh)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Label"
        ]
        self.assertTrue(any(
            keyword.arg == "wraplength"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == 0
            for call in label_calls for keyword in call.keywords
        ))
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("No connected devices", source)
        self.assertIn("No offline devices", source)
        self.assertNotIn('Offline · saved history', source)
        refresh = next(node for node in ast.walk(ast.parse(source))
                       if isinstance(node, ast.FunctionDef) and node.name == "_refresh_history_devices")
        card_text = [node.value for node in ast.walk(refresh)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        self.assertNotIn("Connected", card_text)
        self.assertNotIn("Offline", card_text)
        self.assertIn('"CONNECTED"', source)
        self.assertIn('"OFFLINE"', source)
        self.assertIn('text=device.display_name', source)
        self.assertIn('width=300, height=58', source)
        self.assertIn('height=28', source)
        self.assertIn('icon.place(x=10, rely=0.5, anchor="w", width=28, height=28)', source)
        self.assertIn('name_slot.place', source)
        self.assertIn('chip.destroy()', source)
        self.assertNotIn('for child in chips.winfo_children():', ast.unparse(refresh))
        layout = methods["_layout_history_device_switcher"]
        self.assertNotIn("self._history_device_id", ast.unparse(layout))
        self.assertNotIn("icon.delete", ast.unparse(layout))
        self.assertIn("history_device_switcher.grid_columnconfigure", ast.unparse(layout))
        changed = methods["_history_device_changed"]
        self.assertNotIn("_layout_history_device_switcher", ast.unparse(changed))
        self.assertIn('"laptop", "connected", "offline"', source)

    def test_history_icon_archive_contains_theme_variants_for_supported_devices(self):
        archive_path = ROOT / "assets" / "device_icons.zip"
        self.assertTrue(archive_path.is_file())
        with zipfile.ZipFile(archive_path) as archive:
            names = set(archive.namelist())
            for kind in ("mouse", "keyboard", "headset", "earbuds", "speaker", "controller", "phone"):
                for tint in ("B9B5D7", "625E81", "7041D9"):
                    for size in (22, 58, 62):
                        name = f"device_icons/{kind}_{tint}_{size}.png"
                        self.assertIn(name, names)
                        self.assertTrue(archive.read(name).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_dropdown_popup_palette_is_configured(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn('"*TCombobox*Listbox.background": palette["card"]', source)
        self.assertIn('"*TCombobox*Listbox.selectBackground": palette["accent_dim"]', source)
        self.assertIn('"*TCombobox*Listbox.foreground": palette["text"]', source)
        self.assertIn('"*TCombobox*Listbox.font": (font_family, int(font_size))', source)

    def test_dropdown_popup_uses_active_palette_and_font_with_spaced_family(self):
        import tkinter as tk
        from tkinter import ttk

        for theme in ("light", "dark"):
            try:
                root = tk.Tk()
            except tk.TclError as exc:
                self.skipTest(f"Tk display is unavailable: {exc}")
            root.withdraw()
            try:
                palette = palette_for_theme(theme, accent_color="#9565F7")
                configure_combobox_theme(root, palette, "Segoe UI", 9)
                combo = ttk.Combobox(
                    root, values=("Mouse", "Keyboard"), state="readonly", style="PBM.TCombobox",
                )
                combo.pack()
                root.update_idletasks()
                popdown = str(root.tk.call("ttk::combobox::PopdownWindow", combo))
                root.tk.call("ttk::combobox::Post", combo)
                root.update_idletasks()
                children = root.tk.splitlist(root.tk.call("winfo", "children", popdown))
                listbox = None
                for child in children:
                    for nested in root.tk.splitlist(root.tk.call("winfo", "children", child)):
                        if root.tk.call("winfo", "class", nested) == "Listbox":
                            listbox = str(nested)
                            break
                    if listbox:
                        break
                self.assertIsNotNone(listbox, "Combobox popup listbox was not created")
                self.assertEqual(root.tk.call(listbox, "cget", "-background"), palette["card"])
                self.assertEqual(root.tk.call(listbox, "cget", "-foreground"), palette["text"])
                self.assertEqual(root.tk.call(listbox, "cget", "-selectbackground"), palette["accent_dim"])
                self.assertEqual(root.tk.call(listbox, "cget", "-activestyle"), "none")
                self.assertEqual(
                    root.tk.splitlist(root.tk.call(listbox, "cget", "-font")), ("Segoe UI", "9"),
                )
            finally:
                root.destroy()

    def test_visible_device_icon_survives_photo_cache_eviction(self):
        import tkinter as tk
        from peripheral_battery_manager.ui.dashboard import _REFERENCE_DEVICE_ICON_COLORS

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        root.withdraw()
        canvases = []
        try:
            first = tk.Canvas(root, width=28, height=28, bg="#24293A")
            first.pack()
            canvases.append(first)
            draw_device_outline(first, DeviceKind.MOUSE, "#" + _REFERENCE_DEVICE_ICON_COLORS[0], 22)
            first_item = next(item for item in first.find_all() if first.type(item) == "image")
            first_name = first.itemcget(first_item, "image")
            first_photo = first._pbm_photo_image

            # Force more than the bounded per-root cache capacity using distinct
            # approved icon tints. The first icon must remain a live Tk image.
            kinds = (
                DeviceKind.MOUSE, DeviceKind.KEYBOARD, DeviceKind.HEADSET,
                DeviceKind.EARBUDS, DeviceKind.SPEAKER, DeviceKind.CONTROLLER,
                DeviceKind.PHONE,
            )
            for index, color in enumerate(_REFERENCE_DEVICE_ICON_COLORS[1:]):
                canvas = tk.Canvas(root, width=28, height=28, bg="#24293A")
                canvas.pack()
                canvases.append(canvas)
                draw_device_outline(canvas, kinds[index % len(kinds)], "#" + color, 22)
            root.update_idletasks()
            self.assertIs(first._pbm_photo_image, first_photo)
            self.assertEqual(first.itemcget(first_item, "image"), first_name)
            self.assertGreater(int(root.tk.call("image", "width", first_name)), 0)
        finally:
            for canvas in canvases:
                try:
                    canvas.destroy()
                except tk.TclError:
                    pass
            root.destroy()

    def test_device_category_combobox_uses_pbms_theme_style(self):
        tree = ast.parse(DASHBOARD.read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Combobox"
        ]
        self.assertGreaterEqual(len(calls), 5)
        for call in calls:
            style = next((keyword.value for keyword in call.keywords if keyword.arg == "style"), None)
            self.assertIsNotNone(style, "Every PBM combobox must explicitly use the themed style")
            self.assertIsInstance(style, ast.Constant)
            self.assertEqual(style.value, "PBM.TCombobox")

    def test_approved_icons_render_as_real_tk_image_items(self):
        import tkinter as tk

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display is unavailable: {exc}")
        root.withdraw()
        try:
            for kind in (
                DeviceKind.MOUSE, DeviceKind.KEYBOARD, DeviceKind.HEADSET,
                DeviceKind.EARBUDS, DeviceKind.SPEAKER, DeviceKind.CONTROLLER,
                DeviceKind.PHONE,
            ):
                canvas = tk.Canvas(root, width=26, height=26, bg="#24293A")
                canvas.pack()
                draw_device_outline(canvas, kind, "#B6B6C7", 22)
                root.update_idletasks()
                image_items = [item for item in canvas.find_all() if canvas.type(item) == "image"]
                self.assertEqual(len(image_items), 1, kind.value)
                image_name = canvas.itemcget(image_items[0], "image")
                self.assertGreater(int(root.tk.call("image", "width", image_name)), 0)
                self.assertIsNotNone(getattr(canvas, "_pbm_photo_image", None))
                self.assertEqual(str(canvas._pbm_photo_image), image_name)
                canvas.destroy()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
