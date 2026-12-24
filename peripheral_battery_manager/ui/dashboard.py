"""Modern local dashboard for Peripheral Battery Manager.

The dashboard only consumes snapshots and SQLite history. It never queries HID,
Bluetooth, Explorer, or any other hardware/desktop subsystem directly.
"""
from __future__ import annotations

import base64
import bisect
import csv
import math
import os
import subprocess
import queue
import re
import traceback
import sys
import threading
import time
import tkinter as tk
import zipfile
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Optional, Sequence

from ..config import AppSettings
from ..battery_estimation import estimate_battery_rate
from ..services.charging_inference import rising_battery_trend
from ..services.battery_history_insights import infer_system_charge_target
from ..models import ChargingState, ConnectionState, Device, DeviceKind, connection_state_label
from ..services.windows_system_battery import SYSTEM_BATTERY_DEVICE_ID
from .device_preferences import (
    connected_first_dashboard_snapshots, dashboard_visible_snapshots,
    is_wired_only, moved_device_order, ordered_devices, reordered_device_order,
)


def _asset_roots() -> list[Path]:
    """Return runtime asset roots for source, PyInstaller one-file and onedir runs."""
    roots = []
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        roots.append(Path(frozen_root))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parents[2])
    # Keep order while avoiding duplicate paths.
    return list(dict.fromkeys(path.resolve() for path in roots))


def _asset_file(relative_path: str | Path) -> Path:
    """Resolve loose bundled assets in source and frozen application runs."""
    relative = Path(relative_path)
    roots = _asset_roots()
    for base in roots:
        candidate = base / relative
        if candidate.is_file():
            return candidate
    return roots[-1] / relative


@lru_cache(maxsize=256)
def _read_bundled_device_icon(icon_name: str) -> bytes | None:
    """Read a device PNG from the compact asset archive (legacy loose files still work)."""
    member = f"device_icons/{Path(icon_name).name}"
    for base in _asset_roots():
        archive_path = base / "assets" / "device_icons.zip"
        if not archive_path.is_file():
            continue
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                return archive.read(member)
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
    return None


# Soft Graphite & Lavender: restrained neutral surfaces, comfortable text
# contrast, and violet reserved for selection, emphasis, and chart highlights.
DARK = {
    # Soft graphite + violet: balanced dark surfaces, reduced glare and quieter borders.
    "window": "#11131D",
    "sidebar": "#171A27",
    "surface": "#1D2130",
    "card": "#24293A",
    "card_hover": "#303147",
    "border": "#383E50",
    "text": "#EAEAF1",
    "muted": "#B6B6C7",
    "subtle": "#9698AA",
    "accent": "#A17AF5",
    "accent_dim": "#30264A",
    "success": "#80D7A0",
    "success_dim": "#203B32",
    "blue": "#65BCE7",
    "blue_dim": "#213B4D",
    "amber": "#EAB66A",
    "amber_dim": "#423521",
    "red": "#E47B8A",
    "red_dim": "#40252D",
    "grid": "#3B4253",
    "white": "#FFFFFF",
    "chart_fill": "#40345E",
    "brand_text": "#EAEAF1",
}

LIGHT = {
    # Layered warm-neutral/lavender surfaces instead of a flat white canvas.
    "window": "#DED9E5",
    "sidebar": "#D1CCD9",
    "surface": "#E6E1EB",
    "card": "#ECE8F1",
    "card_hover": "#DED9E7",
    "border": "#C4BECE",
    "text": "#292638",
    "muted": "#6D687C",
    "subtle": "#716D80",
    "accent": "#7041D9",
    "accent_dim": "#E4D9FA",
    "success": "#087A48",
    "success_dim": "#DCEFE4",
    "blue": "#096684",
    "blue_dim": "#D5EAF2",
    "amber": "#855000",
    "amber_dim": "#F3E4CA",
    "red": "#A72B42",
    "red_dim": "#F3DDE2",
    "grid": "#CEC8D9",
    "white": "#EAE6EF",
    "chart_fill": "#D8D0E6",
    "brand_text": "#292638",
}

ACCENT_DIM = {
    "#9565F7": ("#1D142F", "#EEE7FF"),
    "#4F8CFF": ("#203C6E", "#E6EFFF"),
    "#18B6C5": ("#16464A", "#DFF7F8"),
    "#61C96B": ("#254B2A", "#E8F7E9"),
    "#F0A33B": ("#4B351A", "#FFF0D9"),
    "#E65360": ("#4B2028", "#FCE6E8"),
    "#E34FA5": ("#4B2140", "#FBE4F2"),
    "#B9B5D7": ("#39364E", "#ECEBF6"),
}

PALETTE_STYLE_NAME = "Soft Graphite & Lavender"

# Keep enough horizontal space for device identity and complete battery values.
DASHBOARD_MIN_CARD_WIDTH = 420


def battery_level_color(level, palette: dict, *, live: bool = True) -> str:
    """Return the shared battery-level color without implying stale data is live."""
    if not live or isinstance(level, bool) or not isinstance(level, (int, float)):
        return palette["muted"]
    value = max(0, min(100, float(level)))
    if value <= 15:
        return palette["red"]
    if value <= 35:
        return palette["amber"]
    return palette["success"]


def history_metric_columns(width: int, *, card_count: int = 4) -> int:
    """Choose readable History metric columns from the frame's real width."""
    width = max(0, int(width))
    card_count = max(1, int(card_count))
    if width >= 880:
        return min(4, card_count)
    if width >= 420:
        return min(2, card_count)
    return 1
DASHBOARD_CARD_HORIZONTAL_GAP = 12
DASHBOARD_MAX_COLUMNS = 4

def dashboard_columns_for_width(width: int) -> int:
    """Choose a grid that preserves the minimum width of each device card."""
    available = max(1, int(width))
    for columns in range(DASHBOARD_MAX_COLUMNS, 1, -1):
        required = columns * (DASHBOARD_MIN_CARD_WIDTH + DASHBOARD_CARD_HORIZONTAL_GAP)
        if available >= required:
            return columns
    return 1

def _system_prefers_light() -> bool:
    """Read the Windows app-theme preference; fall back to dark off Windows."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return bool(value)
    except Exception:
        return False


def _mix_hex(foreground: str, background: str, foreground_weight: float) -> str:
    """Blend two RGB colors for a clearly visible, theme-aware chart area."""
    weight = max(0.0, min(1.0, float(foreground_weight)))
    fg = tuple(int(foreground.lstrip("#")[i:i+2], 16) for i in (0, 2, 4))
    bg = tuple(int(background.lstrip("#")[i:i+2], 16) for i in (0, 2, 4))
    channels = [round(f * weight + b * (1.0 - weight)) for f, b in zip(fg, bg)]
    return "#" + "".join(f"{value:02X}" for value in channels)


def palette_for_theme(theme: str, *, system_light: Optional[bool] = None, accent_color: Optional[str] = None) -> dict:
    """Return a fresh palette for explicit light/dark or the Windows system theme."""
    if theme == "light":
        use_light = True
    elif theme == "dark":
        use_light = False
    elif theme == "system":
        use_light = _system_prefers_light() if system_light is None else bool(system_light)
    else:
        raise ValueError("theme must be 'system', 'light', or 'dark'")
    palette = dict(LIGHT if use_light else DARK)
    color = accent_color.upper() if isinstance(accent_color, str) else None
    if color in ACCENT_DIM:
        palette["accent"] = color if not use_light else {
            "#9565F7": "#7041D9", "#4F8CFF": "#2E65CF", "#18B6C5": "#087C87",
            "#61C96B": "#2D8E38", "#F0A33B": "#A7680E", "#E65360": "#C33C54",
            "#E34FA5": "#B82E7E", "#B9B5D7": "#625E81",
        }[color]
        palette["accent_dim"] = ACCENT_DIM[color][1 if use_light else 0]
        palette["card_hover"] = palette["accent_dim"]
        # Use a solid accent-tinted fill rather than sparse canvas stippling.
        # The mix adapts to the active accent and card background in both themes.
        palette["chart_fill"] = _mix_hex(
            palette["accent"], "#FFFFFF" if use_light else palette["card"],
            0.16 if use_light else 0.34,
        )
    # Accent chips can be bright yellow, green or cyan. Do not put white text
    # on them blindly, and never use a low-contrast accent as text on a tint.
    if accent_color is not None:
        palette["on_accent"] = (
            "#08090D" if contrast_ratio("#08090D", palette["accent"]) >=
            contrast_ratio("#FFFFFF", palette["accent"]) else "#FFFFFF"
        )
        # Text on the softly tinted accent surface must be neutral, not the
        # accent itself: several yellow, cyan and red accents miss WCAG AA.
        palette["accent_foreground"] = "#11131C" if use_light else "#F5F4FB"
    return palette

def configure_combobox_theme(root, palette: dict, font_family: str, font_size: int = 9):
    """Apply the PBM palette to both ttk combobox fields and their popup listboxes."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    # ttk styles the closed field, but the Windows combobox popup is a Tk
    # listbox. Theme its option-database entries as well so opening a dropdown
    # does not flash a white/black panel in the opposite theme.
    popup_options = {
        "*TCombobox*Listbox.background": palette["card"],
        "*TCombobox*Listbox.foreground": palette["text"],
        "*TCombobox*Listbox.selectBackground": palette["accent_dim"],
        "*TCombobox*Listbox.selectForeground": palette.get("accent_foreground", palette["text"]),
        "*TCombobox*Listbox.activeStyle": "none",
        "*TCombobox*Listbox.borderWidth": 1,
        "*TCombobox*Listbox.relief": "flat",
        "*TCombobox*Listbox.font": (font_family, int(font_size)),
    }
    for option, value in popup_options.items():
        root.option_add(option, value)

    style.configure(
        "PBM.TCombobox", fieldbackground=palette["card"], background=palette["card"],
        foreground=palette["text"], arrowcolor=palette["text"], bordercolor=palette["border"],
        lightcolor=palette["border"], darkcolor=palette["border"], focuscolor=palette["accent"],
        selectbackground=palette["accent_dim"], selectforeground=palette["text"],
        borderwidth=1, relief="flat", padding=(10, 7),
    )
    style.map(
        "PBM.TCombobox",
        fieldbackground=[("disabled", palette["surface"]), ("readonly", palette["card"]),
                         ("focus", palette["card"]), ("!disabled", palette["card"])],
        background=[("active", palette["card_hover"]), ("readonly", palette["card"]),
                    ("!disabled", palette["card"])],
        foreground=[("disabled", palette["subtle"]), ("readonly", palette["text"]),
                    ("!disabled", palette["text"])],
        arrowcolor=[("disabled", palette["subtle"]), ("active", palette["accent"]),
                    ("!disabled", palette["text"])],
        bordercolor=[("focus", palette["accent"]), ("active", palette["accent"]),
                     ("!disabled", palette["border"])],
    )
    return style


def contrast_ratio(foreground: str, background: str) -> float:
    """Calculate WCAG relative-luminance contrast for a #RRGGBB pair."""
    def luminance(color: str) -> float:
        value = color.lstrip("#")
        channels = [int(value[index:index + 2], 16) / 255.0 for index in (0, 2, 4)]
        linear = [channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
                  for channel in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)



KIND_GLYPHS = {
    DeviceKind.MOUSE: "◉",
    DeviceKind.KEYBOARD: "▦",
    DeviceKind.HEADSET: "◖))",
    DeviceKind.EARBUDS: "♫",
    DeviceKind.CONTROLLER: "⌑",
    DeviceKind.MICROPHONE: "♩",
    DeviceKind.SPEAKER: "◖",
    DeviceKind.WEBCAM: "◎",
    DeviceKind.SMARTWATCH: "◷",
    DeviceKind.PHONE: "▯",
    DeviceKind.TRACKER: "◇",
    DeviceKind.DISPLAY: "▣",
    DeviceKind.SMART_HOME: "⌂",
    DeviceKind.OTHER: "◇",
    DeviceKind.UNKNOWN: "◇",
}


def resolve_ui_font_family(preferred: str, available_families: Sequence[str]) -> str:
    """Prefer the crisp Windows 11 variable UI font, with reliable fallbacks.

    Custom configured families are respected when present. For the default
    Segoe UI choice, prefer the variable Text face when Windows exposes it.
    """
    available = {str(name).casefold(): str(name) for name in available_families}
    requested = str(preferred or "").strip()
    if requested and requested.casefold() != "segoe ui":
        match = available.get(requested.casefold())
        if match:
            return match
    for candidate in ("Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", "Arial"):
        match = available.get(candidate.casefold())
        if match:
            return match
    return next(iter(available.values()), "TkDefaultFont")


def connection_method_text(snapshot=None, *, endpoints=(), observation=None) -> str:
    """Describe the endpoint actually active, not every mode a device supports.

    A current observation's endpoint wins when it is still connected. Other
    simultaneously connected links are disclosed separately. A disconnected
    or unknown device is never described as currently connected.
    """
    if snapshot is not None:
        endpoints = tuple(snapshot.endpoints)
        observation = snapshot.latest_observation
        aggregate_connected = snapshot.connection_state == ConnectionState.CONNECTED
    else:
        endpoints = tuple(endpoints)
        aggregate_connected = False

    labels = {
        "bluetooth": "Bluetooth", "bluetooth_le": "Bluetooth LE",
        "2.4ghz": "2.4G", "usb": "USB", "wired": "Wired",
        "windows": "Windows", "unknown": "Unknown",
    }

    def label(endpoint):
        raw = getattr(endpoint.connection_type, "value", endpoint.connection_type)
        return labels.get(str(raw), "Unknown")

    connected = [ep for ep in endpoints if ep.connection_state == ConnectionState.CONNECTED]
    observed_id = getattr(observation, "endpoint_id", None)
    observed_connected = next((ep for ep in connected if ep.id == observed_id), None)
    if observed_connected is not None:
        primary = label(observed_connected)
        others = list(dict.fromkeys(label(ep) for ep in connected if ep.id != observed_connected.id))
        suffix = f" · also {', '.join(others)}" if others else ""
        return f"{primary} active{suffix}"
    active_labels = list(dict.fromkeys(label(ep) for ep in connected))
    if len(active_labels) == 1:
        return f"{active_labels[0]} active"
    if len(active_labels) > 1:
        return " + ".join(active_labels) + " active"
    if aggregate_connected:
        return "Connected · method not confirmed"

    observed_endpoint = next((ep for ep in endpoints if ep.id == observed_id), None)
    if observed_endpoint is not None:
        return f"Last used · {label(observed_endpoint)}"
    known_labels = list(dict.fromkeys(label(ep) for ep in endpoints))
    if len(known_labels) == 1:
        return f"Known method · {known_labels[0]}"
    if known_labels:
        return "No active method confirmed"
    return "No connection method recorded"


def battery_source_text(observation) -> str:
    """Return a short, human-readable label for the actual reading source."""
    if observation is None:
        return "No battery source recorded"
    source = str(getattr(observation, "source", "") or "unknown")
    names = {
        "vxe-r1-nk-2_4g": "VXE receiver · 2.4G",
        "ajazz-ak820-pro-sonix-2_4g": "AJAZZ receiver · 2.4G",
        "gamesir-nova-2-lite-2_4g": "GameSir receiver · 2.4G",
        "windows-bt-battery-property": "Windows Bluetooth property",
    }
    source_label = names.get(source, source.replace("_", " ").replace("-", " ").strip().title())
    quality = getattr(getattr(observation, "quality", None), "value", getattr(observation, "quality", "unknown"))
    quality_labels = {
        "verified": "verified protocol",
        "reported": "Windows-reported",
        "estimated": "estimated",
        "unknown": "unclassified source",
    }
    return f"{source_label} · {quality_labels.get(str(quality), str(quality))}"


# Keep Tk image objects alive for the lifetime of their Tcl interpreter.
# These PNGs are cropped from the approved device-icon reference artwork.
_DEVICE_PHOTO_CACHE: dict[tuple[int, str], tk.PhotoImage] = {}
_REFERENCE_DEVICE_ICONS = {
    "mouse", "keyboard", "headset", "earbuds", "speaker", "controller", "phone",
}
_REFERENCE_DEVICE_ICON_COLORS = (
    "087C87", "18B6C5", "1D1B2C", "2D8E38", "2E65CF", "33334A",
    "4F8CFF", "5D5A70", "61C96B", "625E81", "7041D9", "9565F7",
    "A7680E", "B82E7E", "B9B5D7", "C33C54", "D0CEE0", "E34FA5",
    "E4E8F3", "E65360", "F0A33B", "F5F4FB",
)


def _approved_device_icon_color(color: str) -> str:
    """Map theme colors to the nearest approved icon artwork tint."""
    try:
        raw = str(color).strip().lstrip("#")
        rgb = tuple(int(raw[index:index + 2], 16) for index in (0, 2, 4))
    except (TypeError, ValueError):
        return "5D5A70"
    def distance(candidate: str) -> int:
        values = tuple(int(candidate[index:index + 2], 16) for index in (0, 2, 4))
        return sum((left - right) ** 2 for left, right in zip(rgb, values))
    return min(_REFERENCE_DEVICE_ICON_COLORS, key=distance)


def draw_device_outline(canvas, kind: DeviceKind, color: str, size: int = 64) -> None:
    """Draw bold, filled peripheral silhouettes matching the approved icon set.

    Device icons use negative-space details and solid bodies rather than the thin
    outline treatment from earlier builds. Sidebar/navigation glyphs retain their
    compact line-art style below.
    """
    value = getattr(kind, "value", kind)
    value = str(value).casefold().replace("-", "_").replace(" ", "_")
    bg = str(canvas.cget("bg"))
    ink = color

    # Use the exact approved silhouettes for the principal device categories.
    # The fallback vector artwork below remains available for unsupported or
    # newly added kinds and for uncommon custom colors.
    if isinstance(kind, DeviceKind) and value in _REFERENCE_DEVICE_ICONS:
        icon_size = 22 if size <= 24 else 58 if size <= 60 else 62
        # Never fall back to the old vector glyph for an approved category
        # just because the active theme uses a tint absent from the artwork set.
        color_code = _approved_device_icon_color(color)
        icon_name = f"{value}_{color_code}_{icon_size}.png"
        asset = _asset_file(Path("assets") / "device_icons" / icon_name)
        cache_key = str(asset) if asset.is_file() else f"device-icons-zip:{icon_name}"
        # Keep PhotoImages on the owning Tk root, not in a process-global cache.
        # This lets the cache die with the interpreter and bounds theme-switch growth.
        try:
            owner = canvas.winfo_toplevel()
            photo_cache = getattr(owner, "_pbm_device_photo_cache", None)
            if photo_cache is None:
                photo_cache = {}
                setattr(owner, "_pbm_device_photo_cache", photo_cache)
        except tk.TclError:
            photo_cache = _DEVICE_PHOTO_CACHE
        photo = photo_cache.get(cache_key)
        if photo is None:
            try:
                image_bytes = asset.read_bytes() if asset.is_file() else _read_bundled_device_icon(icon_name)
                if image_bytes:
                    # The archive already contains the exact 22/58/62px variants.
                    # Let Tk decode the PNG directly rather than depending on the
                    # optional Pillow ImageTk bridge for small selector glyphs.
                    photo = tk.PhotoImage(
                        master=canvas,
                        data=base64.b64encode(image_bytes).decode("ascii"),
                        format="png",
                    )
                if photo is not None:
                    photo_cache[cache_key] = photo
                    while len(photo_cache) > 24:
                        oldest_key = next(iter(photo_cache))
                        if oldest_key == cache_key and len(photo_cache) == 1:
                            break
                        photo_cache.pop(oldest_key, None)
            except Exception:
                # Keep the vector silhouette as a working fallback if an asset is
                # missing or Tk cannot decode the PNG on this interpreter.
                photo = None
        if photo is not None:
            center_x = float(canvas.cget("width")) / 2.0
            center_y = float(canvas.cget("height")) / 2.0
            # Tk Canvas stores only the Tcl image name, not a Python reference.
            # Keep the PhotoImage on the owning widget so cache eviction or a
            # theme/device refresh cannot garbage-collect a still-visible icon.
            canvas._pbm_photo_image = photo
            canvas.create_image(center_x, center_y, image=photo, anchor="center")
            return

    def poly(points, fill=ink, smooth=True):
        canvas.create_polygon(*points, fill=fill, outline=fill, smooth=smooth,
                              splinesteps=16, joinstyle=tk.ROUND)

    def oval(x1, y1, x2, y2, fill=ink):
        canvas.create_oval(x1, y1, x2, y2, fill=fill, outline=fill)

    def rounded(x1, y1, x2, y2, radius=6, fill=ink):
        points = [x1+radius,y1, x2-radius,y1, x2,y1+radius, x2,y2-radius,
                  x2-radius,y2, x1+radius,y2, x1,y2-radius, x1,y1+radius]
        poly(points, fill=fill)

    if isinstance(kind, DeviceKind):
        if kind == DeviceKind.MOUSE:
            # Sculpted shell split by a fine curved waist; scroll wheel is negative space.
            poly([31,3, 20,4, 11,10, 6,19, 5,31, 10,35, 20,38, 31,40,
                  42,38, 52,35, 57,31, 56,19, 51,10, 42,4])
            poly([5,37, 17,41, 31,44, 45,41, 57,37, 57,48, 52,56,
                  44,60, 31,61, 18,60, 10,56, 5,48])
            poly([30,4, 32,4, 32,24, 30,24], fill=bg, smooth=False)
            poly([6,34, 17,37, 31,40, 45,37, 56,34, 56,36, 45,40,
                  31,43, 17,40, 6,36], fill=bg, smooth=True)
            rounded(28,12,34,25,3,bg)
        elif kind == DeviceKind.KEYBOARD:
            rounded(3,13,59,49,8)
            # Three rows of keycaps and a long spacebar are cut out of the body.
            for row in range(3):
                for col in range(6 if row == 2 else 7):
                    if row == 2 and col == 3:
                        rounded(18,37,43,44,2,bg)
                        continue
                    x = (8 + col*7.3) if row != 2 or col < 3 else (45 + (col-4)*7)
                    y = 18 + row*9
                    rounded(x,y,x+4.7,y+5.5,1.3,bg)
        elif kind == DeviceKind.HEADSET:
            # A thick overhead arch with distinct cups and a small boom microphone.
            oval(6,0,56,52)
            oval(14,8,48,52,bg)
            poly([5,28, 16,28, 16,51, 10,53, 5,48])
            poly([57,28, 46,28, 46,51, 52,53, 57,48])
            # The arch's lower middle is cleared; cups remain solid.
            poly([7,43, 19,43, 19,56, 7,56], fill=bg, smooth=False)
            poly([43,43, 55,43, 55,56, 43,56], fill=bg, smooth=False)
            # Mic boom at lower right, ending in a pill-shaped microphone.
            canvas.create_line(49,47, 45,53, 38,56, 30,56,
                               fill=ink, width=3.5, capstyle=tk.ROUND, smooth=True)
            rounded(22,53,32,60,4)
        elif kind == DeviceKind.EARBUDS:
            # Two independent in-ear stems and a hinged charge case.
            oval(10,5,25,20)
            rounded(14,16,21,37,3)
            oval(37,5,52,20)
            rounded(41,16,48,37,3)
            rounded(6,34,56,57,8)
            poly([7,39, 55,39, 55,42, 7,42], fill=bg, smooth=False)
            oval(29,47,33,51,bg)
        elif kind == DeviceKind.SPEAKER:
            rounded(13,3,49,58,7)
            oval(19,9,43,33,bg)
            oval(24,14,38,28,ink)
            oval(17,35,45,55,bg)
            oval(24,42,38,53,ink)
            rounded(18,56,24,61,2)
            rounded(38,56,44,61,2)
        elif kind == DeviceKind.CONTROLLER:
            # Smooth gamepad body, with D-pad and four separate face buttons.
            poly([5,18, 13,13, 24,15, 38,15, 49,13, 57,18,
                  60,29, 58,43, 53,53, 46,55, 38,44, 24,44,
                  16,55, 9,53, 4,43, 2,29])
            rounded(11,28,28,33,2,bg)
            rounded(17,22,22,39,2,bg)
            for cx,cy in ((43,24),(50,31),(43,38),(36,31)):
                oval(cx-2.5,cy-2.5,cx+2.5,cy+2.5,bg)
        elif kind == DeviceKind.PHONE:
            rounded(15,2,47,60,6)
            rounded(19,10,43,49,2,bg)
            rounded(27,5,35,7,1,bg)
            oval(28,52,34,58,bg)
        elif kind == DeviceKind.SMARTWATCH:
            rounded(23,0,39,17,5)
            rounded(23,45,39,62,5)
            rounded(11,12,51,50,9)
            rounded(16,17,46,45,5,bg)
            oval(27,26,35,34,ink)
        elif kind == DeviceKind.MICROPHONE:
            rounded(23,3,39,39,8)
            poly([13,25, 18,25, 18,35, 23,42, 39,42, 44,35, 44,25, 49,25,
                  49,36, 43,47, 35,51, 35,56, 44,56, 44,60, 18,60, 18,56,
                  27,56, 27,51, 19,47, 13,36])
        elif kind == DeviceKind.WEBCAM:
            rounded(5,8,57,44,10)
            oval(19,13,43,37,bg)
            oval(25,19,37,31,ink)
            rounded(27,43,35,55,3)
            rounded(18,54,44,59,3)
        elif kind == DeviceKind.DISPLAY:
            rounded(2,4,60,44,6)
            rounded(7,9,55,39,2,bg)
            rounded(28,44,34,55,2)
            rounded(18,54,44,59,3)
        else:
            # Generic/other categories stay clearly distinct and readable.
            oval(9,9,53,53)
            oval(20,20,42,42,bg)
            canvas.create_text(31,31,text=KIND_GLYPHS.get(kind,"◇"),fill=ink,
                               font=("Segoe UI Symbol",22,"bold"))
        if size != 62:
            canvas.scale("all", 0, 0, size / 62.0, size / 62.0)
        return

    # Small line-art glyphs for the sidebar/navigation controls.
    scale = max(0.5, float(size) / 24.0)
    offset = (float(size) - 24.0 * scale) / 2.0
    def p(value: float) -> float:
        return offset + value * scale
    width = max(1.25, 1.7 * scale)
    def line(*coords, weight=1.7, smooth_line=False):
        canvas.create_line(*(p(v) for v in coords), fill=color,
                           width=max(1.1, weight * scale), capstyle=tk.ROUND,
                           joinstyle=tk.ROUND, smooth=smooth_line)
    def nav_oval(x1,y1,x2,y2,fill=""):
        canvas.create_oval(p(x1),p(y1),p(x2),p(y2),outline=color,fill=fill,width=width)
    def nav_rect(x1,y1,x2,y2):
        canvas.create_rectangle(p(x1),p(y1),p(x2),p(y2),outline=color,width=width)
    if value in ("laptop", "computer", "system_battery"):
        # Built-in battery gets its own computer silhouette, not a generic monitor.
        nav_rect(3.5, 2.5, 20.5, 16.5)
        line(2, 19.5, 22, 19.5, weight=2.1)
        line(5, 17.5, 3, 19.5, weight=1.8)
        line(19, 17.5, 21, 19.5, weight=1.8)
        line(9, 13, 15, 13, weight=1.2)
    elif value in ("dashboard","home"):
        canvas.create_polygon(*(p(v) for v in (2,11,12,2,22,11)),fill="",outline=color,width=width,joinstyle=tk.ROUND)
        line(4.5,10,4.5,21); line(19.5,10,19.5,21); line(4.5,21,19.5,21)
        nav_rect(9.5,14,14.5,21)
    elif value in ("history","clock"):
        nav_oval(3,3,21,21,fill=""); line(12,6,12,12,17,15)
    elif value in ("settings","sliders"):
        line(3,6,21,6); line(3,12,21,12); line(3,18,21,18)
        nav_oval(7,3,11,9,fill=bg); nav_oval(14,9,18,15,fill=bg); nav_oval(5,15,9,21,fill=bg)
    elif value in ("support","help"):
        nav_oval(3,3,21,21,fill=""); canvas.create_text(p(12),p(12),text="?",fill=color,font=("Segoe UI",int(13*scale),"bold"))
    else:
        nav_rect(4,4,20,20); nav_oval(9,9,15,15,fill="")


_NAV_ICON_CACHE: OrderedDict[tuple[int, str, str, str, int], object] = OrderedDict()
_NAV_ICON_CACHE_LIMIT = 32


def draw_sidebar_icon(canvas, kind: str, color: str, size: int = 32) -> None:
    """Render crisp, antialiased navigation symbols from high-resolution artwork."""
    try:
        from PIL import Image, ImageDraw, ImageTk
        key = (id(canvas.tk), str(kind), str(color), str(canvas.cget("bg")), int(size))
        photo = _NAV_ICON_CACHE.get(key)
        if photo is not None:
            _NAV_ICON_CACHE.move_to_end(key)
        if photo is None:
            scale = 4
            side = 64 * scale
            image = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            ink = str(color)
            bg = str(canvas.cget("bg"))
            stroke = 3.5 * scale

            def box(coords):
                return tuple(round(value * scale) for value in coords)

            def line(points, width=stroke):
                draw.line([box(point) for point in points], fill=ink, width=max(1, round(width)), joint="curve")

            def circle(coords, fill=None, outline=ink, width=stroke):
                draw.ellipse(box(coords), fill=fill, outline=outline, width=max(1, round(width)))

            value = str(kind).casefold()
            if value in ("dashboard", "home"):
                for bounds in ((10, 10, 28, 28), (36, 10, 54, 28), (10, 36, 28, 54), (36, 36, 54, 54)):
                    draw.rounded_rectangle(box(bounds), radius=4 * scale, outline=ink, width=round(stroke))
            elif value in ("history", "clock"):
                circle((8, 8, 56, 56), width=stroke)
                line(((32, 17), (32, 32), (44, 39)), width=stroke)
                circle((28, 28, 36, 36), fill=ink, outline=ink, width=1)
            elif value in ("usage", "activity"):
                line(((12, 48), (12, 34), (25, 34), (25, 48)))
                line(((27, 48), (27, 21), (40, 21), (40, 48)))
                line(((42, 48), (42, 12), (55, 12), (55, 48)))
                line(((8, 53), (58, 53)))
            elif value in ("settings", "sliders"):
                for y, knob_x in ((18, 22), (32, 43), (46, 29)):
                    line(((9, y), (55, y)), width=stroke)
                    circle((knob_x - 5, y - 5, knob_x + 5, y + 5), fill=bg, width=stroke)
            elif value in ("support", "help"):
                # Headset + microphone: distinctive at compact-sidebar scale.
                draw.arc(box((10, 7, 54, 55)), start=185, end=355, fill=ink, width=round(stroke))
                draw.rounded_rectangle(box((7, 29, 18, 48)), radius=4 * scale, fill=ink)
                draw.rounded_rectangle(box((46, 29, 57, 48)), radius=4 * scale, fill=ink)
                line(((51, 46), (47, 53), (37, 55)), width=stroke)
                draw.rounded_rectangle(box((31, 51, 40, 58)), radius=3 * scale, fill=ink)
            else:  # about / info
                circle((8, 8, 56, 56), width=stroke)
                circle((29, 17, 35, 23), fill=ink, outline=ink, width=1)
                draw.rounded_rectangle(box((29, 27, 35, 48)), radius=2 * scale, fill=ink)

            image = image.resize((max(16, int(size)), max(16, int(size))), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(image, master=canvas)
            _NAV_ICON_CACHE[key] = photo
            _NAV_ICON_CACHE.move_to_end(key)
            while len(_NAV_ICON_CACHE) > _NAV_ICON_CACHE_LIMIT:
                _NAV_ICON_CACHE.popitem(last=False)
        # Keep an explicit reference on the canvas so cache eviction cannot
        # invalidate an icon that is still displayed by a mounted page.
        canvas._pbm_nav_photo_image = photo
        # Keep one stable canvas item and replace only its PhotoImage. This
        # preserves widget identity across page switches while avoiding the
        # former broken two-layer/tag approach.
        existing = tuple(canvas.find_all())
        image_items = [item for item in existing if canvas.type(item) == "image"]
        # cget() reflects a just-requested resize immediately; winfo_* may still
        # report the previous geometry until Tk completes its idle layout pass.
        try:
            canvas_width = max(float(canvas.cget("width")), float(canvas.winfo_width()))
            canvas_height = max(float(canvas.cget("height")), float(canvas.winfo_height()))
        except (tk.TclError, TypeError, ValueError):
            canvas_width = canvas_height = float(size)
        center = (canvas_width / 2.0, canvas_height / 2.0)
        if image_items:
            canvas.itemconfigure(image_items[0], image=photo, state="normal")
            canvas.coords(image_items[0], *center)
            for item in existing:
                if item != image_items[0]:
                    canvas.delete(item)
        else:
            canvas.delete("all")
            canvas.create_image(*center, image=photo, anchor="center")
    except Exception:
        # If Pillow is unavailable, retain a functional Tk vector fallback.
        draw_device_outline(canvas, kind, color, size)


def split_history_segments(
    samples: Sequence,
    events: Sequence = (),
    *,
    max_gap_seconds: float = 900.0,
) -> tuple[tuple, ...]:
    """Split plotted readings wherever connection/data continuity is unproven.

    Every plotted point is an actual stored sample. A line is only drawn between
    two readings from the same endpoint when no disconnect/asleep/unknown event
    occurred between them and the sampling gap is not excessive.
    """
    ordered = sorted(samples, key=lambda sample: sample.observed_at)
    if not ordered:
        return ()
    breaks = {
        "disconnected", "asleep", "connection_unknown",
    }
    state_events = sorted(
        (event for event in events if getattr(event.event_type, "value", event.event_type) in breaks),
        key=lambda event: event.occurred_at,
    )
    segments: list[list] = [[ordered[0]]]
    event_index = 0
    for previous, current in zip(ordered, ordered[1:]):
        gap = (current.observed_at - previous.observed_at).total_seconds()
        previous_endpoint = getattr(previous, "endpoint_id", None)
        current_endpoint = getattr(current, "endpoint_id", None)
        should_break = gap > max_gap_seconds or (
            previous_endpoint is not None and current_endpoint is not None
            and previous_endpoint != current_endpoint
        )
        # Events are assigned to the interval (previous, current]. Consuming
        # through the current sample prevents an event exactly on a sample time
        # from splitting both the interval before and the interval after it.
        while event_index < len(state_events) and state_events[event_index].occurred_at <= previous.observed_at:
            event_index += 1
        scan_index = event_index
        while scan_index < len(state_events):
            event = state_events[scan_index]
            if event.occurred_at > current.observed_at:
                break
            # Ignore transitions belonging exclusively to another endpoint.
            event_endpoint = getattr(event, "endpoint_id", None)
            if event_endpoint is None or previous_endpoint is None or event_endpoint == previous_endpoint:
                should_break = True
            scan_index += 1
        event_index = scan_index
        if should_break:
            segments.append([current])
        else:
            segments[-1].append(current)
    return tuple(tuple(segment) for segment in segments)


def _trailing_directional_samples(samples: Sequence, direction: str, *, max_gap_seconds: float) -> tuple:
    """Keep the latest monotonic run, including plateaus, for unknown-state devices."""
    ordered = tuple(sorted(samples, key=lambda sample: sample.observed_at))
    if not ordered:
        return ()
    start_index = len(ordered) - 1
    for index in range(len(ordered) - 2, -1, -1):
        previous, current = ordered[index], ordered[index + 1]
        gap = (current.observed_at - previous.observed_at).total_seconds()
        if gap <= 0 or gap > max_gap_seconds:
            break
        change = int(current.level) - int(previous.level)
        if direction == "discharge" and change > 0:
            break
        if direction == "charge" and change < 0:
            break
        start_index = index
    return ordered[start_index:]


def history_statistics(
    samples: Sequence,
    events: Sequence = (),
    *,
    max_gap_seconds: float = 900.0,
    charge_target_percent: int = 100,
) -> dict:
    """Summarize battery history against the appropriate charge target.

    Peripheral batteries default to 100%. The laptop History loader may pass
    a configured or history-inferred system-battery ceiling.
    """
    if isinstance(charge_target_percent, bool) or not isinstance(charge_target_percent, int):
        charge_target_percent = 100
    charge_target_percent = max(50, min(100, charge_target_percent))
    empty = {
        "metrics_available": True,
        "count": 0, "current": None, "minimum": None, "maximum": None,
        "change": None, "drain_per_hour": None, "charge_per_hour": None,
        "rate_per_hour": None, "rate_direction": None,
        "hours_remaining": None, "hours_to_full": None, "hours_to_20": None,
        "first_at": None, "last_at": None,
        "discharge_samples": 0, "charge_samples": 0,
        "discharge_span_minutes": 0.0, "charge_span_minutes": 0.0,
        "estimate_confidence": "insufficient data", "estimate_r_squared": None,
        "estimate_window_hours": None, "estimate_window_stability_ratio": None, "estimate_net_drop": 0.0,
        "estimate_net_change": 0.0, "estimate_residual_mad": None,
        "estimate_resolution_step": 1, "estimate_current_level": None,
        "estimate_direction": None, "charging_inferred": False,
        "charge_target_percent": charge_target_percent, "charge_limit_reached": False,
    }
    if not samples:
        return empty

    ordered = sorted(samples, key=lambda sample: sample.observed_at)
    levels = [int(sample.level) for sample in ordered]
    first, last = ordered[0], ordered[-1]
    # Never combine multiple endpoint gauges into one trend. Split continuity
    # after selecting the endpoint; splitting the interleaved device-wide stream
    # first would fragment each endpoint into one-sample segments.
    latest_endpoint = getattr(last, "endpoint_id", None)
    endpoint_history = tuple(
        sample for sample in ordered
        if latest_endpoint is None or getattr(sample, "endpoint_id", None) == latest_endpoint
    )
    endpoint_events = tuple(
        event for event in events
        if latest_endpoint is None
        or getattr(event, "endpoint_id", None) in (None, latest_endpoint)
    )
    endpoint_segments = split_history_segments(
        endpoint_history, endpoint_events, max_gap_seconds=max_gap_seconds,
    )
    latest_segment = endpoint_segments[-1] if endpoint_segments else ()

    charge_times = [
        sample.observed_at for sample in latest_segment
        if str(getattr(sample.charging_state, "value", sample.charging_state)).casefold()
        in ("charging", "full")
    ]
    if latest_segment:
        segment_start = latest_segment[0].observed_at
        segment_end = latest_segment[-1].observed_at
        for event in events:
            event_type = str(getattr(event.event_type, "value", event.event_type)).casefold()
            if event_type in ("charging_started", "charging_stopped", "fully_charged"):
                if segment_start <= event.occurred_at <= segment_end:
                    charge_times.append(event.occurred_at)
    last_charge_at = max(charge_times) if charge_times else None
    last_state_value = getattr(last, "charging_state", "unknown")
    latest_state = str(getattr(last_state_value, "value", last_state_value)).casefold()

    # One pure trend classifier drives both live Dashboard status and historical
    # summaries. It may supersede a stale DISCHARGING/NOT_CHARGING flag only when
    # the latest same-endpoint readings show a sustained monotonic rise.
    inferred_charge = (
        latest_state not in ("charging", "full")
        and rising_battery_trend(
            latest_segment, last, now=last.observed_at,
            maximum_gap_seconds=max_gap_seconds,
        )
    )
    charge_active = latest_state == "charging" or inferred_charge
    ac_line_status = getattr(last, "ac_line_status", None)
    charge_limit_reached = (
        charge_target_percent < 100
        and ac_line_status == 1
        and latest_state in ("not_charging", "unknown")
        and charge_target_percent - 1 <= int(last.level) <= charge_target_percent + 2
    )

    estimate = None
    direction = None
    if latest_state == "full" or charge_limit_reached:
        direction = "full"
    elif charge_active:
        direction = "charge"
        charge_candidates = _trailing_directional_samples(
            latest_segment, "charge", max_gap_seconds=max_gap_seconds,
        )
        estimate = estimate_battery_rate(
            charge_candidates, "charge", resolution_samples=endpoint_history,
        )
    elif latest_state in ("discharging", "not_charging", "unknown"):
        direction = "discharge"
        discharge_candidates = [
            sample for sample in latest_segment
            if (last_charge_at is None or sample.observed_at > last_charge_at)
            and str(getattr(sample.charging_state, "value", sample.charging_state)).casefold()
                in ("discharging", "not_charging", "unknown")
        ]
        discharge_candidates = list(_trailing_directional_samples(
            discharge_candidates, "discharge", max_gap_seconds=max_gap_seconds,
        ))
        estimate = estimate_battery_rate(
            discharge_candidates, "discharge", resolution_samples=endpoint_history,
        )

    estimate = estimate or estimate_battery_rate((), "discharge")
    rate = estimate["rate_per_hour"]
    estimate_level = estimate.get("current_level")
    if estimate_level is None:
        estimate_level = int(last.level)
    eta_confident = estimate["confidence"] in {"moderate trend", "stronger trend"}
    # Discharge ETA is only projected after sustained, stable evidence. Charging
    # is stricter: a near-target rate is required because lithium-ion charging
    # tapers as the battery approaches its voltage ceiling. The broad session
    # rate remains useful for the Charging speed metric, but must not be
    # extrapolated from (for example) 30% all the way to 100%.
    hours_remaining = estimate_level / rate if direction == "discharge" and rate and eta_confident else None
    hours_to_20 = max(0, estimate_level - 20) / rate if direction == "discharge" and rate and eta_confident else None
    hours_to_full = None
    if direction == "charge" and estimate_level >= max(0, charge_target_percent - 10):
        eta_band_floor = max(0, charge_target_percent - 20)
        near_target_samples = [
            sample for sample in charge_candidates
            if int(sample.level) >= eta_band_floor
        ]
        near_target_estimate = estimate_battery_rate(
            near_target_samples, "charge", resolution_samples=endpoint_history,
        )
        near_target_rate = near_target_estimate.get("rate_per_hour")
        near_target_confident = near_target_estimate.get("confidence") in {
            "moderate trend", "stronger trend",
        }
        if near_target_rate and near_target_confident:
            hours_to_full = max(0, charge_target_percent - estimate_level) / near_target_rate

    return {
        "count": len(ordered), "current": levels[-1], "minimum": min(levels),
        "maximum": max(levels), "change": levels[-1] - levels[0],
        "drain_per_hour": rate if direction == "discharge" else None,
        "charge_per_hour": rate if direction == "charge" else None,
        "rate_per_hour": rate, "rate_direction": direction,
        "hours_remaining": hours_remaining, "hours_to_full": hours_to_full,
        "charge_eta_ready": bool(hours_to_full is not None) if direction == "charge" else None,
        "hours_to_20": hours_to_20,
        "first_at": first.observed_at, "last_at": last.observed_at,
        "discharge_samples": estimate["sample_count"] if direction == "discharge" else 0,
        "charge_samples": estimate["sample_count"] if direction == "charge" else 0,
        "discharge_span_minutes": estimate["span_minutes"] if direction == "discharge" else 0.0,
        "charge_span_minutes": estimate["span_minutes"] if direction == "charge" else 0.0,
        "estimate_confidence": estimate["confidence"],
        "estimate_r_squared": estimate["r_squared"],
        "estimate_window_hours": estimate["window_hours"],
        "estimate_window_stability_ratio": estimate.get("window_stability_ratio"),
        "estimate_net_drop": estimate["net_change"] if direction == "discharge" else 0.0,
        "estimate_net_change": estimate["net_change"],
        "estimate_residual_mad": estimate["residual_mad"],
        "estimate_resolution_step": estimate["resolution_step"],
        "estimate_current_level": estimate_level,
        "estimate_direction": direction,
        "charging_inferred": bool(inferred_charge),
        "charge_target_percent": charge_target_percent,
        "charge_limit_reached": bool(charge_limit_reached),
        "battery_state": direction,
    }


def calibrate_and_record_estimate(
    database, device_id: str, stats: dict, samples: Sequence, *, now=None, live_available: bool = True,
) -> dict:
    """Apply proven per-device correction and log a displayed forecast safely.

    This is called only by the existing background history/detail loader. It adds
    no polling worker and never runs hardware reads. All persistence is best-effort
    so a prediction-table issue cannot prevent history from displaying.
    """
    result = dict(stats)
    direction = result.get("rate_direction")
    rate = result.get("rate_per_hour")
    if direction not in {"discharge", "charge"} or not samples or not live_available:
        result["metrics_available"] = bool(live_available and direction in {"discharge", "charge"})
        return result
    reference = now or datetime.now(timezone.utc)
    latest = max(samples, key=lambda sample: sample.observed_at)
    age_seconds = (reference - latest.observed_at).total_seconds()
    # A previously learned rate may bridge a sparse run of readings, but only
    # while this endpoint is currently live and its latest battery report is fresh.
    latest_state_value = getattr(latest, "charging_state", "unknown")
    latest_state = str(getattr(latest_state_value, "value", latest_state_value)).casefold()
    # A stored rate can bridge sparse readings only when the live device still
    # explicitly reports that direction. For unknown/not-charging devices, the
    # current samples must first establish a fresh directional trend; otherwise
    # an old discharge profile could mislabel a device that is now charging.
    profile_direction_confirmed = (
        (direction == "charge" and (latest_state == "charging" or result.get("charging_inferred")))
        or (direction == "discharge" and latest_state == "discharging")
    )
    if (not rate and profile_direction_confirmed and 0 <= age_seconds <= 600
            and getattr(latest, "endpoint_id", None)):
        try:
            profile = database.battery_rate_profile(device_id, latest.endpoint_id, direction)
        except Exception:
            profile = None
        if profile is not None:
            profile_age = (reference - profile["last_observed_at"]).total_seconds()
            trusted_profile = (
                str(profile.get("confidence", "")).casefold() in {"moderate trend", "stronger trend"}
                and int(profile.get("sample_count", 0) or 0) >= 12
            )
            profile_level = int(profile.get("reference_level", 0) or 0)
            level = int(latest.level)
            allowed_level_drift = 10 if direction == "charge" else 15
            if (0 <= profile_age <= 7 * 86400 and trusted_profile and profile_level > 0
                    and abs(level - profile_level) <= allowed_level_drift):
                rate = float(profile["rate_per_hour"])
                result["rate_per_hour"] = rate
                result["estimate_current_level"] = level
                result["estimate_confidence"] = "learned estimate"
                result["estimate_resolution_step"] = int(profile.get("resolution_step", 1) or 1)
                result["estimate_sample_count"] = int(profile.get("sample_count", 0) or 0)
                result["rate_profile_reference_level"] = profile_level
                result["rate_profile_reused"] = True
                if direction == "discharge":
                    result["drain_per_hour"] = rate
                    result["hours_remaining"] = level / rate
                    result["hours_to_20"] = max(0, level - 20) / rate
                else:
                    result["charge_per_hour"] = rate
                    target = int(result.get("charge_target_percent", 100) or 100)
                    # A stored low-SOC charging rate is not a safe time-to-full
                    # forecast. Only reuse it for an ETA when its reference point
                    # and the current level are both in the target's final band.
                    near_target_profile = (
                        level >= max(0, target - 10)
                        and profile_level >= max(0, target - 20)
                    )
                    result["hours_to_full"] = max(0, target - level) / rate if near_target_profile else None
                    result["charge_eta_ready"] = bool(near_target_profile)
    if not rate or not math.isfinite(float(rate)) or float(rate) <= 0:
        result["metrics_available"] = True
        return result
    result["metrics_available"] = True
    # History/Details may refresh every 30 seconds. Re-checking calibration and
    # re-opening SQLite on every view refresh adds work but no useful precision;
    # five-minute in-process throttling is much faster than the 30-minute forecast
    # throttle and does not delay meaningful adaptation.
    tracking_cache = getattr(database, "_pbm_estimate_tracking_cache", None)
    if tracking_cache is None:
        tracking_cache = {}
        try:
            setattr(database, "_pbm_estimate_tracking_cache", tracking_cache)
        except Exception:
            tracking_cache = {}
    cache_key = (device_id, getattr(latest, "endpoint_id", None), direction)
    cached = tracking_cache.get(cache_key)
    should_record_forecast = True
    calibration = None
    if isinstance(cached, dict):
        cached_at = cached.get("at")
        cached_calibration = cached.get("calibration")
        try:
            cache_is_fresh = (
                cached_at is not None
                and 0 <= (reference - cached_at).total_seconds() < 300
                and isinstance(cached_calibration, dict)
            )
        except (AttributeError, TypeError):
            cache_is_fresh = False
        if cache_is_fresh:
            # Reuse the last validated correction, but don't repeat database
            # reads/writes on every 30-second UI refresh.
            calibration = cached_calibration
            should_record_forecast = False
    if calibration is None:
        try:
            calibration = database.estimate_rate_calibration(
                device_id, direction, endpoint_id=getattr(latest, "endpoint_id", None),
            )
        except Exception:
            calibration = {"factor": 1.0, "checkpoint_count": 0, "forecast_count": 0, "calibrated": False}
        tracking_cache[cache_key] = {"at": reference, "calibration": dict(calibration)}
    factor = float(calibration.get("factor", 1.0) or 1.0)
    if not math.isfinite(factor):
        factor = 1.0
    adjusted_rate = max(0.02, min(100.0, float(rate) * factor))
    level = int(result.get("estimate_current_level") if result.get("estimate_current_level") is not None
                else samples[-1].level)
    result["rate_per_hour"] = adjusted_rate
    result["rate_calibration"] = calibration
    result["rate_calibration_factor"] = factor
    result["rate_calibration_samples"] = int(calibration.get("checkpoint_count", 0) or 0)
    eta_confident = str(result.get("estimate_confidence", "")).casefold() in {
        "moderate trend", "stronger trend", "learned estimate",
    }
    if direction == "discharge":
        result["drain_per_hour"] = adjusted_rate
        result["hours_remaining"] = level / adjusted_rate if eta_confident else None
        result["hours_to_20"] = max(0, level - 20) / adjusted_rate if eta_confident else None
    else:
        result["charge_per_hour"] = adjusted_rate
        target = int(result.get("charge_target_percent", 100) or 100)
        # Preserve history_statistics' near-target eligibility after calibration.
        # A learned profile can enable an ETA only when its stored reference
        # level also belongs to the final charging band (see the reuse gate above).
        charge_eta_allowed = bool(result.get("charge_eta_ready"))
        result["hours_to_full"] = (
            max(0, target - level) / adjusted_rate
            if eta_confident and charge_eta_allowed else None
        )

    horizon_minutes = (
        level / adjusted_rate if direction == "discharge"
        else max(0, int(result.get("charge_target_percent", 100) or 100) - level) / adjusted_rate
    ) * 60.0
    # A stale/offline reading can still be useful in the chart, but must not seed
    # an accuracy checkpoint that is already partly expired.
    trusted_trend = str(result.get("estimate_confidence", "")).casefold() in {
        "moderate trend", "stronger trend",
    }
    profile_sample_count = int(
        result.get("discharge_samples" if direction == "discharge" else "charge_samples", 0) or 0
    )
    profile_span_minutes = float(
        result.get("discharge_span_minutes" if direction == "discharge" else "charge_span_minutes", 0.0) or 0.0
    )
    profile_net_change = abs(float(result.get("estimate_net_change", 0.0) or 0.0))
    profile_is_mature = (
        trusted_trend and profile_sample_count >= 12 and profile_span_minutes >= 90.0
        and profile_net_change >= max(6.0, int(result.get("estimate_resolution_step", 1) or 1) * 2.0)
    )
    if (should_record_forecast and profile_is_mature and not result.get("rate_profile_reused")
            and 0 <= age_seconds <= 10 * 60 and getattr(latest, "endpoint_id", None)):
        try:
            # Store the raw measured trend. The learned calibration factor is
            # applied when the profile is reused; storing an already-adjusted
            # rate here would compound the same correction on every reuse.
            database.save_battery_rate_profile(
                device_id=device_id, endpoint_id=latest.endpoint_id, direction=direction,
                rate_per_hour=float(rate), confidence=str(result.get("estimate_confidence", "early estimate")),
                resolution_step=int(result.get("estimate_resolution_step", 1) or 1),
                sample_count=profile_sample_count,
                last_observed_at=latest.observed_at, updated_at=reference,
                reference_level=level,
            )
        except Exception:
            pass
    trusted_forecast = trusted_trend or (
        bool(result.get("rate_profile_reused"))
        and str(result.get("estimate_confidence", "")).casefold() == "learned estimate"
    )
    if (
        should_record_forecast
        and trusted_forecast
        and device_id != SYSTEM_BATTERY_DEVICE_ID
        and getattr(latest, "endpoint_id", None)
        and 0 <= age_seconds <= 10 * 60
        and horizon_minutes > 15
        and (direction != "charge" or bool(result.get("charge_eta_ready")))
    ):
        try:
            database.record_battery_estimate(
                device_id=device_id,
                endpoint_id=latest.endpoint_id,
                direction=direction,
                observed_at=latest.observed_at,
                starting_level=level,
                rate_per_hour=adjusted_rate,
                estimated_minutes=horizon_minutes,
                confidence=str(result.get("estimate_confidence", "early estimate")),
                resolution_step=int(result.get("estimate_resolution_step", 1) or 1),
                created_at=reference,
            )
        except Exception:
            # Estimate logging is diagnostic/learning data, never a dependency
            # for showing the actual measured history.
            pass
    return result


def downsample_history(samples: Sequence, maximum: int = 240) -> tuple:
    """Evenly thin a long history trace while preserving first and last samples."""
    if maximum < 2:
        raise ValueError("maximum must be at least 2")
    if len(samples) <= maximum:
        return tuple(samples)
    last = len(samples) - 1
    indices = sorted({round(i * last / (maximum - 1)) for i in range(maximum)})
    return tuple(samples[index] for index in indices)


def split_history_device_groups(devices: Sequence[Device], snapshots: Sequence) -> tuple[tuple[Device, ...], tuple[Device, ...]]:
    """Separate registered devices by live connection state for history selection.

    A device absent from the visible snapshot set is treated as offline, but its
    stored battery history remains selectable.
    """
    connected_ids = {
        snapshot.device.id
        for snapshot in snapshots
        if snapshot.connection_state == ConnectionState.CONNECTED
    }
    connected = tuple(device for device in devices if device.id in connected_ids)
    offline = tuple(device for device in devices if device.id not in connected_ids)
    return connected, offline


def history_max_gap_seconds(settings=None) -> float:
    """Plot continuity breaks only after a gap longer than 15 minutes.

    This is intentionally independent of the device polling interval: harmless
    short polling delays must not fragment the visual history trace.
    """
    return 15.0 * 60.0


def history_chart_y_axis_layout(
    axis_title_width: float,
    tick_label_width: float,
    *,
    left_padding: float = 8.0,
    label_gap: float = 9.0,
    plot_gap: float = 10.0,
) -> tuple[float, float, float]:
    """Return non-overlapping X positions for the rotated title, ticks and plot.

    Font dimensions are measured by Tk at the active Windows DPI, rather than
    relying on a fixed pixel gutter that becomes too narrow at 150-250% scaling.
    The return values are (axis_title_center_x, tick_label_right_x, plot_left_x).
    """
    title_width = max(1.0, float(axis_title_width))
    tick_width = max(1.0, float(tick_label_width))
    title_center = float(left_padding) + title_width / 2.0
    tick_right = float(left_padding) + title_width + float(label_gap) + tick_width
    plot_left = tick_right + float(plot_gap)
    return title_center, tick_right, plot_left


def history_chart_y_axis_font(canvas, font_family: str):
    """Create DPI-aware axis font metrics, with a safe fallback for test doubles."""
    from tkinter import font as tkfont
    try:
        font = tkfont.Font(root=canvas, family=font_family, size=9, weight="bold")
        title_width = max(1, int(font.metrics("linespace")))
        tick_width = max(font.measure(f"{value}%") for value in (0, 25, 50, 75, 100))
        return font, title_width, tick_width
    except (AttributeError, tk.TclError):
        # Isolated fake canvases in non-UI render tests have no Tcl interpreter.
        return (font_family, 9, "bold"), 18, 34


def history_chart_time_domain(
    now_timestamp: float,
    period_hours: float,
    latest_timestamp=None,
    oldest_timestamp=None,
    *,
    fit_sparse_history: bool = False,
) -> tuple[float, float]:
    """Return a useful chart window without pretending sparse history spans a year.

    When a long range is selected but the device has only a short recorded history,
    fit the chart to the available dates (with a small leading margin). The UI also
    labels the coverage explicitly. Once enough history accumulates, the full
    selected period is shown.
    """
    end_timestamp = max(float(now_timestamp), float(latest_timestamp or now_timestamp))
    span_seconds = max(1.0, float(period_hours) * 3600.0)
    start_timestamp = end_timestamp - span_seconds
    if fit_sparse_history and oldest_timestamp is not None and period_hours >= 720:
        oldest = max(start_timestamp, float(oldest_timestamp))
        available_span = max(0.0, end_timestamp - oldest)
        # Use the available range until at least 80% of the selected period has
        # been observed. This avoids compressing a handful of readings into the
        # final pixels of a nominal 30-day / 1-year chart.
        if available_span < span_seconds * 0.80:
            leading_margin = min(86400.0, max(3600.0, available_span * 0.06))
            start_timestamp = max(start_timestamp, oldest - leading_margin)
    return start_timestamp, end_timestamp


def history_chart_bucket_granularity(period_hours: float, oldest_timestamp: float,
                                     latest_timestamp: float) -> str:
    """Use daily detail until a yearly view has enough coverage for monthly ranges."""
    if period_hours < 720:
        return "raw"
    available_days = max(0.0, float(latest_timestamp) - float(oldest_timestamp)) / 86400.0
    return "month" if period_hours >= 8760 and available_days >= 90.0 else "day"


def aggregate_history_chart_buckets(
    samples: Sequence,
    period_hours: float,
    start_timestamp: float,
    end_timestamp: float,
    *,
    granularity: Optional[str] = None,
) -> tuple[dict, ...]:
    """Summarize long history ranges into daily or monthly observed ranges.

    Empty buckets are retained so missing history remains visibly blank. Each
    populated bucket carries its real minimum, maximum and mean; no interpolation
    or synthetic battery observations are created.
    """
    from types import SimpleNamespace
    if end_timestamp <= start_timestamp or period_hours < 720:
        return ()
    local_start = datetime.fromtimestamp(float(start_timestamp)).astimezone()
    local_end = datetime.fromtimestamp(float(end_timestamp)).astimezone()
    selected_granularity = granularity or ("month" if float(period_hours) >= 8760 else "day")
    monthly = selected_granularity == "month"
    bucket_specs = []
    if monthly:
        cursor = local_start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while cursor < local_end:
            if cursor.month == 12:
                next_cursor = cursor.replace(year=cursor.year + 1, month=1)
            else:
                next_cursor = cursor.replace(month=cursor.month + 1)
            left, right = max(cursor, local_start), min(next_cursor, local_end)
            if right > left:
                bucket_specs.append((("month", cursor.year, cursor.month), left, right))
            cursor = next_cursor
    else:
        cursor = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
        while cursor < local_end:
            next_cursor = cursor + timedelta(days=1)
            left, right = max(cursor, local_start), min(next_cursor, local_end)
            if right > left:
                bucket_specs.append((("day", cursor.date()), left, right))
            cursor = next_cursor

    grouped = {key: [] for key, _left, _right in bucket_specs}
    local_tz = local_start.tzinfo
    for sample in samples:
        observed = sample.observed_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        observed = observed.astimezone(local_tz)
        key = (("month", observed.year, observed.month) if monthly
               else ("day", observed.date()))
        rows = grouped.get(key)
        if rows is not None and float(start_timestamp) <= observed.timestamp() <= float(end_timestamp):
            try:
                level = max(0, min(100, float(sample.level)))
            except (TypeError, ValueError):
                continue
            rows.append((level, sample))

    result = []
    for key, left, right in bucket_specs:
        rows = grouped[key]
        entry = {
            "start": left.timestamp(), "end": right.timestamp(),
            "label": left.strftime("%b %Y" if monthly else "%d %b"),
            "count": len(rows), "minimum": None, "maximum": None,
            "average": None, "inspection": None,
        }
        if rows:
            levels = [row[0] for row in rows]
            minimum, maximum = min(levels), max(levels)
            average = sum(levels) / len(levels)
            midpoint = left + (right - left) / 2
            entry.update({
                "minimum": minimum, "maximum": maximum, "average": average,
                "inspection": SimpleNamespace(
                    observed_at=midpoint.astimezone(timezone.utc),
                    level=int(round(average)), minimum=int(round(minimum)),
                    maximum=int(round(maximum)), sample_count=len(rows),
                    bucket_label=left.strftime("%B %Y" if monthly else "%A, %d %B %Y"),
                ),
            })
        result.append(entry)
    return tuple(result)


def downsample_history_segments(
    samples: Sequence,
    events: Sequence = (),
    *,
    maximum: int = 240,
    max_gap_seconds: float = 900.0,
) -> tuple[tuple, ...]:
    """Split continuity first, then thin each real segment without bridging gaps.

    Downsampling the entire timeline before splitting can create artificial gaps
    in 7-day views (because retained points become far apart), or obscure short
    disconnected intervals. This preserves segment boundaries and real samples.
    """
    if maximum < 1:
        raise ValueError("maximum must be at least 1")
    raw_segments = list(split_history_segments(samples, events, max_gap_seconds=max_gap_seconds))
    if not raw_segments:
        return ()
    # If there are more disconnected runs than the display budget, preserve the
    # most recent runs rather than silently joining any of them.
    if len(raw_segments) > maximum:
        raw_segments = raw_segments[-maximum:]
    allocations = [1] * len(raw_segments)
    remaining = maximum - len(raw_segments)
    weights = [max(0, len(segment) - 1) for segment in raw_segments]
    total_weight = sum(weights)
    if remaining > 0 and total_weight:
        exact = [remaining * weight / total_weight for weight in weights]
        additions = [int(value) for value in exact]
        allocations = [base + extra for base, extra in zip(allocations, additions)]
        leftover = maximum - sum(allocations)
        order = sorted(range(len(exact)), key=lambda i: exact[i] - additions[i], reverse=True)
        for index in order[:leftover]:
            allocations[index] += 1
    result = []
    for segment, allocation in zip(raw_segments, allocations):
        allocation = min(len(segment), max(1, allocation))
        if len(segment) <= allocation:
            result.append(tuple(segment))
        elif allocation == 1:
            result.append((segment[-1],))
        else:
            result.append(downsample_history(segment, allocation))
    return tuple(result)


def _human_duration(hours: Optional[float]) -> str:
    if hours is None or not math.isfinite(hours):
        return "Not enough data"
    if hours <= 0:
        return "Now"
    if hours >= 24 * 30:
        return f"~{hours / (24 * 30):.1f} months"
    if hours >= 48:
        return f"~{hours / 24:.1f} days"
    if hours >= 1:
        return f"~{hours:.1f} hours"
    return f"~{max(1, round(hours * 60))} min"


def _time_ago(value: Optional[datetime]) -> str:
    if value is None:
        return "No recorded charge yet"
    local = value.astimezone()
    now = datetime.now().astimezone()
    seconds = max(0, int((now - local).total_seconds()))
    if seconds < 60:
        relative = "just now"
    elif seconds < 3600:
        relative = f"{seconds // 60} min ago"
    elif seconds < 86400:
        relative = f"{seconds // 3600}h ago"
    else:
        relative = f"{seconds // 86400}d ago"
    return f"{relative} · {local.strftime('%d %b, %H:%M')}"


class DashboardPanel(tk.Frame):
    """A sidebar-based dashboard with device cards, history charts and settings."""

    def __init__(self, app, root: tk.Tk):
        palette = palette_for_theme(app.settings.theme, accent_color=getattr(app.settings, "accent_color", "#9565F7"))
        super().__init__(root, bg=palette["window"], bd=0, highlightthickness=0)
        self.app = app
        self.root = root
        try:
            import tkinter.font as tkfont
            available_fonts = tkfont.families(root)
        except Exception:
            available_fonts = ()
        self.font_family = resolve_ui_font_family(
            getattr(self.app.settings, "font_family", "Segoe UI"), available_fonts
        )
        self.app.ui_font_family = self.font_family
        self.c = palette
        # No page is mounted until show_page() raises the initial Dashboard.
        # Starting with "devices" here made the first show_page("devices") call
        # return early, leaving the first launch blank until another page was opened.
        self.active_page = None
        self._page_refresh_times: dict[str, float] = {}
        self._page_switch_samples: list[float] = []
        self._page_build_samples: list[float] = []
        self._page_refresh_samples: list[float] = []
        self._page_refresh_counts: dict[str, int] = {}
        self._page_metric_samples: dict[str, dict[str, deque]] = {}
        self._page_refresh_after_id = None
        self.selected_device_id: Optional[str] = None
        self.snapshots = ()
        self._age_labels: dict[str, tk.Label] = {}
        self._images = []
        self._history_ids: dict[str, str] = {}
        self._history_period_hours = 24
        self._history_zoom = 1.0
        self._history_scroll_fraction = 1.0  # 1.0 keeps the viewport at the newest readings.
        self._history_total_span_seconds = 0.0
        self._history_visible_fraction = 1.0
        self._history_samples = ()
        self._history_events = ()
        self._history_sample_timestamps = ()
        self._history_event_timestamps = ()
        self._history_chart_render_signature = None
        self._detail_chart_render_signature = None
        self._history_device_id: Optional[str] = None
        self._history_refresh_signature = None
        self._history_last_loaded_at = 0.0
        self._history_loading_signature = None
        self._history_load_generation = 0
        # Worker threads only access SQLite / pure Python. Results are delivered
        # through this queue and applied by a timer running on the Tk main thread.
        self._background_ui_results = queue.Queue()
        self._pending_background_ui_tasks = 0
        self._background_ui_poll_after_id = None
        self.bind("<Destroy>", self._on_dashboard_destroy, add="+")
        self.detail_device_id: Optional[str] = None
        self._detail_period_hours = 24
        self._detail_zoom = 1.0
        self._detail_scroll_fraction = 1.0
        self._detail_total_span_seconds = 0.0
        self._detail_visible_fraction = 1.0
        self._detail_samples = ()
        self._detail_events = ()
        self._detail_sample_timestamps = ()
        self._detail_event_timestamps = ()
        self._detail_loaded_at = 0.0
        self._detail_signature = None
        self._detail_loading_signature = None
        self._detail_load_generation = 0
        self._card_frames: dict[str, tk.Frame] = {}
        self._card_signatures: dict[str, tuple] = {}
        self._card_transport_labels: dict[str, tk.Label] = {}
        self._card_status_labels: dict[str, tk.Label] = {}
        self._card_value_labels: dict[str, tk.Label] = {}
        self._empty_device_card = None
        self._device_pref_order: list[str] = []
        self._device_pref_vars: dict[str, dict] = {}
        self._syncing_device_preferences = False
        self._drag_device_id: Optional[str] = None
        self._drag_target_index: Optional[int] = None
        self._drag_source_row = None
        self._drag_indicator = None
        self._device_pref_row_widgets: dict[str, tk.Frame] = {}
        self._device_pref_render_signature = None
        self._device_pref_rows_rebuild_count = 0
        self._settings_scrollregion_after_id = None
        self._settings_scrollregion_update_count = 0
        self._preview_redraw_after_id = None
        self._history_chart_draw_after_id = None
        self._detail_chart_draw_after_id = None
        self._settings_preview_font_cache = {}
        self._history_zoom_index = self._HISTORY_ZOOM_LEVELS.index(1.0)
        self._history_chart_expanded = False
        self._detail_chart_expanded = False
        self._build_shell()
        self.show_page("devices")

    def _scaled_font(self, size: int) -> int:
        # Global Tk point scaling is applied once by TrayApplication. Keep the
        # logical font size unchanged here to avoid double-scaling.
        return int(size)

    def _button(self, parent, text, command, *, active=False, width=None, anchor="center"):
        bg = self.c["accent_dim"] if active else self.c["surface"]
        fg = self.c["accent_foreground"] if active else self.c["text"]
        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=self.c["card_hover"], activeforeground=self.c["accent_foreground"],
            relief="flat", bd=0, padx=13, pady=8, cursor="hand2",
            font=(self.font_family, self._scaled_font(9), "bold" if active else "normal"),
            width=width, anchor=anchor, highlightthickness=0,
        )

    def _label(self, parent, text, *, size=10, color=None, bold=False, bg=None, **kwargs):
        kwargs.setdefault("anchor", "w")
        kwargs.setdefault("justify", "left")
        return tk.Label(
            parent, text=text, bg=bg or self.c["surface"], fg=color or self.c["text"],
            font=(self.font_family, self._scaled_font(size), "bold" if bold else "normal"),
            **kwargs,
        )

    def _card(self, parent, *, padding=14):
        frame = tk.Frame(parent, bg=self.c["card"], highlightbackground=self.c["border"],
                         highlightthickness=1, bd=0, padx=padding, pady=padding)
        return frame

    def _checkbox(self, parent, *, text, variable, command=None, bg=None, fg=None,
                  font=None, **_style):
        """A larger, palette-aware checkbox with a clear custom indicator."""
        background = bg or self.c["card"]
        foreground = fg or self.c["text"]
        control = tk.Frame(parent, bg=background, cursor="hand2", takefocus=True,
                           highlightthickness=1, highlightbackground=background,
                           highlightcolor=self.c["accent"])
        indicator = tk.Canvas(control, width=30, height=30, bg=background,
                              highlightthickness=0, bd=0, cursor="hand2")
        indicator.pack(side="left", padx=(0, 9))
        label = tk.Label(
            control, text=text, bg=background, fg=foreground,
            font=font or (self.font_family, self._scaled_font(9)),
            anchor="w", justify="left", cursor="hand2",
        )
        label.pack(side="left", fill="x", expand=True)

        def redraw(*_args):
            try:
                selected = bool(variable.get())
                indicator.delete("all")
                fill = self.c["accent"] if selected else self.c["card"]
                outline = self.c["accent"] if selected else self.c["border"]
                indicator.create_polygon(
                    8, 2, 22, 2, 28, 8, 28, 22, 22, 28, 8, 28, 2, 22, 2, 8,
                    smooth=True, splinesteps=8, fill=fill, outline=outline, width=2,
                )
                if selected:
                    indicator.create_line(8, 15, 13, 20, 22, 9,
                                          fill=self.c["on_accent"], width=3,
                                          capstyle=tk.ROUND, joinstyle=tk.ROUND)
            except tk.TclError:
                return

        def toggle(_event=None):
            try:
                variable.set(not bool(variable.get()))
                if callable(command):
                    command()
            except tk.TclError:
                pass
            return "break"

        for widget in (control, indicator, label):
            widget.bind("<Button-1>", toggle, add="+")
            widget.bind("<space>", toggle, add="+")
            widget.bind("<Return>", toggle, add="+")
        control.bind("<FocusIn>", lambda _event: control.configure(highlightbackground=self.c["accent"]))
        control.bind("<FocusOut>", lambda _event: control.configure(highlightbackground=background))
        trace_id = None
        try:
            trace_id = variable.trace_add("write", redraw)
        except (AttributeError, tk.TclError):
            pass

        def release_trace(event):
            if event.widget is control and trace_id is not None:
                try:
                    variable.trace_remove("write", trace_id)
                except (AttributeError, tk.TclError):
                    pass

        control.bind("<Destroy>", release_trace, add="+")
        redraw()
        return control

    def _bind_ellipsize(self, label, container, original_text: str) -> None:
        """Keep device-card labels on one line while preserving their full source text."""
        import tkinter.font as tkfont
        label._pbm_full_text = str(original_text)
        label._pbm_measure_font = tkfont.Font(root=self.root, font=label.cget("font"))

        def fit(event=None):
            try:
                container_width = int(event.width if event is not None else container.winfo_width())
                # A collapsed/off-screen widget can report width 1 before it is
                # ever laid out. Keep its full text until it receives a real
                # allocation; its next Configure event will fit it normally.
                if container_width <= 1:
                    return
                available = max(18, container_width - 6)
                value = label._pbm_full_text
                font = label._pbm_measure_font
                if font.measure(value) <= available:
                    shown = value
                else:
                    shown = value
                    while shown and font.measure(shown + "…") > available:
                        shown = shown[:-1]
                    shown = shown.rstrip() + "…" if shown else "…"
                if label.cget("text") != shown:
                    label.configure(text=shown)
            except tk.TclError:
                return

        container.bind("<Configure>", fit, add="+")
        self.root.after_idle(lambda: fit() if label.winfo_exists() and container.winfo_exists() else None)

    def _build_shell(self) -> None:
        self.pack(fill="both", expand=True)
        self.root.configure(bg=self.c["window"])
        shell = tk.Frame(self, bg=self.c["window"])
        shell.pack(fill="both", expand=True)

        sidebar = tk.Frame(shell, bg=self.c["sidebar"], width=380)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        self.sidebar = sidebar
        # Preserve the roomy navigation dimensions from the earlier stable UI.
        self._sidebar_expanded_width = 380
        self._sidebar_collapsed_width = 108
        # Start expanded on every launch. Compact mode remains a manual, reversible choice.
        self._sidebar_collapsed = False
        self.app.settings.sidebar_collapsed = False
        self._sidebar_user_override = bool(getattr(self.app, "_sidebar_user_override", False))

        toggle_row = tk.Frame(sidebar, bg=self.c["sidebar"], padx=7, pady=4)
        toggle_row.pack(fill="x")
        self.sidebar_toggle_row = toggle_row
        self.sidebar_toggle_button = tk.Button(
            toggle_row, text="‹", command=self.toggle_sidebar, relief="flat", bd=0,
            bg=self.c["sidebar"], fg=self.c["muted"], activebackground=self.c["card_hover"],
            activeforeground=self.c["text"], font=("Segoe UI Symbol", 16),
            width=2, padx=0, pady=0, cursor="hand2", highlightthickness=0,
        )
        self.sidebar_toggle_button.pack(side="right")
        # Keep Refresh in the top control row so it remains visible even when
        # the sidebar is compact or the window is short / scaled up.
        self.sidebar_refresh_button = tk.Button(
            toggle_row, text="↻  Refresh", command=self.app.refresh_now, relief="flat", bd=0,
            bg=self.c["card"], fg=self.c["text"], activebackground=self.c["card_hover"],
            activeforeground=self.c["text"], font=(self.font_family, 9, "bold"),
            padx=10, pady=5, cursor="hand2", highlightthickness=0,
        )
        self.sidebar_refresh_button.pack(side="left", padx=(0, 6))

        brand = tk.Frame(sidebar, bg=self.c["sidebar"], padx=20, pady=17)
        self.sidebar_brand = brand
        brand.pack(fill="x")
        brand.grid_columnconfigure(0, weight=0)
        brand.grid_columnconfigure(1, weight=1)
        icon_path = (
            self.app._asset_path("pbm_sidebar_mark.png")
            if hasattr(self.app, "_asset_path")
            else _asset_file(Path("assets") / "pbm_sidebar_mark.png")
        )
        try:
            from PIL import Image, ImageTk
            with Image.open(icon_path) as logo_source:
                target_px = max(58, min(72, round(66 * self.app.settings.icon_size / 64)))
                logo_image = logo_source.convert("RGBA").resize(
                    (target_px, target_px), Image.Resampling.LANCZOS
                )
                self._brand_icon_small = ImageTk.PhotoImage(logo_image, master=brand)
            self._brand_icon_full = self._brand_icon_small
            brand_tile = tk.Frame(brand, bg=self.c["sidebar"], padx=0, pady=0)
            brand_tile.grid(row=0, column=0, sticky="w", padx=(0, 13))
            self.sidebar_brand_tile = brand_tile
            brand_mark = tk.Label(brand_tile, image=self._brand_icon_small, bg=self.c["sidebar"], bd=0)
            brand_mark.pack()
        except Exception:
            self._brand_icon_full = None
            self._brand_icon_small = None
            brand_mark = tk.Label(brand, text="🪶", bg=self.c["sidebar"], fg=self.c["text"],
                                  font=(self.font_family, 34, "bold"), bd=0)
            brand_mark.grid(row=0, column=0, sticky="w", padx=(0, 12))
            self.sidebar_brand_tile = brand_mark
        brand_text = tk.Frame(brand, bg=self.c["sidebar"])
        self.sidebar_brand_text = brand_text
        brand_text.grid(row=0, column=1, sticky="ew")
        self.sidebar_app_name = tk.Label(
            brand_text, text="Peripheral Battery Manager", bg=self.c["sidebar"],
            fg=self.c["text"], font=(self.font_family, 12, "bold"),
            anchor="w", justify="left", wraplength=252,
        )
        self.sidebar_app_name.pack(fill="x", anchor="w")
        self.nav_buttons = {}
        nav = tk.Frame(sidebar, bg=self.c["sidebar"], padx=10)
        nav.pack(fill="x", pady=(20, 0))
        for key, icon_kind, title in (
            ("devices", "dashboard", "Dashboard"),
            ("history", "history", "Battery History"),
            ("usage", "usage", "Usage"),
            ("settings", "settings", "Settings"),
            ("support", "support", "Support"),
            ("about", "about", "About"),
        ):
            button = tk.Frame(
                nav, bg=self.c["sidebar"], padx=12, pady=11,
                cursor="hand2", highlightthickness=0,
            )
            icon = tk.Canvas(button, width=30, height=30, bg=self.c["sidebar"],
                             highlightthickness=0, bd=0)
            icon.pack(side="left", padx=(0, 13))
            # Tk may finish a canvas resize after the icon was redrawn. Always
            # recenter the existing image on the actual allocated canvas area.
            icon.bind(
                "<Configure>",
                lambda event, target=icon: self._recenter_sidebar_icon(target, event),
                add="+",
            )
            draw_sidebar_icon(icon, icon_kind, self.c["muted"], 26)
            label = tk.Label(
                button, text=title, anchor="w", bg=self.c["sidebar"],
                fg=self.c["muted"], font=(self.font_family, 10), cursor="hand2",
            )
            label.pack(side="left", fill="x", expand=True)
            click = lambda _event=None, page=key: self.show_page(page)
            for widget in (button, icon, label):
                widget.bind("<Button-1>", click)
            button.pack(fill="x", pady=3)
            self.nav_buttons[key] = (button, icon, label, icon_kind)

        sidebar_footer = tk.Frame(sidebar, bg=self.c["sidebar"], padx=13, pady=14)
        sidebar_footer.pack(side="bottom", fill="x")
        system_card = tk.Frame(
            sidebar_footer, bg=self.c["card"], padx=12, pady=12,
            highlightbackground=self.c["border"], highlightthickness=1,
        )
        system_card.pack(fill="x", pady=(0, 11))
        self._label(system_card, "System Status", size=9, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        state_row = tk.Frame(system_card, bg=self.c["card"])
        state_row.pack(fill="x", pady=(7, 8))
        self.sidebar_status_dot = tk.Label(
            state_row, text="●", bg=self.c["card"], fg=self.c["success"],
            font=("Segoe UI Symbol", 10),
        )
        self.sidebar_status_dot.pack(side="left", padx=(0, 6))
        self.sidebar_status_label = self._label(
            state_row, "Monitoring active", size=8, color=self.c["success"],
            bg=self.c["card"], bold=True,
        )
        self.sidebar_status_label.pack(side="left", anchor="w")
        self._label(system_card, "Last update", size=8, color=self.c["muted"],
                    bg=self.c["card"]).pack(anchor="w")
        update_row = tk.Frame(system_card, bg=self.c["card"])
        update_row.pack(fill="x", pady=(2, 0))
        self.sidebar_last_update = self._label(
            update_row, "Waiting for scan", size=8, color=self.c["text"], bg=self.c["card"]
        )
        self.sidebar_last_update.pack(side="left", anchor="w")
        self.sidebar_footer = sidebar_footer
        self.sidebar_system_card = system_card

        content = tk.Frame(shell, bg=self.c["window"], padx=25, pady=20)
        content.pack(side="left", fill="both", expand=True)
        self.content = content
        header = tk.Frame(content, bg=self.c["window"])
        header.pack(fill="x", pady=(0, 17))
        self.main_header = header
        header_left = tk.Frame(header, bg=self.c["window"])
        header_left.pack(side="left", fill="x", expand=True)
        self.page_title = self._label(header_left, "Dashboard", size=25, bold=True, bg=self.c["window"])
        self.page_title.pack(anchor="w")
        self.page_subtitle = self._label(header_left, "", size=9, color=self.c["muted"], bg=self.c["window"])
        self.count_label = self._label(header, "Starting…", size=9, color=self.c["muted"], bg=self.c["window"])
        self.count_label.pack(side="right", padx=(10, 0))
        self.refresh_button = self._button(header, "↻  Refresh", self.app.refresh_now)
        self.refresh_button.pack(side="right")

        self.page_host = tk.Frame(content, bg=self.c["window"])
        self.page_host.pack(fill="both", expand=True)
        self.pages = {}
        self._build_devices_page()
        # Construct secondary pages only when first opened. They contain large
        # settings forms, chart controls and previews; eager creation needlessly
        # raises startup time and resident memory for users who stay on Dashboard.
        self._page_builders = {
            "history": self._build_history_page,
            "usage": self._build_usage_page,
            "device_details": self._build_device_details_page,
            "settings": self._build_settings_page,
            "support": self._build_support_page,
            "about": self._build_about_page,
        }

        self.status_label = self._label(content, "", size=8,
                                        color=self.c["subtle"], bg=self.c["window"], anchor="w")
        self.status_label.pack(fill="x", pady=(10, 0), anchor="w")
        self._apply_sidebar_layout(save=False)

    def toggle_sidebar(self):
        """Toggle the persistent full navigation / compact icon rail."""
        self._sidebar_collapsed = not self._sidebar_collapsed
        self._sidebar_user_override = True
        self.app._sidebar_user_override = True
        self.app.settings.sidebar_collapsed = self._sidebar_collapsed
        self._apply_sidebar_layout(save=False)
        if not self.app._save_settings():
            # Keep the new layout active for this session if settings storage is
            # temporarily unavailable; the next successful save persists it.
            self.set_status("Sidebar layout changed for this session; settings could not be saved.")


    @staticmethod
    def _recenter_sidebar_icon(canvas, event=None) -> None:
        """Keep a sidebar image centered after Tk/DPI/compact-rail reflow."""
        try:
            image_items = [item for item in canvas.find_all() if canvas.type(item) == "image"]
            if not image_items:
                return
            width = float(event.width) if event is not None else float(canvas.winfo_width())
            height = float(event.height) if event is not None else float(canvas.winfo_height())
            canvas.coords(image_items[0], width / 2.0, height / 2.0)
        except (tk.TclError, TypeError, ValueError):
            return

    def _apply_sidebar_layout(self, *, save=False):
        """Apply the expanded or icon-only navigation layout without rebuilding pages."""
        collapsed = bool(self._sidebar_collapsed)
        self.sidebar.configure(width=self._sidebar_collapsed_width if collapsed else self._sidebar_expanded_width)
        self.sidebar_brand.configure(padx=8 if collapsed else 20, pady=12 if collapsed else 17)
        # Grid preserves a fixed left-to-right brand order in both modes.
        if collapsed:
            self.sidebar_brand_tile.grid_configure(row=0, column=0, columnspan=2, sticky="")
            self.sidebar_brand_text.grid_remove()
            self.sidebar_toggle_button.configure(text="›")
            self.sidebar_system_card.pack_forget()
            self.sidebar_refresh_button.configure(text="↻", width=3, padx=0)
            self.sidebar_footer.configure(padx=8, pady=12)
        else:
            self.sidebar_brand_tile.grid_configure(row=0, column=0, columnspan=1, sticky="w", padx=(0, 13))
            self.sidebar_brand_text.grid()
            self.sidebar_toggle_button.configure(text="‹")
            self.sidebar_system_card.pack(fill="x", pady=(0, 11))
            self.sidebar_refresh_button.configure(text="↻  Refresh", width=0, padx=10)
            self.sidebar_footer.configure(padx=13, pady=14)
        for key, (button, icon, label, icon_kind) in self.nav_buttons.items():
            button.configure(padx=5 if collapsed else 12, pady=13 if collapsed else 12)
            icon.configure(width=54 if collapsed else 30, height=54 if collapsed else 30)
            icon.pack_configure(side="top" if collapsed else "left", padx=(0, 0) if collapsed else (0, 13))
            if collapsed:
                label.pack_forget()
            elif not label.winfo_manager():
                label.pack(side="left", fill="x", expand=True)
            active = self.active_page == key or (self.active_page == "device_details" and key == "devices")
            self._build_sidebar_icon_layers(icon, icon_kind, active, collapsed)
        self.sidebar_toggle_button.configure(
            bg=self.c["sidebar"], fg=self.c["muted"], activebackground=self.c["card_hover"]
        )
        if save:
            self.app.settings.sidebar_collapsed = collapsed
            self.app._save_settings()

    def _set_estimate_metric_titles(self, title_labels, stats: dict) -> None:
        """Switch rate/ETA captions without changing the metric-card layout."""
        direction = stats.get("rate_direction")
        if stats.get("metrics_available", True) is False or direction == "full":
            rate_title = eta_title = ""
        elif direction == "charge":
            rate_title, eta_title = "Charging speed", "Time to target"
        else:
            rate_title, eta_title = "Drain rate", "Estimated time remaining"
        for key, value in (("drain", rate_title), ("runtime", eta_title)):
            label = title_labels.get(key)
            if label is not None:
                label.configure(text=value.upper())

    def _set_rate_metric_cards_visible(self, visible: bool, *, detail: bool = False) -> None:
        attribute = "_detail_rate_metrics_visible" if detail else "_history_rate_metrics_visible"
        if getattr(self, attribute, None) == bool(visible):
            return
        setattr(self, attribute, bool(visible))
        if detail:
            self._reflow_detail_metrics()
        else:
            self._history_metric_layout_signature = None
            self._reflow_history_metrics()

    def _live_estimate_available(self, device_id: Optional[str]) -> bool:
        """A rate/ETA is only a live metric when its current source is fresh."""
        if not device_id:
            return False
        if device_id == SYSTEM_BATTERY_DEVICE_ID:
            sample = self.app.database.latest_system_battery_sample()
            if sample is None:
                return False
            age = (datetime.now(timezone.utc) - sample.observed_at).total_seconds()
            return 0 <= age <= 180
        snapshot = next((item for item in self.snapshots if item.device.id == device_id), None)
        return bool(
            snapshot is not None
            and snapshot.connection_state == ConnectionState.CONNECTED
            and not snapshot.is_battery_stale
            and snapshot.latest_observation is not None
            and snapshot.latest_observation.level is not None
        )

    def _metric_card(self, parent, title: str, value: str, accent: str):
        card = self._card(parent, padding=12)
        title_label = self._label(card, title.upper(), size=8, color=self.c["muted"], bg=self.c["card"], bold=True)
        title_label.pack(anchor="w")
        card._pbm_metric_title_label = title_label
        value_label = self._label(card, value, size=19, color=accent, bg=self.c["card"], bold=True)
        value_label.pack(anchor="w", pady=(5, 0))
        return card, value_label

    def _build_devices_page(self):
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["devices"] = page
        # No hidden metric strip is allocated on the dashboard. Device cards
        # and the sidebar status cover the useful information without idle
        # widgets or resize callbacks for an invisible section.
        filter_row = tk.Frame(page, bg=self.c["window"])
        filter_row.pack(fill="x", pady=(2, 5))
        self._label(filter_row, "QUICK VIEW", size=8, color=self.c["muted"],
                    bg=self.c["window"], bold=True).pack(side="left", padx=(0, 10))
        self.dashboard_filter = "all"
        self.quick_filter_buttons = {}
        for filter_key, caption in (("all", "All devices"), ("connected", "Connected"), ("low", "Low battery")):
            button = self._button(
                filter_row, caption, lambda key=filter_key: self._set_dashboard_filter(key),
                active=(filter_key == "all"),
            )
            button.pack(side="left", padx=(0, 6))
            self.quick_filter_buttons[filter_key] = button

        toolbar = tk.Frame(page, bg=self.c["window"])
        toolbar.pack(fill="x", pady=(0, 8))
        self._label(toolbar, "TRAY", size=8, color=self.c["muted"], bg=self.c["window"], bold=True).pack(side="left")
        self.mode_var = tk.StringVar(value=self.app.settings.tray_display_mode)
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=self.c["window"])
        style.configure("TLabel", background=self.c["window"], foreground=self.c["text"])
        style.configure("TButton", background=self.c["surface"], foreground=self.c["text"],
                        padding=(10, 6), borderwidth=0)
        style.map("TButton", background=[("active", self.c["card_hover"])],
                  foreground=[("disabled", self.c["subtle"])])
        style.configure("TCheckbutton", background=self.c["window"], foreground=self.c["text"])
        style.configure("TLabelframe", background=self.c["surface"], foreground=self.c["text"])
        style.configure("TLabelframe.Label", background=self.c["window"], foreground=self.c["text"])
        # Use a single palette-aware field and popup style for every combobox.
        # Explicit state maps prevent white fields/lists from bleeding into dark mode.
        style = configure_combobox_theme(
            self.root, self.c, self.font_family, self._scaled_font(9),
        )
        style.configure(
            "PBM.TSpinbox", fieldbackground=self.c["card"], background=self.c["card"],
            foreground=self.c["text"], arrowcolor=self.c["text"], bordercolor=self.c["border"],
            lightcolor=self.c["border"], darkcolor=self.c["border"], padding=(7, 4),
        )
        style.map(
            "PBM.TSpinbox",
            fieldbackground=[("disabled", self.c["surface"]), ("readonly", self.c["card"]),
                             ("focus", self.c["card"]), ("!disabled", self.c["card"])],
            foreground=[("disabled", self.c["subtle"]), ("!disabled", self.c["text"])],
            arrowcolor=[("disabled", self.c["subtle"]), ("active", self.c["accent"]),
                        ("!disabled", self.c["text"])],
        )
        style.configure(
            "PBM.Vertical.TScrollbar", background=self.c["surface"], troughcolor=self.c["window"],
            bordercolor=self.c["window"], arrowcolor=self.c["muted"], darkcolor=self.c["surface"],
            lightcolor=self.c["surface"], gripcount=0,
        )
        style.map(
            "PBM.Vertical.TScrollbar",
            background=[("active", self.c["card_hover"]), ("!disabled", self.c["surface"])],
        )
        # The horizontal history thumb needs a distinct, high-contrast track
        # and accent thumb; Windows' default scrollbar is too faint in both themes.
        style.configure(
            "PBM.Horizontal.TScrollbar", background=self.c["accent"],
            troughcolor=self.c["card_hover"], bordercolor=self.c["border"],
            arrowcolor=self.c["muted"], darkcolor=self.c["accent"],
            lightcolor=self.c["accent"], gripcount=0, width=18,
            sliderrelief="raised", troughrelief="sunken", borderwidth=1,
        )
        style.map(
            "PBM.Horizontal.TScrollbar",
            background=[("active", self.c["accent"]), ("!disabled", self.c["accent"])],
            troughcolor=[("!disabled", self.c["card_hover"])],
        )
        self.mode_box = ttk.Combobox(toolbar, textvariable=self.mode_var, values=("individual", "combined"),
                                     state="readonly", width=12, style="PBM.TCombobox")
        self.mode_box.pack(side="left", padx=(8, 18))
        self.mode_box.bind("<<ComboboxSelected>>", self.app._mode_changed)
        self.offline_var = tk.BooleanVar(value=self.app.settings.show_offline_devices)
        offline = self._checkbox(
            toolbar, text="Offline", variable=self.offline_var, command=self.app._offline_changed,
            bg=self.c["window"], fg=self.c["muted"], selectcolor=self.c["card"], activebackground=self.c["window"],
            activeforeground=self.c["text"], font=(self.font_family, 9),
        )
        offline.pack(side="left", padx=(0, 12))
        self.wired_var = tk.BooleanVar(value=self.app.settings.show_wired_devices)
        wired = self._checkbox(
            toolbar, text="Wired", variable=self.wired_var, command=self._quick_wired_changed,
            bg=self.c["window"], fg=self.c["muted"], selectcolor=self.c["card"],
            activebackground=self.c["window"], activeforeground=self.c["text"],
            font=(self.font_family, 9),
        )
        wired.pack(side="left")
        self.notifications_var = tk.BooleanVar(value=self.app.settings.notifications_enabled)
        notifications_toggle = self._checkbox(
            toolbar, text="Alerts", variable=self.notifications_var,
            command=self._quick_notifications_changed,
            bg=self.c["window"], fg=self.c["muted"], selectcolor=self.c["card"],
            activebackground=self.c["window"], activeforeground=self.c["text"],
            font=(self.font_family, 9),
        )
        notifications_toggle.pack(side="left", padx=(12, 0))
        self.reset_tray_controls_button = self._button(toolbar, "Reset", self.reset_tray_controls)
        self.reset_tray_controls_button.pack(side="right", padx=(8, 0))
        self.find_device_button = self._button(toolbar, "+  Add device", self._support_add_device, active=True)
        self.find_device_button.pack(side="right", padx=(8, 0))
        self.selected_hint = self._label(toolbar, "Set Dashboard and tray visibility independently in Settings → Device Preferences", size=8,
                                         color=self.c["subtle"], bg=self.c["window"])
        self.selected_hint.pack(side="left", padx=(10, 0), fill="x", expand=True)
        toolbar.bind(
            "<Configure>",
            lambda event: self.selected_hint.configure(wraplength=max(100, event.width - 470)),
            add="+",
        )
        # These quick controls apply immediately; detailed configuration remains
        # in Settings. The dashboard stays useful without a settings detour.

        list_host = tk.Frame(page, bg=self.c["window"])
        list_host.pack(fill="both", expand=True)
        self.device_canvas = tk.Canvas(
            list_host, height=230, bg=self.c["window"], bd=0, highlightthickness=0,
        )
        scrollbar = ttk.Scrollbar(
            list_host, orient="vertical", command=self.device_canvas.yview,
            style="PBM.Vertical.TScrollbar",
        )
        self.device_cards_frame = tk.Frame(self.device_canvas, bg=self.c["window"])
        self.device_cards_frame.bind(
            "<Configure>", lambda _event: self.device_canvas.configure(scrollregion=self.device_canvas.bbox("all"))
        )
        self._cards_window = self.device_canvas.create_window((0, 0), window=self.device_cards_frame, anchor="nw")
        self.device_canvas.configure(yscrollcommand=scrollbar.set)
        self.device_canvas.bind("<Configure>", self._on_device_canvas_configure)
        self.device_canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self._card_age_labels = {}
        self._card_frames = {}
        self._card_signatures = {}
        self._card_transport_labels = {}
        self._empty_device_card = None

    def _quick_notifications_changed(self) -> None:
        callback = getattr(self.app, "_notifications_changed", None)
        if callable(callback):
            callback()
        else:
            self.app.settings.notifications_enabled = bool(self.notifications_var.get())
            if hasattr(self.app, "_save_settings"):
                self.app._save_settings()

    def sync_settings_controls(self, *, mode=None, offline=None, wired=None, notifications=None):
        """Mirror immediate dashboard toggles into the settings form without dirtying it."""
        was_dirty = bool(getattr(self, "_settings_dirty", False))
        for attribute, value in (("settings_mode_var", mode),
                                 ("settings_offline_var", offline),
                                 ("show_wired_var", wired),
                                 ("settings_notifications_var", notifications)):
            variable = getattr(self, attribute, None)
            if variable is not None and value is not None:
                try:
                    variable.set(value)
                except tk.TclError:
                    pass
        self._set_settings_dirty(was_dirty)

    def _set_dashboard_filter(self, filter_key: str) -> None:
        if filter_key not in ("all", "connected", "low"):
            return
        self.dashboard_filter = filter_key
        for key, button in self.quick_filter_buttons.items():
            active = key == filter_key
            button.configure(
                bg=self.c["accent_dim"] if active else self.c["surface"],
                fg=self.c["accent_foreground"] if active else self.c["text"],
            )
        self._render_device_cards()

    def _quick_wired_changed(self) -> None:
        callback = getattr(self.app, "_wired_changed", None)
        if callable(callback):
            callback()
        else:
            self.app.settings.show_wired_devices = bool(self.wired_var.get())
            if hasattr(self.app, "_save_settings"):
                self.app._save_settings()
            self._render_device_cards()

    def _on_device_canvas_configure(self, event):
        self.device_canvas.itemconfigure(self._cards_window, width=event.width)
        width = max(0, event.width)
        columns = dashboard_columns_for_width(width)
        if columns == getattr(self, "_device_grid_columns", None):
            return
        self._device_grid_columns = columns
        for column in range(max(4, columns)):
            self.device_cards_frame.grid_columnconfigure(
                column, weight=1 if column < columns else 0,
                uniform="device_cards" if column < columns else "",
            )
        visible = self._filtered_dashboard_snapshots()
        # Reposition the already-rendered cards rather than destroying and
        # recreating them; this keeps active click/double-click targets stable.
        for index, snapshot in enumerate(visible):
            self.device_cards_frame.grid_rowconfigure(
                index // columns, weight=0, minsize=214, uniform="device_card_rows",
            )
            card = self._card_frames.get(snapshot.device.id)
            if card is not None and card.winfo_exists():
                card.grid_configure(row=index // columns, column=index % columns)

    def _reflow_history_toolbar(self, _event=None):
        """Reflow period and timeline controls without clipping on narrow windows."""
        controls = getattr(self, "_history_toolbar_items", None)
        if not controls:
            return
        parent = controls[0].master
        if not parent.winfo_exists():
            return
        width = max(0, int(parent.winfo_width()))
        if width <= 1:
            return
        compact = width < 900
        signature = (compact, width // 32)
        if getattr(self, "_history_toolbar_layout_signature", None) == signature:
            return
        self._history_toolbar_layout_signature = signature
        for widget in controls:
            widget.grid_forget()
        for column in range(9):
            parent.grid_columnconfigure(column, weight=0, uniform="")
        if compact:
            placements = (
                (0, 0, "w"), (0, 1, "w"), (0, 2, "w"), (0, 3, "w"),
                (1, 0, "w"), (1, 1, ""), (1, 2, "w"), (1, 3, "w"), (1, 4, "e"),
            )
            parent.grid_columnconfigure(5, weight=1)
            for widget, (row, column, sticky) in zip(controls, placements):
                widget.grid(row=row, column=column, sticky=sticky, padx=(0, 5), pady=(0, 4))
        else:
            for index, widget in enumerate(controls):
                parent.grid_columnconfigure(index, weight=1 if index == 8 else 0)
                widget.grid(
                    row=0, column=index, sticky="e" if index == 8 else "w",
                    padx=(0 if index == 0 else 4, 0), pady=0,
                )

    def _reflow_history_metrics(self, _event=None):
        """Keep each History metric readable at narrow widths and high DPI."""
        cards = getattr(self, "history_metric_cards", ())
        if not cards:
            return
        parent = getattr(self, "history_metrics_frame", None)
        if parent is None or not parent.winfo_exists():
            return
        width = max(0, int(parent.winfo_width()))
        if width <= 1:
            return
        rate_visible = getattr(self, "_history_rate_metrics_visible", True)
        visible_count = len(cards) if rate_visible else min(2, len(cards))
        columns = history_metric_columns(width, card_count=max(1, visible_count))
        signature = (columns, width // 24, rate_visible)
        if getattr(self, "_history_metric_layout_signature", None) == signature:
            return
        self._history_metric_layout_signature = signature
        for column in range(max(4, len(cards))):
            parent.grid_columnconfigure(
                column, weight=1 if column < columns else 0,
                uniform="history_metrics" if column < columns else "",
                minsize=0,
            )
        for index, card in enumerate(cards):
            if index >= 2 and not rate_visible:
                card.grid_remove()
                continue
            card.grid_configure(
                row=index // columns, column=index % columns, sticky="nsew",
                padx=(0 if index % columns == 0 else 5, 0 if index % columns == columns - 1 else 5),
                pady=(0, 8 if index // columns < (len(cards) - 1) // columns else 0),
            )
            title = getattr(card, "_pbm_metric_title_label", None)
            if title is not None:
                title.configure(wraplength=max(110, int(card.winfo_width()) - 28))

    def scroll_from_mousewheel(self, event) -> bool:
        """Scroll whichever PBM page owns the pointer, including lazy pages."""
        # Shift + wheel is reserved for the history/detail chart timeline.
        if int(getattr(event, "state", 0)) & 0x0001:
            return False
        try:
            widget = event.widget
            canvases = (
                getattr(self, "device_canvas", None),
                getattr(self, "history_scroll_canvas", None),
                getattr(self, "detail_canvas_scroller", None),
                getattr(self, "settings_canvas", None),
                getattr(self, "support_scroll_canvas", None),
                getattr(self, "about_canvas", None),
            )
            owner = None
            while widget is not None:
                for canvas in canvases:
                    if canvas is not None and widget is canvas:
                        owner = canvas
                        break
                if owner is not None:
                    break
                widget = getattr(widget, "master", None)
            if owner is None or not owner.winfo_exists():
                return False
            delta = int(getattr(event, "delta", 0) or 0)
            if delta:
                units = int(-delta / 120)
                if units == 0:
                    units = -1 if delta > 0 else 1
                owner.yview_scroll(units, "units")
                return True
            number = int(getattr(event, "num", 0) or 0)
            if number in (4, 5):
                owner.yview_scroll(-1 if number == 4 else 1, "units")
                return True
        except tk.TclError:
            return False
        return False


    def _build_usage_page(self):
        """Build the local Active/Idle Usage Insights page."""
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["usage"] = page
        body = tk.Frame(page, bg=self.c["window"])
        body.pack(fill="both", expand=True)
        toolbar = tk.Frame(body, bg=self.c["window"])
        toolbar.pack(fill="x", pady=(0, 12))
        self.usage_period_buttons = {}
        for key, label in (("day", "Today"), ("week", "Week"), ("month", "Month"), ("year", "Year")):
            button = self._button(toolbar, label, lambda value=key: self.set_usage_period(value),
                                  active=(key == "day"))
            button.pack(side="left", padx=(0, 6))
            self.usage_period_buttons[key] = button
        self.usage_export_button = self._button(toolbar, "↓  Export CSV", self.export_usage)
        self.usage_export_button.pack(side="right")

        metrics = tk.Frame(body, bg=self.c["window"])
        metrics.pack(fill="x", pady=(0, 12))
        self.usage_metric_cards = []
        self.usage_metric_labels = {}
        for key, title, color in (("active", "Active time", self.c["success"]),
                                  ("idle", "Idle time", self.c["muted"])):
            card, value = self._metric_card(metrics, title, "—", color)
            card.pack(side="left", fill="x", expand=True, padx=(0, 6) if key == "active" else (6, 0))
            self.usage_metric_cards.append(card)
            self.usage_metric_labels[key] = value

        chart_card = self._card(body, padding=16)
        chart_card.pack(fill="both", expand=True)
        chart_header = tk.Frame(chart_card, bg=self.c["card"])
        chart_header.pack(fill="x", pady=(0, 12))
        self._label(chart_header, "TIME BY STATE", size=9, bold=True, bg=self.c["card"]).pack(side="left")
        legend = tk.Frame(chart_header, bg=self.c["card"])
        legend.pack(side="right")
        for title, color in (
            ("Active", self.c["success"]), ("Idle", self.c["border"]),
            ("Sleep", self.c["accent"]),
        ):
            tk.Label(legend, text="  ", bg=color, width=2, height=1).pack(side="left", padx=(7, 3))
            self._label(legend, title, size=8, color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        self.usage_chart_canvas = tk.Canvas(
            chart_card, height=270, bg=self.c["card"], highlightthickness=0, bd=0,
        )
        self.usage_chart_canvas.pack(fill="both", expand=True)
        self.usage_chart_canvas.bind("<Configure>", lambda _event: self._draw_usage_chart())
        self.usage_chart_canvas.bind("<Motion>", self._usage_chart_pointer, add="+")
        self.usage_chart_canvas.bind("<Leave>", self._clear_usage_chart_tooltip, add="+")
        self.usage_empty_label = self._label(
            chart_card, "No recorded usage yet", size=9, color=self.c["subtle"], bg=self.c["card"],
        )
        self.usage_empty_label.place(relx=0.5, rely=0.55, anchor="center")
        self._usage_period = "day"
        self._usage_last_refresh = 0.0
        self._usage_data = []
        self._usage_totals = {"active": 0.0, "idle": 0.0}
        self._usage_bucket_labels = []
        self._usage_bucket_seconds = []
        self._usage_bucket_bounds = []
        self._usage_plot_bounds = None
        self._usage_hover_index = None
        self._usage_loading = False
        self._usage_data_signature = None
        self.refresh_usage_page(force=True)

    def set_usage_period(self, period: str):
        if period not in {"day", "week", "month", "year"}:
            return
        self._usage_period = period
        for key, button in self.usage_period_buttons.items():
            button.configure(
                bg=self.c["accent_dim"] if key == period else self.c["surface"],
                fg=self.c["accent"] if key == period else self.c["text"],
            )
        self.refresh_usage_page(force=True)

    @staticmethod
    def _usage_duration_label(seconds: float) -> str:
        minutes = max(0, int(round(float(seconds) / 60.0)))
        hours, remainder = divmod(minutes, 60)
        if hours >= 24:
            days, hours = divmod(hours, 24)
            return f"{days}d {hours}h" if hours else f"{days}d"
        if hours:
            return f"{hours}h {remainder}m" if remainder else f"{hours}h"
        return f"{remainder}m"

    def _usage_period_range(self):
        now_local = datetime.now().astimezone()
        start_day = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        if self._usage_period == "day":
            start = start_day
        elif self._usage_period == "week":
            start = start_day - timedelta(days=start_day.weekday())
        elif self._usage_period == "month":
            start = start_day.replace(day=1)
        else:
            start = start_day.replace(month=1, day=1)
        return start.astimezone(timezone.utc), now_local.astimezone(timezone.utc), start, now_local

    def refresh_usage_page(self, force: bool = False):
        if not hasattr(self, "usage_chart_canvas") or self._usage_loading:
            return
        if not bool(getattr(self.app.settings, "usage_tracking_enabled", True)):
            self._usage_data = []
            self._usage_totals = {"active": 0.0, "idle": 0.0}
            self._usage_bucket_labels = []
            self._usage_bucket_seconds = []
            self._usage_bucket_bounds = []
            self._usage_metric_refresh()
            if hasattr(self, "usage_empty_label"):
                self.usage_empty_label.configure(text="Usage tracking is off")
            self._draw_usage_chart()
            return
        if hasattr(self, "usage_empty_label"):
            self.usage_empty_label.configure(text="No recorded usage yet")
        if not force and time.monotonic() - self._usage_last_refresh < 30:
            return
        self._usage_last_refresh = time.monotonic()
        start_utc, end_utc, start_local, end_local = self._usage_period_range()
        try:
            segments = self.app.database.usage_segments(start_utc, end_utc)
        except Exception as exc:
            self.app.record_ui_error(f"Could not refresh usage history: {exc}")
            segments = []
        active_total = sum(s["duration_seconds"] for s in segments if s["state"] == "active")
        idle_total = sum(s["duration_seconds"] for s in segments if s["state"] == "idle")
        self._usage_data = segments
        self._usage_totals = {"active": active_total, "idle": idle_total}
        self._build_usage_buckets(start_local, end_local, segments)
        self._usage_metric_refresh()
        self._draw_usage_chart()

    def _usage_metric_refresh(self):
        if not hasattr(self, "usage_metric_labels"):
            return
        for key, label in self.usage_metric_labels.items():
            label.configure(text=self._usage_duration_label(self._usage_totals.get(key, 0.0)))
        tracked = sum(self._usage_totals.values())
        if hasattr(self, "usage_empty_label"):
            if tracked <= 0:
                self.usage_empty_label.place(relx=0.5, rely=0.55, anchor="center")
            else:
                self.usage_empty_label.place_forget()

    def _build_usage_buckets(self, start_local, end_local, segments):
        from calendar import monthrange
        period = self._usage_period
        if period == "day":
            labels = [f"{hour:02d}" for hour in range(24)]
            spans = [
                (start_local + timedelta(hours=index), start_local + timedelta(hours=index + 1))
                for index in range(24)
            ]
        elif period == "week":
            labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            spans = [
                (start_local + timedelta(days=index), start_local + timedelta(days=index + 1))
                for index in range(7)
            ]
        elif period == "month":
            count = monthrange(start_local.year, start_local.month)[1]
            labels = [str(index + 1) for index in range(count)]
            spans = [
                (start_local + timedelta(days=index), start_local + timedelta(days=index + 1))
                for index in range(count)
            ]
        else:
            labels = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
            spans = []
            for month in range(1, 13):
                bucket_start = start_local.replace(month=month, day=1)
                bucket_end = (
                    bucket_start.replace(year=bucket_start.year + 1, month=1)
                    if month == 12 else bucket_start.replace(month=month + 1)
                )
                spans.append((bucket_start, bucket_end))

        states = ("active", "idle", "sleep")
        values, bounds = [], []
        for bucket_start, bucket_end in spans:
            clipped_end = min(bucket_end, end_local)
            elapsed_seconds = max(0.0, (clipped_end - bucket_start).total_seconds())
            totals = {state: 0.0 for state in states}
            for segment in segments:
                state = segment["state"]
                if state not in totals:
                    continue
                seg_start = segment["started_at"].astimezone(bucket_start.tzinfo)
                seg_end = segment["ended_at"].astimezone(bucket_start.tzinfo)
                left, right = max(seg_start, bucket_start), min(seg_end, clipped_end)
                if right > left:
                    totals[state] += (right - left).total_seconds()
            tracked = sum(totals.values())
            totals["coverage_gap"] = max(0.0, elapsed_seconds - tracked)
            day_count = max(1.0 / 24.0, elapsed_seconds / 86400.0)
            values.append({
                **totals,
                "elapsed": elapsed_seconds,
                "days": day_count,
                "coverage": min(1.0, tracked / elapsed_seconds) if elapsed_seconds > 0 else 0.0,
            })
            bounds.append((bucket_start, clipped_end))
        self._usage_bucket_labels = labels
        self._usage_bucket_seconds = values
        self._usage_bucket_bounds = bounds

    def _draw_usage_chart(self):
        canvas = getattr(self, "usage_chart_canvas", None)
        if canvas is None:
            return
        try:
            canvas.delete("all")
            width = max(1, int(canvas.winfo_width()))
            height = max(1, int(canvas.winfo_height()))
            if not self._usage_bucket_seconds:
                self._usage_plot_bounds = None
                return
            # Reserve a dedicated vertical title lane and a separate unit-bearing
            # tick-label lane. They cannot collide when Windows text scaling is high.
            left, right = 106, width - 16
            top, bottom = 30, height - 38
            plot_height = max(10, bottom - top)
            plot_width = max(10, right - left)
            count = len(self._usage_bucket_seconds)
            slot = plot_width / max(1, count)
            bar_width = max(2, min(22, slot * 0.58))
            self._usage_plot_bounds = (left, top, right, bottom)
            is_hourly = self._usage_period == "day"
            is_yearly = self._usage_period == "year"
            tick_values = (0, 15, 30, 45, 60) if is_hourly else (0, 6, 12, 18, 24)
            max_value = 60.0 if is_hourly else 24.0
            state_colors = {
                "active": self.c["success"], "idle": self.c["border"],
                "sleep": self.c["accent"],
            }
            unit = "min" if is_hourly else "h"
            for tick in tick_values:
                y = bottom - plot_height * tick / max_value
                canvas.create_line(left, y, right, y, fill=self.c["grid"], dash=(2, 4))
                canvas.create_text(left - 9, y, text=f"{int(tick)} {unit}", fill=self.c["text"],
                                   anchor="e", font=(self.font_family, 8, "bold"))
            canvas.create_text(15, (top + bottom) / 2, text="Duration", angle=90,
                               anchor="center", fill=self.c["text"],
                               font=(self.font_family, 8, "bold"))

            ordered_states = ("active", "idle", "sleep")
            for index, values in enumerate(self._usage_bucket_seconds):
                x = left + index * slot + (slot - bar_width) / 2
                if is_hourly:
                    per_day = {key: values[key] / 60.0 for key in ordered_states}
                    capacity = 60.0
                elif is_yearly:
                    days = values["days"]
                    per_day = {key: values[key] / days / 3600.0 for key in ordered_states}
                    capacity = 24.0
                else:
                    per_day = {key: values[key] / 3600.0 for key in ordered_states}
                    capacity = 24.0
                cumulative = 0.0
                for state in ordered_states:
                    amount = max(0.0, per_day[state])
                    segment_height = plot_height * min(amount, max(0.0, capacity - cumulative)) / capacity
                    if segment_height > 0.4:
                        y1 = bottom - cumulative / capacity * plot_height
                        y0 = y1 - segment_height
                        canvas.create_rectangle(
                            x, y0, x + bar_width, y1,
                            fill=state_colors[state], outline="", width=0,
                        )
                    cumulative += amount
                show_label = (
                    (self._usage_period == "day" and index % 4 == 0)
                    or self._usage_period == "week"
                    or (self._usage_period == "month" and index % 5 == 0)
                    or is_yearly
                )
                if show_label:
                    label = self._usage_bucket_labels[index]
                    if self._usage_period == "day" and index == 0:
                        label = "12a"
                    elif self._usage_period == "day" and index == 12:
                        label = "12p"
                    canvas.create_text(
                        x + bar_width / 2, height - 16, text=label,
                        fill=self.c["text"], font=(self.font_family, 8),
                    )
            self._usage_hover_index = None
        except tk.TclError:
            return

    def _usage_chart_pointer(self, event):
        canvas = getattr(self, "usage_chart_canvas", None)
        bounds = getattr(self, "_usage_plot_bounds", None)
        if canvas is None or bounds is None:
            return
        left, top, right, bottom = bounds
        if not (left <= event.x <= right and top <= event.y <= bottom):
            self._clear_usage_chart_tooltip()
            return
        count = len(self._usage_bucket_seconds)
        if count <= 0:
            return
        index = min(count - 1, max(0, int((event.x - left) / max(1.0, right - left) * count)))
        if getattr(self, "_usage_hover_index", None) == index:
            return
        self._usage_hover_index = index
        values = self._usage_bucket_seconds[index]
        start, end = self._usage_bucket_bounds[index]
        if self._usage_period == "day":
            title = start.strftime("%d %b · %H:%M")
        elif self._usage_period == "year":
            title = start.strftime("%B %Y")
        else:
            title = start.strftime("%a · %d %b")
        rows = [("Active", "active"), ("Idle", "idle"), ("Sleep", "sleep")]
        text_lines = [title]
        for label, key in rows:
            text_lines.append(f"{label}: {self._usage_duration_label(values.get(key, 0.0))}")
        if self._usage_period == "year":
            active_per_day = values.get("active", 0.0) / max(1.0 / 24.0, values.get("days", 1.0))
            text_lines.append(f"Active average: {self._usage_duration_label(active_per_day)} / day")
        text_lines.append(f"Coverage: {values.get('coverage', 0.0) * 100:.0f}%")
        self._draw_usage_chart_tooltip(event.x, event.y, "\n".join(text_lines))

    def _draw_usage_chart_tooltip(self, pointer_x: int, pointer_y: int, text_value: str):
        canvas = self.usage_chart_canvas
        canvas.delete("usage_tooltip")
        width = max(1, int(canvas.winfo_width()))
        height = max(1, int(canvas.winfo_height()))
        tooltip_width = 210
        x = pointer_x + 14
        if x + tooltip_width > width - 8:
            x = pointer_x - tooltip_width - 14
        x = max(6, min(width - tooltip_width - 6, x))
        y = max(6, min(height - 178, pointer_y + 10))
        text_item = canvas.create_text(
            x + 10, y + 8, text=text_value, width=tooltip_width - 20,
            anchor="nw", justify="left", fill=self.c["text"],
            font=(self.font_family, 9, "bold"), tags=("usage_tooltip",),
        )
        bbox = canvas.bbox(text_item)
        if bbox:
            canvas.create_rectangle(
                bbox[0] - 7, bbox[1] - 6, bbox[2] + 7, bbox[3] + 6,
                fill=self.c["surface"], outline=self.c["accent"], width=1,
                tags=("usage_tooltip",),
            )
            canvas.tag_raise(text_item)

    def _clear_usage_chart_tooltip(self, _event=None):
        canvas = getattr(self, "usage_chart_canvas", None)
        if canvas is not None:
            try:
                canvas.delete("usage_tooltip")
            except tk.TclError:
                pass
        self._usage_hover_index = None

    def export_usage(self):
        """Export the selected Usage chart buckets and state totals as CSV."""
        buckets = tuple(getattr(self, "_usage_bucket_seconds", ()))
        bounds = tuple(getattr(self, "_usage_bucket_bounds", ()))
        labels = tuple(getattr(self, "_usage_bucket_labels", ()))
        if not buckets or len(buckets) != len(bounds) or len(buckets) != len(labels):
            self.status_label.configure(text="No Usage data is available to export yet.")
            return
        period_names = {"day": "Today", "week": "Week", "month": "Month", "year": "Year"}
        period_name = period_names.get(self._usage_period, "Usage")
        today = datetime.now().astimezone().date().isoformat()
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Export Usage history",
            initialfile=f"PBM_Usage_{period_name}_{today}.csv",
            defaultextension=".csv",
            filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
        )
        if not destination:
            return
        state_keys = ("active", "idle", "sleep", "coverage_gap")
        headers = [
            "period", "bucket", "start_local", "end_local", "elapsed_minutes",
            "active_minutes", "idle_minutes", "sleep_minutes", "coverage_gap_minutes",
            "recorded_minutes", "coverage_percent",
        ]
        total_elapsed = 0.0
        total_by_state = {key: 0.0 for key in state_keys}
        exported = 0
        try:
            with Path(destination).expanduser().open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(headers)
                for label, (started, ended), values in zip(labels, bounds, buckets):
                    elapsed = max(0.0, float(values.get("elapsed", 0.0)))
                    if elapsed <= 0.0:  # Exclude future, not-yet-started buckets.
                        continue
                    state_seconds = {key: max(0.0, float(values.get(key, 0.0))) for key in state_keys}
                    recorded = sum(state_seconds[key] for key in state_keys[:-1])
                    coverage = min(1.0, recorded / elapsed) if elapsed > 0 else 0.0
                    writer.writerow([
                        period_name, label, started.isoformat(timespec="seconds"),
                        ended.isoformat(timespec="seconds"), round(elapsed / 60.0, 2),
                        *[round(state_seconds[key] / 60.0, 2) for key in state_keys],
                        round(recorded / 60.0, 2), round(coverage * 100.0, 1),
                    ])
                    total_elapsed += elapsed
                    for key in state_keys:
                        total_by_state[key] += state_seconds[key]
                    exported += 1
                total_recorded = sum(total_by_state[key] for key in state_keys[:-1])
                total_coverage = min(1.0, total_recorded / total_elapsed) if total_elapsed > 0 else 0.0
                writer.writerow([
                    period_name, "TOTAL", "", "", round(total_elapsed / 60.0, 2),
                    *[round(total_by_state[key] / 60.0, 2) for key in state_keys],
                    round(total_recorded / 60.0, 2), round(total_coverage * 100.0, 1),
                ])
            self.status_label.configure(text=f"Exported {exported} Usage periods to CSV.")
        except OSError as exc:
            messagebox.showerror("Could not export Usage history", str(exc), parent=self.root)

    def _build_history_page(self):
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["history"] = page
        host = tk.Frame(page, bg=self.c["window"])
        host.pack(fill="both", expand=True)
        self.history_scroll_canvas = tk.Canvas(host, bg=self.c["window"], bd=0, highlightthickness=0)
        history_scrollbar = ttk.Scrollbar(
            host, orient="vertical", command=self.history_scroll_canvas.yview,
            style="PBM.Vertical.TScrollbar",
        )
        self.history_body = tk.Frame(self.history_scroll_canvas, bg=self.c["window"])
        self.history_body.bind(
            "<Configure>",
            lambda _event: self.history_scroll_canvas.configure(
                scrollregion=self.history_scroll_canvas.bbox("all")
            ),
        )
        self.history_canvas_window = self.history_scroll_canvas.create_window(
            (0, 0), window=self.history_body, anchor="nw",
        )
        self.history_scroll_canvas.configure(yscrollcommand=history_scrollbar.set)
        self.history_scroll_canvas.bind(
            "<Configure>",
            lambda event: self.history_scroll_canvas.itemconfigure(self.history_canvas_window, width=event.width),
        )
        self.history_scroll_canvas.pack(side="left", fill="both", expand=True)
        history_scrollbar.pack(side="right", fill="y")
        device_picker = tk.Frame(self.history_body, bg=self.c["window"])
        device_picker.pack(fill="x", pady=(0, 10))
        self._label(device_picker, "DEVICES", size=8, color=self.c["muted"],
                    bg=self.c["window"], bold=True).pack(anchor="w", pady=(0, 6))
        # Keep live devices visually separate from devices that only have
        # historical data. Offline devices remain selectable.
        self.history_device_switcher = tk.Frame(device_picker, bg=self.c["window"])
        self.history_device_switcher.pack(fill="x")
        # Every device tile is a child of this one stable parent. Group headings
        # are grid rows, not separate widget parents, so a Connected/Offline
        # transition never destroys and recreates the device icon.
        self._history_device_sections = {}
        self._history_device_section_titles = {}
        self._history_device_group_empty_labels = {}
        self._history_device_group_order = ("laptop", "connected", "offline")
        # Keep the useful live groups open, but tuck historical/offline devices
        # away by default so the selector does not dominate the history page.
        self._history_device_collapsed = {"laptop": False, "connected": False, "offline": True}
        for group_key, heading, empty_text in (
            ("laptop", "THIS LAPTOP", "No readings yet"),
            ("connected", "CONNECTED", "No connected devices"),
            ("offline", "OFFLINE", "No offline devices"),
        ):
            section_title = self._label(
                self.history_device_switcher, heading, size=8, color=self.c["muted"],
                bg=self.c["window"], bold=True, cursor="hand2",
            )
            section_title.bind(
                "<Button-1>", lambda _event, key=group_key: self._toggle_history_device_group(key)
            )
            empty_label = self._label(
                self.history_device_switcher, empty_text, size=8, color=self.c["subtle"],
                bg=self.c["window"],
            )
            self._history_device_sections[group_key] = (self.history_device_switcher, self.history_device_switcher)
            self._history_device_section_titles[group_key] = section_title
            self._history_device_group_empty_labels[group_key] = empty_label
        self.history_device_switcher.bind(
            "<Configure>", lambda _event: self._layout_history_device_switcher(), add="+"
        )
        self._history_device_buttons = {}
        self._history_device_widget_signatures = {}
        self._history_device_layout_signature = None
        self._history_device_columns = None
        self._history_device_models = {}
        self._history_device_order = []
        self._history_device_groups = {"laptop": [], "connected": [], "offline": []}
        self._history_device_empty = self._label(
            device_picker, "No devices yet",
            size=8, color=self.c["subtle"], bg=self.c["window"],
        )
        self._history_device_empty.pack(anchor="w", pady=(2, 6))
        controls = tk.Frame(self.history_body, bg=self.c["window"])
        controls.pack(fill="x", pady=(0, 12))
        self.history_24_button = self._button(controls, "24 hours", lambda: self.set_history_period(24), active=True)
        self.history_7_button = self._button(controls, "7 days", lambda: self.set_history_period(168))
        self.history_30_button = self._button(controls, "30 days", lambda: self.set_history_period(720))
        self.history_year_button = self._button(controls, "1 year", lambda: self.set_history_period(8760))
        self.history_period_buttons = {
            24: self.history_24_button, 168: self.history_7_button,
            720: self.history_30_button, 8760: self.history_year_button,
        }
        self.history_zoom_out_button = self._button(controls, "−", lambda: self._history_step_zoom(-1))
        self.history_zoom_label = self._label(controls, "1×", size=8, color=self.c["muted"], bg=self.c["window"])
        self.history_zoom_in_button = self._button(controls, "+", lambda: self._history_step_zoom(1))
        self.history_zoom_reset_button = self._button(
            controls, "Reset zoom", self.reset_history_zoom,
        )
        self.export_button = self._button(controls, "Export CSV", self.export_history)
        self._history_toolbar_items = (
            self.history_24_button, self.history_7_button, self.history_30_button,
            self.history_year_button, self.history_zoom_out_button, self.history_zoom_label,
            self.history_zoom_in_button, self.history_zoom_reset_button, self.export_button,
        )
        controls.bind("<Configure>", self._reflow_history_toolbar, add="+")
        # Apply the constructor's 1x zoom index as soon as all controls exist.
        self._sync_history_zoom_controls()
        self._reflow_history_toolbar()

        # Keep connection context visible on the history screen. Users should
        # not have to switch pages just to check how a peripheral is connected.
        overview = self._card(self.history_body, padding=12)
        overview.pack(fill="x", pady=(0, 12))
        overview_top = tk.Frame(overview, bg=self.c["card"])
        overview_top.pack(fill="x")
        level_block = tk.Frame(overview_top, bg=self.c["card"])
        level_block.pack(side="left", padx=(0, 18), anchor="center")
        self.history_overview_level = self._label(
            level_block, "—", size=20, bold=True, color=self.c["muted"], bg=self.c["card"],
        )
        self.history_overview_level.pack(anchor="w")
        self.history_overview_level_note = self._label(
            level_block, "Latest reading", size=7, color=self.c["subtle"], bg=self.c["card"],
        )
        self.history_overview_level_note.pack(anchor="w", pady=(1, 0))
        overview_identity = tk.Frame(overview_top, bg=self.c["card"])
        overview_identity.pack(side="left", fill="x", expand=True)
        self.history_overview_name = self._label(
            overview_identity, "Select a device", size=12, bold=True, bg=self.c["card"],
        )
        self.history_overview_name.pack(anchor="w", fill="x")
        self.history_overview_connection = self._label(
            overview_identity, "Connection: —    Transport: —", size=9, color=self.c["muted"],
            bg=self.c["card"], anchor="w", justify="left", wraplength=900,
        )
        self.history_overview_connection.pack(fill="x", anchor="w", pady=(3, 0))
        self.history_overview_status = tk.Label(
            overview_top, text="—", bg=self.c["surface"], fg=self.c["muted"],
            padx=10, pady=4, font=(self.font_family, 8, "bold"),
        )
        self.history_overview_status.pack(side="right", padx=(10, 0), anchor="n")
        overview.bind("<Configure>", lambda event: self.history_overview_connection.configure(
            wraplength=max(110, event.width - 190)
        ), add="+")

        stats = tk.Frame(self.history_body, bg=self.c["window"])
        stats.pack(fill="x", pady=(0, 12))
        self.history_metrics_frame = stats
        self.history_stat_labels = {}
        self.history_stat_title_labels = {}
        self.history_metric_cards = []
        self._history_metric_layout_signature = None
        stats.bind("<Configure>", self._reflow_history_metrics, add="+")
        for key, title, color in (
            ("change", "Change", self.c["text"]),
            ("range", "Recorded range", self.c["blue"]),
            ("drain", "Drain rate", self.c["amber"]),
            ("runtime", "Estimated time remaining", self.c["success"]),
        ):
            card, label = self._metric_card(stats, title, "—", color)
            self.history_metric_cards.append(card)
            self.history_stat_labels[key] = label
            self.history_stat_title_labels[key] = card._pbm_metric_title_label
        self._reflow_history_metrics()

        chart_card = self._card(self.history_body, padding=12)
        chart_card.pack(fill="both", expand=True)
        chart_header = tk.Frame(chart_card, bg=self.c["card"])
        chart_header.pack(fill="x", pady=(0, 8))
        self._label(chart_header, "BATTERY LEVEL", size=9, bold=True, bg=self.c["card"]).pack(side="left")
        self.history_data_coverage_note = self._label(chart_header, "", size=8, color=self.c["muted"], bg=self.c["card"])
        self.history_data_coverage_note.pack(side="left", padx=(12, 0))
        self.history_chart_expand_button = self._button(
            chart_header, "Expand", self._toggle_history_chart_expansion,
        )
        self.history_chart_expand_button.pack(side="right", padx=(8, 0))
        self.history_last_charge = self._label(chart_header, "Last charge: —", size=8,
                                               color=self.c["muted"], bg=self.c["card"])
        self.history_last_charge.pack(side="right")
        self.history_chart = tk.Canvas(chart_card, height=400, bg=self.c["card"],
                                       highlightthickness=0, bd=0)
        self.history_chart.pack(fill="both", expand=True)
        self.history_chart.bind("<Configure>", lambda _event: self._queue_history_chart_draw())
        self.history_chart.bind("<Shift-MouseWheel>", self._history_shift_wheel, add="+")
        self.history_timeline_scrollbar = ttk.Scrollbar(
            chart_card, orient="horizontal", command=self._history_scrollbar_command,
            style="PBM.Horizontal.TScrollbar",
        )
        self.history_timeline_scrollbar.pack(fill="x", pady=(5, 0))
        self.history_empty_label = None
        # Runtime is shown as a compact metric; no extra explanatory text is needed.

    def _build_device_details_page(self):
        """Build a scrollable, responsive detail/history page for one device."""
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["device_details"] = page

        host = tk.Frame(page, bg=self.c["window"])
        host.pack(fill="both", expand=True)
        self.detail_canvas_scroller = tk.Canvas(
            host, bg=self.c["window"], bd=0, highlightthickness=0,
        )
        detail_scrollbar = ttk.Scrollbar(
            host, orient="vertical", command=self.detail_canvas_scroller.yview,
            style="PBM.Vertical.TScrollbar",
        )
        self.detail_body = tk.Frame(self.detail_canvas_scroller, bg=self.c["window"])

        def on_detail_body_configure(_event=None):
            self.detail_canvas_scroller.configure(
                scrollregion=self.detail_canvas_scroller.bbox("all")
            )
            self._reflow_detail_metrics()

        self.detail_body.bind("<Configure>", on_detail_body_configure, add="+")
        self.detail_canvas_window = self.detail_canvas_scroller.create_window(
            (0, 0), window=self.detail_body, anchor="nw",
        )
        self.detail_canvas_scroller.configure(yscrollcommand=detail_scrollbar.set)
        self.detail_canvas_scroller.bind(
            "<Configure>",
            lambda event: (
                self.detail_canvas_scroller.itemconfigure(self.detail_canvas_window, width=event.width),
                self._reflow_detail_metrics(),
            ),
        )
        self.detail_canvas_scroller.pack(side="left", fill="both", expand=True)
        detail_scrollbar.pack(side="right", fill="y")

        top = tk.Frame(self.detail_body, bg=self.c["window"])
        top.pack(fill="x", pady=(0, 12))
        self._button(top, "←  All devices", lambda: self.show_page("devices")).pack(side="left")
        self.detail_live_badge = self._label(
            top, "DEVICE DETAILS", size=8, bold=True, color=self.c["accent"], bg=self.c["window"]
        )
        self.detail_live_badge.pack(side="right")

        hero = self._card(self.detail_body, padding=18)
        hero.pack(fill="x", pady=(0, 12))
        hero_top = tk.Frame(hero, bg=self.c["card"])
        hero_top.pack(fill="x")
        self.detail_glyph = tk.Canvas(
            hero_top, width=62, height=62, bg=self.c["accent_dim"],
            highlightthickness=0, bd=0,
        )
        self.detail_glyph.pack(side="left", padx=(0, 14))
        title_block = tk.Frame(hero_top, bg=self.c["card"])
        title_block.pack(side="left", fill="x", expand=True)
        self.detail_name = self._label(title_block, "Device", size=17, bold=True, bg=self.c["card"])
        self.detail_name.pack(anchor="w")
        self.detail_kind = self._label(title_block, "Peripheral", size=9, color=self.c["muted"], bg=self.c["card"])
        self.detail_kind.pack(anchor="w", pady=(3, 0))
        self.detail_status = tk.Label(
            hero_top, text="Unknown", bg=self.c["surface"], fg=self.c["muted"],
            padx=10, pady=5, font=(self.font_family, 9, "bold"),
        )
        self.detail_status.pack(side="right", anchor="n")

        hero_bottom = tk.Frame(hero, bg=self.c["card"])
        hero_bottom.pack(fill="x", pady=(18, 0))
        self.detail_battery_canvas = tk.Canvas(
            hero_bottom, width=112, height=112, bg=self.c["card"], highlightthickness=0,
        )
        self.detail_battery_canvas.pack(side="left", padx=(0, 16))
        info = tk.Frame(hero_bottom, bg=self.c["card"])
        info.pack(side="left", fill="both", expand=True)
        self.detail_battery_heading = self._label(info, "Battery unavailable", size=13, bold=True, bg=self.c["card"])
        self.detail_battery_heading.pack(anchor="w", pady=(10, 4))
        self.detail_connection = self._label(info, "Connection: Unknown", size=9, color=self.c["muted"], bg=self.c["card"], justify="left")
        self.detail_connection.pack(anchor="w", pady=2)
        self.detail_transport = self._label(info, "Transport: Unknown", size=9, color=self.c["muted"], bg=self.c["card"], justify="left")
        self.detail_transport.pack(anchor="w", pady=2)
        self.detail_updated = self._label(info, "Last reading: —", size=9, color=self.c["subtle"], bg=self.c["card"], justify="left")
        self.detail_updated.pack(anchor="w", pady=2)
        self.detail_source = self._label(info, "Battery source: —", size=8, color=self.c["subtle"], bg=self.c["card"], justify="left")
        self.detail_source.pack(anchor="w", pady=2)
        self.detail_metadata = self._label(info, "", size=8, color=self.c["subtle"], bg=self.c["card"], justify="left")
        self.detail_metadata.pack(anchor="w", pady=(4, 0))
        info.bind("<Configure>", lambda event: [
            widget.configure(wraplength=max(120, event.width - 8))
            for widget in (self.detail_battery_heading, self.detail_connection,
                           self.detail_transport, self.detail_updated, self.detail_source, self.detail_metadata)
        ], add="+")

        stats = tk.Frame(self.detail_body, bg=self.c["window"])
        stats.pack(fill="x", pady=(0, 12))
        self.detail_metric_parent = stats
        self.detail_metric_cards = []
        self.detail_stat_labels = {}
        self.detail_stat_title_labels = {}
        for column, (key, title, color) in enumerate((
            ("change", "24h change", self.c["accent"]),
            ("range", "Recorded range", self.c["blue"]),
            ("drain", "Drain rate", self.c["amber"]),
            ("runtime", "Estimated time remaining", self.c["success"]),
        )):
            card, value = self._metric_card(stats, title, "—", color)
            self.detail_metric_cards.append(card)
            self.detail_stat_labels[key] = value
            self.detail_stat_title_labels[key] = card._pbm_metric_title_label
        self._reflow_detail_metrics()
        self.detail_estimate_note = self._label(
            self.detail_body,
            "Approximate · based on recent discharge.",
            size=8, color=self.c["subtle"], bg=self.c["window"],
        )
        self.detail_estimate_note.pack_forget()

        chart_card = self._card(self.detail_body, padding=14)
        chart_card.pack(fill="x", pady=(0, 8))
        chart_header = tk.Frame(chart_card, bg=self.c["card"])
        chart_header.pack(fill="x", pady=(0, 10))
        self._label(chart_header, "BATTERY HISTORY", size=9, bold=True, bg=self.c["card"]).pack(side="left")
        self.detail_last_charge = self._label(
            chart_header, "Last charge: —", size=8, color=self.c["muted"], bg=self.c["card"]
        )
        self.detail_chart_expand_button = self._button(
            chart_header, "Expand", self._toggle_detail_chart_expansion,
        )
        self.detail_chart_expand_button.pack(side="right", padx=(8, 0))
        self.detail_last_charge.pack(side="right")
        controls = tk.Frame(chart_card, bg=self.c["card"])
        controls.pack(fill="x", pady=(0, 8))
        self.detail_24_button = self._button(controls, "24 hours", lambda: self.set_detail_period(24), active=True)
        self.detail_24_button.pack(side="left")
        self.detail_7_button = self._button(controls, "7 days", lambda: self.set_detail_period(168))
        self.detail_7_button.pack(side="left", padx=(6, 0))
        self.detail_zoom_out_button = self._button(
            controls, "−", lambda: self._step_detail_zoom(-1),
        )
        self.detail_zoom_out_button.pack(side="left", padx=(12, 3))
        self.detail_zoom_label = self._label(controls, "1×", size=8, color=self.c["muted"], bg=self.c["card"])
        self.detail_zoom_label.pack(side="left", padx=3)
        self.detail_zoom_in_button = self._button(
            controls, "+", lambda: self._step_detail_zoom(1),
        )
        self.detail_zoom_in_button.pack(side="left", padx=3)
        self.detail_zoom_reset_button = self._button(
            controls, "Reset", lambda: self.set_detail_zoom(1.0, reset_position=True),
        )
        self.detail_zoom_reset_button.pack(side="left", padx=3)
        self.detail_export_button = self._button(controls, "⇩  Export CSV", self.export_detail_history)
        self.detail_export_button.pack(side="right")
        self.detail_chart = tk.Canvas(
            chart_card, height=220, bg=self.c["card"], highlightthickness=0, bd=0,
        )
        self.detail_chart.pack(fill="x", expand=False)
        self.detail_chart.bind("<Configure>", lambda _event: self._queue_detail_chart_draw())
        self.detail_chart.bind("<Shift-MouseWheel>", self._detail_shift_wheel, add="+")
        self.detail_timeline_scrollbar = ttk.Scrollbar(
            chart_card, orient="horizontal", command=self._detail_scrollbar_command,
            style="PBM.Horizontal.TScrollbar",
        )
        self.detail_timeline_scrollbar.pack(fill="x", pady=(4, 0))

    def _reflow_detail_metrics(self):
        if not getattr(self, "detail_metric_cards", None):
            return
        width = max(0, self.detail_body.winfo_width())
        rate_visible = getattr(self, "_detail_rate_metrics_visible", True)
        visible_count = len(self.detail_metric_cards) if rate_visible else min(2, len(self.detail_metric_cards))
        columns = (4 if width >= 700 else 2 if width >= 480 else 1) if rate_visible else min(2, visible_count)
        for column in range(4):
            self.detail_metric_parent.grid_columnconfigure(
                column, weight=1 if column < columns else 0,
                uniform="detail_metrics" if column < columns else "",
            )
        for index, card in enumerate(self.detail_metric_cards):
            if index >= 2 and not rate_visible:
                card.grid_remove()
                continue
            card.grid_configure(
                row=index // columns, column=index % columns, sticky="ew",
                padx=(0 if index % columns == 0 else 5, 0 if index % columns == columns - 1 else 5),
                pady=(0, 8 if columns < 4 and index < len(self.detail_metric_cards) - columns else 0),
            )

    def _build_settings_page(self):
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["settings"] = page
        self._settings_dirty = False
        self._settings_tracking_suspended = False
        self._reset_all_pending = False
        self._settings_sections = {}
        self._settings_categories = {}

        # The shared page title above the page host supplies the heading on
        # every page. Do not add a second, oversized Settings-only icon/title.
        # Category tabs mirror the reference design and keep the settings area
        # organized without forcing users to scroll through unrelated controls.
        tab_bar = tk.Frame(page, bg=self.c["window"])
        tab_bar.pack(fill="x", pady=(0, 12))
        self.settings_tab_buttons = {}
        for key, title, glyph in (
            ("Appearance", "Appearance", "◉"),
            ("Devices", "Devices", "⌨"),
            ("Notifications", "Notifications", "♧"),
            ("Advanced", "Advanced", "⚙"),
        ):
            button = tk.Button(
                tab_bar, text=f"{glyph}  {title}", relief="flat", bd=0,
                bg=self.c["surface"], fg=self.c["muted"], activebackground=self.c["card_hover"],
                activeforeground=self.c["text"], padx=14, pady=10, cursor="hand2",
                font=(self.font_family, 9, "bold"),
                command=lambda category=key: self._set_settings_category(category),
            )
            self.settings_tab_buttons[key] = button
        self.settings_tab_bar = tab_bar
        tab_bar.bind("<Configure>", self._reflow_settings_tabs, add="+")

        # The primary column scrolls independently; the preview remains fixed
        # at the right on wide windows, matching the user's reference screen.
        settings_layout = tk.Frame(page, bg=self.c["window"])
        settings_layout.pack(fill="both", expand=True)
        settings_host = tk.Frame(settings_layout, bg=self.c["window"])
        self.settings_host = settings_host
        settings_host.pack(side="left", fill="both", expand=True)
        self.settings_canvas = tk.Canvas(
            settings_host, bg=self.c["window"], bd=0, highlightthickness=0,
        )
        settings_scrollbar = ttk.Scrollbar(
            settings_host, orient="vertical", command=self.settings_canvas.yview,
            style="PBM.Vertical.TScrollbar",
        )
        self.settings_body = tk.Frame(self.settings_canvas, bg=self.c["window"])
        self.settings_body.bind("<Configure>", self._queue_settings_scrollregion, add="+")
        self.settings_canvas_window = self.settings_canvas.create_window(
            (0, 0), window=self.settings_body, anchor="nw",
        )
        self.settings_canvas.configure(yscrollcommand=settings_scrollbar.set)
        self.settings_canvas.bind(
            "<Configure>",
            lambda event: self.settings_canvas.itemconfigure(self.settings_canvas_window, width=event.width),
        )
        self.settings_canvas.pack(side="left", fill="both", expand=True)
        settings_scrollbar.pack(side="right", fill="y")

        self.settings_preview = tk.Frame(
            settings_layout, bg=self.c["card"], width=360,
            highlightbackground=self.c["border"], highlightthickness=1,
            padx=15, pady=15,
        )
        self.settings_preview.pack_propagate(False)
        self._build_settings_preview(self.settings_preview)
        settings_layout.bind("<Configure>", self._reflow_settings_preview, add="+")

        # Appearance — theme, typography, icon sizing and accent color.
        theme_card = self._card(self.settings_body, padding=16)
        self._settings_sections["theme"] = theme_card
        self._label(theme_card, "Theme Mode", size=15, bold=True, bg=self.c["card"]).pack(anchor="w")
        self.theme_var = tk.StringVar(value=self.app.settings.theme)
        theme_content = tk.Frame(theme_card, bg=self.c["card"])
        theme_content.pack(fill="x")
        theme_choices = tk.Frame(theme_content, bg=self.c["card"])
        theme_choices.pack(side="left", fill="y", expand=True, padx=(0, 10))
        self.theme_choice_buttons = {}
        for value, title, note in (
            ("dark", "Dark Theme", "A sleek, modern dark interface"),
            ("light", "Light Theme", "A clean, bright interface"),
            ("system", "System Theme", "Follow Windows appearance"),
        ):
            choice = tk.Radiobutton(
                theme_choices, text=f"○  {title}\n    {note}", value=value,
                variable=self.theme_var, indicatoron=False, anchor="w", justify="left",
                bg=self.c["surface"], fg=self.c["text"], selectcolor=self.c["accent_dim"],
                activebackground=self.c["card_hover"], activeforeground=self.c["text"],
                padx=12, pady=9, relief="flat", bd=0,
                highlightthickness=1, highlightbackground=self.c["border"],
                highlightcolor=self.c["accent"],
                font=(self.font_family, 9, "bold"), cursor="hand2",
                command=self._theme_selection_changed,
            )
            choice.pack(fill="x", pady=(0, 4))
            self.theme_choice_buttons[value] = choice
        self._refresh_theme_choice_buttons()
        app_preview = tk.Frame(
            theme_content, bg=self.c["surface"], padx=6, pady=6,
            highlightbackground=self.c["border"], highlightthickness=1,
        )
        app_preview.pack(side="right", fill="both", expand=True)

        def reflow_theme_content(event=None):
            width = int(event.width if event is not None else theme_content.winfo_width())
            layout = "stacked" if width < 700 else "side"
            if layout == getattr(self, "_theme_content_layout", None):
                return
            theme_choices.pack_forget()
            app_preview.pack_forget()
            if layout == "stacked":
                theme_choices.pack(side="top", fill="x", expand=False)
                app_preview.pack(side="top", fill="x", expand=False, pady=(8, 0))
            else:
                theme_choices.pack(side="left", fill="y", expand=True, padx=(0, 10))
                app_preview.pack(side="right", fill="both", expand=True)
            self._theme_content_layout = layout

        theme_content.bind("<Configure>", reflow_theme_content, add="+")
        self._label(app_preview, "APP LAYOUT PREVIEW", size=7, bold=True,
                    color=self.c["muted"], bg=self.c["surface"]).pack(anchor="w", pady=(0, 5))
        self.settings_layout_preview = tk.Canvas(
            app_preview, height=190, bg=self.c["surface"], bd=0, highlightthickness=0,
        )
        self.settings_layout_preview.pack(fill="both", expand=True)
        self.settings_layout_preview.bind("<Configure>", lambda _event: self._queue_settings_preview_redraw())

        sizing = self._card(self.settings_body, padding=16)
        self._settings_sections["sizing"] = sizing
        self._label(sizing, "Font & Icon Size", size=14, bold=True, bg=self.c["card"]).pack(anchor="w")
        size_row = tk.Frame(sizing, bg=self.c["card"])
        size_row.pack(fill="x")
        self.ui_font_size_var = tk.IntVar(value=self.app.settings.font_size)
        self.ui_icon_size_var = tk.IntVar(value=self.app.settings.icon_size)
        self._label(size_row, "Interface Font Size", size=9, color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        ttk.Combobox(size_row, textvariable=self.ui_font_size_var,
                     values=(8, 9, 10, 11, 12, 14, 16, 18, 20, 22, 24),
                     state="readonly", width=8, style="PBM.TCombobox").pack(side="left", padx=(8, 20))
        self._label(size_row, "Icon Detail Size", size=9, color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        ttk.Combobox(size_row, textvariable=self.ui_icon_size_var,
                     values=(48, 64, 72, 80, 96, 112, 128),
                     state="readonly", width=8, style="PBM.TCombobox").pack(side="left", padx=(8, 0))
        self._button(size_row, "Reset to Default", self._reset_sizing_values).pack(side="right")

        accent_card = self._card(self.settings_body, padding=16)
        self._settings_sections["accent"] = accent_card
        # Keep the accent palette in a compact horizontal card so the full
        # Appearance tab fits at the reference 1614x975 workspace size.
        accent_row = tk.Frame(accent_card, bg=self.c["card"])
        accent_row.pack(fill="x")
        accent_copy = tk.Frame(accent_row, bg=self.c["card"])
        accent_copy.pack(side="left", fill="x", expand=True)
        self._label(accent_copy, "Color Accent", size=14, bold=True, bg=self.c["card"]).pack(anchor="w")
        self.accent_color_var = tk.StringVar(value=getattr(self.app.settings, "accent_color", "#9565F7"))
        accent_chips = tk.Frame(accent_row, bg=self.c["card"])
        accent_chips.pack(side="right")
        self.accent_choice_buttons = {}
        for color in ("#9565F7", "#4F8CFF", "#18B6C5", "#61C96B", "#F0A33B", "#E65360", "#E34FA5", "#B9B5D7"):
            chip = tk.Canvas(
                accent_chips, width=34, height=34, bg=self.c["card"],
                highlightthickness=0, bd=0, cursor="hand2",
            )
            chip.pack(side="left", padx=(0, 5))
            chip.bind("<Button-1>", lambda _event, selected=color: self._select_accent(selected))
            self.accent_choice_buttons[color] = chip
        self._refresh_accent_chips()

        # Layout & display controls shown on the Appearance tab, matching the supplied reference.
        layout_card = self._card(self.settings_body, padding=16)
        self._settings_sections["layout"] = layout_card
        layout_row = tk.Frame(layout_card, bg=self.c["card"])
        layout_row.pack(fill="x")
        layout_copy = tk.Frame(layout_row, bg=self.c["card"])
        layout_copy.pack(side="left", fill="x", expand=True)
        self._label(layout_copy, "Layout & Display", size=14, bold=True, bg=self.c["card"]).pack(anchor="w")
        layout_controls = tk.Frame(layout_row, bg=self.c["card"])
        layout_controls.pack(side="right", padx=(12, 0))
        self.layout_controls = layout_controls
        self.settings_mode_var = tk.StringVar(value=self.app.settings.tray_display_mode)
        tray_mode_row = tk.Frame(layout_controls, bg=self.c["card"])
        tray_mode_row.pack(fill="x", pady=(0, 4))
        self._label(
            tray_mode_row, "Tray icon mode", size=9, color=self.c["muted"],
            bg=self.c["card"],
        ).pack(side="left", padx=(0, 8))
        self.settings_mode_box = ttk.Combobox(
            tray_mode_row, textvariable=self.settings_mode_var,
            values=("individual", "combined"), state="readonly", width=13,
            style="PBM.TCombobox",
        )
        self.settings_mode_box.pack(side="right")
        self.show_device_names_var = tk.BooleanVar(value=self.app.settings.show_device_names_in_tray)
        self.show_detailed_tooltips_var = tk.BooleanVar(value=self.app.settings.show_detailed_tooltips)
        for text, variable in (
            ("Show device names in tray icons", self.show_device_names_var),
            ("Show detailed tooltips", self.show_detailed_tooltips_var),
        ):
            self._checkbox(
                layout_controls, text=text, variable=variable,
                bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
                activebackground=self.c["card"], activeforeground=self.c["text"],
                font=(self.font_family, 9), anchor="w",
                command=lambda: self._set_settings_dirty(True),
            ).pack(anchor="w", pady=1)

        # Device preferences and offline-device visibility.
        device_management = self._card(self.settings_body, padding=16)
        self._settings_sections["devices"] = device_management
        self._label(device_management, "Device Preferences", size=14, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        self._label(
            device_management,
            "Choose independently whether each device appears in the Dashboard, tray, both or neither. "
            "Monitoring, history and alerts continue when a device is hidden from either view.",
            size=8, color=self.c["muted"], bg=self.c["card"], wraplength=760, justify="left",
        ).pack(anchor="w", pady=(3, 10))
        self.device_preferences_controls = tk.Frame(device_management, bg=self.c["card"])
        self.device_preferences_controls.pack(fill="x", pady=(0, 10))
        self.show_wired_var = tk.BooleanVar(value=self.app.settings.show_wired_devices)
        self._checkbox(
            self.device_preferences_controls, text="Show wired-only devices", variable=self.show_wired_var,
            bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
            activebackground=self.c["card"], activeforeground=self.c["text"],
            font=(self.font_family, 9),
        ).pack(side="left", padx=(0, 20))
        self.settings_offline_var = tk.BooleanVar(value=self.app.settings.show_offline_devices)
        self.settings_offline_checkbox = self._checkbox(
            self.device_preferences_controls,
            text="Show offline devices in Dashboard and tray panel",
            variable=self.settings_offline_var, bg=self.c["card"], fg=self.c["text"],
            selectcolor=self.c["surface"], activebackground=self.c["card"],
            activeforeground=self.c["text"], font=(self.font_family, 9),
        )
        self.settings_offline_checkbox.pack(side="left")
        self.device_preferences_rows = tk.Frame(device_management, bg=self.c["card"])
        self.device_preferences_rows.pack(fill="x")
        self.device_preferences_footer = tk.Frame(device_management, bg=self.c["card"])
        self.device_preferences_footer.pack(fill="x", pady=(12, 0))
        self._button(self.device_preferences_footer, "Reset device defaults",
                     self.reset_device_preferences).pack(side="right")

        # Notifications are configured directly on this Settings page. There is
        # no second dialog or duplicate notification-settings surface.
        notifications = self._card(self.settings_body, padding=16)
        self._settings_sections["notifications"] = notifications
        self._label(notifications, "Notifications", size=14, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        self.settings_notifications_var = tk.BooleanVar(value=self.app.settings.notifications_enabled)
        self._checkbox(
            notifications, text="Enable Windows notifications",
            variable=self.settings_notifications_var,
            bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
            activebackground=self.c["card"], activeforeground=self.c["text"],
            font=(self.font_family, 9, "bold"), anchor="w",
        ).pack(anchor="w", pady=(0, 10))

        global_rules = tk.Frame(notifications, bg=self.c["card"])
        global_rules.pack(fill="x", pady=(0, 10))
        self.notification_threshold_var = tk.IntVar(value=self.app.settings.low_battery_threshold)
        self.notification_cooldown_var = tk.IntVar(value=self.app.settings.notification_cooldown_minutes)
        self.notification_charging_var = tk.BooleanVar(value=self.app.settings.charging_started_notifications)
        self.notification_full_var = tk.BooleanVar(value=self.app.settings.fully_charged_notifications)

        threshold_row = tk.Frame(global_rules, bg=self.c["card"])
        threshold_row.pack(fill="x", pady=3)
        self._label(threshold_row, "Low-battery alert at", size=9, color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        ttk.Spinbox(threshold_row, from_=1, to=100, width=6,
                    textvariable=self.notification_threshold_var,
                    style="PBM.TSpinbox").pack(side="left", padx=(9, 4))
        self._label(threshold_row, "%", size=9, color=self.c["muted"], bg=self.c["card"]).pack(side="left")

        cooldown_row = tk.Frame(global_rules, bg=self.c["card"])
        cooldown_row.pack(fill="x", pady=3)
        self._label(cooldown_row, "Repeat low-battery alerts every", size=9,
                    color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        ttk.Spinbox(cooldown_row, from_=0, to=1440, width=6,
                    textvariable=self.notification_cooldown_var,
                    style="PBM.TSpinbox").pack(side="left", padx=(9, 4))
        self._label(cooldown_row, "minutes (0 = once per low-battery episode)", size=8,
                    color=self.c["muted"], bg=self.c["card"]).pack(side="left")

        event_row = tk.Frame(global_rules, bg=self.c["card"])
        event_row.pack(fill="x", pady=(7, 0))
        for title, variable in (
            ("Charging started", self.notification_charging_var),
            ("Fully charged", self.notification_full_var),
        ):
            self._checkbox(
                event_row, text=title, variable=variable,
                bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
                activebackground=self.c["card"], activeforeground=self.c["text"],
                font=(self.font_family, 9),
            ).pack(side="left", padx=(0, 18))

        separator = tk.Frame(notifications, bg=self.c["border"], height=1)
        separator.pack(fill="x", pady=(2, 10))
        self._label(notifications, "Per-device overrides", size=10, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        self.notification_device_rows = tk.Frame(notifications, bg=self.c["card"])
        self.notification_device_rows.pack(fill="x")
        self._notification_device_vars = {}
        self._refresh_notification_settings_rows(force=True)

        # Advanced and data retention controls.
        retention = self._card(self.settings_body, padding=16)
        self._settings_sections["history"] = retention
        self._label(retention, "History & Data", size=14, bold=True, bg=self.c["card"]).pack(anchor="w")
        retention_row = tk.Frame(retention, bg=self.c["card"])
        retention_row.pack(fill="x")
        self.history_forever_var = tk.BooleanVar(value=self.app.settings.history_retention_days is None)
        self.history_days_var = tk.IntVar(value=self.app.settings.history_retention_days or 30)
        self.history_days_spin = ttk.Spinbox(
            retention_row, from_=1, to=36500, width=9, textvariable=self.history_days_var,
            style="PBM.TSpinbox",
        )
        self.history_days_spin.pack(side="left")
        self._label(retention_row, "days", size=9, color=self.c["muted"],
                    bg=self.c["card"]).pack(side="left", padx=(7, 18))
        self._checkbox(
            retention_row, text="Keep history indefinitely", variable=self.history_forever_var,
            bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
            activebackground=self.c["card"], activeforeground=self.c["text"],
            command=self._toggle_history_days,
        ).pack(side="left")

        advanced = self._card(self.settings_body, padding=16)
        self._settings_sections["advanced"] = advanced
        self._label(advanced, "Window & Device Behaviour", size=14, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        stale_row = tk.Frame(advanced, bg=self.c["card"])
        stale_row.pack(fill="x", pady=(0, 10))
        self.stale_minutes_var = tk.IntVar(value=self.app.settings.stale_retention_minutes)
        ttk.Label(stale_row, text="Offline device display (minutes)").pack(side="left")
        ttk.Spinbox(stale_row, from_=0, to=1440, width=8, textvariable=self.stale_minutes_var,
                    style="PBM.TSpinbox").pack(side="right")

        laptop_target_row = tk.Frame(advanced, bg=self.c["card"])
        laptop_target_row.pack(fill="x", pady=(0, 8))
        target_copy = tk.Frame(laptop_target_row, bg=self.c["card"])
        target_copy.pack(side="left", fill="x", expand=True)
        self._label(target_copy, "Laptop charging target", size=9, color=self.c["text"],
                    bg=self.c["card"], bold=True).pack(anchor="w")
        self._label(target_copy,
                    "Auto learns a repeatable limit from this laptop's history. Peripheral targets are unaffected.",
                    size=8, color=self.c["muted"], bg=self.c["card"], wraplength=560,
                    justify="left").pack(anchor="w", pady=(2, 0))
        configured_target = getattr(self.app.settings, "system_battery_charge_target_percent", None)
        self.laptop_charge_target_var = tk.StringVar(
            value="Auto" if configured_target is None else f"{configured_target}%"
        )
        self.laptop_charge_target_box = ttk.Combobox(
            laptop_target_row, textvariable=self.laptop_charge_target_var,
            values=("Auto",) + tuple(f"{value}%" for value in range(50, 101, 5)),
            state="readonly", width=9, style="PBM.TCombobox",
        )
        self.laptop_charge_target_box.pack(side="right", padx=(12, 0))

        self.startup_var = tk.BooleanVar(value=self.app.settings.start_with_windows)
        self._checkbox(
            advanced, text="Start Peripheral Battery Manager when Windows starts",
            variable=self.startup_var, bg=self.c["card"], fg=self.c["text"],
            selectcolor=self.c["surface"], activebackground=self.c["card"],
            activeforeground=self.c["text"], font=(self.font_family, 9),
        ).pack(anchor="w")

        usage = self._card(self.settings_body, padding=16)
        self._settings_sections["usage"] = usage
        self._label(usage, "Usage Insights", size=14, bold=True, bg=self.c["card"]).pack(anchor="w")
        self.usage_tracking_var = tk.BooleanVar(
            value=bool(getattr(self.app.settings, "usage_tracking_enabled", True))
        )
        self._checkbox(
            usage, text="Enable local usage tracking", variable=self.usage_tracking_var,
            bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
            activebackground=self.c["card"], activeforeground=self.c["text"],
            font=(self.font_family, 9, "bold"),
        ).pack(anchor="w", pady=(5, 8))
        idle_row = tk.Frame(usage, bg=self.c["card"])
        idle_row.pack(fill="x")
        self._label(idle_row, "Consider idle after", size=9, color=self.c["muted"], bg=self.c["card"]).pack(side="left")
        self.usage_idle_minutes_var = tk.IntVar(
            value=int(getattr(self.app.settings, "usage_idle_minutes", 5) or 5)
        )
        ttk.Spinbox(
            idle_row, from_=1, to=60, width=6, textvariable=self.usage_idle_minutes_var,
            style="PBM.TSpinbox",
        ).pack(side="left", padx=(9, 5))
        self._label(idle_row, "minutes without keyboard/mouse input or recognized media playback",
                    size=8, color=self.c["muted"], bg=self.c["card"]).pack(side="left")

        privacy = self._card(self.settings_body, padding=16)
        self._settings_sections["privacy"] = privacy
        self._label(privacy, "Privacy & Local Storage", size=14, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        self._label(privacy, "All data stays on this PC.", size=9,
                    color=self.c["muted"], bg=self.c["card"]).pack(anchor="w", pady=(3, 0))

        self._settings_categories = {
            "Appearance": ["theme", "sizing", "accent", "layout"],
            "Devices": ["devices"],
            "Notifications": ["notifications"],
            "Advanced": ["history", "advanced", "usage", "privacy"],
        }

        # Fixed bottom action bar mirrors the reference: both actions are wide,
        # with Save All as the primary violet action and Reset as the outline action.
        footer = tk.Frame(page, bg=self.c["window"], pady=10)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        footer_status = tk.Frame(footer, bg=self.c["window"])
        footer_status.pack(fill="x", pady=(0, 7))
        self.settings_dirty_label = self._label(
            footer_status, "✓  All changes saved", size=8, color=self.c["success"],
            bg=self.c["window"],
        )
        self.settings_dirty_label.pack(side="right")
        action_row = tk.Frame(footer, bg=self.c["window"])
        action_row.pack(fill="x")
        self.reset_all_button = tk.Button(
            action_row, text="↺  Reset All Settings", command=self.reset_all_settings,
            relief="flat", bd=0, bg=self.c["surface"], fg=self.c["text"],
            activebackground=self.c["card_hover"], activeforeground=self.c["text"],
            padx=20, pady=13, cursor="hand2",
            highlightthickness=1, highlightbackground=self.c["accent"],
            font=(self.font_family, 10, "bold"),
        )
        self.reset_all_button.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.discard_settings_button = tk.Button(
            action_row, text="Discard Changes", command=self.discard_settings_changes,
            relief="flat", bd=0, bg=self.c["surface"], fg=self.c["text"],
            activebackground=self.c["card_hover"], activeforeground=self.c["text"],
            padx=16, pady=13, cursor="hand2", state="disabled",
            highlightthickness=1, highlightbackground=self.c["border"],
            font=(self.font_family, 10, "bold"),
        )
        self.discard_settings_button.pack(side="left", fill="x", expand=True, padx=5)
        self.save_all_button = tk.Button(
            action_row, text="✓  Save All Changes", command=self.save_all_settings,
            relief="flat", bd=0, bg=self.c["accent"], fg=self.c["on_accent"],
            activebackground=self.c["accent"], activeforeground=self.c["on_accent"],
            disabledforeground=self.c["on_accent"],
            padx=24, pady=13, cursor="hand2", state="disabled",
            font=(self.font_family, 10, "bold"),
        )
        self.save_all_button.pack(side="left", fill="x", expand=True, padx=(5, 0))

        # Pack the fixed action bar before the expanding settings body. If the
        # scrollable body claims expansion first, short windows can squeeze the
        # Save/Reset controls out of view.
        settings_layout.pack_forget()
        footer.pack_forget()
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        settings_layout.pack(side="top", fill="both", expand=True)

        self._toggle_history_days()
        self._refresh_device_preferences()
        self._wire_settings_dirty_tracking()
        self._set_settings_category("Appearance")
        self._set_settings_dirty(False)
        self._reflow_settings_tabs()
        self._reflow_settings_preview()
        self._update_settings_preview()

    def _queue_settings_scrollregion(self, _event=None):
        """Coalesce Settings geometry changes into one idle scrollregion update."""
        if getattr(self, "_settings_scrollregion_after_id", None) is not None:
            return
        try:
            self._settings_scrollregion_after_id = self.root.after_idle(
                self._update_settings_scrollregion
            )
        except tk.TclError:
            self._settings_scrollregion_after_id = None

    def _update_settings_scrollregion(self):
        self._settings_scrollregion_after_id = None
        canvas = getattr(self, "settings_canvas", None)
        try:
            if canvas is not None and canvas.winfo_exists():
                bounds = canvas.bbox("all")
                if bounds is not None:
                    canvas.configure(scrollregion=bounds)
                    self._settings_scrollregion_update_count = (
                        getattr(self, "_settings_scrollregion_update_count", 0) + 1
                    )
        except tk.TclError:
            return

    def _build_settings_preview(self, parent):
        """Create a live preview whose colours and tray mode follow pending settings."""
        self._label(parent, "Live Preview", size=13, bold=True, bg=self.c["card"]).pack(anchor="w")
        self.settings_preview_description = self._label(
            parent, "Updates with your appearance settings.",
            size=8, color=self.c["muted"], bg=self.c["card"], wraplength=320,
            justify="left",
        )
        self.settings_preview_description.pack(anchor="w", pady=(3, 10))
        self.settings_preview_canvas = tk.Canvas(
            parent, height=350, bg=self.c["card"], bd=0, highlightthickness=0,
        )
        self.settings_preview_canvas.pack(fill="both", expand=True)
        self.settings_preview_canvas.bind("<Configure>", lambda _event: self._queue_settings_preview_redraw())
        self._settings_preview_signature = None

    def _queue_settings_preview_redraw(self, delay_ms: int = 100):
        """Coalesce rapid Configure events into one preview render."""
        try:
            pending = getattr(self, "_preview_redraw_after_id", None)
            if pending is not None:
                self.root.after_cancel(pending)
            self._preview_redraw_after_id = self.root.after(
                max(40, int(delay_ms)), self._run_settings_preview_redraw,
            )
        except tk.TclError:
            self._preview_redraw_after_id = None

    def _run_settings_preview_redraw(self):
        self._preview_redraw_after_id = None
        self._update_settings_preview()

    def _toggle_history_chart_expansion(self) -> None:
        self._history_chart_expanded = not self._history_chart_expanded
        expanded = self._history_chart_expanded
        try:
            self.history_chart.configure(height=620 if expanded else 400)
            self.history_chart_expand_button.configure(text="Reduce" if expanded else "Expand")
            self.history_body.update_idletasks()
            self.history_scroll_canvas.configure(scrollregion=self.history_scroll_canvas.bbox("all"))
            self._queue_history_chart_draw(40)
        except tk.TclError:
            return

    def _toggle_detail_chart_expansion(self) -> None:
        self._detail_chart_expanded = not self._detail_chart_expanded
        expanded = self._detail_chart_expanded
        try:
            self.detail_chart.configure(height=420 if expanded else 220)
            self.detail_chart_expand_button.configure(text="Reduce" if expanded else "Expand")
            self.detail_body.update_idletasks()
            self.detail_canvas_scroller.configure(scrollregion=self.detail_canvas_scroller.bbox("all"))
            self._queue_detail_chart_draw(40)
        except tk.TclError:
            return

    def _queue_history_chart_draw(self, delay_ms: int = 90):
        try:
            pending = self._history_chart_draw_after_id
            if pending is not None:
                self.root.after_cancel(pending)
            self._history_chart_draw_after_id = self.root.after(max(40, int(delay_ms)), self._run_history_chart_draw)
        except tk.TclError:
            self._history_chart_draw_after_id = None

    def _run_history_chart_draw(self):
        self._history_chart_draw_after_id = None
        self._draw_history_chart()

    def _queue_detail_chart_draw(self, delay_ms: int = 90):
        try:
            pending = self._detail_chart_draw_after_id
            if pending is not None:
                self.root.after_cancel(pending)
            self._detail_chart_draw_after_id = self.root.after(max(40, int(delay_ms)), self._run_detail_chart_draw)
        except tk.TclError:
            self._detail_chart_draw_after_id = None

    def _run_detail_chart_draw(self):
        self._detail_chart_draw_after_id = None
        self._draw_detail_chart()

    def _update_settings_preview(self):
        """Render an adaptive preview only when its settings or geometry changed."""
        if not all(hasattr(self, name) for name in (
            "theme_var", "accent_color_var", "ui_font_size_var", "ui_icon_size_var", "settings_mode_var"
        )):
            return
        try:
            theme = self.theme_var.get()
            accent = self.accent_color_var.get().upper()
            mode = self.settings_mode_var.get()
            font_size = max(8, min(24, int(self.ui_font_size_var.get())))
            icon_size = max(48, min(128, int(self.ui_icon_size_var.get())))
            palette = palette_for_theme(theme, accent_color=accent)
            import tkinter.font as tkfont
            # Tk's scaling is already set to the persisted preference. Scale only
            # by the ratio from the live setting to the unsaved preview selection.
            current_size = max(8, min(24, int(self.app.settings.font_size)))
            layout_size = (self.settings_layout_preview.winfo_width(), self.settings_layout_preview.winfo_height())
            tray_size = (self.settings_preview_canvas.winfo_width(), self.settings_preview_canvas.winfo_height())
            signature = (theme, accent, mode, font_size, icon_size, layout_size, tray_size)
            if signature == self._settings_preview_signature:
                return
            self._settings_preview_signature = signature
            preview_ratio = font_size / float(current_size)
            font_key = (font_size, current_size, self.font_family)
            fonts = self._settings_preview_font_cache.get(font_key)
            if fonts is None:
                def make_font(points, bold=False):
                    logical_points = max(5, int(round(points * preview_ratio)))
                    return tkfont.Font(
                        root=self.root, family=self.font_family, size=logical_points,
                        weight="bold" if bold else "normal",
                    )

                fonts = {
                    "title": make_font(14, True),
                    "body": make_font(10),
                    "body_bold": make_font(10, True),
                    "caption": make_font(8),
                    "caption_bold": make_font(8, True),
                    "metric": make_font(19, True),
                    "small": make_font(7),
                    "small_bold": make_font(7, True),
                }
                if len(self._settings_preview_font_cache) >= 8:
                    self._settings_preview_font_cache.pop(next(iter(self._settings_preview_font_cache)))
                self._settings_preview_font_cache[font_key] = fonts
        except (tk.TclError, ValueError, TypeError):
            return

        def fit_text(text, font, max_width):
            """Elide preview labels by measured pixel width; never let text collide."""
            value = str(text)
            limit = max(8, int(max_width))
            if font.measure(value) <= limit:
                return value
            ellipsis = "…"
            if font.measure(ellipsis) > limit:
                return ""
            while value and font.measure(value + ellipsis) > limit:
                value = value[:-1]
            return value.rstrip() + ellipsis if value else ellipsis

        def draw_dashboard(canvas, compact=False):
            if not canvas.winfo_exists():
                return
            canvas.delete("all")
            width = max(180, int(canvas.winfo_width()))
            height = max(120, int(canvas.winfo_height()))
            bg, sidebar = palette["window"], palette["sidebar"]
            card, border = palette["card"], palette["border"]
            canvas.configure(bg=palette["surface"] if compact else bg)
            canvas.create_rectangle(0, 0, width, height, fill=bg, outline=bg)
            side_w = max(30, min(58, int(width * 0.17)))
            canvas.create_rectangle(0, 0, side_w, height, fill=sidebar, outline=sidebar)
            mark = max(8, min(20, int(icon_size / 6)))
            canvas.create_oval(side_w/2-mark/2, 10, side_w/2+mark/2, 10+mark,
                               fill=accent, outline=accent)
            for idx, bar_width in enumerate((0.55, 0.72, 0.48)):
                yy = 42 + idx * 17
                canvas.create_rectangle(7, yy, max(12, side_w-7), yy+4,
                                        fill=palette["surface"], outline="")
            pad = 9 if compact else 12
            left = side_w + pad
            right = width - pad
            content_width = max(40, right - left)
            title_font, caption_font = fonts["title"], fonts["caption"]
            title_y = 7
            title_h = max(14, title_font.metrics("linespace"))
            canvas.create_text(left, title_y, text=fit_text("Dashboard", title_font, content_width),
                               fill=palette["text"], anchor="nw", font=title_font)
            subtitle_y = title_y + title_h + 1
            subtitle_h = max(10, caption_font.metrics("linespace"))
            canvas.create_text(left, subtitle_y,
                               text=fit_text("Connected peripherals", caption_font, content_width),
                               fill=palette["muted"], anchor="nw", font=caption_font)
            card_top = subtitle_y + subtitle_h + 7
            remaining_h = max(24, height - card_top - 7)
            card_gap = 6
            name_line_h = max(10, fonts["body_bold"].metrics("linespace"))
            method_line_h = max(9, fonts["caption"].metrics("linespace"))
            metric_line_h = max(10, fonts["metric"].metrics("linespace"))
            preferred_h = max(name_line_h + method_line_h + 15, metric_line_h + 12, 34)
            card_h = max(22, min(remaining_h, preferred_h))
            value_w = min(max(38, fonts["metric"].measure("100%") + 5), content_width * 0.34)

            def draw_device_card(y, name, method, value, value_color, stripe):
                bottom = min(height - 4, y + card_h)
                actual_h = bottom - y
                if actual_h < 20:
                    return False
                canvas.create_rectangle(left, y, right, bottom, fill=card, outline=border, width=1)
                canvas.create_rectangle(left+7, y+7, left+10, max(y+9, bottom-7),
                                        fill=stripe, outline=stripe)
                name_x = left + 16
                name_max = max(24, right - name_x - value_w - 8)
                name_font = fonts["body_bold"]
                method_font = fonts["caption"]
                name_y = y + 5
                if name_line_h + 7 <= actual_h:
                    canvas.create_text(name_x, name_y,
                                       text=fit_text(name, name_font, name_max),
                                       fill=palette["text"], anchor="nw", font=name_font)
                method_y = name_y + name_line_h + 1
                if method_y + method_line_h <= bottom - 2:
                    canvas.create_text(name_x, method_y,
                                       text=fit_text(method, method_font, max(22, name_max)),
                                       fill=palette["muted"], anchor="nw", font=method_font)
                value_font = fonts["metric"]
                if metric_line_h + 8 <= actual_h:
                    value_y = y + max(4, (actual_h-metric_line_h)/2)
                    canvas.create_text(right-7, value_y,
                                       text=fit_text(value, value_font, value_w),
                                       fill=value_color, anchor="ne", font=value_font)
                return True

            draw_device_card(card_top, "VXE R1 NK", "2.4G active · Connected",
                             "87%", palette["success"], accent)
            second_top = card_top + card_h + card_gap
            if second_top + card_h <= height - 4:
                draw_device_card(second_top, "AJAZZ AK820 Pro", "2.4G active · Connected",
                                 "—", palette["muted"], palette["blue"])

        def draw_tray(canvas):
            if not canvas.winfo_exists():
                return
            canvas.delete("all")
            width = max(180, int(canvas.winfo_width()))
            height = max(120, int(canvas.winfo_height()))
            canvas.configure(bg=palette["card"])
            canvas.create_rectangle(4, 4, width-4, height-4,
                                    fill=palette["surface"], outline=palette["border"])
            left, right = 12, width - 12
            header_font = fonts["caption_bold"]
            header_y = 10
            canvas.create_text(left, header_y,
                               text=fit_text(f"TRAY · {mode.upper()} MODE", header_font, right-left),
                               fill=palette["muted"], anchor="nw", font=header_font)
            header_h = max(10, header_font.metrics("linespace"))
            if mode == "individual":
                labels = (("VXE R1 NK", "87%", "2.4G"), ("AJAZZ AK820 Pro", "—", "2.4G"))
            else:
                labels = (("All devices", "76% avg", "4 online"),)
            y = header_y + header_h + 7
            body_font, body_bold, caption_font = fonts["body"], fonts["body_bold"], fonts["caption"]
            metric_w = min(max(42, body_bold.measure("76% avg") + 8), (right-left) * 0.34)
            for title, value, method in labels:
                title_h = max(10, body_bold.metrics("linespace"))
                method_h = max(9, caption_font.metrics("linespace"))
                row_h = max(42, title_h + method_h + 12)
                if y + row_h > height - 8:
                    break
                canvas.create_rectangle(left, y, right, y+row_h,
                                        fill=palette["card"], outline=palette["border"])
                cy = y + max(7, (row_h - 15) / 2)
                dot = max(8, min(14, int(icon_size / 7)))
                canvas.create_oval(left+7, cy, left+7+dot, cy+dot,
                                   fill=accent, outline=accent)
                text_x = left + 14 + dot
                text_right = right - metric_w - 8
                canvas.create_text(text_x, y+5,
                                   text=fit_text(title, body_bold, text_right-text_x),
                                   fill=palette["text"], anchor="nw", font=body_bold)
                canvas.create_text(text_x, y+6+title_h,
                                   text=fit_text(method, caption_font, text_right-text_x),
                                   fill=palette["muted"], anchor="nw", font=caption_font)
                value_font = fonts["body_bold"]
                value_color = palette["muted"] if value == "—" else palette["success"]
                canvas.create_text(right-7, y+max(7, (row_h-value_font.metrics("linespace"))/2),
                                   text=fit_text(value, value_font, metric_w),
                                   fill=value_color, anchor="ne", font=value_font)
                y += row_h + 7
            note_font = fonts["small_bold"]
            notification_title_font = fonts["body_bold"]
            notification_caption_font = caption_font
            note_height = max(11, note_font.metrics("linespace"))
            title_height = max(10, notification_title_font.metrics("linespace"))
            notification_caption_height = max(9, notification_caption_font.metrics("linespace"))
            note_y = y + note_height + 4
            title_y = note_y + 7
            caption_y = title_y + title_height + 2
            notification_bottom = caption_y + notification_caption_height + 7
            card_height = notification_bottom - note_y
            if height >= 260 and notification_bottom <= height - 8:
                canvas.create_text(left, y, text="NOTIFICATION PREVIEW", fill=palette["muted"],
                                   anchor="nw", font=note_font)
                canvas.create_rectangle(left, note_y, right, notification_bottom,
                                        fill=palette["card"], outline=palette["border"])
                canvas.create_rectangle(left+7, note_y+7, left+10, notification_bottom-7,
                                        fill=accent, outline=accent)
                canvas.create_text(left+17, title_y,
                                   text=fit_text("VXE R1 NK", notification_title_font, right-left-26),
                                   fill=palette["text"], anchor="nw", font=notification_title_font)
                canvas.create_text(left+17, caption_y,
                                   text=fit_text("Battery low · 15%", notification_caption_font, right-left-26),
                                   fill=palette["muted"], anchor="nw", font=notification_caption_font)
            elif y < height - 18:
                footer = "Low-battery notification preview"
                canvas.create_text(left, height-14,
                                   text=fit_text(footer, caption_font, right-left),
                                   fill=palette["muted"], anchor="w", font=caption_font)

        try:
            draw_dashboard(self.settings_layout_preview, compact=True)
            draw_tray(self.settings_preview_canvas)
        except tk.TclError:
            # A resize can briefly destroy/recreate child widgets; next Configure redraws.
            return

    def _reflow_settings_preview(self, event=None):
        if not hasattr(self, "settings_preview"):
            return
        preview = self.settings_preview
        host = self.settings_host
        if getattr(self, "active_settings_category", "Appearance") != "Appearance":
            preview.pack_forget()
            if not host.winfo_manager():
                host.pack(side="top", fill="both", expand=True)
            return
        width = event.width if event is not None else self.settings_preview.master.winfo_width()
        layout_mode = "side" if width >= 1180 else "stacked"
        must_repack = (
            layout_mode != getattr(self, "_settings_preview_layout_mode", None)
            or not preview.winfo_manager() or not host.winfo_manager()
        )
        if must_repack:
            if host.winfo_manager():
                host.pack_forget()
            if preview.winfo_manager():
                preview.pack_forget()
            if layout_mode == "side":
                preview.configure(width=360, height=420)
                preview.pack_propagate(False)
                host.pack(side="left", fill="both", expand=True)
                preview.pack(side="right", fill="y", padx=(14, 0))
            else:
                # Reserve a stable preview height above Settings instead of
                # letting the packer compress it against the bottom edge.
                preview.configure(width=max(320, width - 4), height=258)
                preview.pack_propagate(False)
                preview.pack(side="top", fill="x", expand=False, pady=(0, 10))
                host.pack(side="top", fill="both", expand=True)
            self._settings_preview_layout_mode = layout_mode
        elif layout_mode == "stacked":
            preview.configure(width=max(320, width - 4), height=258)
        if getattr(self, "active_settings_category", "Appearance") == "Appearance":
            self._queue_settings_preview_redraw()

    def _reflow_settings_tabs(self, event=None):
        """Wrap settings category tabs instead of letting captions run off-screen."""
        if not hasattr(self, "settings_tab_bar"):
            return
        width = event.width if event is not None else self.settings_tab_bar.winfo_width()
        columns = 4 if width >= 940 else 3 if width >= 700 else 2 if width >= 460 else 1
        for column in range(len(self.settings_tab_buttons)):
            self.settings_tab_bar.grid_columnconfigure(column, weight=1 if column < columns else 0)
        for index, button in enumerate(self.settings_tab_buttons.values()):
            button.grid(
                row=index // columns, column=index % columns, sticky="ew",
                padx=3, pady=3,
            )

    def _set_settings_category(self, category: str):
        if category not in self._settings_categories:
            return
        if category == "Notifications":
            self._refresh_notification_settings_rows()
        # A page refresh also calls this method. Repacking an unchanged category
        # and forcing update_idletasks stalls the event loop without changing UI.
        if category == getattr(self, "active_settings_category", None):
            return
        for frame in self._settings_sections.values():
            frame.pack_forget()
        for index, key in enumerate(self._settings_categories[category]):
            self._settings_sections[key].pack(fill="x", pady=(0, 12 if index < len(self._settings_categories[category]) - 1 else 0))
        for key, button in self.settings_tab_buttons.items():
            active = key == category
            button.configure(
                bg=self.c["accent"] if active else self.c["surface"],
                fg=self.c["on_accent"] if active else self.c["muted"],
                activebackground=self.c["accent_dim"] if active else self.c["card_hover"],
            )
        self.active_settings_category = category
        # The live preview is useful only while changing appearance. Other
        # settings get the full width and less visual clutter.
        if hasattr(self, "settings_preview"):
            if category == "Appearance":
                self._settings_preview_layout_mode = None
                self._reflow_settings_preview()
            else:
                self.settings_preview.pack_forget()
                self.settings_host.pack_forget()
                self.settings_host.pack(side="top", fill="both", expand=True)
        self.settings_canvas.yview_moveto(0)
        self._queue_settings_scrollregion()

    def _refresh_notification_settings_rows(self, *, force: bool = False):
        """Keep the inline per-device alert editor in sync with discovered devices."""
        if not hasattr(self, "notification_device_rows"):
            return
        devices = ordered_devices(
            self.app.database.list_devices(), self.app.settings.device_order
        )
        ids = [device.id for device in devices]
        signature = tuple((device.id, device.display_name, device.kind) for device in devices)
        if not force and signature == getattr(self, "_notification_device_signature", None):
            return

        previous = self._notification_device_vars
        for child in self.notification_device_rows.winfo_children():
            child.destroy()
        self._notification_device_vars = {}
        self._notification_device_order = ids
        self._notification_device_signature = signature
        disabled = set(self.app.settings.disabled_notification_device_ids)
        thresholds = self.app.settings.device_low_battery_thresholds

        if not devices:
            self._label(
                self.notification_device_rows, "No devices have been discovered yet.",
                size=9, color=self.c["muted"], bg=self.c["card"],
            ).pack(anchor="w", pady=4)
            return

        for index, device in enumerate(devices):
            old = previous.get(device.id, {})
            enabled = old.get("enabled") or tk.BooleanVar(value=device.id not in disabled)
            threshold = old.get("threshold") or tk.IntVar(value=thresholds.get(device.id, 0))
            row = tk.Frame(
                self.notification_device_rows, bg=self.c["card"],
                highlightbackground=self.c["border"] if index else self.c["card"],
                highlightthickness=1 if index else 0, padx=8, pady=5,
            )
            row.pack(fill="x", pady=(0, 5))
            icon = tk.Canvas(row, width=23, height=23, bg=self.c["card"],
                             highlightthickness=0, bd=0)
            icon.pack(side="left", padx=(0, 7))
            draw_device_outline(icon, device.kind, self.c["muted"], 21)
            self._label(row, device.display_name, size=9, color=self.c["text"],
                        bg=self.c["card"], width=24, wraplength=220).pack(
                            side="left", fill="x", expand=True, anchor="w"
                        )
            self._checkbox(
                row, text="Alerts", variable=enabled,
                bg=self.c["card"], fg=self.c["text"], selectcolor=self.c["surface"],
                activebackground=self.c["card"], activeforeground=self.c["text"],
                font=(self.font_family, 8),
            ).pack(side="left", padx=(8, 12))
            self._label(row, "Low %", size=8, color=self.c["muted"],
                        bg=self.c["card"]).pack(side="left", padx=(0, 5))
            ttk.Spinbox(row, from_=0, to=100, width=5,
                        textvariable=threshold, style="PBM.TSpinbox").pack(side="left")
            for variable in (enabled, threshold):
                variable.trace_add("write", lambda *_args: self._settings_value_changed())
            self._notification_device_vars[device.id] = {
                "enabled": enabled, "threshold": threshold,
            }

    def _refresh_accent_chips(self):
        if not hasattr(self, "accent_choice_buttons"):
            return
        selected = self.accent_color_var.get().upper()
        for color, chip in self.accent_choice_buttons.items():
            chip.delete("all")
            if selected == color:
                chip.create_oval(1, 1, 33, 33, outline=self.c["accent"], width=2)
                chip.create_oval(6, 6, 28, 28, fill=color, outline=color)
            else:
                chip.create_oval(6, 6, 28, 28, fill=color, outline=color)

    def _select_accent(self, color: str):
        self.accent_color_var.set(color)
        self._refresh_accent_chips()
        self._set_settings_dirty(True)

    def _refresh_theme_choice_buttons(self):
        """Make the selected appearance tile unmistakable in both themes."""
        selected = self.theme_var.get()
        labels = {
            "dark": ("Dark Theme", "A sleek, modern dark interface"),
            "light": ("Light Theme", "A layered, warm-neutral interface"),
            "system": ("System Theme", "Follow Windows appearance"),
        }
        # A stronger accent/card blend makes the selected option obvious in
        # Light mode without turning the tile into a saturated accent block.
        selected_fill = _mix_hex(self.c["accent"], self.c["card"], 0.18)
        for value, button in getattr(self, "theme_choice_buttons", {}).items():
            active = value == selected
            title, note = labels[value]
            tile_fill = selected_fill if active else self.c["surface"]
            button.configure(
                text=f"{'●' if active else '○'}  {title}\n    {note}",
                bg=tile_fill,
                fg=self.c["text"],
                selectcolor=tile_fill,
                activebackground=selected_fill if active else self.c["card_hover"],
                highlightthickness=2 if active else 1,
                highlightbackground=self.c["accent"] if active else self.c["border"],
                highlightcolor=self.c["accent"],
            )

    def _theme_selection_changed(self):
        self._refresh_theme_choice_buttons()
        self._settings_value_changed()

    def _settings_value_changed(self):
        if getattr(self, "_settings_tracking_suspended", False):
            return
        self._set_settings_dirty(True)
        self._queue_settings_preview_redraw()

    def _wire_settings_dirty_tracking(self):
        variables = (
            self.theme_var, self.ui_font_size_var, self.ui_icon_size_var,
            self.history_forever_var, self.history_days_var, self.stale_minutes_var,
            self.show_wired_var, self.startup_var, self.settings_mode_var,
            self.settings_offline_var, self.settings_notifications_var,
            self.show_device_names_var, self.show_detailed_tooltips_var,
            self.notification_threshold_var, self.notification_cooldown_var,
            self.notification_charging_var, self.notification_full_var,
            self.laptop_charge_target_var, self.usage_tracking_var,
            self.usage_idle_minutes_var,
        )
        for variable in variables:
            variable.trace_add("write", lambda *_args: self._settings_value_changed())
        self.accent_color_var.trace_add("write", lambda *_args: self._settings_value_changed())

    def _set_settings_dirty(self, dirty: bool):
        self._settings_dirty = bool(dirty)
        if not hasattr(self, "settings_dirty_label"):
            return
        if self._settings_dirty:
            self.settings_dirty_label.configure(text="●  Unsaved changes", fg=self.c["amber"])
            self.save_all_button.configure(state="normal")
            self.discard_settings_button.configure(state="normal")
        else:
            self.settings_dirty_label.configure(text="✓  All changes saved", fg=self.c["success"])
            self.save_all_button.configure(state="disabled")
            self.discard_settings_button.configure(state="disabled")

    def _build_support_page(self):
        page = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["support"] = page
        host = tk.Frame(page, bg=self.c["window"])
        host.pack(fill="both", expand=True)
        self.support_scroll_canvas = tk.Canvas(
            host, bg=self.c["window"], bd=0, highlightthickness=0,
        )
        scrollbar = ttk.Scrollbar(
            host, orient="vertical", command=self.support_scroll_canvas.yview,
            style="PBM.Vertical.TScrollbar",
        )
        self.support_body = tk.Frame(self.support_scroll_canvas, bg=self.c["window"])
        self.support_body.bind(
            "<Configure>",
            lambda _event: self.support_scroll_canvas.configure(
                scrollregion=self.support_scroll_canvas.bbox("all")
            ),
        )
        self.support_canvas_window = self.support_scroll_canvas.create_window(
            (0, 0), window=self.support_body, anchor="nw",
        )
        self.support_scroll_canvas.configure(yscrollcommand=scrollbar.set)
        self.support_scroll_canvas.bind(
            "<Configure>",
            lambda event: self.support_scroll_canvas.itemconfigure(
                self.support_canvas_window, width=event.width
            ),
        )
        self.support_scroll_canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        support = self.support_body
        discovery = self._card(support, padding=20)
        discovery.pack(fill="x", pady=(0, 12))
        self._label(discovery, "Find a device", size=15, bold=True, bg=self.c["card"]).pack(anchor="w")
        self.support_discovery_text = self._label(
            discovery,
            "Pair in Windows or connect a receiver, then scan.",
            size=9, color=self.c["muted"], bg=self.c["card"], wraplength=850, justify="left",
        )
        self.support_discovery_text.pack(fill="x", anchor="w", pady=(5, 12))
        self._button(discovery, "+  Add / find device", self._support_add_device, active=True).pack(anchor="w")

        health_card = self._card(support, padding=20)
        health_card.pack(fill="x", pady=(0, 12))
        header = tk.Frame(health_card, bg=self.c["card"])
        header.pack(fill="x")
        self._label(header, "Reader health", size=14, bold=True, bg=self.c["card"]).pack(side="left")
        self.support_bundle_button = self._button(
            header, "Create support bundle", self._support_export_bundle, active=True,
        )
        self.support_bundle_button.pack(side="right")
        self.reader_health_grid = tk.Frame(health_card, bg=self.c["card"])
        self.reader_health_grid.pack(fill="x", pady=(12, 8))
        self.reader_health_grid.grid_columnconfigure(0, weight=1, uniform="reader_health")
        self.reader_health_grid.grid_columnconfigure(1, weight=1, uniform="reader_health")
        self.reader_health_grid.bind("<Configure>", self._reflow_support_health, add="+")
        self._reader_health_cards = {}
        self.support_unknown_label = self._label(
            health_card, "", size=8, color=self.c["muted"], bg=self.c["card"], anchor="w",
        )
        self.support_unknown_label.pack(fill="x", pady=(0, 5))
        self.support_db_label = self._label(
            health_card, "Storage status will appear after the first check.",
            size=9, color=self.c["muted"], bg=self.c["card"], anchor="w",
        )
        self.support_db_label.pack(fill="x")
        self.support_performance_label = self._label(
            health_card, "App resources · waiting for first sample…", size=9,
            color=self.c["muted"], bg=self.c["card"], anchor="w",
        )
        self.support_performance_label.pack(fill="x", pady=(8, 0))
        self.support_extended_capture_status = self._label(
            health_card, "Extended diagnostics · off by default; uses existing sampling only when started.",
            size=8, color=self.c["muted"], bg=self.c["card"], anchor="w",
        )
        self.support_extended_capture_status.pack(fill="x", pady=(6, 3))
        self.support_extended_capture_button = self._button(
            health_card, "Start 60-minute diagnostic capture",
            self._support_toggle_extended_diagnostic_capture,
        )
        self.support_extended_capture_button.pack(anchor="w", pady=(3, 0))
        self._support_db_checked_at = 0.0

        local_data = self._card(support, padding=16)
        local_data.pack(fill="x", pady=(0, 12))
        local_data_header = tk.Frame(local_data, bg=self.c["card"])
        local_data_header.pack(fill="x")
        local_data_copy = tk.Frame(local_data_header, bg=self.c["card"])
        local_data_copy.pack(side="left", fill="x", expand=True)
        self._label(local_data_copy, "Application diagnostics & local data", size=12, bold=True,
                    bg=self.c["card"]).pack(anchor="w")
        self.support_local_data_text = self._label(
            local_data_copy,
            "View diagnostics or open the data folder.",
            size=8, color=self.c["muted"], bg=self.c["card"], wraplength=700,
            justify="left",
        )
        self.support_local_data_text.pack(fill="x", anchor="w", pady=(3, 0))
        local_data_actions = tk.Frame(local_data, bg=self.c["card"])
        local_data_actions.pack(fill="x", pady=(12, 0))
        self.support_view_log_button = self._button(
            local_data_actions, "View diagnostic log", self._support_view_diagnostic_log,
            active=True,
        )
        self.support_view_log_button.pack(side="left", padx=(0, 7))
        self.support_export_log_button = self._button(
            local_data_actions, "Export log", self._support_export_diagnostic_log,
        )
        self.support_export_log_button.pack(side="left", padx=(0, 7))
        self.support_data_folder_button = self._button(
            local_data_actions, "Open data folder", self._support_open_data_folder,
        )
        self.support_data_folder_button.pack(side="left")

        def reflow_support_content(event=None):
            width = int(event.width if event is not None else self.support_scroll_canvas.winfo_width())
            text_width = max(180, width - 48)
            self.support_discovery_text.configure(wraplength=text_width)
            self.support_local_data_text.configure(wraplength=text_width)
            local_data_copy.pack_forget()
            local_data_actions.pack_forget()
            self.support_view_log_button.pack_forget()
            self.support_export_log_button.pack_forget()
            self.support_data_folder_button.pack_forget()
            if width < 520:
                local_data_copy.pack(side="top", fill="x", expand=True)
                local_data_actions.pack(side="top", fill="x", pady=(10, 0))
                for button in (self.support_view_log_button, self.support_export_log_button,
                               self.support_data_folder_button):
                    button.pack(anchor="w", fill="x", pady=(0, 6))
            else:
                local_data_copy.pack(side="top", fill="x", expand=True)
                local_data_actions.pack(side="top", fill="x", pady=(12, 0))
                self.support_view_log_button.pack(side="left", padx=(0, 7))
                self.support_export_log_button.pack(side="left", padx=(0, 7))
                self.support_data_folder_button.pack(side="left")

        self.support_scroll_canvas.bind("<Configure>", reflow_support_content, add="+")
        self.support_body.bind("<Configure>", reflow_support_content, add="+")

    def _reflow_support_health(self, event=None):
        if not hasattr(self, "reader_health_grid"):
            return
        width = int(event.width if event is not None else self.reader_health_grid.winfo_width())
        columns = 2 if width >= 680 else 1
        for column in range(2):
            self.reader_health_grid.grid_columnconfigure(column, weight=1 if column < columns else 0)
        for index, widgets in enumerate(self._reader_health_cards.values()):
            card = widgets[0]
            card.grid_configure(
                row=index // columns, column=index % columns, sticky="ew",
                padx=(0 if index % columns == 0 else 6, 0 if index % columns == columns - 1 else 6),
                pady=(0, 6),
            )

    def _apply_dialog_titlebar_theme(self, dialog):
        """Apply PBM's current DWM caption colors to a native child dialog."""
        if sys.platform != "win32":
            return
        def apply():
            try:
                if not dialog.winfo_exists():
                    return
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                child = ctypes.c_void_p(dialog.winfo_id())
                user32.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]
                user32.GetAncestor.restype = ctypes.c_void_p
                hwnd = user32.GetAncestor(child, 2) or child
                dwm = ctypes.windll.dwmapi
                dwm.DwmSetWindowAttribute.argtypes = [
                    ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                ]
                dwm.DwmSetWindowAttribute.restype = ctypes.c_long
                def colorref(value):
                    raw = str(value).lstrip("#")
                    red, green, blue = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
                    return ctypes.c_uint(red | (green << 8) | (blue << 16))
                channels = [int(self.c["window"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)]
                dark = (0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]) < 128
                dark_mode = ctypes.c_int(1 if dark else 0)
                dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_mode), ctypes.sizeof(dark_mode))
                for attribute, key in ((34, "border"), (35, "window"), (36, "text")):
                    value = colorref(self.c.get(key, self.c["window"]))
                    dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
            except Exception:
                return
        try:
            dialog.bind("<Map>", lambda _event: dialog.after_idle(apply), add="+")
            dialog.after(120, apply)
        except tk.TclError:
            return

    def _build_about_page(self):
        about = tk.Frame(self.page_host, bg=self.c["window"])
        self.pages["about"] = about
        host = tk.Frame(about, bg=self.c["window"])
        host.pack(fill="both", expand=True)
        canvas = tk.Canvas(host, bg=self.c["window"], bd=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(
            host, orient="vertical", command=canvas.yview,
            style="PBM.Vertical.TScrollbar",
        )
        body = tk.Frame(canvas, bg=self.c["window"])
        body.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        window_id = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window_id, width=event.width))
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        from .. import __version__
        card = self._card(body, padding=24)
        card.pack(fill="x", anchor="nw", pady=(0, 10))
        title_row = tk.Frame(card, bg=self.c["card"])
        title_row.pack(fill="x", anchor="w")
        mark = tk.Label(
            title_row, text="PBM", bg=self.c["accent_dim"], fg=self.c["accent"],
            font=(self.font_family, 11, "bold"), padx=10, pady=7,
        )
        mark.pack(side="left", padx=(0, 12))
        title_block = tk.Frame(title_row, bg=self.c["card"])
        title_block.pack(side="left", fill="x", expand=True)
        self._label(
            title_block, "Peripheral Battery Manager", size=19, bold=True,
            bg=self.c["card"], anchor="w",
        ).pack(anchor="w")
        self._label(
            title_block, f"Version {__version__}", size=9, color=self.c["muted"],
            bg=self.c["card"], anchor="w",
        ).pack(anchor="w", pady=(3, 0))

        self._label(
            card, "PROJECT GOAL", size=8, bold=True, color=self.c["accent"],
            bg=self.c["card"], anchor="w",
        ).pack(anchor="w", pady=(24, 6))
        goal_label = self._label(
            card, "Battery monitoring for wireless peripherals and this laptop.",
            size=11, color=self.c["text"], bg=self.c["card"], anchor="w",
            justify="left", wraplength=900,
        )
        goal_label.pack(fill="x", anchor="w")

        self._label(
            card, "PROJECT PRIORITIES", size=8, bold=True, color=self.c["accent"],
            bg=self.c["card"], anchor="w",
        ).pack(anchor="w", pady=(24, 8))
        priorities = (
            ("Accuracy", "Verified readings; never invent battery values."),
            ("Responsiveness", "Fast navigation, stable controls and minimal redraws."),
            ("Low resource use", "Keep CPU, memory and background activity small."),
            ("Useful history", "Show trends and estimates only when data supports them."),
            ("Privacy", "Keep device data and history on this PC."),
        )
        priority_grid = tk.Frame(card, bg=self.c["card"])
        priority_grid.pack(fill="x")
        priority_details = []
        priority_cells = []
        for heading, detail in priorities:
            cell = tk.Frame(priority_grid, bg=self.c["card"])
            priority_cells.append(cell)
            self._label(cell, heading, size=10, bold=True, bg=self.c["card"], anchor="w").pack(anchor="w")
            description = self._label(
                cell, detail, size=8, color=self.c["muted"], bg=self.c["card"],
                anchor="w", justify="left", wraplength=430,
            )
            description.pack(fill="x", anchor="w", pady=(2, 0))
            priority_details.append(description)

        targets = tk.Frame(card, bg=self.c["surface"], padx=14, pady=12)
        targets.pack(fill="x", pady=(10, 0))
        self._label(
            targets, "PERFORMANCE TARGETS", size=8, bold=True,
            color=self.c["muted"], bg=self.c["surface"], anchor="w",
        ).pack(anchor="w", pady=(0, 8))
        target_row = tk.Frame(targets, bg=self.c["surface"])
        target_row.pack(fill="x")
        target_cells = []
        for label, value in (
            ("CPU · 10-minute average", "≤ 0.5% of one core"),
            ("Working set", "≤ 60 MB"),
            ("Page switching", "≤ 100 ms"),
        ):
            item = tk.Frame(target_row, bg=self.c["surface"])
            target_cells.append(item)
            self._label(item, label, size=8, color=self.c["muted"], bg=self.c["surface"], anchor="w").pack(anchor="w")
            self._label(item, value, size=11, bold=True, bg=self.c["surface"], anchor="w").pack(anchor="w", pady=(3, 0))

        creator_row = tk.Frame(card, bg=self.c["card"])
        creator_row.pack(fill="x", anchor="w", pady=(24, 0))
        self._label(creator_row, "Created by", size=9, color=self.c["muted"],
                    bg=self.c["card"], anchor="w").pack(side="left")
        creator_link = tk.Label(
            creator_row, text="Azmayeen Ahnaf Areen", bg=self.c["card"],
            fg=self.c["accent"], font=(self.font_family, 9, "underline"), cursor="hand2",
            anchor="w", justify="left",
        )
        creator_link.pack(side="left", padx=(4, 0))
        creator_link.bind("<Button-1>", lambda _event: self._open_creator_page())

        def reflow_about(event=None):
            try:
                width = max(260, int(event.width if event is not None else canvas.winfo_width()))
                goal_label.configure(wraplength=max(180, width - 72))
                columns = 1 if width < 720 else 2
                for column in range(2):
                    priority_grid.grid_columnconfigure(column, weight=1 if column < columns else 0)
                for index, cell in enumerate(priority_cells):
                    cell.grid(
                        row=index // columns, column=index % columns, sticky="ew",
                        padx=(0, 20 if index % columns == 0 and columns == 2 else 0),
                        pady=(0, 10),
                    )
                detail_width = max(160, (width - 100) // columns)
                for description in priority_details:
                    description.configure(wraplength=detail_width)
                target_columns = 1 if width < 520 else 2 if width < 900 else 3
                for column in range(3):
                    target_row.grid_columnconfigure(column, weight=1 if column < target_columns else 0)
                for index, cell in enumerate(target_cells):
                    cell.grid(
                        row=index // target_columns, column=index % target_columns,
                        sticky="ew", padx=(0, 14 if index % target_columns < target_columns - 1 else 0),
                        pady=(0, 8),
                    )
            except tk.TclError:
                return

        canvas.bind("<Configure>", reflow_about, add="+")
        canvas.bind("<Enter>", lambda _event: canvas.focus_set(), add="+")
        self._about_canvas = canvas

    def _open_creator_page(self) -> None:
        """Open the creator link without allowing a shell error to break the UI."""
        try:
            url = "https://www.facebook.com/azmayeenahnaf.areen/"
            if os.name == "nt":
                os.startfile(url)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            self.app.record_ui_error(f"Could not open the creator link: {type(exc).__name__}: {exc}")

    def _reader_health_summary(self) -> str:
        health = getattr(self.app.service, "source_health", {})
        if not health:
            return "No integrated battery readers are available."
        names = {
            "windows-hid": "Windows HID",
            "windows-bluetooth-properties": "Windows Bluetooth",
        }
        runtime = self.app.service.runtime_diagnostics()
        runtime_by_id = {item.get("source_id"): item for item in runtime.get("sources", ())}
        lines = []
        for source_id, item in health.items():
            name = names.get(source_id, source_id.replace("-", " ").title())
            worker = runtime_by_id.get(source_id, {})
            scans = int(item.get("scans") or 0)
            completed = int(item.get("completed") or 0)
            failures = int(item.get("failures") or 0)
            state = "healthy" if worker.get("worker_state") == "running" and not item.get("last_error") else "needs attention"
            average = item.get("average_duration_ms_20")
            detail = f"{completed}/{scans} scans · {int(item.get('last_result_count') or 0)} results"
            if average is not None:
                detail += f" · {average:g} ms average"
            if failures:
                detail += f" · {failures} failures"
            lines.append(f"{name}: {state} · {detail}")
        return "\n".join(lines)

    def _refresh_reader_health(self):
        if not hasattr(self, "reader_health_grid"):
            return self._reader_health_summary()
        names = {
            "windows-hid": "Windows HID",
            "windows-bluetooth-properties": "Windows Bluetooth",
        }
        health = getattr(self.app.service, "source_health", {})
        runtime = self.app.service.runtime_diagnostics()
        runtime_by_id = {item.get("source_id"): item for item in runtime.get("sources", ())}
        for index, source_id in enumerate(("windows-hid", "windows-bluetooth-properties")):
            if source_id not in health:
                continue
            item = health[source_id]
            worker = runtime_by_id.get(source_id, {})
            card_widgets = self._reader_health_cards.get(source_id)
            if card_widgets is None:
                card = tk.Frame(
                    self.reader_health_grid, bg=self.c["surface"],
                    highlightbackground=self.c["border"], highlightthickness=1,
                    padx=12, pady=10,
                )
                title = self._label(card, names[source_id], size=10, bold=True, bg=self.c["surface"])
                title.pack(anchor="w")
                state = self._label(card, "Checking…", size=9, color=self.c["success"],
                                    bg=self.c["surface"], bold=True)
                state.pack(anchor="w", pady=(4, 2))
                detail = self._label(card, "", size=8, color=self.c["muted"], bg=self.c["surface"], anchor="w")
                detail.pack(anchor="w")
                card.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 6, 0), pady=2)
                card_widgets = (card, state, detail)
                self._reader_health_cards[source_id] = card_widgets
            card, state_label, detail_label = card_widgets
            scans = int(item.get("scans") or 0)
            completed = int(item.get("completed") or 0)
            failures = int(item.get("failures") or 0)
            worker_state = worker.get("worker_state", "unknown")
            if item.get("last_error") or (failures and completed == 0) or worker_state == "stopped":
                state_text, state_color = "Needs attention", self.c["red"]
            elif scans == 0:
                state_text, state_color = "Starting", self.c["muted"]
            else:
                state_text, state_color = "Healthy", self.c["success"]
            average = item.get("average_duration_ms_20")
            details = [f"{completed}/{scans} scans", f"{int(item.get('last_result_count') or 0)} results"]
            if average is not None:
                details.append(f"avg. {average:g} ms")
            if failures:
                details.append(f"{failures} recovered failures")
            state_label.configure(text=state_text, fg=state_color)
            detail_label.configure(text="  ·  ".join(details))

        unknown_hid_count = 0
        hid_health = health.get("windows-hid", {})
        diagnostic = str(hid_health.get("last_diagnostic") or "")
        match = re.search(r"Unqueried HID candidates:\s*(\d+)", diagnostic, flags=re.I)
        if match:
            unknown_hid_count = int(match.group(1))
        self.support_unknown_label.configure(
            text=(f"{unknown_hid_count} unrecognized HID interface signatures observed · metadata only, not queried"
                  if unknown_hid_count else "No unrecognized HID interfaces reported by the latest scan.")
        )

        import time
        metrics = getattr(self.app, "performance_metrics", {}) or {}
        if metrics.get("available"):
            cpu = metrics.get("cpu_one_core_percent")
            cpu_average = metrics.get("cpu_one_core_60s_avg_percent")
            cpu_text = "sampling CPU…" if cpu is None else f"{cpu:g}% of one core"
            if isinstance(cpu_average, (int, float)):
                cpu_text += f" · 60s avg {cpu_average:g}%"
            ui_timing = metrics.get("ui_timing") or {}
            ui_tick = ui_timing.get("average_tick_ms")
            if isinstance(ui_tick, (int, float)):
                cpu_text += f" · UI tick {ui_tick:g} ms"
            working = metrics.get("working_set_mb")
            private = metrics.get("private_memory_mb")
            memory_text = (
                f"{working:g} MB working set · {private:g} MB private"
                if isinstance(working, (int, float)) and isinstance(private, (int, float))
                else "memory unavailable"
            )
            self.support_performance_label.configure(text=f"App resources · {cpu_text} · {memory_text}")
        else:
            reason = str(metrics.get("reason") or "Waiting for first sample")
            self.support_performance_label.configure(text=f"App resources · {reason[:100]}")

        if getattr(self.app, "_extended_diagnostic_capture_active", False):
            started = getattr(self.app, "_extended_diagnostic_capture_started_monotonic", None)
            elapsed = max(0.0, time.monotonic() - started) if started is not None else 0.0
            remaining = max(0, 3600 - int(elapsed))
            self.support_extended_capture_button.configure(text="Cancel diagnostic capture")
            self.support_extended_capture_status.configure(
                text=f"Extended capture running · {elapsed / 60:.0f}/60 min · {remaining // 60} min remaining · no extra polling",
                fg=self.c["success"],
            )
        else:
            self.support_extended_capture_button.configure(text="Start 60-minute diagnostic capture")
            last_capture = getattr(self.app, "_last_extended_diagnostic_capture", None)
            if isinstance(last_capture, dict) and last_capture.get("status") == "completed":
                self.support_extended_capture_status.configure(
                    text=f"Last extended capture completed · {last_capture.get('duration_seconds', 0) / 60:.1f} min · included in next support bundle",
                    fg=self.c["success"],
                )
            elif isinstance(last_capture, dict) and last_capture.get("status") == "cancelled":
                self.support_extended_capture_status.configure(
                    text="Last extended capture was cancelled; no partial capture will be exported.",
                    fg=self.c["muted"],
                )
            else:
                self.support_extended_capture_status.configure(
                    text="Extended diagnostics · off by default; uses existing sampling only when started.",
                    fg=self.c["muted"],
                )

        now = time.monotonic()
        if now - getattr(self, "_support_db_checked_at", 0.0) >= 60:
            try:
                database = self.app.database.diagnostics()
                history = database.get("history", {})
                integrity = database.get("integrity_check", "unknown")
                violations = int(database.get("foreign_key_violations", 0) or 0)
                samples = int(history.get("total_samples", 0) or 0)
                healthy = database.get("status") == "healthy" and integrity == "ok" and violations == 0
                caption = (f"Storage healthy · {samples:,} history samples · SQLite integrity OK"
                           if healthy else f"Storage needs attention · integrity: {integrity} · foreign-key issues: {violations}")
                self.support_db_label.configure(
                    text=caption, fg=self.c["success"] if healthy else self.c["red"],
                )
            except Exception as exc:
                self.support_db_label.configure(
                    text=f"Storage check failed: {type(exc).__name__}", fg=self.c["red"],
                )
            self._support_db_checked_at = now
        return self._reader_health_summary()

    def _support_toggle_extended_diagnostic_capture(self):
        """Run or cancel the optional 60-minute capture without changing polling."""
        if getattr(self.app, "_extended_diagnostic_capture_active", False):
            if not messagebox.askyesno(
                "Cancel extended diagnostics?",
                "Stop the current capture? An incomplete capture will not be included in a report.",
                parent=self.root,
            ):
                return
            self.app.cancel_extended_diagnostic_capture()
            self._refresh_reader_health()
            return
        if not messagebox.askyesno(
            "Start 60-minute diagnostic capture?",
            "PBM will retain CPU, memory, process I/O, UI responsiveness and page-activity samples for 60 minutes. "
            "It reuses existing sampling and polling intervals: no new worker, timer, hardware query or faster polling is added. "
            "The capture stays in memory and is included in the next support bundle. Continue?",
            parent=self.root,
        ):
            return
        try:
            if not self.app.start_extended_diagnostic_capture():
                messagebox.showinfo("Diagnostics already active", "An extended capture is already running.", parent=self.root)
            self._refresh_reader_health()
        except Exception as exc:
            messagebox.showerror("Could not start diagnostics", str(exc), parent=self.root)

    def _support_rescan(self):
        """Ask existing readers to scan sooner; never add unknown hardware probes."""
        try:
            self.app.service.wake()
            self.status_label.configure(text="Device scan requested. Supported readers will update shortly.")
        except Exception as exc:
            self.status_label.configure(text=f"Could not request a scan: {type(exc).__name__}")

    def _support_add_device(self):
        """Run a supported-device discovery scan; never create a nonfunctional placeholder."""
        import time
        dialog = tk.Toplevel(self.root)
        dialog.title("Add / find a device")
        dialog.transient(self.root)
        dialog.resizable(True, False)
        dialog.minsize(500, 360)
        dialog.configure(bg=self.c["window"])
        self._apply_dialog_titlebar_theme(dialog)
        body = tk.Frame(dialog, bg=self.c["window"], padx=22, pady=20)
        body.pack(fill="both", expand=True)
        self._label(body, "Add / find a device", size=16, bold=True, bg=self.c["window"]).pack(anchor="w")
        self._label(
            body,
            "Pair in Windows or connect a receiver. Unsupported devices are not queried.",
            size=9, color=self.c["muted"], bg=self.c["window"], wraplength=540, justify="left",
        ).pack(anchor="w", pady=(6, 12))
        result_card = self._card(body, padding=14)
        result_card.pack(fill="both", expand=True)
        self._label(result_card, "DISCOVERED SUPPORTED DEVICES", size=8, bold=True,
                    color=self.c["muted"], bg=self.c["card"]).pack(anchor="w", pady=(0, 8))
        results_frame = tk.Frame(result_card, bg=self.c["card"])
        results_frame.pack(fill="both", expand=True)
        result_message = self._label(
            results_frame, "Run a scan to check connected devices.", size=9,
            color=self.c["muted"], bg=self.c["card"], justify="left", anchor="w", wraplength=500,
        )
        result_message.pack(fill="x", anchor="w")
        unknown_frame = tk.Frame(result_card, bg=self.c["card"])
        unknown_frame.pack(fill="x", pady=(10, 0))
        unknown_label = self._label(
            unknown_frame, "No unrecognized HID interfaces reported yet.", size=8,
            color=self.c["muted"], bg=self.c["card"], anchor="w", justify="left", wraplength=500,
        )
        unknown_label.pack(side="left", fill="x", expand=True, anchor="w")
        copy_signatures_button = self._button(
            unknown_frame, "Copy interface IDs", lambda: copy_signatures(),
        )
        copy_signatures_button.pack(side="right", padx=(10, 0))
        scan_status = self._label(body, "", size=8, color=self.c["muted"], bg=self.c["window"])
        scan_status.pack(anchor="w", pady=(8, 0))
        buttons = tk.Frame(body, bg=self.c["window"])
        buttons.pack(fill="x", pady=(12, 0))

        def open_bluetooth_settings():
            try:
                import os
                if os.name == "nt":
                    os.startfile("ms-settings:bluetooth")
                else:
                    scan_status.configure(text="Bluetooth pairing settings are available on Windows.")
            except Exception as exc:
                scan_status.configure(text=f"Could not open Bluetooth settings: {type(exc).__name__}")

        def get_hid_diagnostic():
            health = self.app.service.source_health.get("windows-hid", {})
            return str(health.get("last_diagnostic") or "")

        def copy_signatures():
            diagnostic = get_hid_diagnostic()
            signatures = re.findall(
                r"(?i)([0-9a-f]{4}:[0-9a-f]{4}\s+page\s+[0-9a-f]{4}\s+usage\s+[0-9a-f]{4})",
                diagnostic,
            )
            signatures = list(dict.fromkeys(item.upper() for item in signatures))
            if not signatures:
                scan_status.configure(text="No unknown HID interface signatures are available to copy yet.")
                return
            payload = "PBM unqueried HID interface signatures (metadata only):\n" + "\n".join(signatures)
            try:
                dialog.clipboard_clear()
                dialog.clipboard_append(payload)
                scan_status.configure(text=f"Copied {len(signatures)} interface signature(s). Share these with the device model and connection type.")
            except tk.TclError:
                scan_status.configure(text="Could not copy interface signatures.")

        def update_results():
            for child in results_frame.winfo_children():
                if child is not result_message:
                    child.destroy()
            snapshots = tuple(self.app.service.snapshots(include_hidden=True))
            connected = [snap for snap in snapshots if snap.connection_state == ConnectionState.CONNECTED]
            if not connected:
                result_message.configure(
                    text="No recognized supported devices are connected yet. Make sure the device is powered on, paired in Windows, or connected through its receiver, then scan again."
                )
                result_message.pack(fill="x", anchor="w")
            else:
                result_message.pack_forget()
                for snap in connected:
                    row = tk.Frame(results_frame, bg=self.c["surface"], padx=10, pady=8)
                    row.pack(fill="x", pady=3)
                    device = snap.device
                    obs = snap.latest_observation
                    value = "Battery unavailable" if obs is None or obs.level is None else f"{obs.level}%"
                    if snap.is_battery_stale and obs is not None and obs.level is not None:
                        value += " · last known"
                    self._label(row, device.display_name, size=9, bold=True,
                                bg=self.c["surface"]).pack(side="left", anchor="w")
                    self._label(
                        row, f"{device.kind.value.replace('_', ' ').title()} · {value}",
                        size=8, color=self.c["muted"], bg=self.c["surface"],
                    ).pack(side="right", anchor="e")
            diagnostic = get_hid_diagnostic()
            match = re.search(r"Unqueried HID candidates:\s*(\d+)", diagnostic, flags=re.I)
            count = int(match.group(1)) if match else 0
            signatures = re.findall(
                r"(?i)([0-9a-f]{4}:[0-9a-f]{4}\s+page\s+[0-9a-f]{4}\s+usage\s+[0-9a-f]{4})",
                diagnostic,
            )
            signatures = list(dict.fromkeys(item.upper() for item in signatures))
            unknown_label.configure(
                text=(f"{count} unrecognized HID interface signatures were detected. They were not queried. "
                      "Copy the interface IDs and share them with the device model and connection type so support can be evaluated."
                      if count else "No unrecognized HID interfaces reported by the latest scan."),
            )
            copy_signatures_button.configure(state="normal" if signatures else "disabled")

        def scan():
            try:
                before = {
                    key: int(value.get("scans", 0))
                    for key, value in self.app.service.source_health.items()
                }
                self.app.service.wake()
                scan_button.configure(state="disabled")
                scan_status.configure(text="Scanning Bluetooth and supported HID readers…")
                deadline = time.monotonic() + 15.0

                def poll_completion():
                    if not dialog.winfo_exists():
                        return
                    current = self.app.service.source_health
                    finished = bool(before) and all(
                        int(current.get(key, {}).get("scans", 0)) > count
                        for key, count in before.items()
                    )
                    if finished or time.monotonic() >= deadline:
                        self.app.refresh_view(force=True)
                        update_results()
                        scan_button.configure(state="normal")
                        scan_status.configure(
                            text="Scan complete." if finished else "Scan is taking longer than expected; current results are shown."
                        )
                        return
                    self.root.after(250, poll_completion)

                self.root.after(200, poll_completion)
            except Exception as exc:
                scan_button.configure(state="normal")
                scan_status.configure(text=f"Could not start scan: {type(exc).__name__}")

        self._button(buttons, "Open Bluetooth settings", open_bluetooth_settings).pack(side="left", padx=(0, 8))
        scan_button = self._button(buttons, "Scan now", scan, active=True)
        scan_button.pack(side="left")
        self._button(buttons, "Close", dialog.destroy).pack(side="right")
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_width()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        update_results()
        scan_button.focus_set()

    def _support_review_devices(self):
        self.show_page("settings")
        self._set_settings_category("Devices")
        self.status_label.configure(text="Review hidden devices and visibility preferences here.")

    def _support_view_diagnostic_log(self):
        """Open the local crash/diagnostic log in a themed, read-only viewer."""
        dialog = tk.Toplevel(self.root)
        dialog.title("PBM diagnostic log")
        dialog.transient(self.root)
        dialog.configure(bg=self.c["window"])
        dialog.geometry("860x560")
        dialog.minsize(520, 340)
        self._apply_dialog_titlebar_theme(dialog)

        header = tk.Frame(dialog, bg=self.c["window"], padx=16, pady=12)
        header.pack(fill="x")
        self._label(header, "Application diagnostic log", size=13, bold=True,
                    bg=self.c["window"]).pack(anchor="w")
        self._label(
            header,
            "Application logs stay on this PC.",
            size=8, color=self.c["muted"], bg=self.c["window"],
        ).pack(anchor="w", pady=(3, 0))
        body = tk.Frame(dialog, bg=self.c["window"], padx=16)
        body.pack(fill="both", expand=True)
        text_widget = tk.Text(
            body, wrap="word", state="normal", bg=self.c["surface"],
            fg=self.c["text"], insertbackground=self.c["text"],
            selectbackground=self.c["accent_dim"], relief="flat", bd=0,
            padx=12, pady=10, font=(self.font_family, 9),
        )
        scroll = ttk.Scrollbar(body, orient="vertical", command=text_widget.yview,
                               style="PBM.Vertical.TScrollbar")
        text_widget.configure(yscrollcommand=scroll.set)
        text_widget.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        content = getattr(self.app, "read_diagnostic_log", lambda: "")()
        text_widget.insert("1.0", content.strip() or "No diagnostic entries yet. If PBM encounters an error, details will appear here.")
        text_widget.configure(state="disabled")
        footer = tk.Frame(dialog, bg=self.c["window"], padx=16, pady=12)
        footer.pack(fill="x")
        self._button(footer, "Export log", self._support_export_diagnostic_log).pack(side="left")
        self._button(footer, "Open log folder", self._support_open_diagnostic_folder).pack(side="left", padx=(8, 0))
        self._button(footer, "Close", dialog.destroy).pack(side="right")
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_width()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")

    def _support_export_diagnostic_log(self):
        content = getattr(self.app, "read_diagnostic_log", lambda: "")()
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Export PBM diagnostic log",
            defaultextension=".log", initialfile="PBM-diagnostics.log",
            filetypes=(("Log file", "*.log"), ("Text file", "*.txt")),
        )
        if not destination:
            return
        try:
            from ..support import _redact_crash_log
            safe_content = _redact_crash_log(content) if content else "No diagnostic entries yet.\n"
            Path(destination).write_text(safe_content, encoding="utf-8")
            self.set_status("Diagnostic log exported.")
        except OSError as exc:
            messagebox.showerror("Could not export diagnostic log", str(exc), parent=self.root)

    def _support_open_diagnostic_folder(self):
        try:
            folder = Path(getattr(self.app, "_diagnostic_log_path", self.app.database.path)).expanduser().resolve().parent
            folder.mkdir(parents=True, exist_ok=True)
            import os
            if hasattr(os, "startfile"):
                os.startfile(str(folder))
            else:
                messagebox.showinfo("PBM diagnostic folder", str(folder), parent=self.root)
        except Exception as exc:
            messagebox.showerror("Could not open diagnostic folder", str(exc), parent=self.root)

    def _support_open_data_folder(self):
        try:
            import os
            folder = Path(self.app.database.path).expanduser().resolve().parent
            folder.mkdir(parents=True, exist_ok=True)
            if hasattr(os, "startfile"):
                os.startfile(str(folder))
            else:
                messagebox.showinfo("PBM data folder", str(folder), parent=self.root)
        except Exception as exc:
            messagebox.showerror("Could not open data folder", str(exc), parent=self.root)

    def ui_layout_diagnostics(self) -> dict:
        """Return privacy-safe geometry/state useful for diagnosing UI layout glitches."""
        def size(widget):
            if widget is None:
                return None
            try:
                if not widget.winfo_exists():
                    return None
                return {"width_px": int(widget.winfo_width()), "height_px": int(widget.winfo_height())}
            except tk.TclError:
                return None

        window = size(self.root)
        try:
            screen = {"width_px": int(self.root.winfo_screenwidth()),
                      "height_px": int(self.root.winfo_screenheight())}
            scaling = float(self.root.tk.call("tk", "scaling"))
        except (tk.TclError, TypeError, ValueError):
            screen, scaling = None, None

        checked_labels = truncated_labels = overflow_labels = 0
        checked_battery_values = clipped_battery_values = 0
        for value_label in tuple(getattr(self, "_card_value_labels", {}).values()):
            try:
                if value_label.winfo_exists():
                    checked_battery_values += 1
                    value_text = str(value_label.cget("text"))
                    from tkinter import font as tkfont
                    measured_font = tkfont.Font(root=self.root, font=value_label.cget("font"))
                    width = max(0, int(value_label.winfo_width()))
                    clipped_battery_values += int(
                        width > 0 and measured_font.measure(value_text) > width + 2
                    )
            except (tk.TclError, TypeError, ValueError):
                continue
        for card in tuple(self._card_frames.values()):
            stack = [card]
            while stack:
                widget = stack.pop()
                try:
                    stack.extend(widget.winfo_children())
                except tk.TclError:
                    continue
                full_text = getattr(widget, "_pbm_full_text", None)
                measure_font = getattr(widget, "_pbm_measure_font", None)
                if full_text is None or measure_font is None:
                    continue
                try:
                    checked_labels += 1
                    shown = str(widget.cget("text"))
                    truncated_labels += int(shown != str(full_text))
                    width = max(0, int(widget.winfo_width()))
                    overflow_labels += int(width > 0 and measure_font.measure(shown) > width + 2)
                except (tk.TclError, TypeError, ValueError):
                    continue

        dashboard_page = self.pages.get("devices")
        history_page = self.pages.get("history")
        detail_page = self.pages.get("device_details")
        card_sizes = []
        for card in tuple(self._card_frames.values()):
            dimensions = size(card)
            if dimensions and dimensions["width_px"] > 1 and dimensions["height_px"] > 1:
                card_sizes.append(dimensions)
        def extent(values, key, method):
            measured = [int(value[key]) for value in values]
            return method(measured) if measured else None
        try:
            mounted_pages = [key for key, value in self.pages.items() if value.winfo_manager() == "place"]
        except tk.TclError:
            mounted_pages = []
        return {
            "active_page": self.active_page,
            "window": window,
            "screen": screen,
            "tk_scaling": scaling,
            "mounted_pages": mounted_pages,
            "page_refresh_counts": dict(self._page_refresh_counts),
            "dashboard": {
                "mounted": bool(dashboard_page and dashboard_page.winfo_manager() == "place"),
                "size": size(dashboard_page),
                "device_canvas": size(getattr(self, "device_canvas", None)),
                "active_quick_filter": getattr(self, "dashboard_filter", "all"),
                "base_visible_device_count": len(self._dashboard_base_snapshots()),
                "quick_filter_result_count": len(self._filtered_dashboard_snapshots()),
                "device_card_count": len(self._card_frames),
                "measured_device_card_count": len(card_sizes),
                "card_width_min_px": extent(card_sizes, "width_px", min),
                "card_width_max_px": extent(card_sizes, "width_px", max),
                "card_height_min_px": extent(card_sizes, "height_px", min),
                "card_height_max_px": extent(card_sizes, "height_px", max),
                "grid_columns": getattr(self, "_device_grid_columns", None),
                "checked_card_labels": checked_labels,
                "truncated_card_labels": truncated_labels,
                "overflowing_card_labels": overflow_labels,
                "checked_battery_values": checked_battery_values,
                "clipped_battery_values": clipped_battery_values,
                "minimum_card_width_target_px": DASHBOARD_MIN_CARD_WIDTH,
            },
            "settings_performance": {
                "device_preference_rows": len(getattr(self, "_device_pref_row_widgets", {})),
                "device_preference_rows_rebuilds": getattr(self, "_device_pref_rows_rebuild_count", 0),
                "scrollregion_updates": getattr(self, "_settings_scrollregion_update_count", 0),
                "active_category": getattr(self, "active_settings_category", None),
            },
            "history": {
                "built": history_page is not None,
                "size": size(history_page),
                "device_switcher_size": size(getattr(self, "history_device_switcher", None)),
                "device_group_counts": {
                    key: len(values) for key, values in getattr(self, "_history_device_groups", {}).items()
                },
                "chart_size": size(getattr(self, "history_chart", None)),
                "chart_expanded": bool(self._history_chart_expanded),
                "collapsed_groups": dict(getattr(self, "_history_device_collapsed", {})),
            },
            "device_details": {
                "built": detail_page is not None,
                "size": size(detail_page),
                "scroll_area_size": size(getattr(self, "detail_canvas_scroller", None)),
                "chart_size": size(getattr(self, "detail_chart", None)),
                "chart_expanded": bool(self._detail_chart_expanded),
            },
        }

    def _support_export_bundle(self):
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Save PBM support bundle",
            defaultextension=".zip", initialfile="PBM-support-bundle.zip",
            filetypes=(("ZIP archive", "*.zip"),),
        )
        if not destination:
            return
        try:
            refresh_diagnostics = getattr(self.app, "refresh_performance_diagnostics", None)
            if callable(refresh_diagnostics):
                refresh_diagnostics()
            from ..support import build_support_report, write_support_bundle
            snapshots = self.app.service.snapshots(include_hidden=True)
            report = build_support_report(
                self.app.settings, snapshots,
                errors=self.app.service.errors,
                source_ids=self.app.service.source_ids,
                source_health=self.app.service.source_health,
                runtime_health=self.app.service.runtime_diagnostics(),
                database_health=self.app.database.diagnostics(),
                ui_errors=getattr(self.app, "_ui_errors", ()),
                performance_metrics={
                    **(getattr(self.app, "performance_metrics", {}) or {}),
                    "ui_timing": getattr(self.app, "ui_timing_metrics", {}),
                    "extended_capture": (
                        getattr(self.app, "_last_extended_diagnostic_capture", None)
                        or ({
                            "status": "in_progress",
                            "elapsed_seconds": round(max(0.0, time.monotonic() - (getattr(self.app, "_extended_diagnostic_capture_started_monotonic", None) or time.monotonic())), 1),
                            "note": "Capture is still running; start or complete it before exporting a full extended window.",
                        } if getattr(self.app, "_extended_diagnostic_capture_active", False) else None)
                    ),
                },
                ui_diagnostics=self.ui_layout_diagnostics(),
                reader_diagnostics=getattr(self.app.service, "diagnostics", ()),
                usage_diagnostics=(
                    self.app.usage_tracker.diagnostics()
                    if getattr(self.app, "usage_tracker", None) is not None else {}
                ),
            )
            write_support_bundle(
                Path(destination), report,
                crash_log=getattr(self.app, "read_diagnostic_log", lambda: "")(),
            )
            db_status = report.get("database_health", {}).get("status", "unknown")
            self.status_label.configure(
                text=f"Support bundle created · database check: {db_status}. Review device names before sharing."
            )
        except Exception as exc:
            messagebox.showerror("Support bundle failed", str(exc), parent=self.root)

    def _device_preference_value_changed(self, *_args):
        if not self._syncing_device_preferences and not getattr(self, "_settings_tracking_suspended", False):
            self._set_settings_dirty(True)

    def sync_device_preference_state(self, device_id: str, *, show_tray=None, show_dashboard=None,
                                     name=None, kind=None):
        """Synchronize a committed device preference into the Settings controls.

        Dashboard card actions write through immediately; reflect those committed
        values in Settings without marking the page dirty or overwriting unrelated
        edits the user may still have pending there.
        """
        values = self._device_pref_vars.get(device_id)
        if not values:
            return
        self._syncing_device_preferences = True
        try:
            updates = {
                "show_tray": show_tray,
                "show_dashboard": show_dashboard,
                "name": name,
                "kind": kind,
            }
            for key, value in updates.items():
                if value is not None and key in values:
                    values[key].set(value)
        finally:
            self._syncing_device_preferences = False

    def _refresh_device_preferences(self, *, force_values=False):
        if not hasattr(self, "device_preferences_rows"):
            return
        devices = ordered_devices(self.app.database.list_devices(), self.app.settings.device_order)
        ids = [device.id for device in devices]
        identities_changed = not self._device_pref_vars or set(ids) != set(self._device_pref_vars)
        if identities_changed:
            self._device_pref_vars = {}
            for device in devices:
                self._device_pref_vars[device.id] = {
                    "name": tk.StringVar(value=device.display_name),
                    "kind": tk.StringVar(value=device.kind.value.replace("_", " ").title()),
                    "show_dashboard": tk.BooleanVar(value=not device.hidden),
                    "show_tray": tk.BooleanVar(value=device.show_in_tray),
                }
                for variable in self._device_pref_vars[device.id].values():
                    variable.trace_add("write", self._device_preference_value_changed)
        # When returning to Settings, reload committed values so quick actions
        # performed on Dashboard cannot leave stale checkboxes behind. Preserve
        # intentionally staged edits until they are saved or discarded.
        if identities_changed or force_values or not getattr(self, "_settings_dirty", False):
            self._syncing_device_preferences = True
            try:
                for device in devices:
                    values = self._device_pref_vars[device.id]
                    values["name"].set(device.display_name)
                    values["kind"].set(device.kind.value.replace("_", " ").title())
                    values["show_dashboard"].set(not device.hidden)
                    values["show_tray"].set(device.show_in_tray)
            finally:
                self._syncing_device_preferences = False
        self._device_pref_order = ids if not self._device_pref_order or set(ids) != set(self._device_pref_order) else [
            device_id for device_id in self._device_pref_order if device_id in set(ids)
        ] + [device_id for device_id in ids if device_id not in self._device_pref_order]
        self._draw_device_preference_rows(devices)

    def _draw_device_preference_rows(self, devices=None):
        if not hasattr(self, "device_preferences_rows"):
            return
        by_id = {device.id: device for device in (devices or self.app.database.list_devices())}
        ordered = [by_id[device_id] for device_id in self._device_pref_order if device_id in by_id]
        render_signature = tuple(
            (device.id, device.name, device.display_name, device.kind.value)
            for device in ordered
        )
        existing_rows = getattr(self, "_device_pref_row_widgets", {})
        if (
            render_signature == getattr(self, "_device_pref_render_signature", None)
            and len(existing_rows) == len(ordered)
            and all(row.winfo_exists() for row in existing_rows.values())
        ):
            return
        for child in self.device_preferences_rows.winfo_children():
            child.destroy()
        self._device_pref_row_widgets = {}
        self._drag_indicator = None
        self._device_pref_render_signature = render_signature
        self._device_pref_rows_rebuild_count = (
            getattr(self, "_device_pref_rows_rebuild_count", 0) + 1
        )
        if not ordered:
            self._label(self.device_preferences_rows, "No devices have been registered yet.", size=9,
                        color=self.c["muted"], bg=self.c["card"]).pack(anchor="w", pady=6)
            return
        header = tk.Frame(self.device_preferences_rows, bg=self.c["card"])
        header.pack(fill="x", pady=(0, 5))
        self._label(header, "DEVICE NAME", size=8, color=self.c["subtle"], bg=self.c["card"], bold=True).pack(side="left")
        self._label(header, "SHOW IN (INDEPENDENT)", size=8, color=self.c["subtle"], bg=self.c["card"], bold=True).pack(side="right", padx=(0, 66))
        for index, device in enumerate(ordered):
            vars_for_device = self._device_pref_vars[device.id]
            row = tk.Frame(self.device_preferences_rows, bg=self.c["surface"], padx=9, pady=8,
                           highlightbackground=self.c["border"], highlightthickness=1)
            row.pack(fill="x", pady=3)
            row._pbm_device_id = device.id
            self._device_pref_row_widgets[device.id] = row
            grip = tk.Label(
                row, text="⠿", bg=self.c["surface"], fg=self.c["subtle"],
                font=(self.font_family, 18, "bold"), cursor="fleur", padx=7,
            )
            grip.pack(side="left", padx=(0, 5))
            grip.bind("<ButtonPress-1>", lambda event, did=device.id: self._begin_device_drag(event, did))
            grip.bind("<B1-Motion>", self._track_device_drag)
            grip.bind("<ButtonRelease-1>", self._finish_device_drag)
            left = tk.Frame(row, bg=self.c["surface"])
            left.pack(side="left", fill="x", expand=True)
            self._label(left, device.name, size=8, color=self.c["subtle"], bg=self.c["surface"]).pack(anchor="w")
            entry = tk.Entry(
                left, textvariable=vars_for_device["name"], width=31,
                bg=self.c["card"], fg=self.c["text"], insertbackground=self.c["text"],
                relief="flat", highlightthickness=1, highlightbackground=self.c["border"],
                highlightcolor=self.c["accent"], font=(self.font_family, self._scaled_font(9)),
            )
            entry.pack(fill="x", pady=(4, 0))
            category_row = tk.Frame(left, bg=self.c["surface"])
            category_row.pack(fill="x", pady=(5, 0))
            self._label(category_row, "Category", size=8, color=self.c["muted"],
                        bg=self.c["surface"]).pack(side="left", padx=(0, 7))
            kind_values = ("Mouse", "Keyboard", "Headset", "Earbuds", "Speaker", "Controller",
                           "Microphone", "Webcam", "Smartwatch", "Phone", "Tracker", "Display",
                           "Smart Home", "Other", "Unknown")
            kind_box = ttk.Combobox(category_row, textvariable=vars_for_device["kind"],
                                    values=kind_values, state="readonly", width=16,
                                    style="PBM.TCombobox")
            kind_box.pack(side="left")
            kind_box.bind("<<ComboboxSelected>>", lambda _event: self._set_settings_dirty(True))
            toggles = tk.Frame(row, bg=self.c["surface"])
            toggles.pack(side="left", padx=(8, 8))
            self._checkbox(
                toggles, text="Dashboard", variable=vars_for_device["show_dashboard"],
                bg=self.c["surface"], fg=self.c["muted"], selectcolor=self.c["card"],
                activebackground=self.c["surface"], activeforeground=self.c["text"],
                font=(self.font_family, self._scaled_font(8)),
            ).pack(anchor="w")
            self._checkbox(
                toggles, text="Tray", variable=vars_for_device["show_tray"],
                bg=self.c["surface"], fg=self.c["muted"], selectcolor=self.c["card"],
                activebackground=self.c["surface"], activeforeground=self.c["text"],
                font=(self.font_family, self._scaled_font(8)),
            ).pack(anchor="w")
            order_controls = tk.Frame(row, bg=self.c["surface"])
            order_controls.pack(side="right")
            up = self._button(order_controls, "↑", lambda did=device.id: self._move_device_preference(did, -1), width=2)
            up.pack(side="left", padx=2)
            down = self._button(order_controls, "↓", lambda did=device.id: self._move_device_preference(did, 1), width=2)
            down.pack(side="left", padx=2)
            if index == 0:
                up.configure(state="disabled")
            if index == len(ordered) - 1:
                down.configure(state="disabled")

    def _begin_device_drag(self, event, device_id: str):
        row = self._device_pref_row_widgets.get(device_id)
        if row is None:
            return "break"
        self._drag_device_id = device_id
        self._drag_target_index = self._device_pref_order.index(device_id)
        self._drag_source_row = row
        row.configure(highlightbackground=self.c["accent"], highlightthickness=2, bg=self.c["card_hover"])
        indicator = tk.Frame(
            self.device_preferences_rows, bg=self.c["accent_dim"], height=24,
            bd=0, highlightbackground=self.c["accent"], highlightthickness=1,
        )
        indicator.pack_propagate(False)
        tk.Label(
            indicator, text="DROP HERE", bg=self.c["accent_dim"], fg=self.c["accent_foreground"],
            font=(self.font_family, 8, "bold"),
        ).pack(expand=True)
        self._drag_indicator = indicator
        self._position_drag_indicator(self._drag_target_index)
        self.status_label.configure(text="Drag to a highlighted insertion point; release to place the device.")
        return "break"

    def _drag_target_for_y(self, y_root: int) -> int:
        moving_id = self._drag_device_id
        remaining = [device_id for device_id in self._device_pref_order if device_id != moving_id]
        for index, device_id in enumerate(remaining):
            row = self._device_pref_row_widgets.get(device_id)
            if row is None:
                continue
            midpoint = row.winfo_rooty() + max(1, row.winfo_height()) / 2
            if y_root < midpoint:
                return index
        return len(remaining)

    def _position_drag_indicator(self, target_index: int):
        indicator = self._drag_indicator
        if indicator is None:
            return
        remaining = [device_id for device_id in self._device_pref_order if device_id != self._drag_device_id]
        target_widget = None
        if target_index < len(remaining):
            target_widget = self._device_pref_row_widgets.get(remaining[target_index])
        indicator.pack_forget()
        if target_widget is not None:
            indicator.pack(fill="x", before=target_widget, pady=(3, 3))
        else:
            indicator.pack(fill="x", pady=(3, 3))
        self.root.update_idletasks()

    def _track_device_drag(self, event):
        if not self._drag_device_id:
            return "break"
        try:
            target_index = self._drag_target_for_y(int(event.y_root))
            if target_index != self._drag_target_index:
                self._drag_target_index = target_index
                self._position_drag_indicator(target_index)
            device = self.app.database.get_device(self._drag_device_id)
            label = device.display_name if device else "Device"
            self.status_label.configure(text=f"Moving {label} · drop position {target_index + 1} of {len(self._device_pref_order)}")
        except tk.TclError:
            pass
        return "break"

    def _finish_device_drag(self, event):
        device_id = self._drag_device_id
        target_index = self._drag_target_index
        source_row = self._drag_source_row
        indicator = self._drag_indicator
        self._drag_device_id = None
        self._drag_target_index = None
        self._drag_source_row = None
        self._drag_indicator = None
        try:
            if indicator is not None:
                indicator.destroy()
            if source_row is not None and source_row.winfo_exists():
                source_row.configure(highlightbackground=self.c["border"], highlightthickness=1,
                                     bg=self.c["surface"])
        except tk.TclError:
            pass
        if not device_id or target_index is None:
            return "break"
        self._device_pref_order = reordered_device_order(self._device_pref_order, device_id, target_index)
        self._draw_device_preference_rows()
        self._set_settings_dirty(True)
        self.status_label.configure(text="Device order changed. Save device preferences to keep it.")
        return "break"

    def reset_tray_controls(self):
        """Keep the Dashboard quick-reset immediate; Settings edits remain staged."""
        if self.active_page == "settings" and hasattr(self, "settings_mode_var"):
            self.settings_mode_var.set(AppSettings().tray_display_mode)
            self.settings_offline_var.set(AppSettings().show_offline_devices)
            self._settings_value_changed()
            return
        if not self.app.reset_tray_controls():
            return
        self.mode_var.set(self.app.settings.tray_display_mode)
        self.offline_var.set(self.app.settings.show_offline_devices)
        self.status_label.configure(text="Tray controls restored to their defaults.")

    def _reset_sizing_values(self):
        defaults = AppSettings()
        self.ui_font_size_var.set(defaults.font_size)
        self.ui_icon_size_var.set(defaults.icon_size)
        self._set_settings_dirty(True)

    def reset_appearance(self):
        defaults = AppSettings()
        self.theme_var.set(defaults.theme)
        self.accent_color_var.set(defaults.accent_color)
        self._refresh_accent_chips()
        if hasattr(self, "show_device_names_var"):
            self.show_device_names_var.set(defaults.show_device_names_in_tray)
            self.show_detailed_tooltips_var.set(defaults.show_detailed_tooltips)
        self._set_settings_dirty(True)

    def reset_history_settings(self):
        """Stage the default history retention; deletion waits for Save confirmation."""
        self.history_forever_var.set(False)
        self.history_days_var.set(30)
        self._toggle_history_days()
        self._set_settings_dirty(True)

    def reset_display_settings(self):
        self.stale_minutes_var.set(5)
        self._set_settings_dirty(True)

    def reset_display_customization(self):
        self.ui_font_size_var.set(12)
        self.ui_icon_size_var.set(64)
        self._set_settings_dirty(True)

    def reset_device_preferences(self):
        """Stage default device names/visibility/order without writing until Save."""
        from ..models import DeviceKind
        devices = sorted(self.app.database.list_devices(), key=lambda d: (d.created_at, d.id))
        self._refresh_device_preferences(force_values=True)
        self._settings_tracking_suspended = True
        try:
            self.show_wired_var.set(True)
            self._device_pref_order = [device.id for device in devices]
            for device in devices:
                values = self._device_pref_vars.get(device.id)
                if not values:
                    continue
                values["name"].set(device.name)
                values["kind"].set(device.kind.value.replace("_", " ").title())
                values["show_dashboard"].set(True)
                values["show_tray"].set(True)
        finally:
            self._settings_tracking_suspended = False
        self._draw_device_preference_rows(devices)
        self._set_settings_dirty(True)
        self.status_label.configure(text="Device defaults staged. Save to apply, or Discard to undo.")

    def reset_startup_setting(self):
        self.startup_var.set(False)
        self._set_settings_dirty(True)

    def discard_settings_changes(self):
        """Restore every Settings control from committed config/database state."""
        self._settings_tracking_suspended = True
        try:
            settings = self.app.settings
            self.theme_var.set(settings.theme)
            self.ui_font_size_var.set(settings.font_size)
            self.ui_icon_size_var.set(settings.icon_size)
            self.accent_color_var.set(getattr(settings, "accent_color", "#9565F7"))
            self.settings_mode_var.set(settings.tray_display_mode)
            self.settings_offline_var.set(settings.show_offline_devices)
            self.show_wired_var.set(settings.show_wired_devices)
            self.show_device_names_var.set(settings.show_device_names_in_tray)
            self.show_detailed_tooltips_var.set(settings.show_detailed_tooltips)
            self.history_forever_var.set(settings.history_retention_days is None)
            self.history_days_var.set(settings.history_retention_days or 30)
            self.stale_minutes_var.set(settings.stale_retention_minutes)
            self.startup_var.set(settings.start_with_windows)
            self.settings_notifications_var.set(settings.notifications_enabled)
            self.notification_threshold_var.set(settings.low_battery_threshold)
            self.notification_cooldown_var.set(settings.notification_cooldown_minutes)
            self.notification_charging_var.set(settings.charging_started_notifications)
            self.notification_full_var.set(settings.fully_charged_notifications)
            configured = getattr(settings, "system_battery_charge_target_percent", None)
            self.laptop_charge_target_var.set("Auto" if configured is None else f"{configured}%")
            self.usage_tracking_var.set(bool(getattr(settings, "usage_tracking_enabled", True)))
            self.usage_idle_minutes_var.set(int(getattr(settings, "usage_idle_minutes", 5) or 5))
            disabled = set(settings.disabled_notification_device_ids)
            thresholds = settings.device_low_battery_thresholds
            for device_id, values in self._notification_device_vars.items():
                values["enabled"].set(device_id not in disabled)
                values["threshold"].set(thresholds.get(device_id, 0))
            self._device_pref_order = []
            self._refresh_device_preferences(force_values=True)
            self._refresh_notification_settings_rows(force=True)
            self._reset_all_pending = False
            self._toggle_history_days()
            self._refresh_theme_choice_buttons()
            self._refresh_accent_chips()
        finally:
            self._settings_tracking_suspended = False
        self._set_settings_dirty(False)
        self._queue_settings_preview_redraw()
        self.status_label.configure(text="Unsaved settings discarded. Saved preferences were restored.")

    def save_all_settings(self) -> bool:
        """Validate and persist every editable settings control as one action."""
        from copy import deepcopy

        old_settings = deepcopy(self.app.settings)
        old_devices = self.app.database.list_devices() if hasattr(self.app, "database") else []
        startup_applied = False
        devices_saved = False
        history_retention_applied = False
        stale_retention_applied = False
        theme = self.theme_var.get()
        accent_color = self.accent_color_var.get().upper()
        tray_mode = self.settings_mode_var.get()
        show_offline = bool(self.settings_offline_var.get())
        notifications_enabled = bool(self.settings_notifications_var.get())
        show_device_names = bool(self.show_device_names_var.get())
        show_detailed_tooltips = bool(self.show_detailed_tooltips_var.get())

        try:
            history_days = None if self.history_forever_var.get() else int(self.history_days_var.get())
            stale_minutes = int(self.stale_minutes_var.get())
            target_text = str(self.laptop_charge_target_var.get()).strip()
            laptop_charge_target = None if target_text.casefold() == "auto" else int(target_text.rstrip("%"))
            font_size = int(self.ui_font_size_var.get())
            icon_size = int(self.ui_icon_size_var.get())
            startup_enabled = bool(self.startup_var.get())
            wired_enabled = bool(self.show_wired_var.get())
            notification_threshold = int(self.notification_threshold_var.get())
            notification_cooldown = int(self.notification_cooldown_var.get())
            charging_notifications = bool(self.notification_charging_var.get())
            full_notifications = bool(self.notification_full_var.get())
            usage_tracking_enabled = bool(self.usage_tracking_var.get())
            usage_idle_minutes = int(self.usage_idle_minutes_var.get())
            disabled_notification_devices = [
                device_id for device_id, values in self._notification_device_vars.items()
                if not bool(values["enabled"].get())
            ]
            notification_overrides = {}
            for device_id, values in self._notification_device_vars.items():
                override = int(values["threshold"].get())
                if not 0 <= override <= 100:
                    raise ValueError("Per-device alert thresholds must be between 0 and 100%.")
                if override:
                    notification_overrides[device_id] = override

            if history_days is not None and not 1 <= history_days <= 36500:
                raise ValueError("History retention must be between 1 and 36,500 days, or indefinite.")
            if not 0 <= stale_minutes <= 1440:
                raise ValueError("Offline-device display must be between 0 and 1,440 minutes.")
            if laptop_charge_target is not None and not 50 <= laptop_charge_target <= 100:
                raise ValueError("Laptop charging target must be Auto or between 50% and 100%.")
            if not 8 <= font_size <= 24:
                raise ValueError("Interface font size must be between 8 and 24 pt.")
            if not 48 <= icon_size <= 128:
                raise ValueError("Device and tray icon size must be between 48 and 128 px.")
            if theme not in ("system", "dark", "light"):
                raise ValueError("Choose System, Dark, or Light appearance.")
            if accent_color not in ACCENT_DIM:
                raise ValueError("Choose one of the available accent colors.")
            if tray_mode not in ("individual", "combined"):
                raise ValueError("Choose Individual or Combined tray icon mode.")
            if not 1 <= notification_threshold <= 100:
                raise ValueError("The global low-battery threshold must be between 1 and 100%.")
            if not 0 <= notification_cooldown <= 1440:
                raise ValueError("The notification cooldown must be between 0 and 1,440 minutes.")
            if not 1 <= usage_idle_minutes <= 60:
                raise ValueError("The Usage idle threshold must be between 1 and 60 minutes.")

            old_days = self.app.settings.history_retention_days
            destructive = history_days is not None and (old_days is None or history_days < old_days)
            if destructive and not messagebox.askyesno(
                "Reduce history retention?",
                "Battery samples and events older than the new retention period will be permanently deleted. Continue?",
                parent=self.root,
            ):
                return False

            if self._reset_all_pending:
                defaults = AppSettings()
                self.app.settings.__dict__.clear()
                self.app.settings.__dict__.update(deepcopy(defaults.__dict__))

            self.app.settings.history_retention_days = history_days
            self.app.settings.stale_retention_minutes = stale_minutes
            self.app.settings.system_battery_charge_target_percent = laptop_charge_target
            self.app.settings.font_size = font_size
            self.app.settings.icon_size = icon_size
            self.app.settings.show_wired_devices = wired_enabled
            self.app.settings.tray_display_mode = tray_mode
            self.app.settings.show_offline_devices = show_offline
            self.app.settings.notifications_enabled = notifications_enabled
            self.app.settings.low_battery_threshold = notification_threshold
            self.app.settings.notification_cooldown_minutes = notification_cooldown
            self.app.settings.charging_started_notifications = charging_notifications
            self.app.settings.fully_charged_notifications = full_notifications
            self.app.settings.usage_tracking_enabled = usage_tracking_enabled
            self.app.settings.usage_idle_minutes = usage_idle_minutes
            self.app.settings.disabled_notification_device_ids = disabled_notification_devices
            self.app.settings.device_low_battery_thresholds = notification_overrides
            self.app.settings.show_device_names_in_tray = show_device_names
            self.app.settings.show_detailed_tooltips = show_detailed_tooltips
            if not self.app._save_settings():
                raise OSError("Could not write the settings file.")

            preferences = {
                device_id: {
                    "name": values["name"].get(),
                    "kind": values["kind"].get(),
                    "show_dashboard": bool(values["show_dashboard"].get()),
                    "show_tray": bool(values["show_tray"].get()),
                }
                for device_id, values in self._device_pref_vars.items()
            }
            if hasattr(self.app, "save_device_preferences"):
                if not self.app.save_device_preferences(self._device_pref_order, preferences):
                    raise RuntimeError("Device preferences could not be saved.")
                devices_saved = True

            if startup_enabled != old_settings.start_with_windows:
                if hasattr(self.app, "apply_startup_setting"):
                    if not self.app.apply_startup_setting(startup_enabled):
                        raise RuntimeError("The Windows startup setting could not be applied.")
                    startup_applied = True
                else:
                    self.app.settings.start_with_windows = startup_enabled

            manager = getattr(getattr(self.app, "service", None), "manager", None)
            if manager is not None and hasattr(manager, "set_stale_retention_minutes") and stale_minutes != old_settings.stale_retention_minutes:
                manager.set_stale_retention_minutes(stale_minutes)
                stale_retention_applied = True
            service = getattr(self.app, "service", None)
            if service is not None and hasattr(service, "set_history_retention_days") and history_days != old_settings.history_retention_days:
                service.set_history_retention_days(history_days)
                history_retention_applied = True

            # Theme and accent changes rebuild the dashboard once, after all
            # other settings and device edits have safely persisted.
            appearance_changed = (
                theme != old_settings.theme
                or accent_color != getattr(old_settings, "accent_color", "#9565F7")
            )
            if appearance_changed and hasattr(self.app, "apply_appearance_settings"):
                if not self.app.apply_appearance_settings(theme, accent_color):
                    raise RuntimeError("The selected appearance could not be applied.")

            if hasattr(self.app, "_apply_tk_font_scaling"):
                self.app._apply_tk_font_scaling()
            if hasattr(self.app, "_last_signature"):
                self.app._last_signature = None
            if hasattr(self.app, "refresh_view"):
                self.app.refresh_view(force=True)
            dashboard = getattr(self.app, "dashboard", self)
            sync_quick = getattr(self.app, "_sync_dashboard_quick_controls", None)
            if callable(sync_quick):
                sync_quick()
                dashboard = getattr(self.app, "dashboard", dashboard)
            if getattr(dashboard, "_history_refresh_signature", None) is not None:
                dashboard._history_refresh_signature = None
            if getattr(dashboard, "_detail_signature", None) is not None:
                dashboard._detail_signature = None
            if hasattr(dashboard, "_set_settings_dirty"):
                dashboard._reset_all_pending = False
                dashboard._system_charge_target_cache = None
                dashboard._set_settings_dirty(False)
            if hasattr(dashboard, "_refresh_device_preferences"):
                dashboard._refresh_device_preferences(force_values=True)
            status = getattr(self.app, "status_label", None)
            if status is not None:
                status.configure(text="Settings saved successfully.")
            return True

        except Exception as exc:
            self.app.settings.__dict__.clear()
            self.app.settings.__dict__.update(deepcopy(old_settings.__dict__))
            try:
                if hasattr(self.app, "apply_appearance_settings"):
                    self.app.apply_appearance_settings(
                        old_settings.theme, getattr(old_settings, "accent_color", "#9565F7")
                    )
                if devices_saved and old_devices:
                    self.app.database.save_devices(old_devices)
                    manager = getattr(getattr(self.app, "service", None), "manager", None)
                    if manager is not None and hasattr(manager, "register_device"):
                        for device in old_devices:
                            manager.register_device(device)
                if startup_applied and hasattr(self.app, "apply_startup_setting"):
                    self.app.apply_startup_setting(old_settings.start_with_windows)
                if history_retention_applied:
                    self.app.service.set_history_retention_days(old_settings.history_retention_days)
                if stale_retention_applied:
                    self.app.service.manager.set_stale_retention_minutes(old_settings.stale_retention_minutes)
                self.app._save_settings()
                if hasattr(self.app, "_apply_tk_font_scaling"):
                    self.app._apply_tk_font_scaling()
                if hasattr(self.app, "refresh_view"):
                    self.app.refresh_view(force=True)
            except Exception:
                pass
            dashboard = getattr(self.app, "dashboard", self)
            status = getattr(self.app, "status_label", None)
            if status is not None:
                status.configure(text=f"Could not save all settings: {exc}")
            else:
                self.set_status(f"Could not save all settings: {exc}")
            return False

    def reset_all_settings(self):
        message = (
            "Stage every PBM preference at its default? Device names and visibility will be restored, "
            "custom alert overrides cleared, and Windows startup disabled when you save. Battery samples "
            "and device records are preserved. History older than 30 days may be removed after Save. "
            "Nothing is changed until you choose Save All Changes."
        )
        if not messagebox.askyesno("Reset all PBM settings?", message, parent=self.root):
            return
        defaults = AppSettings()
        devices = sorted(self.app.database.list_devices(), key=lambda d: (d.created_at, d.id))
        self._settings_tracking_suspended = True
        try:
            self.theme_var.set(defaults.theme)
            self.ui_font_size_var.set(defaults.font_size)
            self.ui_icon_size_var.set(defaults.icon_size)
            self.accent_color_var.set(defaults.accent_color)
            self.settings_mode_var.set(defaults.tray_display_mode)
            self.settings_offline_var.set(defaults.show_offline_devices)
            self.show_wired_var.set(defaults.show_wired_devices)
            self.show_device_names_var.set(defaults.show_device_names_in_tray)
            self.show_detailed_tooltips_var.set(defaults.show_detailed_tooltips)
            self.history_forever_var.set(defaults.history_retention_days is None)
            self.history_days_var.set(defaults.history_retention_days or 30)
            self.stale_minutes_var.set(defaults.stale_retention_minutes)
            self.startup_var.set(defaults.start_with_windows)
            self.settings_notifications_var.set(defaults.notifications_enabled)
            self.notification_threshold_var.set(defaults.low_battery_threshold)
            self.notification_cooldown_var.set(defaults.notification_cooldown_minutes)
            self.notification_charging_var.set(defaults.charging_started_notifications)
            self.notification_full_var.set(defaults.fully_charged_notifications)
            self.laptop_charge_target_var.set("Auto")
            self.usage_tracking_var.set(defaults.usage_tracking_enabled)
            self.usage_idle_minutes_var.set(defaults.usage_idle_minutes)
            self._refresh_device_preferences(force_values=True)
            self._device_pref_order = [device.id for device in devices]
            for device in devices:
                values = self._device_pref_vars.get(device.id)
                if values:
                    values["name"].set(device.name)
                    values["kind"].set(device.kind.value.replace("_", " ").title())
                    values["show_dashboard"].set(True)
                    values["show_tray"].set(True)
            self._refresh_notification_settings_rows(force=True)
            for values in self._notification_device_vars.values():
                values["enabled"].set(True)
                values["threshold"].set(0)
            self._reset_all_pending = True
            self._toggle_history_days()
            self._refresh_theme_choice_buttons()
            self._refresh_accent_chips()
        finally:
            self._settings_tracking_suspended = False
        self._draw_device_preference_rows(devices)
        self._set_settings_dirty(True)
        self._queue_settings_preview_redraw()
        self.status_label.configure(text="Default settings staged. Save to apply, or Discard to restore saved settings.")

    def _move_device_preference(self, device_id: str, direction: int):
        self._device_pref_order = moved_device_order(self._device_pref_order, device_id, direction)
        self._draw_device_preference_rows()
        self._set_settings_dirty(True)

    def _save_device_preferences(self):
        preferences = {
            device_id: {
                "name": values["name"].get(),
                "kind": values["kind"].get(),
                "show_dashboard": values["show_dashboard"].get(),
                "show_tray": values["show_tray"].get(),
            }
            for device_id, values in self._device_pref_vars.items()
        }
        if self.app.save_device_preferences(self._device_pref_order, preferences):
            self._refresh_device_preferences()

    def _save_wired_visibility(self):
        self.app.apply_wired_visibility(bool(self.show_wired_var.get()))

    def _save_display_customization(self):
        try:
            self.app.apply_display_customization(self.ui_font_size_var.get(), self.ui_icon_size_var.get())
        except (tk.TclError, ValueError) as exc:
            self.app.record_ui_error(f"Invalid display customization value: {exc}")

    def _save_startup_setting(self):
        enabled = bool(self.startup_var.get())
        if not self.app.apply_startup_setting(enabled):
            self.startup_var.set(self.app.settings.start_with_windows)

    def _build_sidebar_icon_layers(self, icon, icon_kind: str, active: bool, collapsed: bool) -> None:
        """Draw one visible icon in the correct state color and background."""
        size = 40 if collapsed else 28
        background = self.c["accent"] if active else self.c["sidebar"]
        foreground = self.c["on_accent"] if active else self.c["muted"]
        icon.configure(bg=background)
        draw_sidebar_icon(icon, icon_kind, foreground, size)

    def _style_nav_button(self, key: str, active: bool) -> None:
        widgets = self.nav_buttons.get(key)
        if not widgets:
            return
        button, icon, label, icon_kind = widgets
        background = self.c["accent"] if active else self.c["sidebar"]
        foreground = self.c["on_accent"] if active else self.c["muted"]
        button.configure(bg=background)
        icon.configure(bg=background)
        size = 40 if self._sidebar_collapsed else 28
        draw_sidebar_icon(icon, icon_kind, foreground, size)
        label.configure(
            bg=background, fg=foreground,
            font=(self.font_family, 10, "bold" if active else "normal"),
        )

    def _record_page_timing(self, page: str, phase: str, duration_ms: float) -> None:
        """Keep small per-page timing windows so slow pages are identifiable."""
        page_key = str(page)[:40]
        phase_key = str(phase)[:24]
        phases = self._page_metric_samples.setdefault(page_key, {})
        samples = phases.setdefault(phase_key, deque(maxlen=20))
        samples.append(max(0.0, float(duration_ms)))
        summary = {
            "samples": len(samples),
            "last_ms": round(samples[-1], 2),
            "average_ms": round(sum(samples) / len(samples), 2),
            "peak_ms": round(max(samples), 2),
        }
        metrics = getattr(self.app, "ui_timing_metrics", None)
        if isinstance(metrics, dict):
            by_page = metrics.setdefault("page_timings_by_page", {})
            page_metrics = by_page.setdefault(page_key, {})
            page_metrics[phase_key] = summary

    def _refresh_visible_page(self, page: str, generation: int) -> None:
        self._page_refresh_after_id = None
        if generation != getattr(self, "_page_refresh_generation", 0) or self.active_page != page:
            return
        self._page_refresh_counts[page] = self._page_refresh_counts.get(page, 0) + 1
        started = time.perf_counter()
        try:
            if page == "history":
                self._refresh_history_devices()
                self._render_history()
            elif page == "devices":
                self._render_device_cards()
            elif page == "usage":
                self.refresh_usage_page(force=True)
            elif page == "settings":
                self._refresh_device_preferences()
                self._set_settings_category(getattr(self, "active_settings_category", "Appearance"))
            elif page == "support":
                self._refresh_reader_health()
            elif page == "device_details":
                self._render_device_details()
        except Exception as exc:
            self.app.record_ui_error(f"Could not refresh {page}: {type(exc).__name__}: {exc}")
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            self._record_page_timing(page, "refresh", elapsed)
            self._page_refresh_samples.append(elapsed)
            self._page_refresh_samples = self._page_refresh_samples[-30:]
            metrics = getattr(self.app, "ui_timing_metrics", None)
            if isinstance(metrics, dict):
                metrics.update({
                    "last_page_refresh_ms": round(elapsed, 2),
                    "average_page_refresh_ms": round(
                        sum(self._page_refresh_samples) / len(self._page_refresh_samples), 2
                    ),
                    "peak_page_refresh_ms": round(max(self._page_refresh_samples), 2),
                    "page_refresh_samples": len(self._page_refresh_samples),
                })

    def show_page(self, page: str):
        if page == self.active_page and page in self.pages:
            return
        if (self.active_page == "settings" and page != "settings"
                and getattr(self, "_settings_dirty", False)):
            choice = messagebox.askyesnocancel(
                "Unsaved settings",
                "Save your changes before leaving Settings? Choose No to discard them, or Cancel to stay.",
                parent=self.root,
            )
            if choice is None:
                return
            if choice:
                if not self.save_all_settings():
                    return
            else:
                self.discard_settings_changes()
        switch_started = time.perf_counter()
        build_ms = 0.0
        built_this_switch = False
        if page not in self.pages:
            builder = self._page_builders.get(page)
            if builder is None:
                return
            build_started = time.perf_counter()
            builder()
            build_ms = (time.perf_counter() - build_started) * 1000.0
            built_this_switch = True
            self._record_page_timing(page, "build", build_ms)
            self._page_build_samples.append(build_ms)
            self._page_build_samples = self._page_build_samples[-30:]
        if page not in self.pages:
            return

        # Keep constructed pages mounted. Raising an existing frame avoids a
        # hide/repack pass and preserves every page's scroll and widget state.
        target = self.pages[page]
        if target.winfo_manager() != "place":
            target.place(relx=0, rely=0, relwidth=1, relheight=1)
        target.tkraise()

        previous = self.active_page
        self.active_page = page
        diagnostic_context_changed = getattr(self.app, "_diagnostic_sampling_context_changed", None)
        if callable(diagnostic_context_changed):
            diagnostic_context_changed()
        titles = {
            "devices": ("Dashboard", ""),
            "history": ("Battery history", ""),
            "usage": ("Usage", ""),
            "settings": ("Settings", ""),
            "device_details": ("Device details", ""),
            "support": ("Support", ""),
            "about": ("About", ""),
        }
        self.page_title.configure(text=titles[page][0])
        self.page_subtitle.configure(text="")
        if self.page_subtitle.winfo_manager():
            self.page_subtitle.pack_forget()
        if not self.main_header.winfo_manager():
            self.main_header.pack(before=self.page_host, fill="x", pady=(0, 13))

        old_nav = "devices" if previous == "device_details" else previous
        new_nav = "devices" if page == "device_details" else page
        if old_nav != new_nav:
            if old_nav in self.nav_buttons:
                self._style_nav_button(old_nav, False)
            if new_nav in self.nav_buttons:
                self._style_nav_button(new_nav, True)
        elif not getattr(self, "_nav_style_initialized", False):
            self._style_nav_button(new_nav, True)
        self._nav_style_initialized = True

        if page == "devices":
            self.count_label.pack(side="right", padx=(10, 0))
            self.refresh_button.pack(side="right")
            self.refresh_button.configure(state="normal")
        else:
            self.refresh_button.pack_forget()
            self.count_label.pack_forget()
        if page == "device_details":
            self.count_label.configure(text="1 device")
            self.status_label.pack_forget()
        elif not self.status_label.winfo_manager():
            self.status_label.pack(fill="x", pady=(8, 0), anchor="w")

        if page == "history":
            for period, button in self.history_period_buttons.items():
                active = self._history_period_hours == period
                button.configure(
                    bg=self.c["accent_dim"] if active else self.c["surface"],
                    fg=self.c["accent_foreground"] if active else self.c["text"],
                )

        elapsed_ms = (time.perf_counter() - switch_started) * 1000.0
        self._record_page_timing(page, "switch", elapsed_ms)
        self._page_switch_samples.append(elapsed_ms)
        self._page_switch_samples = self._page_switch_samples[-30:]
        metrics = getattr(self.app, "ui_timing_metrics", None)
        if isinstance(metrics, dict):
            metrics.update({
                "last_page_switch_ms": round(elapsed_ms, 2),
                "average_page_switch_ms": round(sum(self._page_switch_samples) / len(self._page_switch_samples), 2),
                "peak_page_switch_ms": round(max(self._page_switch_samples), 2),
                "page_switch_samples": len(self._page_switch_samples),
                "last_page_build_ms": round(build_ms, 2),
                "average_page_build_ms": round(sum(self._page_build_samples) / len(self._page_build_samples), 2) if self._page_build_samples else 0.0,
                "peak_page_build_ms": round(max(self._page_build_samples), 2) if self._page_build_samples else 0.0,
            })

        self._page_refresh_generation = getattr(self, "_page_refresh_generation", 0) + 1
        generation = self._page_refresh_generation
        pending_refresh = self._page_refresh_after_id
        self._page_refresh_after_id = None
        if pending_refresh is not None:
            try:
                self.root.after_cancel(pending_refresh)
            except tk.TclError:
                pass
        try:
            # Let Tk/Windows paint the raised page before doing even light
            # page-specific refresh work. after_idle can run before the expose
            # paint and make navigation feel as though it waited for refresh.
            self._page_refresh_after_id = self.root.after(
                16, lambda p=page, g=generation: self._refresh_visible_page(p, g)
            )
        except tk.TclError:
            self._refresh_visible_page(page, generation)

    def set_snapshots(self, snapshots: Sequence, *, force: bool = False):
        started = time.perf_counter()
        try:
            self.snapshots = tuple(snapshots)
            self._render_summary()
            if self.active_page == "devices":
                self._render_device_cards()
            if self.active_page == "history":
                self._refresh_history_devices()
                self._render_history()
            elif self.active_page == "device_details":
                self._render_device_details()
        finally:
            recorder = getattr(self.app, "record_ui_operation", None)
            if callable(recorder):
                recorder("dashboard_snapshot_render", (time.perf_counter() - started) * 1000.0)

    def _displayable_snapshots(self):
        return dashboard_visible_snapshots(self.snapshots, self.app.settings)

    def _dashboard_base_snapshots(self):
        """Devices allowed by visibility and offline-display preferences."""
        visible = list(self._displayable_snapshots())
        if not self.app.settings.show_offline_devices:
            visible = [
                snapshot for snapshot in visible
                if snapshot.connection_state == ConnectionState.CONNECTED
                or bool(getattr(snapshot, "within_display_retention", False))
            ]
        # DeviceManager returns the persisted user order. Apply a stable
        # connected/offline partition without changing the relative order
        # within either group. This also remains stable under quick filters.
        return list(connected_first_dashboard_snapshots(visible))

    def _filtered_dashboard_snapshots(self):
        """Apply the active Dashboard quick filter to the base visible devices."""
        visible = self._dashboard_base_snapshots()
        if self.dashboard_filter == "connected":
            visible = [s for s in visible if s.connection_state == ConnectionState.CONNECTED]
        elif self.dashboard_filter == "low":
            visible = [
                s for s in visible
                if s.connection_state == ConnectionState.CONNECTED and not s.is_battery_stale
                and s.latest_observation is not None and s.latest_observation.level is not None
                and s.latest_observation.level <= self.app.settings.low_battery_threshold
            ]
        return visible

    def _render_summary(self):
        visible = self._displayable_snapshots()
        total = len(visible)
        connected = sum(s.connection_state == ConnectionState.CONNECTED for s in visible)
        if hasattr(self, "sidebar_status_label"):
            self.sidebar_status_label.configure(
                text="Monitoring active" if connected else "Waiting for devices",
                fg=self.c["success"] if connected else self.c["muted"],
            )
            self.sidebar_status_dot.configure(fg=self.c["success"] if connected else self.c["muted"])
            recent = [s.last_active_at for s in visible if s.last_active_at is not None]
            self.sidebar_last_update.configure(text=_time_ago(max(recent)) if recent else "Waiting for scan")
        if self.active_page == "device_details" and self.detail_device_id:
            self.count_label.configure(text="1 device")
        else:
            self.count_label.configure(text=f"{total} device{'s' if total != 1 else ''}")

    def _device_card_render_signature(self, snapshot) -> tuple:
        """Values that affect a card's contents, excluding age-only heartbeat."""
        device = snapshot.device
        observation = snapshot.latest_observation
        charge_provider = getattr(self.app, "charge_status", None)
        charge_status = charge_provider(snapshot) if callable(charge_provider) else None
        observation_signature = None if observation is None else (
            observation.level,
            getattr(observation.charging_state, "value", observation.charging_state),
        )
        endpoint_signature = tuple(
            (
                getattr(endpoint.connection_type, "value", endpoint.connection_type),
                getattr(endpoint.connection_state, "value", endpoint.connection_state),
            )
            for endpoint in snapshot.endpoints
        )
        return (
            device.display_name, device.kind.value, device.monitoring_enabled,
            device.show_in_tray, snapshot.connection_state.value,
            snapshot.is_battery_stale, observation_signature, charge_status,
            endpoint_signature, self.font_family,
            getattr(self.app.settings, "font_size", 12), tuple(sorted(self.c.items())),
        )

    def _remove_device_card(self, device_id: str) -> None:
        card = self._card_frames.pop(device_id, None)
        if card is not None:
            try:
                card.destroy()
            except tk.TclError:
                pass
        self._card_signatures.pop(device_id, None)
        self._card_age_labels.pop(device_id, None)
        self._card_transport_labels.pop(device_id, None)
        self._card_status_labels.pop(device_id, None)
        self._card_value_labels.pop(device_id, None)

    def _render_device_cards(self):
        """Diff visible cards and rebuild only devices whose displayed data changed."""
        visible = self._filtered_dashboard_snapshots()

        visible_ids = {snapshot.device.id for snapshot in visible}
        if self.selected_device_id not in visible_ids:
            with_level = next((item for item in visible if item.latest_observation is not None
                               and item.latest_observation.level is not None), None)
            self.selected_device_id = (with_level or (visible[0] if visible else None)).device.id if visible else None

        for stale_id in tuple(self._card_frames):
            if stale_id not in visible_ids:
                self._remove_device_card(stale_id)

        if not visible:
            if self._empty_device_card is None or not self._empty_device_card.winfo_exists():
                empty = self._card(self.device_cards_frame, padding=28)
                empty.grid(row=0, column=0, sticky="nsew", padx=8, pady=8, columnspan=2)
                self._label(empty, "No devices to show", size=15, bold=True,
                            bg=self.c["card"]).pack(anchor="center", pady=(10, 5))
                self._label(empty, "Connect a device or enable Show offline.",
                            size=9, color=self.c["muted"], bg=self.c["card"],
                            wraplength=600, justify="center").pack(anchor="center")
                self._empty_device_card = empty
            self.device_canvas.configure(height=230)
            return

        if self._empty_device_card is not None:
            try:
                self._empty_device_card.destroy()
            except tk.TclError:
                pass
            self._empty_device_card = None

        width = max(0, self.device_canvas.winfo_width())
        columns = dashboard_columns_for_width(width)
        self._device_grid_columns = columns
        for column in range(max(4, columns)):
            self.device_cards_frame.grid_columnconfigure(
                column, weight=1 if column < columns else 0,
                uniform="device_cards" if column < columns else "",
            )

        for index, snapshot in enumerate(visible):
            device_id = snapshot.device.id
            row, column = divmod(index, columns)
            self.device_cards_frame.grid_rowconfigure(
                row, weight=0, minsize=214, uniform="device_card_rows",
            )
            signature = self._device_card_render_signature(snapshot)
            card = self._card_frames.get(device_id)
            if card is None or not card.winfo_exists() or self._card_signatures.get(device_id) != signature:
                self._remove_device_card(device_id)
                self._device_card(snapshot, row, column)
                self._card_signatures[device_id] = signature
                card = self._card_frames.get(device_id)
            elif card is not None:
                card.grid_configure(row=row, column=column, sticky="nsew", padx=6, pady=6)
                card.configure(
                    highlightbackground=(self.c["accent"] if device_id == self.selected_device_id else self.c["border"])
                )

        total_rows = (len(visible) + columns - 1) // columns
        visible_rows = min(2, total_rows)
        if visible_rows:
            desired_height = visible_rows * 226 + 4
            self.device_canvas.configure(height=max(230, min(460, desired_height)))

    def _draw_device_family_icon(self, canvas, kind: DeviceKind):
        color = "#E4E8F3" if self.c["window"] == DARK["window"] else "#33334A"
        draw_device_outline(canvas, kind, color, 62)

    def _device_card(self, snapshot, row: int, column: int):
        device = snapshot.device
        observation = snapshot.latest_observation
        level = observation.level if observation is not None else None
        stale = snapshot.is_battery_stale
        connected = snapshot.connection_state == ConnectionState.CONNECTED
        charge_provider = getattr(self.app, "charge_status", None)
        charge_status = charge_provider(snapshot) if callable(charge_provider) else (
            "charging" if observation and observation.charging_state == ChargingState.CHARGING else ""
        )
        charging = charge_status in ("charging", "inferred")
        selected = self.selected_device_id == device.id
        border = self.c["accent"] if selected else self.c["border"]
        card = tk.Frame(
            self.device_cards_frame, bg=self.c["card"],
            highlightbackground=border, highlightthickness=1, bd=0, padx=12, pady=11,
            height=214,
        )
        card.grid_propagate(False)
        card.grid(row=row, column=column, sticky="nsew", padx=6, pady=6)
        self._card_frames[device.id] = card

        # Thin category-colour stripe mirrors the compact hardware tiles in the reference.
        accent = self.c["accent"]
        if device.kind == DeviceKind.MOUSE:
            accent = self.c["blue"]
        elif device.kind == DeviceKind.KEYBOARD:
            accent = self.c["accent"]
        elif device.kind in (DeviceKind.PHONE, DeviceKind.SMARTWATCH):
            accent = self.c["success"]
        elif device.kind in (DeviceKind.HEADSET, DeviceKind.EARBUDS):
            accent = self.c["amber"]
        stripe = tk.Frame(card, bg=accent, width=4)
        stripe.pack(side="left", fill="y", padx=(0, 11))
        body = tk.Frame(card, bg=self.c["card"])
        body.pack(side="left", fill="both", expand=True)

        top = tk.Frame(body, bg=self.c["card"])
        top.pack(fill="x")
        top.grid_columnconfigure(0, weight=0, minsize=74)
        top.grid_columnconfigure(1, weight=1, minsize=0)
        # The percentage owns a fixed right-hand column. The identity can
        # shrink/ellipsize, but it cannot claim or paint over the battery value.
        top.grid_columnconfigure(2, weight=0, minsize=72)
        # Fine-stroke category artwork keeps the device row clean; battery
        # state is represented by the percentage and the status line below.
        glyph_label = tk.Canvas(
            top, width=62, height=62, bg=self.c["card"], bd=0, highlightthickness=0,
        )
        self._draw_device_family_icon(glyph_label, device.kind)
        glyph_label.grid(row=0, column=0, sticky="w", padx=(0, 12))
        identity = tk.Frame(top, bg=self.c["card"])
        identity.grid(row=0, column=1, sticky="ew")
        name_label = self._label(identity, device.display_name, size=11, bold=True,
                                 bg=self.c["card"], anchor="w")
        name_label.pack(anchor="w", fill="x")
        self._bind_ellipsize(name_label, identity, device.display_name)
        kind_text = device.kind.value.replace("_", " ").title()
        self._label(identity, kind_text, size=8, color=self.c["muted"],
                    bg=self.c["card"]).pack(anchor="w", pady=(3, 0))

        # A restored database observation is historical context, not a current
        # battery measurement. The primary percentage only displays a fresh,
        # connected hardware reading; all other states are deliberately gray.
        live_level = level is not None and connected and not stale
        level_color = battery_level_color(level, self.c, live=live_level)
        value = "N/A" if level is None else (f"{level}%" if live_level else "—")
        value_label = self._label(top, value, size=20, bold=True, color=level_color,
                                  bg=self.c["card"], anchor="e")
        value_label.grid(row=0, column=2, sticky="e", padx=(8, 1))
        self._card_value_labels[device.id] = value_label

        if charging:
            status_text = "⚡  Charging" if charge_status == "charging" else "⚡  Charging · inferred"
            status_color = self.c["success"]
        elif observation and observation.charging_state == ChargingState.FULL and not stale:
            status_text, status_color = "●  Fully charged", self.c["success"]
        elif not connected:
            status_text = "●  " + connection_state_label(snapshot.connection_state)
            status_color = self.c["muted"]
        elif level is None:
            status_text, status_color = "●  Unavailable", self.c["muted"]
        elif stale:
            status_text, status_color = f"●  Last reported {level}%", self.c["muted"]
        elif level <= 15:
            status_text, status_color = "●  Low battery", self.c["red"]
        else:
            status_text, status_color = "●  Connected", self.c["blue"]
        status_row = tk.Frame(body, bg=self.c["card"])
        status_row.pack(fill="x", pady=(7, 0))
        status_label = self._label(status_row, status_text, size=9, bold=True,
                                   color=status_color, bg=self.c["card"])
        status_label.pack(side="left", anchor="w", fill="x", expand=True)
        self._bind_ellipsize(status_label, status_row, status_text)
        self._card_status_labels[device.id] = status_label
        transport_text = connection_method_text(snapshot)
        transport_full_text = f"Connection · {transport_text}"
        transport_label = self._label(
            body, transport_full_text, size=8, color=self.c["muted"],
            bg=self.c["card"], anchor="w", justify="left",
        )
        transport_label.pack(fill="x", anchor="w", pady=(3, 0))
        self._bind_ellipsize(transport_label, body, transport_full_text)
        self._card_transport_labels[device.id] = transport_label

        bottom = tk.Frame(body, bg=self.c["card"])
        bottom.pack(fill="x", pady=(7, 0))
        age = self._label(bottom, _age_text(snapshot), size=7,
                          color=self.c["subtle"], bg=self.c["card"])
        age.pack(fill="x", anchor="w")
        self._card_age_labels[device.id] = (snapshot, age)
        actions = tk.Frame(bottom, bg=self.c["card"])
        actions.pack(fill="x", anchor="w", pady=(4, 0))
        alerts_enabled = bool(device.monitoring_enabled)
        alerts_action = tk.Button(
            actions, text=f"Alerts {'On' if alerts_enabled else 'Off'}",
            command=lambda item_id=device.id, enabled=alerts_enabled: self._toggle_alerts(item_id, not enabled),
            relief="flat", bd=0, bg=self.c["card"],
            fg=self.c["success"] if alerts_enabled else self.c["subtle"],
            activebackground=self.c["card_hover"], activeforeground=self.c["text"],
            padx=5, pady=2, cursor="hand2", font=(self.font_family, 7),
        )
        alerts_action.pack(side="left", padx=(0, 6))
        action_text = "Tray On" if device.show_in_tray else "Tray Off"
        action = tk.Button(
            actions, text=action_text, command=lambda item_id=device.id: self._toggle_tray(item_id),
            relief="flat", bd=0, bg=self.c["card"],
            fg=self.c["accent_foreground"] if device.show_in_tray else self.c["subtle"],
            activebackground=self.c["card_hover"], activeforeground=self.c["text"],
            padx=5, pady=2, cursor="hand2", font=(self.font_family, 7),
        )
        action.pack(side="left")

        def select(_event=None, device_id=device.id, display_name=device.display_name):
            previous = self.selected_device_id
            self.selected_device_id = device_id
            if previous in self._card_frames:
                self._card_frames[previous].configure(highlightbackground=self.c["border"])
            if device_id in self._card_frames:
                self._card_frames[device_id].configure(highlightbackground=self.c["accent"])
            self.selected_hint.configure(text=f"Selected: {display_name} · Double-click for details")

        def open_details(_event=None, device_id=device.id):
            self.open_device_details(device_id)
            return "break"

        # Tk events do not bubble from child widgets to their parent frame.
        # Bind every passive part of the card so clicking category or connection
        # text is no different from clicking the name/background. Keep real
        # controls independent so Alerts and Tray buttons retain their commands.
        interactive_widget_classes = {
            "Button", "TButton", "Checkbutton", "TCheckbutton",
            "Menubutton", "TMenubutton", "Entry", "TEntry",
            "TCombobox", "TSpinbox", "Text", "Scale", "TScale",
        }

        def bind_card_surface(widget):
            try:
                if widget.winfo_class() in interactive_widget_classes:
                    return
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", select, add="+")
                widget.bind("<Double-Button-1>", open_details, add="+")
                for child in widget.winfo_children():
                    bind_card_surface(child)
            except tk.TclError:
                # A card can be destroyed during a filter/refresh transition.
                return

        bind_card_surface(card)

    def open_device_details(self, device_id: str):
        """Open the unified connection-and-history view for a physical device."""
        if not self.app.database.get_device(device_id):
            self.set_status("That device is no longer in the local device list.")
            return
        self.detail_device_id = device_id
        self._detail_scroll_fraction = 1.0
        self._detail_zoom = 1.0
        self._detail_signature = None
        if hasattr(self, "detail_zoom_label"):
            self.set_detail_zoom(1.0, reset_position=True)
        self.show_page("device_details")

    def _detail_snapshot(self):
        return next((snapshot for snapshot in self.snapshots
                     if snapshot.device.id == self.detail_device_id), None)

    def _render_device_details(self, *, reload_history: bool = False):
        device = self.app.database.get_device(self.detail_device_id) if self.detail_device_id else None
        if device is None:
            self.detail_name.configure(text="Device unavailable")
            self.detail_kind.configure(text="This device is no longer registered.")
            self.detail_battery_heading.configure(text="No battery information")
            self.detail_connection.configure(text="Connection: Unknown")
            self.detail_transport.configure(text="Transport: Unknown")
            self.detail_updated.configure(text="Last reading: —")
            self.detail_source.configure(text="Battery source: —")
            self.detail_metadata.configure(text="")
            self.detail_battery_canvas.delete("all")
            for value in self.detail_stat_labels.values():
                value.configure(text="")
            self._set_rate_metric_cards_visible(False, detail=True)
            self.detail_chart.delete("all")
            setattr(self.detail_chart, "_detail_chart_render_signature", None)
            return

        snapshot = self._detail_snapshot()
        endpoints = snapshot.endpoints if snapshot else tuple(self.app.database.endpoints_for_device(device.id))
        observation = snapshot.latest_observation if snapshot else self.app.database.latest_observation(device.id)
        # If the device is outside the live snapshot set, its database reading is
        # historical by definition; never present it as a fresh current value.
        connected = bool(snapshot and snapshot.connection_state == ConnectionState.CONNECTED)
        level = observation.level if observation is not None else None
        # A recent sample from an offline/asleep/unknown device is still the
        # last report, not a live current percentage. Require both freshness
        # and positive connection evidence before presenting it as current.
        stale = bool(observation is not None and level is not None and not (
            snapshot and connected and not snapshot.is_battery_stale
        ))
        charge_provider = getattr(self.app, "charge_status", None)
        charge_status = charge_provider(snapshot) if snapshot and callable(charge_provider) else (
            "charging" if snapshot and snapshot.latest_observation
            and snapshot.latest_observation.charging_state == ChargingState.CHARGING else ""
        )
        charging = charge_status in ("charging", "inferred")
        if snapshot:
            # Connection state and battery freshness are independent facts.
            # Keep a live Connected state even if its last battery reading is old.
            state_text = connection_state_label(snapshot.connection_state)
        else:
            state_text = "Not currently visible"
        status_color = self.c["success"] if connected else self.c["muted"]
        status_bg = self.c["success_dim"] if connected else self.c["surface"]
        self.detail_status.configure(text=state_text, fg=status_color, bg=status_bg)
        self.detail_name.configure(text=device.display_name)
        self.detail_kind.configure(
            text=f"{device.kind.value.replace('_', ' ').title()}"
            + (f" · {device.manufacturer}" if device.manufacturer else "")
            + (f" {device.model}" if device.model else "")
        )
        glyph_bg = self.c["accent_dim"] if connected else self.c["surface"]
        self.detail_glyph.configure(bg=glyph_bg)
        self.detail_glyph.delete("all")
        draw_device_outline(
            self.detail_glyph, device.kind,
            self.c["text"] if connected else self.c["muted"], 58,
        )
        if observation is None or level is None:
            headline, value_color = "Battery percentage unavailable", self.c["muted"]
        elif stale:
            headline, value_color = f"Last reported: {level}%", self.c["muted"]
        elif charging:
            qualifier = " · inferred" if charge_status == "inferred" else ""
            headline = f"{level}% · Charging{qualifier}"
            value_color = battery_level_color(level, self.c, live=True)
        elif observation.charging_state == ChargingState.FULL:
            headline, value_color = f"{level}% · Fully charged", self.c["success"]
        elif level <= 15:
            headline, value_color = f"{level}% · Low battery", self.c["red"]
        else:
            headline = f"{level}% battery remaining"
            value_color = battery_level_color(level, self.c, live=True)
        self.detail_battery_heading.configure(text=headline, fg=value_color)
        self.detail_connection.configure(
            text=f"Connection: {state_text}"
        )
        self.detail_transport.configure(
            text=f"Transport: {connection_method_text(snapshot, endpoints=endpoints, observation=observation)}"
        )
        self.detail_updated.configure(
            text=(_age_text(snapshot) if snapshot
                  else f"Last battery reading · {_time_ago(observation.observed_at) if observation else 'No reading recorded'}")
        )
        self.detail_source.configure(text=f"Battery source: {battery_source_text(observation)}")
        endpoint_count = len(endpoints)
        charge_note = " · Charging inferred from rising readings" if charge_status == "inferred" else ""
        self.detail_metadata.configure(
            text=f"{endpoint_count} connection endpoint{'s' if endpoint_count != 1 else ''} · "
                 f"Alerts {'enabled' if device.monitoring_enabled else 'paused'} · "
                 f"Tray icon {'visible' if device.show_in_tray else 'hidden'}{charge_note}"
        )

        gauge = self.detail_battery_canvas
        gauge.delete("all")
        gauge.create_oval(8, 8, 104, 104, outline=self.c["border"], width=9)
        if level is not None and not stale:
            gauge_color = battery_level_color(level, self.c, live=not stale and connected)
            gauge.create_arc(8, 8, 104, 104, start=90, extent=-3.6 * max(0, min(100, level)),
                             style="arc", outline=gauge_color, width=9)
            gauge_text = f"{level}%"
        else:
            # Historical percentages remain in the chart and explicit text,
            # but never masquerade as a live gauge value.
            gauge_color, gauge_text = self.c["muted"], "—"
        gauge.create_text(56, 56, text=gauge_text, fill=gauge_color,
                          font=(self.font_family, 19, "bold"))

        import time
        live_available = bool(connected and not stale and observation is not None and level is not None)
        expected_signature = (device.id, self._detail_period_hours, self.app.settings.history_retention_days, live_available)
        if reload_history or time.monotonic() - self._detail_loaded_at >= 30 or self._detail_signature != expected_signature:
            self._load_device_detail_history(device.id, live_available=live_available)

    def _load_device_detail_history(self, device_id: str, *, live_available: bool = True):
        """Load detail history asynchronously with bounded memory and UI work."""
        retention_days = self.app.settings.history_retention_days
        signature = (device_id, self._detail_period_hours, retention_days, bool(live_available))
        if signature == self._detail_loading_signature:
            return
        self._detail_load_generation += 1
        generation = self._detail_load_generation
        self._detail_loading_signature = signature
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=retention_days) if retention_days is not None else None
        period_hours = self._detail_period_hours
        max_gap = history_max_gap_seconds(self.app.settings)

        def load():
            try:
                samples = self.app.database.history(device_id, since=since, until=now, limit=12000, newest=True)
                events = self.app.database.list_events(device_id, limit=5000, newest=True)
                summary_since = now - timedelta(hours=period_hours)
                summary_samples = tuple(x for x in samples if x.observed_at >= summary_since)
                summary_events = tuple(x for x in events if x.occurred_at >= summary_since - timedelta(minutes=15))
                stats = history_statistics(summary_samples, summary_events, max_gap_seconds=max_gap)
                stats = calibrate_and_record_estimate(
                    self.app.database, device_id, stats, summary_samples, now=now,
                    live_available=live_available,
                )
                charged = [x for x in events if x.event_type.value in ("charging_started", "fully_charged")]
                last_charge = charged[-1].occurred_at if charged else None
                result = (tuple(samples), tuple(events), stats, last_charge, None)
            except Exception as exc:
                result = ((), (), None, None, exc)

            def apply_result():
                if generation != self._detail_load_generation:
                    return
                self._detail_loading_signature = None
                samples_result, events_result, stats, last_charge, error = result
                if error is not None:
                    self._detail_loaded_at = time.monotonic()
                    self.app.record_ui_error(f"Could not load device details: {error}")
                    self.detail_estimate_note.configure(text="")
                    return
                self._detail_samples = samples_result
                self._detail_events = events_result
                self._detail_sample_timestamps = tuple(x.observed_at.timestamp() for x in samples_result)
                self._detail_event_timestamps = tuple(x.occurred_at.timestamp() for x in events_result)
                self._detail_signature = signature
                self._detail_loaded_at = time.monotonic()
                self.detail_stat_labels["change"].configure(text="—" if stats["change"] is None else f"{stats['change']:+d}%")
                self.detail_stat_labels["range"].configure(
                    text="—" if stats["minimum"] is None else f"{stats['minimum']}–{stats['maximum']}%"
                )
                self._set_rate_metric_cards_visible(stats.get("metrics_available", live_available), detail=True)
                self._set_estimate_metric_titles(self.detail_stat_title_labels, stats)
                rate_text, eta_text = estimate_metric_display(stats)
                self.detail_stat_labels["drain"].configure(text=rate_text)
                self.detail_stat_labels["runtime"].configure(text=eta_text)
                if hasattr(self, "detail_estimate_note"):
                    direction = stats.get("rate_direction")
                    if direction == "full":
                        note = "Fully charged."
                    elif stats.get("rate_per_hour") is None:
                        note = "Collecting reliable battery readings; no estimate is shown yet."
                    elif direction == "charge":
                        origin = "inferred rising trend" if stats.get("charging_inferred") else "reported charging state"
                        note = f"Approximate time to target · {origin} · {stats['estimate_confidence']}"
                    else:
                        to_twenty = stats.get("hours_to_20")
                        note = (
                            f"About {_human_duration(to_twenty)} to 20% · {stats['estimate_confidence']}"
                            if to_twenty is not None else f"Approximate discharge rate · {stats['estimate_confidence']}"
                        )
                    step = int(stats.get("estimate_resolution_step", 1) or 1)
                    if step > 1:
                        note += f" · observed {step}-point reporting steps"
                    calibration = stats.get("rate_calibration") or {}
                    if calibration.get("calibrated"):
                        note += f" · calibrated from {calibration.get('checkpoint_count', 0)} past checks"
                    self.detail_estimate_note.configure(text=note)
                self.detail_last_charge.configure(text=f"Last charge: {_time_ago(last_charge)}")
                if self.active_page == "device_details":
                    self._draw_detail_chart()

            return apply_result

        self._start_background_ui_task(load, name="PBM-Detail-History-Loader")

    def set_detail_period(self, hours: int):
        if hours not in (24, 168):
            return
        self._detail_period_hours = hours
        self._detail_zoom = 1.0
        self._detail_scroll_fraction = 1.0
        self.detail_zoom_label.configure(text="1×")
        self.detail_zoom_out_button.configure(state="disabled")
        self.detail_zoom_in_button.configure(state="normal")
        self.detail_24_button.configure(
            bg=self.c["accent_dim"] if hours == 24 else self.c["surface"],
            fg=self.c["accent_foreground"] if hours == 24 else self.c["text"],
        )
        self.detail_7_button.configure(
            bg=self.c["accent_dim"] if hours == 168 else self.c["surface"],
            fg=self.c["accent_foreground"] if hours == 168 else self.c["text"],
        )
        self._detail_signature = None
        if self.detail_device_id:
            self._load_device_detail_history(self.detail_device_id)

    def _draw_detail_chart(self):
        started = time.perf_counter()
        try:
            if not hasattr(self, "detail_chart"):
                return
            self._draw_chart(
                self.detail_chart, self._detail_samples, self._detail_events, self._detail_period_hours,
                empty_title="No battery history for this device yet",
                empty_subtitle="Keep monitoring enabled to build a battery timeline.",
                zoom=self._detail_zoom, scroll_fraction=self._detail_scroll_fraction,
                scrollbar=getattr(self, "detail_timeline_scrollbar", None), detail=True,
            )
        finally:
            recorder = getattr(self.app, "record_ui_operation", None)
            if callable(recorder):
                recorder("device_details_chart_draw", (time.perf_counter() - started) * 1000.0)

    def _draw_chart(
        self, canvas, samples, events, period_hours, *, empty_title, empty_subtitle,
        zoom=1.0, scroll_fraction=1.0, scrollbar=None, detail=False,
    ):
        cache_attribute = "_detail_chart_render_signature" if detail else "_history_chart_render_signature"
        signature = self._chart_render_signature(
            canvas, samples, events, period_hours, zoom, scroll_fraction,
        )
        if getattr(canvas, cache_attribute, None) == signature:
            return
        canvas.delete("all")
        width = max(320, int(canvas.winfo_width()))
        height = max(110, int(canvas.winfo_height()))
        top, bottom = 14, height-27
        axis_font, axis_title_width, tick_width = history_chart_y_axis_font(
            canvas, getattr(self, "font_family", "Segoe UI"),
        )
        axis_title_x, tick_label_right, left = history_chart_y_axis_layout(
            axis_title_width, tick_width,
        )
        right = max(left + 80, width - 20)
        plot_h, plot_w = bottom-top, right-left
        canvas.create_text(axis_title_x, top + plot_h / 2, text="Battery level (%)", angle=90,
                           fill=self.c["text"], font=axis_font)
        for percent in (0, 25, 50, 75, 100):
            y = bottom-(percent/100.0)*plot_h
            canvas.create_line(left, y, right, y, fill=self.c["grid"], dash=(2, 4))
            canvas.create_text(tick_label_right, y, text=f"{percent}%", fill=self.c["text"], anchor="e",
                               font=axis_font)
        if not samples:
            canvas.create_text(width/2, height/2-4, text=empty_title,
                               fill=self.c["text"], font=(self.font_family, 12, "bold"))
            canvas.create_text(width/2, height/2+21, text=empty_subtitle,
                               fill=self.c["muted"], font=(self.font_family, 9))
            if scrollbar is not None:
                scrollbar.set(0.0, 1.0)
            if detail:
                self._detail_total_span_seconds = 0.0
                self._detail_visible_fraction = 1.0
            setattr(canvas, cache_attribute, signature)
            return
        now_ts = datetime.now(timezone.utc).timestamp()
        if detail:
            cached_times = getattr(self, "_detail_sample_timestamps", ())
            cached_event_times = getattr(self, "_detail_event_timestamps", ())
        else:
            cached_times = getattr(self, "_history_sample_timestamps", ())
            cached_event_times = getattr(self, "_history_event_timestamps", ())
        sample_times = cached_times if len(cached_times) == len(samples) else tuple(
            sample.observed_at.timestamp() for sample in samples
        )
        latest_ts = sample_times[-1]
        domain_start, domain_end = history_chart_time_domain(
            now_ts, period_hours, latest_ts,
        )
        total_span = max(1.0, domain_end-domain_start)
        visible_span = min(total_span, max(1.0, period_hours/float(zoom)*3600.0))
        visible_fraction = min(1.0, visible_span/total_span)
        max_start = max(0.0, total_span-visible_span)
        offset = max_start*max(0.0, min(1.0, scroll_fraction))
        start_ts = domain_start+offset
        end_ts = min(domain_end, start_ts+visible_span)
        if end_ts-start_ts < visible_span:
            start_ts = max(domain_start, end_ts-visible_span)
        first_fraction = (start_ts-domain_start)/total_span
        last_fraction = min(1.0, (end_ts-domain_start)/total_span)
        if detail:
            self._detail_total_span_seconds = total_span
            self._detail_visible_fraction = visible_fraction
        if scrollbar is not None:
            scrollbar.set(first_fraction, max(first_fraction, last_fraction))
        start_time = datetime.fromtimestamp(start_ts, timezone.utc)
        first_index = bisect.bisect_left(sample_times, start_ts)
        last_index = bisect.bisect_right(sample_times, end_ts)
        visible_samples = samples[first_index:last_index]
        if len(cached_event_times) == len(events):
            event_start = bisect.bisect_left(cached_event_times, start_ts)
            event_end = bisect.bisect_right(cached_event_times, end_ts)
            visible_events = events[event_start:event_end]
        else:
            visible_events = tuple(
                event for event in events
                if start_ts <= event.occurred_at.timestamp() <= end_ts
            )
        segments = downsample_history_segments(
            visible_samples, visible_events, maximum=240,
            max_gap_seconds=history_max_gap_seconds(self.app.settings),
        )
        plotted_points = []
        for segment in segments:
            coords = []
            for sample in segment:
                timestamp = sample.observed_at.timestamp()
                x = left+max(0.0, min(1.0, (timestamp-start_ts)/max(1.0, end_ts-start_ts)))*plot_w
                y = bottom-(max(0, min(100, sample.level))/100.0)*plot_h
                coords.extend((x, y))
                plotted_points.append((x, y, sample))
            if len(coords) >= 4:
                canvas.create_polygon(*coords, coords[-2], bottom, coords[0], bottom,
                                       fill=self.c.get("chart_fill", self.c["accent"]), outline="")
                canvas.create_line(*coords, fill=self.c["accent"], width=2.4,
                                   capstyle=tk.ROUND, joinstyle=tk.ROUND, smooth=True)
            elif len(coords) == 2:
                x, y = coords
                canvas.create_oval(x-3, y-3, x+3, y+3, fill=self.c["accent"],
                                   outline=self.c["card"], width=1)
        if plotted_points:
            x, y, _sample = plotted_points[-1]
            canvas.create_oval(x-4, y-4, x+4, y+4,
                               fill=self.c["white"], outline=self.c["accent"], width=2)
        self._set_chart_interaction_points(canvas, plotted_points, top, bottom, left, right)
        for event in visible_events:
            if event.event_type.value != "charging_started":
                continue
            ts = event.occurred_at.timestamp()
            if start_ts <= ts <= end_ts:
                x = left+((ts-start_ts)/max(1.0, end_ts-start_ts))*plot_w
                canvas.create_line(x, top, x, bottom, fill=self.c["blue"], dash=(3, 4))
        visible_hours = (end_ts-start_ts)/3600.0
        for index in range(5):
            fraction = index/4
            timestamp = start_time+timedelta(seconds=(end_ts-start_ts)*fraction)
            local = timestamp.astimezone()
            label = local.strftime("%H:%M") if visible_hours <= 48 else local.strftime(
                "%d %b %H:%M" if visible_hours <= 168 else ("%d %b" if visible_hours <= 24 * 45 else "%b %y")
            )
            x = left+fraction*plot_w
            canvas.create_text(x, bottom+14, text=label, fill=self.c["muted"], anchor="center",
                               font=(getattr(self, "font_family", "Segoe UI"), 8))
        setattr(canvas, cache_attribute, signature)

    def _set_chart_interaction_points(self, canvas, points, top, bottom, left, right):
        """Attach the real samples behind a chart so hover/click can inspect them."""
        canvas._pbm_points = points
        canvas._pbm_plot_bounds = (left, top, right, bottom)
        if not getattr(canvas, "_pbm_interaction_bound", False):
            canvas.bind("<Motion>", lambda event, target=canvas: self._chart_pointer(target, event), add="+")
            canvas.bind("<Leave>", lambda _event, target=canvas: self._chart_clear_pointer(target), add="+")
            canvas.bind("<Button-1>", lambda event, target=canvas: self._chart_pointer(target, event, pin=True), add="+")
            canvas._pbm_interaction_bound = True
        pinned = getattr(canvas, "_pbm_pinned_sample", None)
        if pinned is not None:
            self._draw_chart_inspection(canvas, pinned)

    def _chart_pointer(self, canvas, event, *, pin=False):
        points = getattr(canvas, "_pbm_points", ())
        if not points:
            return
        nearest = min(points, key=lambda point: (point[0] - event.x) ** 2 + (point[1] - event.y) ** 2)
        if (nearest[0] - event.x) ** 2 + (nearest[1] - event.y) ** 2 > 28 ** 2:
            if not pin and getattr(canvas, "_pbm_pinned_sample", None) is None:
                self._chart_clear_pointer(canvas)
            return
        if pin:
            current = getattr(canvas, "_pbm_pinned_sample", None)
            canvas._pbm_pinned_sample = None if current is nearest else nearest
            if canvas._pbm_pinned_sample is None:
                self._chart_clear_pointer(canvas)
                return
        self._draw_chart_inspection(canvas, nearest)

    def _draw_chart_inspection(self, canvas, point):
        canvas.delete("chart_interaction")
        x, y, sample = point
        bounds = getattr(canvas, "_pbm_plot_bounds", None)
        if not bounds:
            return
        left, top, right, bottom = bounds
        canvas.create_line(x, top, x, bottom, fill=self.c["muted"], dash=(2, 3),
                           tags="chart_interaction")
        canvas.create_line(left, y, right, y, fill=self.c["muted"], dash=(2, 5),
                           tags="chart_interaction")
        canvas.create_oval(x-5, y-5, x+5, y+5, fill=self.c["white"],
                           outline=self.c["accent"], width=2, tags="chart_interaction")
        if hasattr(sample, "minimum") and hasattr(sample, "maximum"):
            label = (f"{sample.bucket_label}\nAverage {sample.level}% · range "
                     f"{sample.minimum}–{sample.maximum}% · {sample.sample_count} readings")
            box_width, box_height = 224, 34
            tx = min(max(left + box_width / 2 + 4, x), right - box_width / 2 - 4)
            ty = max(top + box_height / 2 + 4, y - box_height / 2 - 8)
            canvas.create_rectangle(tx-box_width/2, ty-box_height/2, tx+box_width/2, ty+box_height/2,
                                    fill=self.c["surface"], outline=self.c["border"],
                                    tags="chart_interaction")
            canvas.create_text(tx, ty, text=label, fill=self.c["text"], justify="center",
                               font=(self.font_family, 8, "bold"), tags="chart_interaction")
        else:
            stamp = sample.observed_at.astimezone().strftime("%d %b · %H:%M")
            label = f"{sample.level}%   ·   {stamp}"
            tx = min(max(left + 82, x), right - 82)
            ty = max(top + 13, y - 17)
            canvas.create_rectangle(tx-78, ty-12, tx+78, ty+12,
                                    fill=self.c["surface"], outline=self.c["border"],
                                    tags="chart_interaction")
            canvas.create_text(tx, ty, text=label, fill=self.c["text"],
                               font=(self.font_family, 8, "bold"), tags="chart_interaction")

    def _chart_clear_pointer(self, canvas):
        if getattr(canvas, "_pbm_pinned_sample", None) is None:
            try:
                canvas.delete("chart_interaction")
            except tk.TclError:
                pass

    def export_detail_history(self):
        if not self.detail_device_id:
            return
        device = self.app.database.get_device(self.detail_device_id)
        safe = "device"
        if device:
            safe = "".join(ch for ch in device.display_name if ch.isalnum() or ch in "-_ ").strip().replace(" ", "_") or "device"
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Export battery history", initialfile=f"{safe}_battery_history.csv",
            defaultextension=".csv", filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
        )
        if destination:
            try:
                count = self.app.database.export_csv(self.detail_device_id, destination)
                self.status_label.configure(text=f"Exported {count} battery samples to CSV.")
            except Exception as exc:
                self.app.record_ui_error(f"Device history export failed: {exc}")

    def apply_appearance(self):
        self.app.apply_theme(self.theme_var.get())

    def _toggle_tray(self, device_id: str):
        self.selected_device_id = device_id
        self.app._set_selected_tray_visibility(None)

    def _toggle_alerts(self, device_id: str, enabled: bool):
        callback = getattr(self.app, "set_device_alerts_enabled", None)
        if callable(callback):
            callback(device_id, enabled)
        else:
            self.set_status("Per-device alert controls are unavailable in this test harness.")

    def update_ages(self, snapshots: Sequence):
        latest = {snapshot.device.id: snapshot for snapshot in snapshots}
        if hasattr(self, "sidebar_last_update"):
            recent = [snapshot.last_active_at for snapshot in snapshots if snapshot.last_active_at is not None]
            try:
                self.sidebar_last_update.configure(
                    text=_time_ago(max(recent)) if recent else "Waiting for scan"
                )
            except tk.TclError:
                pass
        for device_id, (_old_snapshot, label) in tuple(self._card_age_labels.items()):
            snapshot = latest.get(device_id)
            if snapshot is None:
                continue
            self._card_age_labels[device_id] = (snapshot, label)
            try:
                label.configure(text=_age_text(snapshot))
            except tk.TclError:
                self._card_age_labels.pop(device_id, None)

    def _on_dashboard_destroy(self, event=None):
        if event is not None and event.widget is not self:
            return
        for attribute in (
            "_background_ui_poll_after_id", "_preview_redraw_after_id",
            "_history_chart_draw_after_id", "_detail_chart_draw_after_id",
            "_page_refresh_after_id", "_settings_scrollregion_after_id",
        ):
            pending = getattr(self, attribute, None)
            setattr(self, attribute, None)
            if pending is not None:
                try:
                    self.root.after_cancel(pending)
                except tk.TclError:
                    pass

    def _schedule_background_ui_poll(self):
        if self._background_ui_poll_after_id is not None:
            return
        try:
            self._background_ui_poll_after_id = self.root.after(30, self._drain_background_ui_results)
        except tk.TclError:
            self._background_ui_poll_after_id = None

    def _drain_background_ui_results(self):
        """Run queued widget updates on Tk's owning thread, never from workers."""
        self._background_ui_poll_after_id = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        while True:
            try:
                callback = self._background_ui_results.get_nowait()
            except queue.Empty:
                break
            if callback is None:
                self._pending_background_ui_tasks = max(0, self._pending_background_ui_tasks - 1)
                continue
            try:
                callback()
            except Exception as exc:
                detail = traceback.format_exc()
                logger = getattr(self.app, "_append_diagnostic_log", None)
                if callable(logger):
                    logger("History/detail UI result callback failed\n" + detail)
                self.app.record_ui_error(f"Could not update a history view: {type(exc).__name__}: {exc}")
        if self._pending_background_ui_tasks > 0 or not self._background_ui_results.empty():
            self._schedule_background_ui_poll()

    def _start_background_ui_task(self, worker, *, name: str):
        """Run a pure worker and dispatch its returned UI callback on the Tk thread."""
        self._pending_background_ui_tasks += 1
        self._schedule_background_ui_poll()

        def run_worker():
            try:
                callback = worker()
                if not callable(callback):
                    raise TypeError(f"{name} worker did not return a UI callback")
            except Exception as exc:
                detail = traceback.format_exc()
                def callback(exc=exc, detail=detail):
                    logger = getattr(self.app, "_append_diagnostic_log", None)
                    if callable(logger):
                        logger(f"{name} worker failed\n{detail}")
                    self.app.record_ui_error(f"{name} failed: {type(exc).__name__}: {exc}")
            self._background_ui_results.put(callback)
            self._background_ui_results.put(None)

        threading.Thread(target=run_worker, name=name, daemon=True).start()

    def maybe_refresh_history(self):
        """Refresh an open history view only when its local 30-second cache expires."""
        import time
        if self.active_page == "history" and time.monotonic() - self._history_last_loaded_at >= 30:
            self._render_history()
        elif self.active_page == "device_details" and time.monotonic() - self._detail_loaded_at >= 30:
            self._render_device_details(reload_history=True)

    def _refresh_history_devices(self):
        devices = ordered_devices(
            self.app.database.list_devices(), self.app.settings.device_order
        )
        connected, offline = split_history_device_groups(devices, self.snapshots)
        laptop_available = (
            getattr(self.app.service, "system_battery_source", None) is not None
            or self.app.database.has_system_battery_history()
        )
        laptop = Device(
            id=SYSTEM_BATTERY_DEVICE_ID,
            name="This laptop",
            kind=DeviceKind.DISPLAY,
            manufacturer="Windows",
            model="Built-in battery",
            show_in_tray=False,
            show_in_taskbar=False,
        )
        grouped = {
            "laptop": (laptop,) if laptop_available else (),
            "connected": connected,
            "offline": offline,
        }
        previous_id = self._history_device_id
        new_models = {
            device.id: device
            for group_key in self._history_device_group_order
            for device in grouped[group_key]
        }
        new_groups = {
            key: [device.id for device in grouped[key]]
            for key in self._history_device_group_order
        }
        new_order = [
            device_id for key in self._history_device_group_order
            for device_id in new_groups[key]
        ]
        signature = tuple(
            (device.id, device.display_name, device.kind, group_key)
            for group_key in self._history_device_group_order
            for device in grouped[group_key]
        )
        old_signature = getattr(self, "_history_device_signature", None)
        structure_changed = signature != old_signature

        # Remove only devices that genuinely disappeared. Existing cards retain
        # the same Canvas and PhotoImage when connection grouping/order changes.
        for device_id in tuple(self._history_device_buttons):
            if device_id not in new_models:
                chip, _icon, _name = self._history_device_buttons.pop(device_id)
                try:
                    chip.destroy()
                except tk.TclError:
                    pass
                self._history_device_widget_signatures.pop(device_id, None)

        for group_key in self._history_device_group_order:
            group_devices = grouped[group_key]
            heading = "THIS LAPTOP" if group_key == "laptop" else "CONNECTED" if group_key == "connected" else "OFFLINE"
            self._history_device_section_titles[group_key].configure(
                text=f"{heading}  ·  {len(group_devices)}"
            )

        for group_key in self._history_device_group_order:
            for device in grouped[group_key]:
                device_id = device.id
                widget_signature = (device.display_name, device.kind)
                parts = self._history_device_buttons.get(device_id)
                if parts is None:
                    chip = tk.Frame(
                        self.history_device_switcher, bg=self.c["surface"], width=300, height=58,
                        highlightbackground=self.c["border"], highlightthickness=1,
                        padx=0, pady=0, cursor="hand2",
                    )
                    chip.grid_propagate(False)
                    icon = tk.Canvas(
                        chip, width=28, height=28, bg=self.c["surface"],
                        highlightthickness=0, bd=0, takefocus=False,
                    )
                    # Fixed placement prevents the icon from shifting when label
                    # width, selection colour or sibling grid geometry changes.
                    icon.place(x=10, rely=0.5, anchor="w", width=28, height=28)
                    name_slot = tk.Frame(chip, bg=self.c["surface"], height=58)
                    name_slot.place(x=49, y=0, relwidth=1, width=-59, relheight=1)
                    name = tk.Label(
                        name_slot, text=device.display_name, bg=self.c["surface"],
                        fg=self.c["text" if group_key in ("laptop", "connected") else "muted"],
                        font=(self.font_family, 9, "bold"),
                        anchor="w", justify="left", wraplength=0,
                    )
                    name.place(relx=0, rely=0.5, anchor="w", relwidth=1)
                    self._bind_ellipsize(name, name_slot, device.display_name)
                    for widget in (chip, icon, name_slot, name):
                        widget.bind(
                            "<Button-1>", lambda _event, did=device_id: self._history_device_changed(did)
                        )
                    self._history_device_buttons[device_id] = (chip, icon, name)
                    self._history_device_widget_signatures[device_id] = widget_signature
                    self._draw_history_device_icon(icon, device)
                elif self._history_device_widget_signatures.get(device_id) != widget_signature:
                    _chip, icon, name = parts
                    name.configure(text=device.display_name)
                    self._bind_ellipsize(name, name.master, device.display_name)
                    self._draw_history_device_icon(icon, device)
                    self._history_device_widget_signatures[device_id] = widget_signature

        self._history_device_models = new_models
        self._history_device_groups = new_groups
        self._history_device_order = new_order
        self._history_device_signature = signature
        if not self._history_device_order:
            self._history_device_id = None
            self._history_device_empty.pack(anchor="w", pady=(2, 6))
        else:
            self._history_device_empty.pack_forget()
            if previous_id not in new_order:
                previous_id = (
                    new_groups["connected"][0] if new_groups["connected"] else
                    new_groups["offline"][0] if new_groups["offline"] else
                    SYSTEM_BATTERY_DEVICE_ID
                )
            self._history_device_id = previous_id

        if structure_changed:
            self._history_device_layout_signature = None
            self._layout_history_device_switcher(force=True)
            for device_id in self._history_device_order:
                self._style_history_device_chip(device_id)
        else:
            self._layout_history_device_switcher()

    def _draw_history_device_icon(self, icon, device):
        icon.delete("all")
        icon._pbm_photo_image = None
        icon_kind = "laptop" if device.id == SYSTEM_BATTERY_DEVICE_ID else device.kind
        draw_device_outline(icon, icon_kind, self.c["muted"], 22)

    def _style_history_device_chip(self, device_id: str) -> None:
        parts = self._history_device_buttons.get(device_id)
        if not parts:
            return
        chip, icon, name = parts
        selected = device_id == self._history_device_id
        group_key = next((key for key, ids in self._history_device_groups.items() if device_id in ids), "offline")
        border = self.c["accent"] if selected else self.c["border"]
        # Selection is a border/text change only. Every tile, icon canvas and
        # label slot retains the same fill and geometry, avoiding a paint/layout
        # transition that made the device glyphs appear to jump.
        chip.configure(bg=self.c["surface"], highlightbackground=border, highlightthickness=1)
        name.configure(
            bg=self.c["surface"],
            fg=self.c["accent"] if selected else (
                self.c["text"] if group_key in ("laptop", "connected") else self.c["muted"]
            ),
        )

    def _layout_history_device_switcher(self, force: bool = False):
        if not hasattr(self, "history_device_switcher"):
            return
        width = max(320, self.history_device_switcher.winfo_width())
        previous_columns = getattr(self, "_history_device_columns", None)
        # Stable breakpoints, with a small hysteresis band, prevent one-pixel
        # Configure changes from repeatedly moving the icon grid between columns.
        if previous_columns is None or force:
            columns = 1 if width < 680 else 2 if width < 1000 else 3 if width < 1320 else 4
        elif previous_columns == 1:
            columns = 2 if width >= 704 else 1
        elif previous_columns == 2:
            columns = 1 if width < 656 else 3 if width >= 1024 else 2
        elif previous_columns == 3:
            columns = 2 if width < 976 else 4 if width >= 1344 else 3
        else:
            columns = 3 if width < 1296 else 4

        group_signature = tuple(
            (key, tuple(self._history_device_groups.get(key, ())),
             bool(self._history_device_collapsed.get(key, False)))
            for key in self._history_device_group_order
        )
        signature = (columns, group_signature)
        if not force and signature == self._history_device_layout_signature:
            return
        self._history_device_columns = columns
        self._history_device_layout_signature = signature

        for column in range(4):
            self.history_device_switcher.grid_columnconfigure(
                column, weight=1 if column < columns else 0,
                uniform="history_device_tiles" if column < columns else "",
            )

        row = 0
        has_physical_devices = bool(self._history_device_models) and any(
            key in ("connected", "offline") and self._history_device_groups.get(key)
            for key in self._history_device_group_order
        )
        laptop_visible = bool(self._history_device_groups.get("laptop"))
        for group_key in self._history_device_group_order:
            ids = self._history_device_groups.get(group_key, ())
            visible = laptop_visible if group_key == "laptop" else bool(self._history_device_models) and has_physical_devices
            title = self._history_device_section_titles[group_key]
            empty = self._history_device_group_empty_labels[group_key]
            collapsed = bool(self._history_device_collapsed.get(group_key, False))
            heading = {"laptop": "THIS LAPTOP", "connected": "CONNECTED", "offline": "OFFLINE"}[group_key]
            title.configure(text=f"{'▸' if collapsed else '▾'}  {heading}  ·  {len(ids)}")
            if not visible:
                title.grid_remove()
                empty.grid_remove()
                continue
            title.grid(
                row=row, column=0, columnspan=columns, sticky="w",
                pady=(5 if row else 0, 5),
            )
            row += 1
            if collapsed:
                empty.grid_remove()
                for device_id in ids:
                    parts = self._history_device_buttons.get(device_id)
                    if parts:
                        parts[0].grid_remove()
                continue
            if not ids:
                empty.grid(row=row, column=0, columnspan=columns, sticky="w", pady=(0, 7))
                row += 1
                continue
            empty.grid_remove()
            for index, device_id in enumerate(ids):
                parts = self._history_device_buttons.get(device_id)
                if not parts:
                    continue
                chip, _icon, _name = parts
                tile_row, column = divmod(index, columns)
                chip.grid(
                    row=row + tile_row, column=column, sticky="ew",
                    padx=(0, 8), pady=(0, 8),
                )
            row += (len(ids) + columns - 1) // columns

    def _toggle_history_device_group(self, group_key: str) -> None:
        if group_key not in getattr(self, "_history_device_collapsed", {}):
            return
        self._history_device_collapsed[group_key] = not self._history_device_collapsed[group_key]
        self._history_device_layout_signature = None
        self._layout_history_device_switcher(force=True)
        try:
            self.history_body.update_idletasks()
            self.history_scroll_canvas.configure(scrollregion=self.history_scroll_canvas.bbox("all"))
        except tk.TclError:
            pass

    def _history_device_changed(self, device_id=None):
        if device_id not in self._history_device_buttons or device_id == self._history_device_id:
            return
        previous_id = self._history_device_id
        self._history_device_id = device_id
        if hasattr(self, "history_overview_level"):
            self.history_overview_level.configure(text="—", fg=self.c["muted"])
            self.history_overview_level_note.configure(text="Loading latest reading…")
        self._history_scroll_fraction = 1.0
        self._style_history_device_chip(previous_id)
        self._style_history_device_chip(device_id)
        # Device tiles and their icons remain mounted. Only the selected
        # device's chart/statistics are invalidated.
        self._history_refresh_signature = None
        self._render_history()

    _HISTORY_ZOOM_LEVELS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)

    @staticmethod
    def _zoom_label(factor: float) -> str:
        return f"{factor:g}×"

    def _sync_history_zoom_controls(self):
        levels = self._HISTORY_ZOOM_LEVELS
        index = max(0, min(len(levels) - 1, int(self._history_zoom_index)))
        self._history_zoom_index = index
        self._history_zoom = levels[index]
        self.history_zoom_label.configure(text=self._zoom_label(self._history_zoom))
        self.history_zoom_out_button.configure(state="normal" if index > 0 else "disabled")
        self.history_zoom_in_button.configure(state="normal" if index < len(levels)-1 else "disabled")

    def _history_step_zoom(self, direction: int):
        # Step the discrete index directly. This keeps the zoom controls reliable
        # immediately after Reset, without depending on float-to-level matching.
        levels = self._HISTORY_ZOOM_LEVELS
        current = max(0, min(len(levels) - 1, int(self._history_zoom_index)))
        target = max(0, min(len(levels) - 1, current + int(direction)))
        if target == current:
            self._sync_history_zoom_controls()
            return
        self._history_zoom_index = target
        self._history_zoom = levels[target]
        self._sync_history_zoom_controls()
        self._draw_history_chart()

    def reset_history_zoom(self):
        self.set_history_zoom(1.0, reset_position=True)

    def set_history_period(self, hours: int):
        if hours not in (24, 168, 720, 8760):
            return
        self._history_period_hours = hours
        self._history_zoom_index = self._HISTORY_ZOOM_LEVELS.index(1.0)
        self._history_zoom = 1.0
        self._history_scroll_fraction = 1.0
        self._sync_history_zoom_controls()
        for period, button in self.history_period_buttons.items():
            active = period == hours
            button.configure(
                bg=self.c["accent_dim"] if active else self.c["surface"],
                fg=self.c["accent_foreground"] if active else self.c["text"],
            )
        self._history_refresh_signature = None
        self._render_history()

    def set_history_zoom(self, factor: float, *, reset_position: bool = False):
        """Change visible timeline width while retaining the user's scroll position."""
        levels = self._HISTORY_ZOOM_LEVELS
        index = min(range(len(levels)), key=lambda i: abs(levels[i] - float(factor)))
        changed = index != self._history_zoom_index
        self._history_zoom_index = index
        self._history_zoom = levels[index]
        if reset_position:
            self._history_scroll_fraction = 1.0
        if changed or reset_position:
            self._sync_history_zoom_controls()
            self._draw_history_chart()

    def _history_scrollbar_command(self, *args):
        if len(args) < 2:
            return
        max_fraction = max(0.0, 1.0 - self._history_visible_fraction)
        if max_fraction <= 0:
            self._history_scroll_fraction = 1.0
            self._draw_history_chart()
            return
        if args[0] == "moveto":
            requested = max(0.0, min(1.0, float(args[1])))
            self._history_scroll_fraction = requested / max_fraction if max_fraction > 0 else 1.0
        elif args[0] == "scroll":
            amount = int(args[1])
            pages = len(args) > 2 and args[2] == "pages"
            step = self._history_visible_fraction * (0.85 if pages else 0.12)
            self._history_scroll_fraction += amount * step / max(max_fraction, 1e-9)
        self._history_scroll_fraction = max(0.0, min(1.0, self._history_scroll_fraction))
        self._draw_history_chart()

    def _history_shift_wheel(self, event):
        delta = int(getattr(event, "delta", 0))
        if delta:
            self._history_scrollbar_command("scroll", -1 if delta > 0 else 1, "pages")
        return "break"

    def _detail_scrollbar_command(self, *args):
        if len(args) < 2:
            return
        max_fraction = max(0.0, 1.0 - self._detail_visible_fraction)
        if max_fraction <= 0:
            self._detail_scroll_fraction = 1.0
            self._draw_detail_chart()
            return
        if args[0] == "moveto":
            requested = max(0.0, min(1.0, float(args[1])))
            self._detail_scroll_fraction = requested / max_fraction if max_fraction > 0 else 1.0
        elif args[0] == "scroll":
            amount = int(args[1])
            pages = len(args) > 2 and args[2] == "pages"
            step = self._detail_visible_fraction * (0.85 if pages else 0.12)
            self._detail_scroll_fraction += amount * step / max(max_fraction, 1e-9)
        self._detail_scroll_fraction = max(0.0, min(1.0, self._detail_scroll_fraction))
        self._draw_detail_chart()

    def _detail_shift_wheel(self, event):
        delta = int(getattr(event, "delta", 0))
        if delta:
            self._detail_scrollbar_command("scroll", -1 if delta > 0 else 1, "pages")
        return "break"

    def _step_detail_zoom(self, direction: int):
        levels = self._HISTORY_ZOOM_LEVELS
        index = min(range(len(levels)), key=lambda i: abs(levels[i] - self._detail_zoom))
        self.set_detail_zoom(levels[max(0, min(len(levels)-1, index + int(direction)))])

    def set_detail_zoom(self, factor: float, *, reset_position: bool = False):
        levels = self._HISTORY_ZOOM_LEVELS
        self._detail_zoom = min(levels, key=lambda value: abs(value - float(factor)))
        if reset_position:
            self._detail_scroll_fraction = 1.0
        index = min(range(len(levels)), key=lambda i: abs(levels[i] - self._detail_zoom))
        self.detail_zoom_label.configure(text=self._zoom_label(self._detail_zoom))
        self.detail_zoom_out_button.configure(state="normal" if index > 0 else "disabled")
        self.detail_zoom_in_button.configure(state="normal" if index < len(levels)-1 else "disabled")
        self._draw_detail_chart()

    def _render_history_device_overview(self):
        """Update the small, single-line context above the history chart."""
        if not hasattr(self, "history_overview_name"):
            return
        device_id = self._history_device_id
        if device_id == SYSTEM_BATTERY_DEVICE_ID:
            sample = self.app.database.latest_system_battery_sample()
            self.history_overview_name.configure(text="This laptop")
            if sample is None:
                self.history_overview_status.configure(
                    text="Waiting", fg=self.c["muted"], bg=self.c["surface"],
                )
                self.history_overview_connection.configure(text="System battery · No readings yet")
                self.history_overview_level.configure(text="—", fg=self.c["muted"])
                self.history_overview_level_note.configure(text="No reading recorded")
            else:
                state = sample.charging_state.replace("_", " ").title()
                ac_text = "AC power" if sample.ac_line_status == 1 else "Battery power" if sample.ac_line_status == 0 else "Power status unavailable"
                sample_age = max(0.0, (datetime.now(timezone.utc) - sample.observed_at).total_seconds())
                live = sample_age <= 180
                self.history_overview_level.configure(
                    text=f"{sample.level}%",
                    fg=battery_level_color(sample.level, self.c, live=live),
                )
                self.history_overview_level_note.configure(
                    text="Current reading" if live else f"Last reported · {_time_ago(sample.observed_at)}",
                )
                self.history_overview_status.configure(
                    text=state, fg=(self.c["success"] if sample.charging_state in ("charging", "full") else self.c["muted"]),
                    bg=(self.c["success_dim"] if sample.charging_state in ("charging", "full") else self.c["surface"]),
                )
                self.history_overview_connection.configure(text=f"System battery · {ac_text}")
            return

        device = self._history_device_models.get(device_id) if device_id else None
        if device is None:
            self.history_overview_name.configure(text="Select a device")
            self.history_overview_status.configure(text="—", fg=self.c["muted"], bg=self.c["surface"])
            self.history_overview_connection.configure(text="")
            self.history_overview_level.configure(text="—", fg=self.c["muted"])
            self.history_overview_level_note.configure(text="Select a device")
            return

        snapshot = next((item for item in self.snapshots if item.device.id == device_id), None)
        if snapshot is None:
            state_text = "Offline"
            connected = False
            transport = "Saved history"
        else:
            if snapshot.connection_state == ConnectionState.DISCONNECTED:
                state_text = "Offline"
            elif snapshot.connection_state == ConnectionState.CONNECTED and not snapshot.is_battery_stale:
                state_text = "Connected"
            else:
                state_text = "Last known"
            connected = state_text == "Connected"
            transport = connection_method_text(snapshot)
        self.history_overview_name.configure(text=device.display_name)
        self.history_overview_status.configure(
            text=state_text,
            fg=self.c["success"] if connected else self.c["muted"],
            bg=self.c["success_dim"] if connected else self.c["surface"],
        )
        kind_text = device.kind.value.replace("_", " ").title()
        self.history_overview_connection.configure(text=f"{kind_text} · {transport}")

    def _render_history(self):
        """Load a whole selected chart window plus a bounded raw recent stats window."""
        self._render_history_device_overview()
        if not hasattr(self, "history_chart"):
            return
        if not self._history_device_id:
            self._history_samples = ()
            self._history_events = ()
            self._draw_history_chart()
            for label in self.history_stat_labels.values():
                label.configure(text="—")
            self.history_overview_level.configure(text="—", fg=self.c["muted"])
            self.history_overview_level_note.configure(text="Select a device")
            self._set_rate_metric_cards_visible(False, detail=False)
            self._set_estimate_metric_titles(self.history_stat_title_labels, {"metrics_available": False})
            self.history_last_charge.configure(text="Last charge: —")
            return

        retention_days = self.app.settings.history_retention_days
        live_available = self._live_estimate_available(self._history_device_id)
        signature = (self._history_device_id, retention_days, self._history_period_hours, live_available)
        if signature == self._history_refresh_signature and time.monotonic() - self._history_last_loaded_at < 30:
            self._draw_history_chart()
            return
        if signature == self._history_loading_signature:
            return

        self._history_load_generation += 1
        generation = self._history_load_generation
        self._history_loading_signature = signature
        self.history_chart.delete("all")
        self._history_chart_render_signature = None
        for label in self.history_stat_labels.values():
            label.configure(text="—")
        self.history_overview_level.configure(text="—", fg=self.c["muted"])
        self.history_overview_level_note.configure(text="Loading latest reading…")
        self.history_last_charge.configure(text="Last charge: —")

        device_id = self._history_device_id
        now = datetime.now(timezone.utc)
        retention_since = now - timedelta(days=retention_days) if retention_days is not None else None
        selected_since = now - timedelta(hours=self._history_period_hours)
        chart_since = max(selected_since, retention_since) if retention_since is not None else selected_since
        stats_since = now - timedelta(hours=min(self._history_period_hours, 168))
        if retention_since is not None:
            stats_since = max(stats_since, retention_since)
        target_since = now - timedelta(days=30)
        if retention_since is not None:
            target_since = max(target_since, retention_since)
        max_gap = history_max_gap_seconds(self.app.settings)

        def system_transition_events(samples):
            from types import SimpleNamespace
            events = []
            previous_state = None
            for sample in samples:
                current_state = str(sample.charging_state).casefold()
                event_name = None
                if current_state == "charging" and previous_state != "charging":
                    event_name = "charging_started"
                elif current_state == "full" and previous_state != "full":
                    event_name = "fully_charged"
                elif previous_state in ("charging", "full") and current_state in ("discharging", "not_charging"):
                    event_name = "charging_stopped"
                if event_name:
                    events.append(SimpleNamespace(
                        event_type=SimpleNamespace(value=event_name),
                        occurred_at=sample.observed_at, endpoint_id=sample.endpoint_id,
                    ))
                previous_state = current_state
            return tuple(events)

        def load():
            try:
                if device_id == SYSTEM_BATTERY_DEVICE_ID:
                    chart_samples = self.app.database.system_battery_history_windowed(
                        since=chart_since, until=now, maximum=1600,
                    )
                    summary_samples = self.app.database.system_battery_history(
                        since=stats_since, until=now, limit=12000, newest=True,
                    )
                    target_samples = self.app.database.system_battery_history(
                        since=target_since, until=now, limit=12000, newest=True,
                    )
                    configured_target = getattr(self.app.settings, "system_battery_charge_target_percent", None)
                    target_key = (target_samples[-1].id if target_samples else None, configured_target)
                    cached_target = getattr(self, "_system_charge_target_cache", None)
                    if cached_target is not None and cached_target[0] == target_key:
                        target_info = cached_target[1]
                    else:
                        target_info = infer_system_charge_target(target_samples, configured_target)
                        self._system_charge_target_cache = (target_key, target_info)
                    chart_events = system_transition_events(chart_samples)
                    summary_events = system_transition_events(summary_samples)
                else:
                    chart_samples = self.app.database.history_windowed(
                        device_id, chart_since, until=now, maximum=1600,
                    )
                    summary_samples = self.app.database.history(
                        device_id, since=stats_since, until=now, limit=12000, newest=True,
                    )
                    chart_events = tuple(self.app.database.list_events(
                        device_id, limit=12000, newest=False, since=chart_since, until=now,
                    ))
                    summary_events = tuple(self.app.database.list_events(
                        device_id, limit=5000, newest=False, since=stats_since, until=now,
                    ))
                    target_info = None

                # Estimate rate/ETA from recent, real observations. Long period
                # charts use the complete selected window for Change and Range,
                # but never calibrate an ETA against downsampled yearly data.
                stats = history_statistics(
                    summary_samples, summary_events, max_gap_seconds=max_gap,
                    charge_target_percent=(target_info or {}).get("target_percent", 100),
                )
                chart_stats = history_statistics(
                    chart_samples, chart_events, max_gap_seconds=max_gap,
                    charge_target_percent=(target_info or {}).get("target_percent", 100),
                )
                stats["change"] = chart_stats.get("change")
                stats["minimum"] = chart_stats.get("minimum")
                stats["maximum"] = chart_stats.get("maximum")
                stats["metrics_available"] = bool(
                    live_available and stats.get("rate_direction") in {"charge", "discharge"}
                )
                if target_info is not None:
                    stats["charge_target_source"] = target_info.get("source", "default")
                    stats["charge_target_confidence"] = target_info.get("confidence", "insufficient evidence")
                    stats["charge_target_evidence_sessions"] = target_info.get("evidence_sessions", 0)
                if device_id != SYSTEM_BATTERY_DEVICE_ID:
                    stats = calibrate_and_record_estimate(
                        self.app.database, device_id, stats, summary_samples, now=now,
                        live_available=live_available,
                    )
                charged = [event for event in chart_events if event.event_type.value in ("charging_started", "fully_charged")]
                last_charge = charged[-1].occurred_at if charged else None
                result = (tuple(chart_samples), tuple(chart_events), stats, last_charge, None)
            except Exception as exc:
                result = ((), (), None, None, exc)

            def apply_result():
                if generation != self._history_load_generation:
                    return
                self._history_loading_signature = None
                samples_result, events_result, stats_result, last_charge_result, error = result
                if error is not None:
                    self._history_last_loaded_at = time.monotonic()
                    self.app.record_ui_error(f"Could not load battery history: {error}")
                    self.history_chart.delete("all")
                    self._history_chart_render_signature = None
                    self.history_chart.create_text(
                        max(160, self.history_chart.winfo_width() // 2),
                        max(90, self.history_chart.winfo_height() // 2),
                        text="Could not load history. Try again shortly.",
                        fill=self.c["muted"], font=(self.font_family, 10),
                    )
                    return
                self._history_samples = samples_result
                self._history_events = events_result
                if hasattr(self, "history_data_coverage_note"):
                    self.history_data_coverage_note.configure(text="")
                    if samples_result and self._history_period_hours >= 720:
                        oldest_observed = min(item.observed_at for item in samples_result)
                        selected_start = datetime.now(timezone.utc) - timedelta(hours=self._history_period_hours)
                        if oldest_observed > selected_start + timedelta(days=1):
                            observed_days = max(1, int((datetime.now(timezone.utc) - oldest_observed).total_seconds() // 86400) + 1)
                            selected_days = max(1, int(self._history_period_hours // 24))
                            self.history_data_coverage_note.configure(
                                text=(f"{observed_days} of {selected_days} days available · "
                                      f"since {oldest_observed.astimezone():%d %b %Y}")
                            )
                self._history_sample_timestamps = tuple(x.observed_at.timestamp() for x in samples_result)
                self._history_event_timestamps = tuple(x.occurred_at.timestamp() for x in events_result)
                self._history_refresh_signature = signature
                self._history_last_loaded_at = time.monotonic()
                stats = stats_result
                latest_sample = max(samples_result, key=lambda item: item.observed_at) if samples_result else None
                latest_level = getattr(latest_sample, "level", None) if latest_sample is not None else None
                latest_is_live = False
                if latest_sample is not None and latest_level is not None:
                    latest_age = max(0.0, (datetime.now(timezone.utc) - latest_sample.observed_at).total_seconds())
                    if device_id == SYSTEM_BATTERY_DEVICE_ID:
                        latest_is_live = latest_age <= 180
                    else:
                        current_snapshot = next((item for item in self.snapshots if item.device.id == device_id), None)
                        current_observation = current_snapshot.latest_observation if current_snapshot is not None else None
                        latest_is_live = bool(
                            current_snapshot is not None
                            and current_snapshot.connection_state == ConnectionState.CONNECTED
                            and not current_snapshot.is_battery_stale
                            and current_observation is not None
                            and current_observation.level == latest_level
                        )
                    self.history_overview_level.configure(
                        text=f"{latest_level}%",
                        fg=battery_level_color(latest_level, self.c, live=latest_is_live),
                    )
                    self.history_overview_level_note.configure(
                        text="Current reading" if latest_is_live else f"Last reported · {_time_ago(latest_sample.observed_at)}",
                    )
                else:
                    self.history_overview_level.configure(text="—", fg=self.c["muted"])
                    self.history_overview_level_note.configure(text="No reading recorded")
                self.history_stat_labels["change"].configure(text="—" if stats["change"] is None else f"{stats['change']:+d}%")
                range_text = "—" if stats["minimum"] is None else f"{stats['minimum']}–{stats['maximum']}%"
                self.history_stat_labels["range"].configure(text=range_text)
                self._set_rate_metric_cards_visible(stats.get("metrics_available", live_available), detail=False)
                self._set_estimate_metric_titles(self.history_stat_title_labels, stats)
                rate_text, eta_text = estimate_metric_display(stats)
                self.history_stat_labels["drain"].configure(text=rate_text)
                self.history_stat_labels["runtime"].configure(text=eta_text)
                if device_id == SYSTEM_BATTERY_DEVICE_ID and stats.get("charge_target_percent", 100) < 100:
                    self.history_overview_status.configure(
                        text=("Charge limit reached" if stats.get("charge_limit_reached") else "Target " + str(stats["charge_target_percent"]) + "%"),
                        fg=self.c["success"] if stats.get("charge_limit_reached") else self.c["muted"],
                        bg=self.c["success_dim"] if stats.get("charge_limit_reached") else self.c["surface"],
                    )
                self.history_last_charge.configure(text=f"Last charge: {_time_ago(last_charge_result)}")
                if self.active_page == "history":
                    self._draw_history_chart()

            return apply_result

        self._start_background_ui_task(load, name="PBM-History-Loader")

    def _chart_render_signature(self, canvas, samples, events, period_hours, zoom, scroll_fraction):
        """Return a cheap key for immutable chart data and current plot geometry."""
        try:
            size = (int(canvas.winfo_width()), int(canvas.winfo_height()))
        except tk.TclError:
            size = (0, 0)
        try:
            scaling = round(float(self.root.tk.call("tk", "scaling")), 4)
        except (tk.TclError, AttributeError, TypeError, ValueError):
            scaling = None
        return (
            id(samples), id(events), len(samples), len(events),
            period_hours, round(float(zoom), 5), round(float(scroll_fraction), 5),
            size, scaling, self.c.get("grid"), self.c.get("accent"), self.c.get("muted"),
            self.c.get("text"), self.c.get("card"), self.c.get("white"),
            self.c.get("blue"), self.c.get("chart_fill"), self.font_family,
        )

    def _draw_history_chart(self):
        started = time.perf_counter()
        try:
            return self._draw_history_chart_impl()
        finally:
            recorder = getattr(self.app, "record_ui_operation", None)
            if callable(recorder):
                recorder("history_chart_draw", (time.perf_counter() - started) * 1000.0)

    def _draw_history_chart_impl(self):
        if not hasattr(self, "history_chart"):
            return
        canvas = self.history_chart
        signature = self._chart_render_signature(
            canvas, self._history_samples, self._history_events,
            self._history_period_hours, self._history_zoom, self._history_scroll_fraction,
        )
        if signature == self._history_chart_render_signature:
            return
        canvas.delete("all")
        width = max(320, int(canvas.winfo_width()))
        height = max(180, int(canvas.winfo_height()))
        top, bottom = 22, height - 38
        axis_font, axis_title_width, tick_width = history_chart_y_axis_font(
            canvas, getattr(self, "font_family", "Segoe UI"),
        )
        axis_title_x, tick_label_right, left = history_chart_y_axis_layout(
            axis_title_width, tick_width,
        )
        right = max(left + 80, width - 20)
        plot_h, plot_w = bottom - top, right - left
        canvas.create_text(axis_title_x, top + plot_h / 2, text="Battery level (%)", angle=90,
                           fill=self.c["text"], font=axis_font)
        for percent in (0, 25, 50, 75, 100):
            y = bottom - (percent / 100.0) * plot_h
            canvas.create_line(left, y, right, y, fill=self.c["grid"], dash=(2, 4))
            canvas.create_text(tick_label_right, y, text=f"{percent}%", fill=self.c["text"], anchor="e",
                               font=axis_font)
        samples = self._history_samples
        if not samples:
            canvas.create_text(width / 2, height / 2 - 4,
                               text="No battery history for this period yet",
                               fill=self.c["text"], font=(self.font_family, 12, "bold"))
            canvas.create_text(width / 2, height / 2 + 21,
                               text="Keep the app running to build a battery timeline.",
                               fill=self.c["muted"], font=(self.font_family, 9))
            self._history_total_span_seconds = 0.0
            self._history_visible_fraction = 1.0
            if hasattr(self, "history_timeline_scrollbar"):
                self.history_timeline_scrollbar.set(0.0, 1.0)
            self._history_chart_render_signature = signature
            return

        now_ts = datetime.now(timezone.utc).timestamp()
        cached_times = getattr(self, "_history_sample_timestamps", ())
        sample_times = cached_times if len(cached_times) == len(samples) else tuple(
            sample.observed_at.timestamp() for sample in samples
        )
        latest_ts = sample_times[-1]
        oldest_ts = sample_times[0]
        domain_start, domain_end = history_chart_time_domain(
            now_ts, self._history_period_hours, latest_ts, oldest_ts,
            fit_sparse_history=True,
        )
        total_span = max(1.0, domain_end - domain_start)
        visible_hours = self._history_period_hours / float(self._history_zoom)
        visible_span = max(1.0, visible_hours * 3600.0)
        visible_span = min(visible_span, total_span)
        max_start = max(0.0, total_span - visible_span)
        offset = max_start * max(0.0, min(1.0, self._history_scroll_fraction))
        start_ts = domain_start + offset
        end_ts = start_ts + visible_span
        if end_ts > domain_end:
            end_ts = domain_end
            start_ts = max(domain_start, end_ts - visible_span)
        self._history_total_span_seconds = total_span
        self._history_visible_fraction = min(1.0, visible_span / total_span)
        first_fraction = (start_ts-domain_start) / total_span
        last_fraction = min(1.0, (end_ts-domain_start) / total_span)
        if hasattr(self, "history_timeline_scrollbar"):
            self.history_timeline_scrollbar.set(first_fraction, max(first_fraction, last_fraction))
        start_time = datetime.fromtimestamp(start_ts, timezone.utc)
        max_gap = history_max_gap_seconds(self.app.settings)
        first_index = bisect.bisect_left(sample_times, start_ts)
        last_index = bisect.bisect_right(sample_times, end_ts)
        visible_samples = samples[first_index:last_index]
        event_times = getattr(self, "_history_event_timestamps", ())
        if len(event_times) == len(self._history_events):
            event_start = bisect.bisect_left(event_times, start_ts)
            event_end = bisect.bisect_right(event_times, end_ts)
            visible_events = self._history_events[event_start:event_end]
        else:
            visible_events = tuple(
                event for event in self._history_events
                if start_ts <= event.occurred_at.timestamp() <= end_ts
            )
        plotted_points = []
        if self._history_period_hours >= 720:
            # Long views summarize real samples. Sparse 1-year history remains
            # daily until 90 days exist; it is not collapsed into one December dot.
            granularity = history_chart_bucket_granularity(
                self._history_period_hours, oldest_ts, latest_ts,
            )
            summaries = aggregate_history_chart_buckets(
                visible_samples, self._history_period_hours, start_ts, end_ts,
                granularity=granularity,
            )
            plotted_summaries = []
            previous_average = None
            for bucket in summaries:
                if bucket["count"] <= 0:
                    previous_average = None
                    continue
                bucket_mid = (bucket["start"] + bucket["end"]) / 2.0
                x = left + max(0.0, min(1.0, (bucket_mid-start_ts) / max(1.0, end_ts-start_ts))) * plot_w
                y_high = bottom - (bucket["maximum"] / 100.0) * plot_h
                y_low = bottom - (bucket["minimum"] / 100.0) * plot_h
                y_average = bottom - (bucket["average"] / 100.0) * plot_h
                if previous_average is not None:
                    previous_x, previous_y, previous_end = previous_average
                    # Link only consecutive populated buckets; a missing bucket
                    # breaks the trace so gaps are never visually filled.
                    if bucket["start"] <= previous_end + 1.0:
                        canvas.create_line(
                            previous_x, previous_y, x, y_average,
                            fill=self.c["accent"], width=2.2,
                            capstyle=tk.ROUND, joinstyle=tk.ROUND, smooth=True,
                        )
                range_height = y_low - y_high
                if range_height >= 2.0:
                    canvas.create_line(x, y_high, x, y_low, fill=self.c["accent"], width=2.5,
                                       capstyle=tk.ROUND)
                    canvas.create_line(x-4, y_high, x+4, y_high, fill=self.c["accent"], width=1.4)
                    canvas.create_line(x-4, y_low, x+4, y_low, fill=self.c["accent"], width=1.4)
                else:
                    # A zero-range day/month is shown as a clear marker, not a
                    # single-pixel whisker that looks like an accidental dot.
                    canvas.create_line(x-5, y_average, x+5, y_average,
                                       fill=self.c["accent"], width=3, capstyle=tk.ROUND)
                canvas.create_oval(x-4.5, y_average-4.5, x+4.5, y_average+4.5,
                                   fill=self.c["white"], outline=self.c["accent"], width=2)
                plotted_points.append((x, y_average, bucket["inspection"]))
                plotted_summaries.append(bucket)
                previous_average = (x, y_average, bucket["end"])
        else:
            segments = downsample_history_segments(
                visible_samples, visible_events, maximum=320, max_gap_seconds=max_gap,
            )
            for segment in segments:
                coords = []
                for sample in segment:
                    timestamp = sample.observed_at.timestamp()
                    x = left + max(0.0, min(1.0, (timestamp-start_ts) / max(1.0, end_ts-start_ts))) * plot_w
                    y = bottom - (max(0, min(100, sample.level)) / 100.0) * plot_h
                    coords.extend((x, y))
                    plotted_points.append((x, y, sample))
                if len(coords) >= 4:
                    canvas.create_polygon(
                        *coords, coords[-2], bottom, coords[0], bottom,
                        fill=self.c.get("chart_fill", self.c["accent"]), outline="",
                    )
                    canvas.create_line(*coords, fill=self.c["accent"], width=2.5,
                                       capstyle=tk.ROUND, joinstyle=tk.ROUND, smooth=True)
                elif len(coords) == 2:
                    x, y = coords
                    canvas.create_oval(x-3, y-3, x+3, y+3,
                                       fill=self.c["accent"], outline=self.c["card"], width=1)
            if plotted_points:
                x, y, _sample = plotted_points[-1]
                canvas.create_oval(x-4, y-4, x+4, y+4,
                                   fill=self.c["white"], outline=self.c["accent"], width=2)
        self._set_chart_interaction_points(canvas, plotted_points, top, bottom, left, right)
        for event in visible_events:
            if event.event_type.value != "charging_started":
                continue
            ts = event.occurred_at.timestamp()
            if start_ts <= ts <= end_ts:
                x = left + ((ts-start_ts) / max(1.0, end_ts-start_ts)) * plot_w
                canvas.create_line(x, top, x, bottom, fill=self.c["blue"], dash=(3, 4))
        visible_hours = (end_ts-start_ts) / 3600.0
        for index in range(5):
            fraction = index / 4
            timestamp = start_time + timedelta(seconds=(end_ts-start_ts) * fraction)
            local = timestamp.astimezone()
            label = local.strftime("%H:%M") if visible_hours <= 48 else local.strftime(
                "%d %b %H:%M" if visible_hours <= 168 else ("%d %b" if visible_hours <= 24 * 45 else "%b %y")
            )
            x = left + fraction * plot_w
            canvas.create_text(x, bottom+14, text=label, fill=self.c["muted"], anchor="center",
                               font=(getattr(self, "font_family", "Segoe UI"), 8))
        self._history_chart_render_signature = signature

    def export_history(self):
        if not self._history_device_id:
            self.status_label.configure(text="Choose a device with recorded history first.")
            return
        if self._history_device_id == SYSTEM_BATTERY_DEVICE_ID:
            name = "This_laptop"
        else:
            device = self.app.database.get_device(self._history_device_id)
            name = device.display_name if device else "device"
        safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_ ").strip().replace(" ", "_") or "device"
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Export battery history", initialfile=f"{safe}_battery_history.csv",
            defaultextension=".csv", filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
        )
        if not destination:
            return
        try:
            count = (
                self.app.database.export_system_battery_csv(destination)
                if self._history_device_id == SYSTEM_BATTERY_DEVICE_ID
                else self.app.database.export_csv(self._history_device_id, destination)
            )
            self.status_label.configure(text=f"Exported {count} battery samples to CSV.")
        except Exception as exc:
            self.app.record_ui_error(f"History export failed: {exc}")

    def _toggle_history_days(self):
        self.history_days_spin.configure(state="disabled" if self.history_forever_var.get() else "normal")

    def save_retention_settings(self):
        old_days = self.app.settings.history_retention_days
        try:
            days = None if self.history_forever_var.get() else max(1, min(36500, int(self.history_days_var.get())))
            destructive = days is not None and (old_days is None or days < old_days)
            if destructive and not messagebox.askyesno(
                "Reduce history retention?",
                "Older battery samples and device events beyond the new retention period will be permanently deleted. Continue?",
                parent=self.root,
            ):
                return
            self.app.settings.history_retention_days = days
            if not self.app._save_settings():
                self.app.settings.history_retention_days = old_days
                return
            self.app.service.set_history_retention_days(days)
            self.status_label.configure(text="Battery history retention settings saved.")
            self._history_refresh_signature = None
        except (ValueError, TypeError) as exc:
            self.app.settings.history_retention_days = old_days
            self.app.record_ui_error(f"Invalid history-retention value: {exc}")

    def save_display_settings(self):
        old_minutes = self.app.settings.stale_retention_minutes
        try:
            minutes = max(0, min(1440, int(self.stale_minutes_var.get())))
            self.app.settings.stale_retention_minutes = minutes
            if not self.app._save_settings():
                self.app.settings.stale_retention_minutes = old_minutes
                return
            self.app.service.manager.set_stale_retention_minutes(minutes)
            self.status_label.configure(text="Offline display retention settings saved.")
            self.app.refresh_view(force=True)
        except (ValueError, TypeError) as exc:
            self.app.settings.stale_retention_minutes = old_minutes
            self.app.record_ui_error(f"Invalid display-retention value: {exc}")

    def set_status(self, value: str):
        try:
            self.status_label.configure(text=value)
        except tk.TclError:
            pass


def _connection_text(snapshot) -> str:
    return connection_state_label(snapshot.connection_state)


def _transport_text(snapshot) -> str:
    """Compatibility wrapper used by callers that already have a snapshot."""
    return connection_method_text(snapshot)


def _endpoint_transport_text(endpoints) -> str:
    """Describe persisted endpoints without implying any one is connected."""
    return connection_method_text(None, endpoints=endpoints)


def estimate_metric_display(stats: dict) -> tuple[str, str]:
    """Format the two existing rate/ETA values identically on History and Details."""
    if stats.get("metrics_available", True) is False:
        return "", ""
    direction = stats.get("rate_direction")
    if direction == "full":
        if stats.get("charge_limit_reached"):
            target = int(stats.get("charge_target_percent") or 100)
            return f"{target}% reached", "—"
        return "Fully charged", "—"
    rate = stats.get("rate_per_hour")
    if rate is None:
        return "—", "—"
    eta = stats.get("hours_to_full") if direction == "charge" else stats.get("hours_remaining")
    confidence = str(stats.get("estimate_confidence", "")).casefold()
    eta_confident = confidence in {"moderate trend", "stronger trend", "learned estimate"}
    if not eta_confident:
        eta = None
    approximate = confidence in {"early estimate", "learned estimate", "windows estimate"} or direction == "charge"
    prefix = "~" if approximate else ""
    rate_text = f"{prefix}{float(rate):.1f}%/h"
    if eta is None:
        eta_text = "More readings needed" if confidence == "early estimate" or direction == "charge" else "—"
    else:
        eta_text = _human_duration(eta)
        # Long durations are already marked approximate by _human_duration.
        # Avoid displaying a confusing doubled marker ("~~8.0 hours").
        if approximate and not eta_text.startswith(("~", "Not enough data")):
            eta_text = f"~{eta_text}"
    return rate_text, eta_text


def _age_text(snapshot) -> str:
    """Describe age of the last battery observation, not device connectivity."""
    age = snapshot.battery_age_seconds
    if age is None:
        return "No battery reading yet"
    seconds = max(0, int(age))
    if seconds < 60:
        return f"Last battery reading · {seconds}s ago"
    if seconds < 3600:
        return f"Last battery reading · {seconds // 60}m ago"
    if seconds < 86400:
        return f"Last battery reading · {seconds // 3600}h {(seconds % 3600) // 60}m ago"
    return f"Last battery reading · {seconds // 86400}d ago"
