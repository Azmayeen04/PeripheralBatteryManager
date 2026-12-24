"""Windows tray UI and compact device panel.

The UI consumes cached DeviceSnapshot objects only. It never enumerates HID or
Windows Bluetooth devices and never sends hardware reports.
"""

from __future__ import annotations

import os
import queue
import threading
import sys
import subprocess
import time
import traceback
import tkinter as tk
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Iterable, Optional, Sequence

from .. import __version__
from ..config import AppSettings, save_settings
from ..models import DeviceKind, ChargingState, ConnectionState, ConnectionType, DeviceSnapshot, connection_state_label
from ..performance import ProcessPerformanceSampler, summarize_event_loop_samples
from ..services.notifications import BatteryAlert, NotificationEngine
from ..services.usage_tracking import UsageTracker
from ..services.charging_inference import rising_battery_indicates_charging
from .dashboard import DashboardPanel, connection_method_text
from .device_preferences import is_wired_only, ordered_devices


def windows_lresult_type(wintypes_module, ctypes_module):
    """Return a pointer-sized Windows LRESULT type across Python versions.

    Some CPython builds do not expose wintypes.LRESULT. Win32 LRESULT is a
    signed pointer-sized integer, so c_ssize_t is the correct portable fallback.
    """
    return getattr(wintypes_module, "LRESULT", ctypes_module.c_ssize_t)


def _enable_windows_dpi_awareness() -> None:
    """Enable per-monitor-v2 DPI awareness before creating the Tk window."""
    if os.name != "nt":
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        setter = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if setter is not None:
            setter.argtypes = [ctypes.c_void_p]
            setter.restype = ctypes.c_int
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 is the pseudo-handle -4.
            if setter(ctypes.c_void_p(-4)):
                return
        try:
            shcore = ctypes.windll.shcore
            shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            # Tk may already have established process DPI awareness through its manifest.
            pass
    except Exception:
        # DPI awareness is an enhancement; it must never prevent startup.
        pass


def _connection_label(snapshot: DeviceSnapshot) -> str:
    return connection_state_label(snapshot.connection_state)


def _transport_label(snapshot: DeviceSnapshot) -> str:
    """Show the currently active connection, not every mode a device supports."""
    return connection_method_text(snapshot)


def should_collect_detailed_diagnostics(active_page, window_visible, capture_active=False) -> bool:
    """Run expensive diagnostic grouping only while Support is visible.

    Extended capture deliberately defers aggregation until completion.
    """
    return bool(not capture_active and active_page == "support" and window_visible)


def should_sample_runtime_diagnostics(active_page, window_visible, capture_active=False) -> bool:
    """Keep high-resolution event-loop timing opt-in in release builds."""
    return bool(capture_active or (active_page == "support" and window_visible))


def should_sample_process_resources(_active_page=None, _window_visible=None, _capture_active=False) -> bool:
    """Use the existing maintenance tick for a cheap, continuous CPU/memory sample."""
    return True


def battery_label(snapshot: DeviceSnapshot, *, inferred_charging: bool = False) -> str:
    observation = snapshot.latest_observation
    if observation is None or observation.level is None:
        return "—"
    not_live = snapshot.is_battery_stale or snapshot.connection_state != ConnectionState.CONNECTED
    suffix = " (last known)" if not_live else ""
    if observation.charging_state == ChargingState.CHARGING:
        suffix += " · Was charging" if not_live else " · Charging"
    elif inferred_charging and not not_live:
        suffix += " · Charging (inferred from rising readings)"
    elif observation.charging_state == ChargingState.FULL:
        suffix += " · Last status: full" if not_live else " · Full"
    return f"{observation.level}%{suffix}"


def age_label(snapshot: DeviceSnapshot) -> str:
    age = snapshot.battery_age_seconds
    if age is None:
        return "No reading"
    seconds = max(0, int(age))
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h {minutes % 60}m ago"
    return f"{hours // 24}d ago"


def tray_visible_snapshots(
    snapshots: Iterable[DeviceSnapshot], settings: AppSettings
) -> tuple[DeviceSnapshot, ...]:
    """Select devices eligible for tray icons, independently of Dashboard visibility."""
    result = []
    hidden_ids = set(settings.hidden_device_ids)
    for snapshot in snapshots:
        device = snapshot.device
        # Device.hidden controls Dashboard visibility only. Do not let it
        # suppress a device whose independent show_in_tray preference is on.
        if not device.show_in_tray or device.id in hidden_ids:
            continue
        if not settings.show_wired_devices and is_wired_only(snapshot):
            continue
        if not device.monitoring_enabled:
            continue
        active = snapshot.connection_state == ConnectionState.CONNECTED
        retained = snapshot.within_display_retention
        if not (active or retained or settings.show_offline_devices):
            continue
        result.append(snapshot)
    preferred = {device_id: index for index, device_id in enumerate(settings.device_order)}
    return tuple(sorted(result, key=lambda s: (
        0 if s.device.id in preferred else 1,
        preferred.get(s.device.id, s.device.sort_order),
        s.device.sort_order, s.device.display_name.casefold(),
    )))


def _level_for_icon(snapshot: DeviceSnapshot) -> Optional[int]:
    """Return only a fresh measured level; stale cache never fills the icon."""
    observation = snapshot.latest_observation
    if (observation is None or observation.level is None or snapshot.is_battery_stale
            or snapshot.connection_state != ConnectionState.CONNECTED):
        return None
    return observation.level


def make_battery_icon(level: Optional[int], charging: bool = False, size: int = 128, stale: bool = False):
    """Render a small neutral battery symbol with an optional level/charge cue."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    scale = size / 64.0
    def box(values):
        return tuple(round(v * scale) for v in values)

    if stale:
        color = (132, 140, 150, 205)
    elif level is None:
        color = (137, 145, 156, 235)
    elif level <= 15:
        color = (224, 86, 86, 245)
    elif level <= 35:
        color = (222, 166, 71, 245)
    else:
        color = (105, 176, 132, 245)

    # Battery body and terminal.
    draw.rounded_rectangle(box((7, 15, 53, 49)), radius=round(7 * scale),
                           outline=color, width=max(2, round(4 * scale)))
    draw.rounded_rectangle(box((54, 25, 60, 39)), radius=round(2 * scale), fill=color)

    # Fill represents the current reading; unknown values remain an empty outline.
    if level is not None:
        inner_left, inner_top, inner_right, inner_bottom = box((12, 20, 48, 44))
        fill_width = round((inner_right - inner_left) * level / 100)
        if fill_width > 0:
            draw.rounded_rectangle((inner_left, inner_top, inner_left + fill_width, inner_bottom),
                                   radius=round(3 * scale), fill=color)

    if charging:
        bolt = [
            (round(35 * scale), round(8 * scale)),
            (round(23 * scale), round(34 * scale)),
            (round(32 * scale), round(34 * scale)),
            (round(27 * scale), round(56 * scale)),
            (round(43 * scale), round(27 * scale)),
            (round(34 * scale), round(27 * scale)),
        ]
        draw.polygon(bolt, fill=(91, 177, 238, 255))
    return image


def make_device_icon(
    kind, level: Optional[int], charging: bool = False, size: int = 128, stale: bool = False
):
    """Render a recognizable peripheral glyph with a battery-level bar.

    Individual notification-area icons identify the device category. The coloured
    bar communicates charge at a glance; the exact percentage remains in the
    Windows hover tooltip because text becomes unreadable at 16px tray size.
    """
    from PIL import Image, ImageDraw

    raw_kind = getattr(kind, "value", kind)
    if not isinstance(raw_kind, str):
        raw_kind = "other"
    raw_kind = raw_kind.casefold().replace("-", "_").replace(" ", "_")
    aliases = {
        "gamepad": "controller", "gaming_controller": "controller",
        "headphones": "headset", "headphone": "headset", "earbud": "earbuds",
        "airpods": "earbuds", "smart_watch": "smartwatch", "display": "monitor",
        "screen": "monitor", "camera": "webcam", "unknown": "other",
    }
    glyph = aliases.get(raw_kind, raw_kind)

    # Draw at 4x vector-like resolution, then export at the larger 128px
    # default source size. Windows still chooses the final notification-area slot.
    factor = 4
    canvas_size = 64 * factor
    image = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def xy(values):
        return tuple(round(v * factor) for v in values)

    line = 6 * factor
    outline = (78, 91, 107, 255) if not stale else (111, 122, 135, 255)
    fill = (211, 222, 233, 255) if not stale else (164, 173, 183, 235)
    detail = (82, 96, 113, 255) if not stale else (112, 123, 136, 255)

    if glyph == "mouse":
        draw.rounded_rectangle(xy((9, 0, 55, 52)), radius=xy((18, 18))[0],
                               fill=fill, outline=outline, width=line)
        draw.line(xy((32, 4, 32, 27)), fill=detail, width=4 * factor)
        draw.rounded_rectangle(xy((28, 10, 36, 24)), radius=3 * factor, fill=detail)
    elif glyph == "keyboard":
        draw.rounded_rectangle(xy((1, 2, 63, 52)), radius=7 * factor,
                               fill=fill, outline=outline, width=line)
        for row_y in (11, 25):
            for col_x in (7, 19, 31, 43, 55):
                draw.rounded_rectangle(xy((col_x, row_y, col_x + 7, row_y + 8)),
                                       radius=2 * factor, fill=detail)
        draw.rounded_rectangle(xy((17, 40, 47, 48)), radius=2 * factor, fill=detail)
    elif glyph == "headset":
        draw.arc(xy((2, -3, 62, 55)), start=185, end=355, fill=outline, width=8 * factor)
        draw.rounded_rectangle(xy((1, 19, 24, 52)), radius=6 * factor,
                               fill=fill, outline=outline, width=5 * factor)
        draw.rounded_rectangle(xy((40, 19, 63, 52)), radius=6 * factor,
                               fill=fill, outline=outline, width=5 * factor)
    elif glyph == "earbuds":
        for cx in (17, 47):
            draw.ellipse(xy((cx - 11, 3, cx + 11, 27)), fill=fill,
                         outline=outline, width=5 * factor)
            draw.rounded_rectangle(xy((cx - 5, 22, cx + 5, 51)), radius=4 * factor,
                                   fill=fill, outline=outline, width=4 * factor)
        draw.arc(xy((8, 30, 56, 55)), start=15, end=165, fill=detail, width=4 * factor)
    elif glyph == "controller":
        draw.rounded_rectangle(xy((0, 7, 64, 53)), radius=16 * factor,
                               fill=fill, outline=outline, width=line)
        draw.line(xy((19, 19, 19, 43)), fill=detail, width=5 * factor)
        draw.line(xy((7, 31, 31, 31)), fill=detail, width=5 * factor)
        draw.ellipse(xy((39, 18, 49, 28)), fill=detail)
        draw.ellipse(xy((49, 34, 59, 44)), fill=detail)
    elif glyph == "phone":
        # A clearer smartphone silhouette: visible screen, earpiece, camera and
        # gesture bar. The dark screen contrasts against the pale chassis even
        # after Windows scales the 128px source down to a 16px tray slot.
        screen = (47, 65, 84, 255) if not stale else (91, 103, 116, 245)
        screen_detail = (177, 197, 214, 255) if not stale else (155, 165, 175, 245)
        draw.rounded_rectangle(xy((9, 0, 55, 52)), radius=9 * factor,
                               fill=fill, outline=outline, width=line)
        draw.rounded_rectangle(xy((14, 7, 50, 44)), radius=4 * factor,
                               fill=screen)
        draw.rounded_rectangle(xy((25, 3, 39, 5)), radius=1 * factor, fill=detail)
        draw.ellipse(xy((19, 3, 22, 6)), fill=detail)
        # A few restrained screen elements make the inner display legible at
        # notification-area scale without making the symbol look like a tablet.
        draw.rounded_rectangle(xy((19, 15, 45, 17)), radius=1 * factor, fill=screen_detail)
        draw.rounded_rectangle(xy((19, 22, 41, 24)), radius=1 * factor, fill=screen_detail)
        draw.rounded_rectangle(xy((19, 29, 44, 31)), radius=1 * factor, fill=screen_detail)
        draw.rounded_rectangle(xy((27, 47, 37, 49)), radius=1 * factor, fill=detail)
    elif glyph == "microphone":
        draw.rounded_rectangle(xy((15, 0, 49, 39)), radius=12 * factor,
                               fill=fill, outline=outline, width=line)
        draw.arc(xy((5, 7, 59, 55)), start=0, end=180, fill=outline, width=6 * factor)
        draw.line(xy((32, 51, 32, 56)), fill=outline, width=6 * factor)
        draw.line(xy((17, 56, 47, 56)), fill=outline, width=6 * factor)
    elif glyph == "speaker":
        draw.rounded_rectangle(xy((6, 0, 58, 55)), radius=8 * factor,
                               fill=fill, outline=outline, width=line)
        draw.ellipse(xy((16, 6, 48, 31)), fill=detail)
        draw.ellipse(xy((12, 30, 52, 54)), fill=detail)
        draw.ellipse(xy((23, 37, 41, 49)), fill=fill)
    elif glyph == "webcam":
        draw.rounded_rectangle(xy((2, 7, 62, 46)), radius=9 * factor,
                               fill=fill, outline=outline, width=line)
        draw.ellipse(xy((21, 12, 43, 37)), fill=detail, outline=outline, width=3 * factor)
        draw.ellipse(xy((28, 19, 36, 29)), fill=(190, 211, 229, 255))
        draw.line(xy((32, 46, 32, 54)), fill=outline, width=4 * factor)
        draw.line(xy((18, 55, 46, 55)), fill=outline, width=4 * factor)
    elif glyph == "smartwatch":
        draw.rounded_rectangle(xy((21, 0, 43, 15)), radius=5 * factor, fill=detail)
        draw.rounded_rectangle(xy((21, 44, 43, 58)), radius=5 * factor, fill=detail)
        draw.rounded_rectangle(xy((12, 10, 52, 49)), radius=8 * factor,
                               fill=fill, outline=outline, width=line)
        draw.rounded_rectangle(xy((19, 17, 45, 42)), radius=4 * factor, fill=detail)
    elif glyph == "monitor":
        draw.rounded_rectangle(xy((2, 2, 62, 45)), radius=5 * factor,
                               fill=fill, outline=outline, width=line)
        draw.line(xy((32, 45, 32, 53)), fill=outline, width=5 * factor)
        draw.line(xy((17, 55, 47, 55)), fill=outline, width=5 * factor)
    else:
        # Generic peripheral glyph for smart-home devices, trackers and unknown
        # categories. It is intentionally distinct from the combined battery icon.
        draw.rounded_rectangle(xy((7, 4, 57, 53)), radius=8 * factor,
                               fill=fill, outline=outline, width=line)
        draw.ellipse(xy((22, 17, 42, 37)), fill=detail)
        draw.line(xy((16, 44, 48, 44)), fill=detail, width=4 * factor)

    # Dedicated charge gauge: red <=15%, amber <=35%, green above 35%.
    # Unknown values show an empty gauge; stale values are muted, not presented
    # as a fresh current reading.
    if stale:
        gauge = (140, 150, 161, 245)
    elif level is None:
        gauge = (135, 146, 159, 245)
    elif level <= 15:
        gauge = (224, 78, 78, 255)
    elif level <= 35:
        gauge = (224, 166, 65, 255)
    else:
        gauge = (79, 181, 119, 255)

    draw.rounded_rectangle(xy((5, 53, 59, 63)), radius=2 * factor,
                           outline=outline, width=2 * factor)
    inner_left, inner_top, inner_right, inner_bottom = xy((8, 56, 56, 60))
    if level is not None:
        width = max(0, round((inner_right - inner_left) * max(0, min(100, level)) / 100))
        if width:
            draw.rounded_rectangle((inner_left, inner_top, inner_left + width, inner_bottom),
                                   radius=1 * factor, fill=gauge)

    if charging and not stale:
        # Small blue charging bolt in the top-right corner.
        bolt = [xy(point) for point in ((53, 2), (44, 18), (51, 18), (47, 29), (60, 12), (53, 12))]
        draw.polygon(bolt, fill=(73, 169, 235, 255))

    if image.size != (size, size):
        image = image.resize((size, size), Image.Resampling.LANCZOS)
    return image


def _charging(snapshot: DeviceSnapshot) -> bool:
    observation = snapshot.latest_observation
    return bool(
        observation and not snapshot.is_battery_stale
        and snapshot.connection_state == ConnectionState.CONNECTED
        and observation.charging_state == ChargingState.CHARGING
    )



def _app_charge_status(app, snapshot: DeviceSnapshot) -> str:
    """Use inferred status when available; keep lightweight tray tests compatible."""
    provider = getattr(app, "charge_status", None)
    if callable(provider):
        try:
            return provider(snapshot)
        except Exception:
            return "charging" if _charging(snapshot) else ""
    return "charging" if _charging(snapshot) else ""

def _tooltip(
    snapshot: DeviceSnapshot, charge_status: str = "", *,
    show_name: bool = True, detailed: bool = True,
) -> str:
    name = f"{snapshot.device.display_name}: " if show_name else ""
    battery = battery_label(snapshot, inferred_charging=charge_status == "inferred")
    if not detailed:
        if charge_status == "inferred" and not snapshot.is_battery_stale:
            battery = battery.replace(" · Charging (inferred from rising readings)", " · Charging*")
        return (name + battery)[:127]
    return (
        name + battery + f" · {_connection_label(snapshot)} · {_transport_label(snapshot)}"
    )[:127]


def combined_tooltip(
    snapshots: Sequence[DeviceSnapshot], max_chars: int = 127, charge_status=None,
    *, show_names: bool = True, detailed: bool = True,
) -> str:
    """List device battery levels in the combined tray icon's hover tooltip.

    Windows notification-area tooltips are short, so include complete rows
    while possible and show a +N marker if the complete list does not fit.
    """
    if not snapshots:
        return "Peripheral Battery Manager · No devices found"[:max_chars]

    rows = []
    for snapshot in snapshots:
        observation = snapshot.latest_observation
        level = "?" if observation is None or observation.level is None else f"{observation.level}%"
        not_live = snapshot.is_battery_stale or snapshot.connection_state != ConnectionState.CONNECTED
        if not_live and level != "?":
            level += " (last)"
        elif snapshot.connection_state == ConnectionState.CONNECTED:
            state = charge_status(snapshot) if charge_status else ("charging" if _charging(snapshot) else "")
            if state == "inferred":
                level += " chg*"
            elif state == "charging":
                level += " chg"
        label = snapshot.device.display_name if show_names else "Device"
        rows.append(f"{label}: {level}" if show_names else level)

    lines = []
    for index, row in enumerate(rows):
        remaining = len(rows) - index - 1
        marker = f"… +{remaining} more" if remaining else ""
        candidate = "\n".join(lines + [row] + ([marker] if marker else []))
        if len(candidate) <= max_chars:
            lines.append(row)
            continue

        # Preserve the current device's percentage while shortening only its
        # name, then use the remaining tooltip space for an omitted-device note.
        if remaining:
            prefix = "\n".join(lines)
            used = len(prefix) + (1 if lines else 0)
            row_budget = max_chars - used - len(marker) - 1
        else:
            prefix = "\n".join(lines)
            used = len(prefix) + (1 if lines else 0)
            row_budget = max_chars - used
        if row_budget >= 6:
            if len(row) > row_budget:
                name, _, level_text = row.rpartition(": ")
                suffix = ": " + level_text if level_text else ""
                name_budget = max(1, row_budget - len(suffix) - 1)
                row = name[:name_budget] + "…" + suffix
            lines.append(row)
        if marker:
            lines.append(marker)
        break
    return "\n".join(lines)[:max_chars]


def _enable_windows_system_menu_theme() -> bool:
    """Allow native popup menus to follow the user's Windows light/dark theme.

    Windows exposes this classic-HMENU preference through undocumented uxtheme
    ordinals on current builds. AllowDark follows Windows rather than PBM's
    in-app theme, and FlushMenuThemes applies it to subsequently-created menus.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        uxtheme = ctypes.WinDLL("uxtheme", use_last_error=True)
        get_proc = ctypes.windll.kernel32.GetProcAddress
        get_proc.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        get_proc.restype = ctypes.c_void_p
        module = ctypes.c_void_p(uxtheme._handle)
        # MAKEINTRESOURCEA(135/136): GetProcAddress accepts ordinal pointers.
        set_mode_address = get_proc(module, ctypes.c_void_p(135))
        if not set_mode_address:
            return False
        set_preferred_app_mode = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int)(set_mode_address)
        set_preferred_app_mode(1)  # PreferredAppMode.AllowDark
        flush_address = get_proc(module, ctypes.c_void_p(136))
        if flush_address:
            flush_menu_themes = ctypes.WINFUNCTYPE(None)(flush_address)
            flush_menu_themes()
        return True
    except Exception:
        return False


def _apply_windows_system_menu_theme_to_icon(icon) -> bool:
    """Allow pystray's native menu-owner windows to use the Windows app theme."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        uxtheme = ctypes.WinDLL("uxtheme", use_last_error=True)
        get_proc = ctypes.windll.kernel32.GetProcAddress
        get_proc.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        get_proc.restype = ctypes.c_void_p
        allow_address = get_proc(ctypes.c_void_p(uxtheme._handle), ctypes.c_void_p(133))
        if not allow_address:
            return False
        allow_dark_for_window = ctypes.WINFUNCTYPE(
            ctypes.c_int, wintypes.HWND, ctypes.c_int,
        )(allow_address)
        applied = False
        for attribute in ("_hwnd", "_menu_hwnd"):
            raw_handle = getattr(icon, attribute, None)
            if not raw_handle:
                continue
            handle = wintypes.HWND(raw_handle)
            allow_dark_for_window(handle, 1)
            applied = True
        if applied:
            flush_address = get_proc(ctypes.c_void_p(uxtheme._handle), ctypes.c_void_p(136))
            if flush_address:
                ctypes.WINFUNCTYPE(None)(flush_address)()
        return applied
    except Exception:
        return False


def _setup_windows_tray_icon(icon) -> None:
    """Apply optional menu theming and explicitly reveal the pystray icon.

    pystray's default setup callback makes the icon visible automatically.
    Passing a custom setup callback replaces that default, so a callback used
    for native Windows menu theming must set ``icon.visible`` itself. Without
    this, PBM's process and polling workers run normally but the tray icon
    remains hidden indefinitely.
    """
    try:
        _apply_windows_system_menu_theme_to_icon(icon)
    finally:
        icon.visible = True


class TrayIconManager:
    """Owns one combined icon or a per-device set of notification-area icons."""

    def __init__(self, app):
        try:
            import pystray
            from PIL import Image, ImageDraw  # noqa: F401 - validate renderer dependency at startup
        except ImportError as exc:
            raise RuntimeError(
                "Tray UI requires pystray and Pillow. From the project folder run: "
                'python -m pip install -e ".[windows-ui]"'
            ) from exc
        self.pystray = pystray
        self.app = app
        self.icons: dict[str, object] = {}
        self.icon_signatures: dict[str, object] = {}
        self._lock = threading.RLock()
        self._notifications_supported = bool(getattr(self.pystray.Icon, "HAS_NOTIFICATION", False))
        self._windows_system_menu_theme = _enable_windows_system_menu_theme()

    def _post(self, command: str, value=None) -> None:
        self.app.commands.put((command, value))

    def _menu(self, device_id: Optional[str] = None):
        p = self.pystray
        items = [
            p.MenuItem("Open PBM", lambda icon, item: self._post("open"), default=True),
            p.MenuItem("Refresh now", lambda icon, item: self._post("refresh")),
            p.MenuItem("Notification settings", lambda icon, item: self._post("alert_settings")),
        ]
        if device_id:
            items.extend([
                p.Menu.SEPARATOR,
                p.MenuItem("Hide this device from tray", lambda icon, item: self._post("hide_device", device_id)),
            ])
        items.extend([
            p.Menu.SEPARATOR,
            p.MenuItem(
                "Individual device icons",
                lambda icon, item: self._post("mode", "individual"),
                checked=lambda item: self.app.settings.tray_display_mode == "individual",
                radio=True,
            ),
            p.MenuItem(
                "One combined icon",
                lambda icon, item: self._post("mode", "combined"),
                checked=lambda item: self.app.settings.tray_display_mode == "combined",
                radio=True,
            ),
            p.Menu.SEPARATOR,
            p.MenuItem("Exit", lambda icon, item: self._post("exit")),
        ])
        return p.Menu(*items)

    def _create_icon(self, key: str, image, title: str):
        device_id = key[len("device_"):] if key.startswith("device_") else None
        menu = self._menu(device_id)
        icon = self.pystray.Icon(
            name=("pbm_" + key.replace("-", "_")[:48]),
            icon=image,
            title=title[:127],
            menu=menu,
        )
        thread = threading.Thread(
            target=self._run_icon, args=(icon,), name=f"PBM-Tray-{key[:16]}", daemon=True
        )
        thread.start()
        self.icons[key] = (icon, thread)

    @staticmethod
    def _stop_icon_safely(icon) -> None:
        try:
            icon.stop()
        except Exception:
            pass

    def _run_icon(self, icon) -> None:
        try:
            if os.name == "nt" and self._windows_system_menu_theme:
                # pystray's setup callback runs after its hidden tray and menu
                # owner HWNDs have been created, but before the message loop.
                icon.run(setup=_setup_windows_tray_icon)
            else:
                icon.run()
        except Exception as exc:
            self.app.commands.put(("error", f"Tray icon stopped unexpectedly: {exc}"))

    def sync(self, snapshots: Sequence[DeviceSnapshot]) -> None:
        """Synchronize shell icons without rasterizing unchanged icons each tick."""
        mode = self.app.settings.tray_display_mode
        visible = tray_visible_snapshots(snapshots, self.app.settings)
        icon_size = max(96, min(256, self.app.settings.icon_size * 2))
        desired = {}

        if mode == "combined" or not visible:
            levels = [
                level for snapshot in visible
                if not snapshot.is_battery_stale
                and (level := _level_for_icon(snapshot)) is not None
            ]
            lowest = min(levels) if levels else None
            charging = any(
                _app_charge_status(self.app, snapshot) in ("charging", "inferred")
                for snapshot in visible
            )
            stale_only = lowest is None and any(
                _level_for_icon(snapshot) is not None for snapshot in visible
            )
            title = combined_tooltip(
                visible, charge_status=lambda item: _app_charge_status(self.app, item),
                show_names=getattr(self.app.settings, "show_device_names_in_tray", True),
                detailed=getattr(self.app.settings, "show_detailed_tooltips", True),
            )[:127]
            signature = (lowest, charging, len(visible), stale_only, title,
                         self.app.settings.icon_size)
            desired["combined"] = (
                signature, title,
                lambda: make_battery_icon(lowest, charging, size=icon_size, stale=stale_only),
            )
        else:
            for snapshot in visible:
                level = _level_for_icon(snapshot)
                key = "device_" + snapshot.device.id
                charge_status = _app_charge_status(self.app, snapshot)
                charging = charge_status in ("charging", "inferred")
                tooltip = _tooltip(
                    snapshot, charge_status,
                    show_name=getattr(self.app.settings, "show_device_names_in_tray", True),
                    detailed=getattr(self.app.settings, "show_detailed_tooltips", True),
                )[:127]
                signature = (
                    snapshot.device.kind.value, level, charging, snapshot.is_battery_stale,
                    tooltip, self.app.settings.icon_size,
                )
                desired[key] = (
                    signature, tooltip,
                    lambda item=snapshot, battery=level, is_charging=charging: make_device_icon(
                        item.device.kind, battery, is_charging, size=icon_size,
                        stale=item.is_battery_stale,
                    ),
                )

        with self._lock:
            for key in tuple(self.icons):
                if key not in desired:
                    icon, _thread = self.icons.pop(key)
                    self.icon_signatures.pop(key, None)
                    threading.Thread(
                        target=self._stop_icon_safely, args=(icon,),
                        name="PBM-Tray-Stop", daemon=True,
                    ).start()

            for key, (signature, title, render_image) in desired.items():
                existing = self.icons.get(key)
                if existing is not None and self.icon_signatures.get(key) == signature:
                    continue
                try:
                    image = render_image()
                    if existing is None:
                        self._create_icon(key, image, title)
                    else:
                        icon, _thread = existing
                        icon.title = title
                        icon.icon = image
                        icon.update_menu()
                    self.icon_signatures[key] = signature
                except Exception as exc:
                    self.app.record_ui_error(f"Could not synchronize tray icon for {key}: {exc}")

    def notify(self, alert: BatteryAlert) -> bool:
        """Display a Windows tray balloon notification using an existing icon."""
        if not self._notifications_supported:
            self.app.record_ui_error("This tray backend does not support Windows notifications.")
            return False
        preferred = "device_" + alert.device_id
        with self._lock:
            candidates = []
            if preferred in self.icons:
                candidates.append(self.icons[preferred][0])
            if "combined" in self.icons:
                candidates.append(self.icons["combined"][0])
            candidates.extend(icon for _key, (icon, _thread) in self.icons.items()
                              if icon not in candidates)
        for icon in candidates:
            try:
                icon.notify(alert.message[:255], title=alert.title[:63])
                return True
            except Exception as exc:
                self.app.record_ui_error(f"Windows notification failed: {exc}")
        return False

    def refresh_menus(self) -> None:
        with self._lock:
            for icon, _thread in self.icons.values():
                try:
                    icon.update_menu()
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            icons = tuple(self.icons.values())
            self.icons.clear()
            self.icon_signatures.clear()
        for icon, _thread in icons:
            try:
                icon.stop()
            except Exception:
                pass
        for _icon, thread in icons:
            thread.join(timeout=2.0)


class TrayApplication:
    """Tk panel + pystray icons; all hardware access stays in PollingService."""

    def __init__(self, settings: AppSettings, settings_path: Path, service, database):
        self.settings = settings
        self.settings_path = settings_path
        self.service = service
        self.database = database
        self.usage_tracker = UsageTracker(database, settings)
        self.usage_tracker.start()
        self.commands: queue.Queue = queue.Queue()
        self._last_signature = None
        self._dashboard_signature = None
        self._closing = False
        self._panel_visible = False
        self._command_pump_after_id = None
        self._service_closed = False
        self._ui_errors: list[str] = []
        self._diagnostic_log_path = settings_path.parent / "logs" / "pbm_diagnostics.log"
        self._original_sys_excepthook = sys.excepthook
        self._original_thread_excepthook = getattr(threading, "excepthook", None)
        self._sys_exception_hook = self._handle_sys_exception
        self._thread_exception_hook = self._handle_thread_exception
        self._exception_hooks_installed = False
        self._charge_inference_cache: dict[str, tuple[tuple, float, str]] = {}
        self._performance_sampler = ProcessPerformanceSampler()
        self.performance_metrics: dict = {
            "available": False,
            "reason": "Waiting for the first process-resource sample on the existing maintenance tick.",
        }
        self._last_ui_interaction_monotonic: float | None = None
        self._event_loop_lag_samples = deque(maxlen=600)
        self._extended_diagnostic_capture_active = False
        self._extended_diagnostic_capture_started_monotonic = None
        self._extended_ui_tick_samples = None
        self._last_extended_diagnostic_capture = None
        self._event_loop_probe_after_id = None
        self._event_loop_probe_due = None
        self._activity_user32 = None
        self._last_activity_context: dict = {"state": "unknown"}
        self.ui_timing_metrics: dict = {"last_tick_ms": None, "average_tick_ms": None, "samples": 0, "active_page": "devices"}
        self._ui_tick_history: list[float] = []
        self._ui_operation_samples: dict[str, deque] = {}
        self._refresh_view_samples = deque(maxlen=60)
        self.notification_engine = NotificationEngine(settings, database)
        # Request per-monitor DPI awareness before the first Tk HWND is created.
        # This lets Windows/Tk use the correct monitor font metrics and avoids
        # bitmap/text scaling artifacts when the app moves between displays.
        _enable_windows_dpi_awareness()
        # Set the shell identity before Tk creates its first native window. This
        # prevents the private pythonw.exe icon/group from becoming the taskbar app.
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "PeripheralBatteryManager.Desktop"
                )
            except Exception as exc:
                self.record_ui_error(f"Could not set the PBM Windows app identity: {exc}")
        # v0.3.2 is intentionally tray-only after the v0.3.1 Windows taskbar freeze.
        self.tray = TrayIconManager(self)

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.report_callback_exception = self._handle_tk_callback_exception
        # Observe input without consuming it. This lets support diagnostics
        # distinguish an actively used PBM window from foreground-idle and
        # tray/background time without installing any global OS hooks.
        self.root.bind_all("<ButtonPress>", self._mark_ui_interaction, add="+")
        self.root.bind_all("<KeyPress>", self._mark_ui_interaction, add="+")
        self.root.bind_all("<MouseWheel>", self._mark_ui_interaction, add="+")
        self.root.bind_all("<MouseWheel>", self._global_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._global_mousewheel, add="+")
        self.root.bind_all("<Button-5>", self._global_mousewheel, add="+")
        self.root.title("Peripheral Battery Manager")
        # Match the 16:10-ish reference workspace while respecting the current
        # display's usable bounds (including smaller laptop external displays).
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        window_w = min(1614, max(900, screen_w - 60))
        window_h = min(975, max(620, screen_h - 90))
        x = max(0, (screen_w - window_w) // 2)
        y = max(0, (screen_h - window_h) // 2)
        self.root.geometry(f"{window_w}x{window_h}+{x}+{y}")
        self.root.minsize(760, 440)
        self.root.resizable(True, True)
        self._set_application_icon()
        try:
            self._base_tk_scaling = float(self.root.tk.call("tk", "scaling"))
            if os.name == "nt":
                import ctypes
                user32 = ctypes.windll.user32
                hwnd = ctypes.c_void_p(self.root.winfo_id())
                get_dpi = getattr(user32, "GetDpiForWindow", None)
                if get_dpi is not None:
                    get_dpi.argtypes = [ctypes.c_void_p]
                    get_dpi.restype = ctypes.c_uint
                    dpi = int(get_dpi(hwnd) or 0)
                    if dpi >= 96:
                        self._base_tk_scaling = dpi / 72.0
        except (tk.TclError, TypeError, ValueError, OSError):
            self._base_tk_scaling = 1.333
        self._apply_tk_font_scaling()
        # Lightweight process CPU/memory sampling reuses the existing 10-second
        # maintenance tick. This lets Support show a useful rolling window as
        # soon as it is opened, without starting another timer or worker. More
        # detailed aggregation and event-loop probes remain opt-in on Support.
        self._last_activity_context = self._get_app_activity_context()
        self.root.protocol("WM_DELETE_WINDOW", self.hide_panel)
        self._redraw_after_id = None
        self._native_titlebar_palette_signature = None
        self.root.bind("<Map>", self._on_root_map, add="+")
        # Let Tk/Windows repaint normally. Child FocusIn events must not restyle DWM.
        self._build_panel()
        # Do not run the event-loop probe during normal use. Support or an
        # explicitly requested extended capture enables it on demand.
        # Mouse side-button navigation is deliberately not intercepted. Windows
        # and the focused application retain their normal Back/Forward behavior.
        # Install process-wide hooks only after all Tk construction succeeds, so
        # a failed constructor cannot leave a stale bound-method hook behind.
        sys.excepthook = self._sys_exception_hook
        if self._original_thread_excepthook is not None:
            threading.excepthook = self._thread_exception_hook
        self._exception_hooks_installed = True

    def _mark_ui_interaction(self, _event=None):
        """Record PBM-window input for activity-aware performance diagnostics."""
        self._last_ui_interaction_monotonic = time.monotonic()
        return None

    def _get_app_activity_context(self) -> dict:
        """Classify PBM as used, foreground-idle, visible-background, or hidden."""
        try:
            window_state = str(self.root.state()).casefold()
            window_visible = bool(self.root.winfo_viewable()) and window_state not in ("withdrawn", "iconic")
        except (tk.TclError, AttributeError):
            window_state, window_visible = "unknown", False

        window_foreground = False
        if window_visible:
            if os.name == "nt":
                try:
                    import ctypes
                    from ctypes import wintypes
                    if self._activity_user32 is None:
                        user32 = ctypes.WinDLL("user32", use_last_error=True)
                        user32.GetForegroundWindow.argtypes = ()
                        user32.GetForegroundWindow.restype = wintypes.HWND
                        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
                        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
                        self._activity_user32 = user32
                    user32 = self._activity_user32
                    foreground_hwnd = user32.GetForegroundWindow()
                    if foreground_hwnd:
                        foreground_pid = wintypes.DWORD()
                        user32.GetWindowThreadProcessId(foreground_hwnd, ctypes.byref(foreground_pid))
                        window_foreground = int(foreground_pid.value) == os.getpid()
                except Exception:
                    window_foreground = False
            else:
                try:
                    window_foreground = self.root.focus_displayof() is not None
                except tk.TclError:
                    window_foreground = False

        now = time.monotonic()
        age = (
            max(0.0, now - self._last_ui_interaction_monotonic)
            if self._last_ui_interaction_monotonic is not None else None
        )
        recent_interaction = age is not None and age <= 60.0
        if not window_visible:
            state = "hidden_or_minimized"
        elif window_foreground and recent_interaction:
            state = "foreground_active"
        elif window_foreground:
            state = "foreground_idle"
        else:
            state = "visible_background"
        dashboard = getattr(self, "dashboard", None)
        active_page = getattr(dashboard, "active_page", "unknown") if dashboard is not None else "unknown"
        return {
            "state": state,
            "active_page": str(active_page or "unknown"),
            "window_state": window_state,
            "window_visible": window_visible,
            "window_foreground": window_foreground,
            "recent_interaction": recent_interaction,
            "seconds_since_interaction": round(age, 1) if age is not None else None,
        }

    def start_extended_diagnostic_capture(self) -> bool:
        """Start a 60-minute in-memory capture using existing sampling callbacks."""
        if not self._performance_sampler.start_extended_capture(3600):
            return False
        self._extended_diagnostic_capture_active = True
        self._extended_diagnostic_capture_started_monotonic = time.monotonic()
        self._last_extended_diagnostic_capture = None
        # Start the existing event-loop probe only because the user explicitly
        # requested an extended capture; normal release operation stays quiet.
        self._event_loop_lag_samples = deque(maxlen=3600)
        self._extended_ui_tick_samples = deque(maxlen=360)
        self._schedule_event_loop_probe()
        for key, samples in tuple(self._ui_operation_samples.items()):
            self._ui_operation_samples[key] = deque(samples, maxlen=300)
        dashboard = getattr(self, "dashboard", None)
        for page, phases in getattr(dashboard, "_page_metric_samples", {}).items():
            for phase, samples in tuple(phases.items()):
                phases[phase] = deque(samples, maxlen=120)
        return True

    def cancel_extended_diagnostic_capture(self) -> bool:
        if not self._performance_sampler.cancel_extended_capture():
            return False
        self._finish_extended_diagnostic_capture(cancelled=True)
        return True

    def _finish_extended_diagnostic_capture(self, *, cancelled: bool = False, capture: dict | None = None):
        if not self._extended_diagnostic_capture_active and not cancelled:
            return
        if capture is not None:
            capture["event_loop_timing"] = {
                **summarize_event_loop_samples(self._event_loop_lag_samples),
                "sampling_interval_seconds": 1.0,
                "hidden_sampling_interval_seconds": 4.0,
                "window_seconds": capture.get("duration_seconds"),
            }
            if isinstance(getattr(self, "performance_metrics", None), dict):
                self.performance_metrics["event_loop_timing"] = dict(capture["event_loop_timing"])
            ticks = tuple(self._extended_ui_tick_samples or ())
            capture["ui_tick_timing"] = {
                "samples": len(ticks),
                "average_ms": round(sum(ticks) / len(ticks), 2) if ticks else None,
                "peak_ms": round(max(ticks), 2) if ticks else None,
                "note": "Existing 10-second maintenance-tick timings; no additional callback was added.",
            }
            capture["ui_timing_snapshot"] = dict(self.ui_timing_metrics)
            capture["ui_operation_windows"] = dict(self.ui_timing_metrics.get("operation_timings", {}))
            self._last_extended_diagnostic_capture = capture
        elif cancelled:
            self._last_extended_diagnostic_capture = {
                "status": "cancelled",
                "duration_seconds": round(
                    max(0.0, time.monotonic() - (self._extended_diagnostic_capture_started_monotonic or time.monotonic())), 1
                ),
                "note": "Capture was cancelled before completion; no partial extended report is attached.",
            }
        self._extended_diagnostic_capture_active = False
        self._extended_diagnostic_capture_started_monotonic = None
        self._extended_ui_tick_samples = None
        self._event_loop_lag_samples = deque(tuple(self._event_loop_lag_samples)[-600:], maxlen=600)
        for key, samples in tuple(self._ui_operation_samples.items()):
            self._ui_operation_samples[key] = deque(samples, maxlen=30)
        dashboard = getattr(self, "dashboard", None)
        for page, phases in getattr(dashboard, "_page_metric_samples", {}).items():
            for phase, samples in tuple(phases.items()):
                phases[phase] = deque(samples, maxlen=20)
        self._schedule_event_loop_probe()

    def _event_loop_timing_snapshot(self) -> dict:
        summary = summarize_event_loop_samples(self._event_loop_lag_samples)
        return {
            **summary,
            "sampling_interval_seconds": 1.0,
            "hidden_sampling_interval_seconds": 4.0,
            "window_seconds": 3600 if self._extended_diagnostic_capture_active else 600,
            "note": "Delay is measured against PBM's existing adaptive Tk after() cadence: 1 second while visible and 4 seconds while hidden/minimized. Extended capture only increases retained samples; it does not add callbacks.",
        }

    def refresh_performance_diagnostics(self) -> dict:
        """Refresh detailed metrics only on a Support/report action."""
        context = self._get_app_activity_context()
        self._last_activity_context = context
        capture_active = bool(getattr(self, "_extended_diagnostic_capture_active", False))
        metrics = self._performance_sampler.sample(
            activity_context=context, include_details=not capture_active,
        )
        if metrics.get("available"):
            if not capture_active:
                metrics["event_loop_timing"] = self._event_loop_timing_snapshot()
            metrics["ui_timing"] = dict(getattr(self, "ui_timing_metrics", {}) or {})
        self.performance_metrics = metrics
        return metrics

    def _diagnostic_sampling_context_changed(self):
        """Start/stop optional diagnostic probes when Support/window state changes."""
        self._schedule_event_loop_probe()

    def _schedule_event_loop_probe(self):
        if self._closing:
            return
        context = self._get_app_activity_context()
        self._last_activity_context = context
        active_page = getattr(getattr(self, "dashboard", None), "active_page", None)
        capture_active = bool(getattr(self, "_extended_diagnostic_capture_active", False))
        allowed = should_sample_runtime_diagnostics(
            active_page, context.get("window_visible", False), capture_active,
        )
        existing_id = getattr(self, "_event_loop_probe_after_id", None)
        if not allowed:
            if existing_id is not None:
                try:
                    self.root.after_cancel(existing_id)
                except tk.TclError:
                    pass
            self._event_loop_probe_after_id = None
            self._event_loop_probe_due = None
            return
        if existing_id is not None:
            return
        visible = bool(context.get("window_visible", False))
        delay_ms = 1000 if visible else 4000
        self._event_loop_probe_due = time.monotonic() + delay_ms / 1000.0
        try:
            self._event_loop_probe_after_id = self.root.after(delay_ms, self._sample_event_loop_probe)
        except tk.TclError:
            self._event_loop_probe_after_id = None

    def _sample_event_loop_probe(self):
        self._event_loop_probe_after_id = None
        if self._closing:
            return
        now = time.monotonic()
        due = self._event_loop_probe_due if self._event_loop_probe_due is not None else now
        lag_ms = max(0.0, (now - due) * 1000.0)
        context = self._get_app_activity_context()
        self._last_activity_context = context
        active_page = getattr(getattr(self, "dashboard", None), "active_page", None)
        capture_active = bool(getattr(self, "_extended_diagnostic_capture_active", False))
        if not should_sample_runtime_diagnostics(
            active_page, context.get("window_visible", False), capture_active,
        ):
            return
        self._event_loop_lag_samples.append((context.get("state", "unknown"), lag_ms))
        if isinstance(self.performance_metrics, dict) and self.performance_metrics.get("available"):
            self.performance_metrics["activity_context_current"] = dict(context)
            # Probe samples are always cheap and bounded. Aggregate their window
            # only while Support is visible; the regular maintenance tick then
            # refreshes the report snapshot. Extended captures aggregate once at
            # completion instead of sorting the ring repeatedly in the background.
            active_page = getattr(getattr(self, "dashboard", None), "active_page", None)
            capture_active = bool(getattr(self, "_extended_diagnostic_capture_active", False))
            support_visible = should_collect_detailed_diagnostics(
                active_page, context.get("window_visible", False), capture_active,
            )
            if support_visible and len(self._event_loop_lag_samples) % 10 == 0:
                self.performance_metrics["event_loop_timing"] = self._event_loop_timing_snapshot()
        self._schedule_event_loop_probe()

    def record_ui_operation(self, name: str, duration_ms: float) -> None:
        """Keep small rolling timings for expensive UI operations."""
        key = str(name)[:80]
        operation_window = 300 if getattr(self, "_extended_diagnostic_capture_active", False) else 30
        samples = self._ui_operation_samples.setdefault(key, deque(maxlen=operation_window))
        if samples.maxlen != operation_window:
            samples = self._ui_operation_samples[key] = deque(samples, maxlen=operation_window)
        page = getattr(getattr(self, "dashboard", None), "active_page", "unknown")
        activity = str(getattr(self, "_last_activity_context", {}).get("state", "unknown"))
        samples.append({
            "duration_ms": max(0.0, float(duration_ms)),
            "page": str(page)[:40],
            "activity_state": activity[:40],
        })
        durations = [item["duration_ms"] for item in samples]
        by_activity = {}
        for state in sorted({item["activity_state"] for item in samples}):
            values = [item["duration_ms"] for item in samples if item["activity_state"] == state]
            by_activity[state] = {
                "samples": len(values),
                "average_ms": round(sum(values) / len(values), 2),
                "peak_ms": round(max(values), 2),
            }
        operations = self.ui_timing_metrics.setdefault("operation_timings", {})
        operations[key] = {
            "samples": len(samples),
            "last_ms": round(durations[-1], 2),
            "average_ms": round(sum(durations) / len(durations), 2),
            "peak_ms": round(max(durations), 2),
            "last_page": samples[-1]["page"],
            "last_activity_state": samples[-1]["activity_state"],
            "by_activity_state": by_activity,
        }
        if isinstance(self.performance_metrics, dict) and self.performance_metrics.get("available"):
            self.performance_metrics["ui_timing"] = dict(self.ui_timing_metrics)

    def _append_diagnostic_log(self, text: str) -> None:
        """Write bounded local diagnostics; keep tracebacks out of the UI thread."""
        try:
            path = self._diagnostic_log_path
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 1_500_000:
                rotated = path.with_name(path.name + ".1")
                try:
                    rotated.unlink(missing_ok=True)
                    path.replace(rotated)
                except OSError:
                    pass
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            with path.open("a", encoding="utf-8", errors="replace") as handle:
                handle.write(f"\n[{stamp}] {text.rstrip()}\n")
        except Exception:
            # Diagnostics must never make the original application error worse.
            pass

    def read_diagnostic_log(self, maximum_chars: int = 60000) -> str:
        """Return the newest local diagnostic text for an explicitly requested bundle."""
        pieces = []
        for path in (self._diagnostic_log_path.with_name(self._diagnostic_log_path.name + ".1"),
                     self._diagnostic_log_path):
            try:
                if path.is_file():
                    pieces.append(path.read_text(encoding="utf-8", errors="replace")[-maximum_chars:])
            except OSError:
                continue
        combined = "\n".join(pieces)
        try:
            from ..support import filter_resolved_diagnostic_entries
            combined = filter_resolved_diagnostic_entries(combined)
        except Exception:
            pass
        return combined[-maximum_chars:]

    def _format_exception(self, heading: str, exc_type, exc, tb) -> str:
        detail = "".join(traceback.format_exception(exc_type, exc, tb))
        return f"{heading}\n{detail[-40000:]}"

    def _handle_tk_callback_exception(self, exc_type, exc, tb) -> None:
        detail = self._format_exception("Unhandled Tkinter callback exception", exc_type, exc, tb)
        self._append_diagnostic_log(detail)
        self.record_ui_error(f"UI callback failed: {getattr(exc_type, '__name__', 'Exception')}: {exc}")
        try:
            if getattr(self, "status_label", None) is not None and self.status_label.winfo_exists():
                self.status_label.configure(text="A page action failed. PBM is still running; details were saved in Support diagnostics.")
        except tk.TclError:
            pass

    def _handle_sys_exception(self, exc_type, exc, tb) -> None:
        self._append_diagnostic_log(self._format_exception("Uncaught main-thread exception", exc_type, exc, tb))
        if self._original_sys_excepthook is not None:
            self._original_sys_excepthook(exc_type, exc, tb)

    def _handle_thread_exception(self, args) -> None:
        self._append_diagnostic_log(self._format_exception(
            f"Uncaught exception in thread {getattr(args.thread, 'name', 'unknown')}",
            args.exc_type, args.exc_value, args.exc_traceback,
        ))
        if self._original_thread_excepthook is not None:
            self._original_thread_excepthook(args)

    def _restore_exception_hooks(self) -> None:
        if not getattr(self, "_exception_hooks_installed", False):
            return
        try:
            if sys.excepthook == self._sys_exception_hook:
                sys.excepthook = self._original_sys_excepthook
            if self._original_thread_excepthook is not None and threading.excepthook == self._thread_exception_hook:
                threading.excepthook = self._original_thread_excepthook
        except Exception:
            pass
        finally:
            self._exception_hooks_installed = False

    def _global_mousewheel(self, event):
        dashboard = getattr(self, "dashboard", None)
        if dashboard is not None and dashboard.scroll_from_mousewheel(event):
            return "break"
        return None


    def _asset_path(self, filename: str) -> Path:
        candidates = []
        frozen_root = getattr(sys, "_MEIPASS", None)
        if frozen_root:
            candidates.append(Path(frozen_root).resolve() / "assets" / filename)
        if getattr(sys, "frozen", False):
            candidates.append(Path(sys.executable).resolve().parent / "assets" / filename)
        try:
            # Installed PBM layout: <install-root>/runtime/Scripts/pythonw.exe;
            # the virtual-environment prefix is <install-root>/runtime and the
            # feather assets live one directory above that prefix.
            candidates.append(Path(sys.prefix).resolve().parent / "assets" / filename)
            candidates.append(Path(sys.executable).resolve().parent.parent.parent / "assets" / filename)
            candidates.append(Path(sys.executable).resolve().parent.parent / "assets" / filename)
        except Exception:
            pass
        candidates.extend((
            Path(__file__).resolve().parents[2] / "assets" / filename,
            Path(__file__).resolve().parents[5] / "assets" / filename,
        ))
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[1] if len(candidates) > 1 else Path(filename)

    def _set_application_icon(self) -> None:
        """Apply PBM's feather to Tk and preload the native Windows HICON."""
        icon_path = self._asset_path("pbm.ico")
        png_path = self._asset_path("pbm_icon.png")
        if png_path.is_file():
            try:
                self._app_icon_photo = tk.PhotoImage(file=str(png_path))
                self.root.iconphoto(True, self._app_icon_photo)
            except tk.TclError:
                self._app_icon_photo = None
        if icon_path.is_file():
            try:
                self.root.iconbitmap(default=str(icon_path))
                self.root.iconbitmap(str(icon_path))
            except tk.TclError:
                pass
        if os.name != "nt" or not icon_path.is_file():
            return
        try:
            import ctypes
            from ctypes import wintypes
            app_id = "PeripheralBatteryManager.Desktop"
            shell32 = ctypes.windll.shell32
            shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
            shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
            shell32.SetCurrentProcessExplicitAppUserModelID(app_id)

            if not getattr(self, "_native_app_icon", None):
                user32 = ctypes.windll.user32
                user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                             ctypes.c_int, ctypes.c_int, wintypes.UINT]
                user32.LoadImageW.restype = wintypes.HANDLE
                self._native_app_icon = user32.LoadImageW(
                    None, str(icon_path), 1, 0, 0, 0x10 | 0x40,
                )
            self._apply_native_window_icon()
        except Exception as exc:
            self.record_ui_error(f"Could not prepare the native PBM application icon: {exc}")

    def _apply_native_window_icon(self) -> None:
        """Reapply the feather after each map; Tk/Windows can restore pythonw's icon."""
        if os.name != "nt" or not getattr(self, "_native_app_icon", None):
            return
        try:
            import ctypes
            from ctypes import wintypes
            app_id = "PeripheralBatteryManager.Desktop"
            user32 = ctypes.windll.user32
            hwnd = ctypes.c_void_p(self.root.winfo_id())
            user32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = user32.GetAncestor(hwnd, 2) or hwnd
            user32.SendMessageW.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                            wintypes.WPARAM, wintypes.LPARAM]
            user32.SendMessageW.restype = windows_lresult_type(wintypes, ctypes)
            icon_handle = int(self._native_app_icon)
            user32.SendMessageW(hwnd, 0x0080, 1, icon_handle)  # WM_SETICON / ICON_BIG
            user32.SendMessageW(hwnd, 0x0080, 0, icon_handle)  # WM_SETICON / ICON_SMALL
            set_class_icon = getattr(user32, "SetClassLongPtrW", user32.SetClassLongW)
            set_class_icon.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_class_icon.restype = ctypes.c_ssize_t
            set_class_icon(hwnd, -14, icon_handle)  # GCLP_HICON
            set_class_icon(hwnd, -34, icon_handle)  # GCLP_HICONSM
            icon_path = self._asset_path("pbm.ico")
            launch_vbs = icon_path.parent.parent / "Launch_PBM.vbs"
            self._set_window_app_user_model_id(hwnd, app_id, icon_path, launch_vbs)
        except Exception as exc:
            self.record_ui_error(f"Could not apply the native PBM window/taskbar icon: {exc}")

    @staticmethod
    def _set_window_app_user_model_id(hwnd, app_id: str, icon_path: Path, launch_vbs: Path) -> None:
        """Give the taskbar HWND a PBM identity and the feather relaunch icon.

        Without PKEY_AppUserModel_RelaunchIconResource, Windows may fall back
        to the host pythonw.exe icon when no matching AppUserModelID shortcut
        can be found. The relaunch command/display name are paired when the
        installed windowless launcher is present.
        """
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
                ]

            class PROPERTYKEY(ctypes.Structure):
                _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

            class PROPVARIANT_VALUE(ctypes.Union):
                _fields_ = [("pwszVal", wintypes.LPWSTR), ("pointer", ctypes.c_void_p)]

            class PROPVARIANT(ctypes.Structure):
                _anonymous_ = ("value",)
                _fields_ = [
                    ("vt", wintypes.USHORT), ("wReserved1", wintypes.USHORT),
                    ("wReserved2", wintypes.USHORT), ("wReserved3", wintypes.USHORT),
                    ("value", PROPVARIANT_VALUE),
                ]

            iid = GUID(0x886D8EEB, 0x8CF2, 0x4446,
                       (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99))
            app_user_model_fmtid = GUID(
                0x9F4C2855, 0x9F79, 0x4B39,
                (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3),
            )
            relaunch_icon_key = PROPERTYKEY(app_user_model_fmtid, 3)  # PKEY_AppUserModel_RelaunchIconResource
            relaunch_command_key = PROPERTYKEY(app_user_model_fmtid, 2)  # PKEY_AppUserModel_RelaunchCommand
            relaunch_name_key = PROPERTYKEY(app_user_model_fmtid, 4)  # PKEY_AppUserModel_RelaunchDisplayNameResource
            app_id_key = PROPERTYKEY(app_user_model_fmtid, 5)  # PKEY_AppUserModel_ID
            shell32 = ctypes.windll.shell32
            shell32.SHGetPropertyStoreForWindow.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
            ]
            shell32.SHGetPropertyStoreForWindow.restype = ctypes.c_long
            store = ctypes.c_void_p()
            if shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(iid), ctypes.byref(store)) != 0:
                return
            vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            set_value = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT),
            )(vtable[6])
            commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])
            release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])

            def string_variant(value_text: str):
                buffer = ctypes.create_unicode_buffer(value_text)
                variant = PROPVARIANT()
                variant.vt = 31  # VT_LPWSTR
                variant.pwszVal = ctypes.cast(buffer, wintypes.LPWSTR)
                return buffer, variant

            # Set relaunch properties before the explicit AppUserModelID so the
            # shell receives the icon/identity tuple as one coherent update.
            icon_resource = str(icon_path.resolve()) + ",0"
            icon_buffer, icon_value = string_variant(icon_resource)
            set_value(store, ctypes.byref(relaunch_icon_key), ctypes.byref(icon_value))
            buffers = [icon_buffer]
            if getattr(sys, "frozen", False):
                # A standalone onedir build relaunches its own executable.
                command_buffer, command_value = string_variant(
                    f'"{Path(sys.executable).resolve()}"'
                )
                name_buffer, name_value = string_variant("Peripheral Battery Manager")
                set_value(store, ctypes.byref(relaunch_command_key), ctypes.byref(command_value))
                set_value(store, ctypes.byref(relaunch_name_key), ctypes.byref(name_value))
                buffers.extend((command_buffer, name_buffer))
            elif launch_vbs.is_file():
                windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
                wscript = windir / "System32" / "wscript.exe"
                command_buffer, command_value = string_variant(
                    f'"{wscript}" "{launch_vbs.resolve()}"'
                )
                name_buffer, name_value = string_variant("Peripheral Battery Manager")
                set_value(store, ctypes.byref(relaunch_command_key), ctypes.byref(command_value))
                set_value(store, ctypes.byref(relaunch_name_key), ctypes.byref(name_value))
                buffers.extend((command_buffer, name_buffer))
            app_id_buffer, app_id_value = string_variant(app_id)
            buffers.append(app_id_buffer)
            set_value(store, ctypes.byref(app_id_key), ctypes.byref(app_id_value))
            commit(store)
            release(store)
        except Exception:
            # The process-level AUMID and native icon handles remain in place
            # if this optional HWND property-store path is unavailable.
            return

    def _on_root_map(self, _event=None):
        # The shell can reapply the host icon when a withdrawn Tk window is restored.
        self._apply_native_window_icon()
        self._schedule_dashboard_redraw()
        self._diagnostic_sampling_context_changed()

    def _on_root_configure(self, event=None):
        """Window resize is handled by each page; never auto-collapse navigation."""
        return

    def _activate_native_window(self) -> None:
        """Ask Windows to foreground the mapped PBM window after a tray click."""
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            child = ctypes.c_void_p(self.root.winfo_id())
            user32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = user32.GetAncestor(child, 2) or child
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.BringWindowToTop(hwnd)
            activated = bool(user32.SetForegroundWindow(hwnd))
            if not activated:
                # Windows can deny foreground activation when another process
                # owns the input queue. Flash the taskbar button instead of
                # using thread-input attachment or invasive focus workarounds.
                class FLASHWINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", wintypes.UINT), ("hwnd", ctypes.c_void_p),
                        ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                        ("dwTimeout", wintypes.DWORD),
                    ]
                flash = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x0000000E, 2, 0)
                user32.FlashWindowEx(ctypes.byref(flash))
        except Exception as exc:
            self.record_ui_error(f"Could not activate the PBM window: {exc}")

    def _schedule_dashboard_redraw(self):
        """Apply caption colors once after a real theme change or window map."""
        if self._closing or self._redraw_after_id is not None:
            return
        def apply_caption():
            self._redraw_after_id = None
            self._apply_native_titlebar_theme()

        try:
            self._redraw_after_id = self.root.after_idle(apply_caption)
        except tk.TclError:
            self._redraw_after_id = None

    def _apply_native_titlebar_theme(self) -> None:
        """Blend the native caption, text and border with PBM's active palette."""
        if os.name != "nt" or not hasattr(self, "dashboard"):
            return
        try:
            import ctypes
            from ctypes import wintypes
            palette = self.dashboard.c
            palette_signature = tuple((key, str(palette.get(key, ""))) for key in ("window", "border", "text"))
            if palette_signature == self._native_titlebar_palette_signature:
                return
            user32 = ctypes.windll.user32
            child = ctypes.c_void_p(self.root.winfo_id())
            user32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
            user32.GetAncestor.restype = ctypes.c_void_p
            hwnd = user32.GetAncestor(child, 2) or child
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long

            def colorref(value: str) -> ctypes.c_uint:
                raw = value.lstrip("#")
                red, green, blue = (int(raw[i:i+2], 16) for i in (0, 2, 4))
                return ctypes.c_uint(red | (green << 8) | (blue << 16))

            # DWM caption color attributes are supported on current Windows 11;
            # failures on older builds are intentionally ignored.
            window_color = str(palette.get("window", "#F2F1F7"))
            channels = [int(window_color.lstrip("#")[i:i+2], 16) for i in (0, 2, 4)]
            is_dark = (0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]) < 128
            dark_mode = ctypes.c_int(1 if is_dark else 0)
            result = dwm.DwmSetWindowAttribute(
                hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode)
            )
            if result < 0:
                # Attribute 19 is used by some earlier DWM builds.
                dwm.DwmSetWindowAttribute(
                    hwnd, 19, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode)
                )
            for attribute, key in ((34, "border"), (35, "window"), (36, "text")):
                value = colorref(str(palette.get(key, "#DAD8E4")))
                dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))

            self._native_titlebar_palette_signature = palette_signature
        except Exception:
            # The app remains usable when DWM caption-color APIs are unavailable.
            return

    def record_ui_error(self, message: str) -> None:
        value = str(message)[:500]
        self._ui_errors.append(value)
        self._ui_errors = self._ui_errors[-30:]
        self._append_diagnostic_log("UI ERROR: " + value)

    def _build_panel(self) -> None:
        """Create the sidebar-based local dashboard; taskbar integration stays absent."""
        self.dashboard = DashboardPanel(self, self.root)
        self.count_label = self.dashboard.count_label
        self.status_label = self.dashboard.status_label
        self.mode_var = self.dashboard.mode_var
        self.mode_box = self.dashboard.mode_box
        self.offline_var = self.dashboard.offline_var
        self.wired_var = self.dashboard.wired_var
        self.notifications_var = self.dashboard.notifications_var
        self.ui_font_family = self.dashboard.font_family
        self._apply_tk_font_scaling()

    def _apply_tk_font_scaling(self) -> None:
        """Apply a crisp Windows UI font and scale all named Tk control fonts."""
        try:
            ratio = max(8, min(24, int(self.settings.font_size))) / 12.0
            self.root.tk.call("tk", "scaling", self._base_tk_scaling * ratio)
            import tkinter.font as tkfont
            family = getattr(self, "ui_font_family", "Segoe UI Variable Text")
            for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                         "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"):
                try:
                    named = tkfont.nametofont(name, root=self.root)
                    named.configure(family=family)
                except tk.TclError:
                    continue
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def apply_startup_setting(self, enabled: bool) -> bool:
        """Apply the opt-in current-user Windows startup value and persist it."""
        from ..startup import set_startup_enabled

        old_value = self.settings.start_with_windows
        try:
            set_startup_enabled(bool(enabled))
            self.settings.start_with_windows = bool(enabled)
            if not self._save_settings():
                self.settings.start_with_windows = old_value
                # Restore the previous registry state if settings persistence failed.
                set_startup_enabled(old_value)
                return False
            self.status_label.configure(
                text=("Starts with Windows for this user." if enabled
                      else "Windows startup has been disabled.")
            )
            return True
        except Exception as exc:
            self.settings.start_with_windows = old_value
            self.record_ui_error(f"Could not update Windows startup: {exc}")
            self.status_label.configure(text="Could not update Windows startup; see application log.")
            return False

    def apply_display_customization(self, font_size: int, icon_size: int) -> bool:
        old_font, old_icon = self.settings.font_size, self.settings.icon_size
        try:
            self.settings.font_size = max(8, min(24, int(font_size)))
            self.settings.icon_size = max(48, min(128, int(icon_size)))
            if not self._save_settings():
                self.settings.font_size, self.settings.icon_size = old_font, old_icon
                return False
            self._apply_tk_font_scaling()
            self._last_signature = None
            self.refresh_view(force=True)
            self.status_label.configure(
                text=(f"Display settings saved · {self.settings.font_size} pt text · "
                      f"{self.settings.icon_size} px device/tray artwork")
            )
            return True
        except (ValueError, TypeError, tk.TclError) as exc:
            self.settings.font_size, self.settings.icon_size = old_font, old_icon
            self._apply_tk_font_scaling()
            self.record_ui_error(f"Invalid display-size setting: {exc}")
            return False

    def apply_wired_visibility(self, enabled: bool) -> bool:
        old_value = self.settings.show_wired_devices
        self.settings.show_wired_devices = bool(enabled)
        if not self._save_settings():
            self.settings.show_wired_devices = old_value
            return False
        self._sync_dashboard_quick_controls()
        self._last_signature = None
        self.refresh_view(force=True)
        self.status_label.configure(
            text=("Wired devices are visible." if enabled else "Wired-only devices are hidden from the dashboard and tray.")
        )
        return True

    def reset_tray_controls(self) -> bool:
        """Restore the tray mode and offline visibility controls to defaults."""
        old_mode, old_offline = self.settings.tray_display_mode, self.settings.show_offline_devices
        self.settings.tray_display_mode = "individual"
        self.settings.show_offline_devices = False
        if not self._save_settings():
            self.settings.tray_display_mode, self.settings.show_offline_devices = old_mode, old_offline
            return False
        self._sync_dashboard_quick_controls()
        self._last_signature = None
        self.refresh_view(force=True)
        return True

    def reset_history_retention(self) -> bool:
        """Restore 30-day history retention, with data deletion confirmed by the UI."""
        old_value = self.settings.history_retention_days
        self.settings.history_retention_days = 30
        if not self._save_settings():
            self.settings.history_retention_days = old_value
            return False
        try:
            self.service.set_history_retention_days(30)
        except Exception as exc:
            self.settings.history_retention_days = old_value
            self._save_settings()
            self.record_ui_error(f"Could not reset history retention: {exc}")
            return False
        self.status_label.configure(text="History retention restored to 30 days.")
        self.dashboard._history_refresh_signature = None
        self.dashboard._detail_signature = None
        return True

    def reset_display_retention(self) -> bool:
        """Restore the five-minute offline-device display interval."""
        old_value = self.settings.stale_retention_minutes
        self.settings.stale_retention_minutes = 5
        if not self._save_settings():
            self.settings.stale_retention_minutes = old_value
            return False
        try:
            self.service.manager.set_stale_retention_minutes(5)
        except Exception as exc:
            self.settings.stale_retention_minutes = old_value
            self._save_settings()
            self.record_ui_error(f"Could not reset offline display retention: {exc}")
            return False
        self.status_label.configure(text="Offline-device display restored to five minutes.")
        self.refresh_view(force=True)
        return True

    def reset_device_preferences(self) -> bool:
        """Restore per-device names, visibility and ordering without touching history."""
        from dataclasses import replace

        old_order = list(self.settings.device_order)
        old_wired = self.settings.show_wired_devices
        old_hidden_ids = list(self.settings.hidden_device_ids)
        old_devices = self.database.list_devices()
        devices = sorted(old_devices, key=lambda d: (d.created_at, d.id))
        updated = [
            replace(device, custom_name=None, hidden=False, show_in_tray=True, sort_order=index)
            for index, device in enumerate(devices)
        ]
        self.settings.device_order = []
        self.settings.hidden_device_ids = []
        self.settings.show_wired_devices = True
        if not self._save_settings():
            self.settings.device_order = old_order
            self.settings.hidden_device_ids = old_hidden_ids
            self.settings.show_wired_devices = old_wired
            return False
        try:
            self.database.save_devices(updated)
            for device in updated:
                self.service.manager.register_device(device)
        except Exception as exc:
            self.settings.device_order = old_order
            self.settings.hidden_device_ids = old_hidden_ids
            self.settings.show_wired_devices = old_wired
            self._save_settings()
            try:
                self.database.save_devices(old_devices)
                for device in old_devices:
                    self.service.manager.register_device(device)
            except Exception:
                pass
            self.record_ui_error(f"Could not reset device preferences: {exc}")
            return False
        self._last_signature = None
        self.refresh_view(force=True)
        return True

    def reset_all_settings(self) -> bool:
        """Restore all app preferences while preserving devices and battery history."""
        from dataclasses import asdict, replace
        from ..config import AppSettings

        old_values = dict(self.settings.__dict__)
        old_devices = self.database.list_devices()
        was_startup_enabled = bool(self.settings.start_with_windows)
        ordered = sorted(old_devices, key=lambda d: (d.created_at, d.id))
        reset_devices = [
            replace(
                device, custom_name=None, hidden=False, monitoring_enabled=True,
                show_in_tray=True, sort_order=index,
            )
            for index, device in enumerate(ordered)
        ]
        try:
            if was_startup_enabled:
                from ..startup import set_startup_enabled
                set_startup_enabled(False)
            self.database.save_devices(reset_devices)
            self.settings.__dict__.clear()
            self.settings.__dict__.update(asdict(AppSettings()))
            if not self._save_settings():
                raise OSError("Could not save the default settings file")
        except Exception as exc:
            self.settings.__dict__.clear()
            self.settings.__dict__.update(old_values)
            try:
                self.database.save_devices(old_devices)
                if was_startup_enabled:
                    from ..startup import set_startup_enabled
                    set_startup_enabled(True)
                self._save_settings()
            except Exception:
                pass
            self.record_ui_error(f"Could not reset all settings: {exc}")
            self.status_label.configure(text="Could not reset all settings; existing values were restored where possible.")
            return False

        for device in reset_devices:
            self.service.manager.register_device(device)
        self.service.manager.set_stale_retention_minutes(5)
        try:
            self.service.set_history_retention_days(30)
        except Exception as exc:
            self.record_ui_error(f"History retention default was saved, but pruning could not run: {exc}")

        old_page = getattr(self.dashboard, "active_page", "settings")
        old_history_id = getattr(self.dashboard, "_history_device_id", None)
        old_detail_id = getattr(self.dashboard, "detail_device_id", None)
        try:
            self.dashboard.destroy()
        except Exception:
            pass
        self._apply_tk_font_scaling()
        self._build_panel()
        self.dashboard._history_device_id = old_history_id
        self.dashboard.set_snapshots(self._all_snapshots(), force=True)
        if old_page == "history" and old_history_id:
            self.dashboard.show_page("history")
        elif old_page == "device_details" and old_detail_id:
            self.dashboard.open_device_details(old_detail_id)
        else:
            self.dashboard.show_page("settings")
        self._last_signature = None
        self.refresh_view(force=True)
        self.status_label.configure(text="All settings restored to defaults. Device records and battery history were preserved.")
        self._schedule_dashboard_redraw()
        return True

    def save_device_preferences(self, order, preferences) -> bool:
        """Persist names, categories, dashboard/tray visibility, and manual display order.

        Validate the entire edit set before writing anything, then save all device
        rows in one SQLite transaction. This prevents partial preference saves.
        """
        from dataclasses import replace
        try:
            if not isinstance(preferences, dict):
                raise TypeError("Device preferences must be a mapping")
            if not isinstance(order, (list, tuple)):
                raise TypeError("Device order must be a list or tuple")
            if any(not isinstance(value, str) for value in order):
                raise TypeError("Device IDs in the order must be strings")

            devices = {device.id: device for device in self.database.list_devices()}
            ordered_ids = list(dict.fromkeys(device_id for device_id in order if device_id in devices))
            ordered_ids.extend(device_id for device_id in devices if device_id not in ordered_ids)

            updated_devices = []
            for sort_order, device_id in enumerate(ordered_ids):
                device = devices[device_id]
                item = preferences.get(device_id, {})
                if not isinstance(item, dict):
                    raise TypeError(f"Preferences for {device.display_name} must be a mapping")
                proposed_name = item.get("name", device.display_name)
                if not isinstance(proposed_name, str):
                    raise TypeError(f"Display name for {device.display_name} must be text")
                proposed_name = proposed_name.strip()
                if len(proposed_name) > 100:
                    raise ValueError(f"Display name for {device.display_name} is longer than 100 characters")
                if any(ord(char) < 32 for char in proposed_name):
                    raise ValueError(f"Display name for {device.display_name} contains control characters")

                show_dashboard = item.get("show_dashboard", not device.hidden)
                show_tray = item.get("show_tray", device.show_in_tray)
                if not isinstance(show_dashboard, bool) or not isinstance(show_tray, bool):
                    raise TypeError(f"Visibility options for {device.display_name} must be boolean")
                raw_kind = item.get("kind", device.kind.value)
                try:
                    proposed_kind = raw_kind if isinstance(raw_kind, DeviceKind) else DeviceKind(
                        str(raw_kind).strip().casefold().replace(" ", "_")
                    )
                except ValueError as exc:
                    raise ValueError(f"Choose a valid category for {device.display_name}.") from exc
                custom_name = None if not proposed_name or proposed_name == device.name else proposed_name
                updated_devices.append(replace(
                    device, custom_name=custom_name, kind=proposed_kind, hidden=not show_dashboard,
                    show_in_tray=show_tray, sort_order=sort_order,
                ))

            old_order = list(self.settings.device_order)
            self.settings.device_order = ordered_ids
            if not self._save_settings():
                self.settings.device_order = old_order
                return False
            try:
                self.database.save_devices(updated_devices)
            except Exception:
                self.settings.device_order = old_order
                self._save_settings()
                raise

            for updated in updated_devices:
                self.service.manager.register_device(updated)
            self._last_signature = None
            self.refresh_view(force=True)
            self.status_label.configure(text="Device preferences saved.")
            return True
        except Exception as exc:
            self.record_ui_error(f"Could not save device preferences: {exc}")
            self.status_label.configure(text="Could not save device preferences; see application log.")
            return False

    def open_alert_settings(self) -> None:
        """Navigate to the single inline notification editor in Settings."""
        self._panel_visible = True
        self.root.deiconify()
        self.root.lift()
        self._activate_native_window()
        self._schedule_dashboard_redraw()
        self.root.after(60, self._refresh_panel_from_cache)
        self.dashboard.show_page("settings")
        self.dashboard._set_settings_category("Notifications")

    def apply_theme(self, theme: str) -> None:
        """Apply a theme while preserving the current page and selected device."""
        self.apply_appearance_settings(theme, getattr(self.settings, "accent_color", "#9565F7"))

    def apply_appearance_settings(self, theme: str, accent_color: str) -> bool:
        """Persist the PBM theme without overriding third-party DWM composition."""
        if theme not in ("system", "dark", "light"):
            self.record_ui_error("Unsupported appearance theme.")
            return False
        if accent_color not in {"#9565F7", "#4F8CFF", "#18B6C5", "#61C96B", "#F0A33B", "#E65360", "#E34FA5", "#B9B5D7"}:
            self.record_ui_error("Unsupported accent color.")
            return False
        old_theme = self.settings.theme
        old_accent = getattr(self.settings, "accent_color", "#9565F7")
        if theme == old_theme and accent_color == old_accent:
            return True
        old_page = self.dashboard.active_page
        old_detail_id = self.dashboard.detail_device_id
        old_history_id = self.dashboard._history_device_id
        old_history_period = self.dashboard._history_period_hours
        old_detail_period = self.dashboard._detail_period_hours
        self.settings.theme = theme
        self.settings.accent_color = accent_color
        if not self._save_settings():
            self.settings.theme = old_theme
            self.settings.accent_color = old_accent
            return False
        try:
            self.dashboard.destroy()
            self._apply_tk_font_scaling()
            self._build_panel()
            self.dashboard._history_period_hours = old_history_period
            self.dashboard._detail_period_hours = old_detail_period
            self.dashboard.set_snapshots(self._all_snapshots(), force=True)
            if old_page == "device_details" and old_detail_id:
                self.dashboard.open_device_details(old_detail_id)
            elif old_page == "history":
                self.dashboard._history_device_id = old_history_id
                self.dashboard.show_page("history")
            elif old_page == "settings":
                self.dashboard.show_page("settings")
            elif old_page in ("support", "about"):
                self.dashboard.show_page(old_page)
            else:
                self.dashboard.show_page("devices")
            self._last_signature = None
            self.status_label.configure(text=f"Appearance saved · {theme.title()} theme")
            self._native_titlebar_palette_signature = None
            self._schedule_dashboard_redraw()
            return True
        except Exception as exc:
            self.record_ui_error(f"Could not apply appearance: {exc}")
            self.settings.theme = old_theme
            self.settings.accent_color = old_accent
            try:
                if self.dashboard.winfo_exists():
                    self.dashboard.destroy()
            except Exception:
                pass
            self._build_panel()
            self.dashboard.set_snapshots(self._all_snapshots(), force=True)
            return False

    def _save_settings(self) -> bool:
        try:
            save_settings(self.settings_path, self.settings)
            return True
        except Exception as exc:
            self.record_ui_error(f"Could not save settings: {exc}")
            self.status_label.configure(text="Could not save settings; see application log.")
            return False

    def _sync_dashboard_quick_controls(self) -> None:
        dashboard = getattr(self, "dashboard", None)
        if dashboard is None:
            return
        try:
            dashboard.mode_var.set(self.settings.tray_display_mode)
            dashboard.offline_var.set(self.settings.show_offline_devices)
            dashboard.wired_var.set(self.settings.show_wired_devices)
            dashboard.notifications_var.set(self.settings.notifications_enabled)
            dashboard.sync_settings_controls(
                mode=self.settings.tray_display_mode,
                offline=self.settings.show_offline_devices,
                wired=self.settings.show_wired_devices,
                notifications=self.settings.notifications_enabled,
            )
        except (AttributeError, tk.TclError):
            pass

    def _mode_changed(self, _event=None) -> None:
        value = self.mode_var.get()
        if value not in ("individual", "combined"):
            return
        old_value = self.settings.tray_display_mode
        self.settings.tray_display_mode = value
        if not self._save_settings():
            self.settings.tray_display_mode = old_value
            self.mode_var.set(old_value)
            return
        self._sync_dashboard_quick_controls()
        self._last_signature = None
        self.refresh_view(force=True)

    def _offline_changed(self) -> None:
        old_value = self.settings.show_offline_devices
        self.settings.show_offline_devices = bool(self.offline_var.get())
        if not self._save_settings():
            self.settings.show_offline_devices = old_value
            self.offline_var.set(old_value)
            return
        self._sync_dashboard_quick_controls()
        self._last_signature = None
        self.refresh_view(force=True)

    def _wired_changed(self) -> None:
        old_value = self.settings.show_wired_devices
        self.settings.show_wired_devices = bool(self.wired_var.get())
        if not self._save_settings():
            self.settings.show_wired_devices = old_value
            self.wired_var.set(old_value)
            return
        self._sync_dashboard_quick_controls()
        self._last_signature = None
        self.refresh_view(force=True)

    def _notifications_changed(self) -> None:
        old_value = self.settings.notifications_enabled
        self.settings.notifications_enabled = bool(self.notifications_var.get())
        if not self._save_settings():
            self.settings.notifications_enabled = old_value
            self.notifications_var.set(old_value)
            return
        self._sync_dashboard_quick_controls()
        self.status_label.configure(
            text=("Windows notifications enabled." if self.settings.notifications_enabled
                  else "Windows notifications paused. Battery readings and history continue.")
        )

    def set_device_alerts_enabled(self, device_id: str, enabled: bool) -> bool:
        """Toggle notifications for one device without changing its battery polling."""
        device = self.database.get_device(device_id)
        if device is None:
            self.status_label.configure(text="That device is no longer available.")
            return False
        updated = replace(device, monitoring_enabled=bool(enabled))
        old_device = device
        try:
            self.database.save_device(updated)
            self.service.manager.register_device(updated)
            self._last_signature = None
            self.refresh_view(force=True)
            self.status_label.configure(
                text=f"Alerts {'enabled' if enabled else 'paused'} for {updated.display_name}. Battery monitoring continues."
            )
            return True
        except Exception as exc:
            try:
                self.database.save_device(old_device)
                self.service.manager.register_device(old_device)
            except Exception:
                pass
            self.record_ui_error(f"Could not change alert preference: {exc}")
            self.status_label.configure(text="Could not change this device's alert preference.")
            return False

    def _set_selected_tray_visibility(self, visible: Optional[bool]) -> None:
        device_id = self.dashboard.selected_device_id
        if not device_id:
            self.status_label.configure(text="Select a device card first.")
            return
        device = self.service.manager.get_device(device_id)
        if device is None:
            return
        try:
            target = not device.show_in_tray if visible is None else bool(visible)
            updated = replace(device, show_in_tray=target)
            self.service.manager.register_device(updated)
            self.database.save_device(updated)
            dashboard = getattr(self, "dashboard", None)
            if dashboard is not None and hasattr(dashboard, "sync_device_preference_state"):
                dashboard.sync_device_preference_state(device_id, show_tray=target)
            self._last_signature = None
            self.refresh_view(force=True)
            action = "shown in" if target else "hidden from"
            self.status_label.configure(text=f"{updated.display_name} {action} the tray.")
        except Exception as exc:
            self.record_ui_error(f"Could not change tray visibility: {exc}")

    def refresh_now(self) -> None:
        self.service.wake()
        self.status_label.configure(text="Refresh requested; readers will update independently.")

    def open_panel(self) -> None:
        """Show the built panel immediately; update its cached view after first paint."""
        if self._closing:
            return
        self._mark_ui_interaction()
        self._panel_visible = True
        try:
            self.root.state("normal")
            self.root.deiconify()
            self.root.lift()
            self._activate_native_window()
            self.root.focus_set()
            # The tray click itself does not wait for SQLite or device refreshes.
            self.root.after(60, self._refresh_panel_from_cache)
        except tk.TclError:
            pass

    def _refresh_panel_from_cache(self) -> None:
        if self._closing or not self._panel_visible:
            return
        try:
            # refresh_view compares the cached snapshot signature before
            # touching widgets; opening the panel must not rebuild the page.
            self.refresh_view(force=False)
        except Exception as exc:
            self.record_ui_error(f"Panel refresh recovered from {type(exc).__name__}: {exc}")

    def hide_panel(self) -> None:
        if not self._closing:
            self._panel_visible = False
            self.root.withdraw()
            self._diagnostic_sampling_context_changed()

    def _process_commands(self) -> int:
        processed = 0
        while processed < 32:
            try:
                command, value = self.commands.get_nowait()
            except queue.Empty:
                break
            processed += 1
            if command == "open":
                self.open_panel()
            elif command == "refresh":
                self.refresh_now()
            elif command == "mode" and value in ("individual", "combined"):
                previous = self.settings.tray_display_mode
                self.settings.tray_display_mode = value
                self.mode_var.set(value)
                if self._save_settings():
                    self.dashboard.sync_settings_controls(mode=value)
                    self._last_signature = None
                    # Rebuild only the icon arrangement from cached snapshots.
                    if self.tray is not None:
                        self.tray.sync(self._all_snapshots())
                else:
                    self.settings.tray_display_mode = previous
                    self.mode_var.set(previous)
            elif command == "alert_settings":
                self.open_alert_settings()
            elif command == "hide_device":
                device = self.service.manager.get_device(str(value))
                if device is not None:
                    updated = replace(device, show_in_tray=False)
                    self.service.manager.register_device(updated)
                    self.database.save_device(updated)
                    self._last_signature = None
                    if self.tray is not None:
                        self.tray.sync(self._all_snapshots())
            elif command == "error":
                self.record_ui_error(str(value))
            elif command == "exit":
                self.exit_app()
                return processed
        return processed

    def _schedule_command_pump(self, delay_ms: int = 100) -> None:
        if self._closing:
            return
        try:
            self._command_pump_after_id = self.root.after(delay_ms, self._pump_tray_commands)
        except tk.TclError:
            self._command_pump_after_id = None

    def _pump_tray_commands(self) -> None:
        self._command_pump_after_id = None
        if self._closing:
            return
        processed = 0
        try:
            processed = self._process_commands()
        except Exception as exc:
            self.record_ui_error(f"Tray command recovered from {type(exc).__name__}: {exc}")
        finally:
            # Keep tray-originated actions responsive while avoiding a busy
            # loop. Poll at 10 Hz while idle; drain command bursts immediately.
            delay = 8 if processed >= 32 or not self.commands.empty() else self.COMMAND_IDLE_POLL_INTERVAL_MS
            self._schedule_command_pump(delay)

    def charge_status(self, snapshot: DeviceSnapshot) -> str:
        """Return direct, inferred or absent charging evidence for UI surfaces."""
        observation = snapshot.latest_observation
        if (observation is None or observation.level is None or snapshot.is_battery_stale
                or snapshot.connection_state != ConnectionState.CONNECTED):
            return ""
        if observation.charging_state == ChargingState.CHARGING:
            return "charging"
        if observation.charging_state == ChargingState.FULL:
            return "full"
        if observation.charging_state not in (
            ChargingState.UNKNOWN, ChargingState.NOT_CHARGING, ChargingState.DISCHARGING
        ):
            return ""
        now_mono = __import__("time").monotonic()
        key = (observation.level, observation.observed_at, snapshot.connection_state.value)
        cached = self._charge_inference_cache.get(snapshot.device.id)
        if cached and cached[0] == key and now_mono - cached[1] < 20:
            return cached[2]
        from datetime import timedelta, timezone
        since = observation.observed_at - timedelta(minutes=30)
        try:
            samples = self.database.history(snapshot.device.id, since=since, limit=40)
        except Exception as exc:
            self.record_ui_error(f"Could not assess charging trend for {snapshot.device.display_name}: {exc}")
            samples = ()
        inferred = rising_battery_indicates_charging(
            samples, observation, snapshot.connection_state,
            now=datetime.now(timezone.utc),
        )
        result = "inferred" if inferred else ""
        self._charge_inference_cache[snapshot.device.id] = (key, now_mono, result)
        return result

    def _all_snapshots(self) -> tuple[DeviceSnapshot, ...]:
        snapshots = self.service.snapshots(include_hidden=True)
        if self.settings.show_offline_devices:
            return tuple(snapshots)
        return tuple(
            snapshot for snapshot in snapshots
            if snapshot.connection_state == ConnectionState.CONNECTED or snapshot.within_display_retention
        )

    def refresh_view(self, force: bool = False) -> None:
        started = time.perf_counter()
        try:
            self._refresh_view_impl(force=force)
        finally:
            elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
            self._refresh_view_samples.append(elapsed_ms)
            self.ui_timing_metrics.update({
                "last_refresh_view_ms": round(elapsed_ms, 2),
                "average_refresh_view_ms": round(sum(self._refresh_view_samples) / len(self._refresh_view_samples), 2),
                "peak_refresh_view_ms": round(max(self._refresh_view_samples), 2),
                "refresh_view_samples": len(self._refresh_view_samples),
            })
            self.performance_metrics["ui_timing"] = dict(self.ui_timing_metrics)

    def _refresh_view_impl(self, force: bool = False) -> None:
        snapshots = self._all_snapshots()
        snapshot_signature = tuple(
            (
                s.device.id, s.device.display_name, s.device.kind.value,
                s.device.show_in_tray, s.device.show_in_taskbar, s.device.hidden,
                s.device.monitoring_enabled, s.connection_state.value,
                s.latest_observation.level if s.latest_observation else None,
                s.latest_observation.charging_state.value if s.latest_observation else None,
                s.is_battery_stale, s.battery_age_seconds is None, self.charge_status(s),
                tuple((ep.connection_type.value, ep.connection_state.value) for ep in s.endpoints),
                s.last_active_at,
            ) for s in snapshots
        )
        tray_signature = (
            snapshot_signature, self.settings.tray_display_mode, self.settings.icon_size,
            self.settings.show_wired_devices, tuple(self.settings.device_order),
            self.settings.show_device_names_in_tray, self.settings.show_detailed_tooltips,
        )
        # Tray-only settings must not invalidate the visible dashboard. A click
        # that changes combined/individual icons should never reconstruct pages.
        # last_active_at is a heartbeat, not a displayed device-card value.
        # Age labels and the sidebar timestamp are refreshed separately below;
        # exclude it so heartbeat-only changes never reconstruct the dashboard.
        dashboard_snapshot_signature = tuple(item[:-1] for item in snapshot_signature)
        dashboard_signature = (
            dashboard_snapshot_signature, self.settings.show_wired_devices,
            self.settings.icon_size, self.settings.font_size,
            tuple(self.settings.device_order),
        )
        tray_changed = tray_signature != self._last_signature
        if force or tray_changed:
            self._last_signature = tray_signature
            try:
                if self.tray is not None:
                    self.tray.sync(snapshots)
            except Exception as exc:
                self.record_ui_error(f"Tray display update failed: {exc}")

        # The dashboard receives snapshots only when visible content actually
        # changes. `force` is reserved for tray synchronization, not page redraws.
        if (self._panel_visible or force) and dashboard_signature != self._dashboard_signature:
            try:
                self.dashboard.set_snapshots(snapshots, force=False)
                self._dashboard_signature = dashboard_signature
            except Exception as exc:
                self.record_ui_error(f"Dashboard update failed: {exc}")
        if self.tray is not None:
            try:
                for alert in self.notification_engine.evaluate(snapshots):
                    if self.tray.notify(alert):
                        try:
                            self.notification_engine.mark_delivered(alert)
                        except Exception as exc:
                            self.record_ui_error(f"Could not persist notification cooldown: {exc}")
            except Exception as exc:
                self.record_ui_error(f"Notification processing recovered from {type(exc).__name__}: {exc}")
        self._last_mode = self.settings.tray_display_mode
        if self._panel_visible:
            try:
                self.dashboard.update_ages(snapshots)
                self.dashboard.maybe_refresh_history()
                if self.dashboard.active_page == "support":
                    self.dashboard._refresh_reader_health()
            except Exception as exc:
                self.record_ui_error(f"Dashboard age refresh failed: {exc}")
        if self._ui_errors:
            self.status_label.configure(text=self._ui_errors[-1])

    UI_REFRESH_INTERVAL_MS = 10000
    COMMAND_IDLE_POLL_INTERVAL_MS = 100

    def _tick(self) -> None:
        if self._closing:
            return
        tick_started = time.perf_counter()
        try:
            activity_context = self._get_app_activity_context()
            self._last_activity_context = activity_context
            active_page = getattr(getattr(self, "dashboard", None), "active_page", None)
            capture_active = bool(self._extended_diagnostic_capture_active)
            include_details = should_collect_detailed_diagnostics(
                active_page, activity_context.get("window_visible", False), capture_active,
            )
            # The process counter query is bounded and piggybacks the existing
            # maintenance tick. It runs every 10 seconds in the background so
            # CPU/working-set windows do not restart when Support is opened.
            # Event-loop sampling and expensive grouping remain opt-in.
            if should_sample_process_resources(
                active_page, activity_context.get("window_visible", False), capture_active,
            ):
                self.performance_metrics = self._performance_sampler.sample(
                    activity_context=activity_context, include_details=include_details,
                )
                if include_details:
                    self.performance_metrics["event_loop_timing"] = self._event_loop_timing_snapshot()
            if self.usage_tracker is not None:
                self.usage_tracker.ensure_running()
            self.refresh_view()
            dashboard = getattr(self, "dashboard", None)
            if dashboard is not None and getattr(dashboard, "active_page", None) == "usage":
                dashboard.refresh_usage_page()
        except Exception as exc:
            self.record_ui_error(f"UI refresh recovered from {type(exc).__name__}: {exc}")
        finally:
            duration_ms = max(0.0, (time.perf_counter() - tick_started) * 1000.0)
            self._ui_tick_history.append(duration_ms)
            self._ui_tick_history = self._ui_tick_history[-60:]
            if self._extended_diagnostic_capture_active and self._extended_ui_tick_samples is not None:
                self._extended_ui_tick_samples.append(duration_ms)
            active_page = getattr(getattr(self, "dashboard", None), "active_page", "unknown")
            navigation_metrics = {
                key: value for key, value in self.ui_timing_metrics.items()
                if key in {
                    "last_page_switch_ms", "average_page_switch_ms", "peak_page_switch_ms",
                    "page_switch_samples", "last_page_build_ms", "average_page_build_ms",
                    "last_page_refresh_ms", "average_page_refresh_ms", "peak_page_refresh_ms",
                    "page_refresh_samples", "peak_page_build_ms",
                    "last_refresh_view_ms", "average_refresh_view_ms",
                    "peak_refresh_view_ms", "refresh_view_samples", "operation_timings",
                    "page_timings_by_page",
                }
            }
            self.ui_timing_metrics = {
                "last_tick_ms": round(duration_ms, 2),
                "average_tick_ms": round(sum(self._ui_tick_history) / len(self._ui_tick_history), 2),
                "samples": len(self._ui_tick_history),
                "average_window_seconds": round(max(0, len(self._ui_tick_history) - 1) * self.UI_REFRESH_INTERVAL_MS / 1000.0, 1),
                "peak_tick_ms": round(max(self._ui_tick_history), 2),
                "active_page": active_page,
                **navigation_metrics,
            }
            self.performance_metrics["ui_timing"] = dict(self.ui_timing_metrics)
            completed_capture = self._performance_sampler.consume_completed_extended_capture()
            if completed_capture is not None:
                self._finish_extended_diagnostic_capture(capture=completed_capture)
                dashboard = getattr(self, "dashboard", None)
                if dashboard is not None and getattr(dashboard, "active_page", None) == "support":
                    try:
                        dashboard._refresh_reader_health()
                    except Exception as exc:
                        self.record_ui_error(f"Extended diagnostic completion refresh failed: {exc}")
            if not self._closing:
                self.root.after(self.UI_REFRESH_INTERVAL_MS, self._tick)

    def _close_service(self) -> None:
        if self._service_closed:
            return
        self._service_closed = True
        try:
            self.service.close()
        except Exception as exc:
            self.record_ui_error(f"Polling service shutdown issue: {exc}")

    def run(self) -> None:
        try:
            self.service.start()
            self.refresh_view(force=True)
            self._tick()
            self._schedule_command_pump()
            self.root.mainloop()
        finally:
            self._closing = True
            try:
                if self.tray is not None:
                    self.tray.stop()
            except Exception:
                pass
            self._close_service()
            try:
                self.usage_tracker.close()
            except Exception:
                pass
            try:
                self.root.destroy()
            except tk.TclError:
                pass
            self._restore_exception_hooks()

    def exit_app(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            if self.tray is not None:
                self.tray.stop()
        except Exception:
            pass
        self._close_service()
        try:
            self.usage_tracker.close()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except tk.TclError:
            pass
        self._restore_exception_hooks()


def run_tray_application(settings: AppSettings, settings_path: Path, service, database) -> None:
    """Start the Windows tray UI and background polling workers."""
    if not settings.show_tray:
        raise RuntimeError("This stability release requires notification-area tray icons.")
    app = TrayApplication(settings, settings_path, service, database)
    app.run()
