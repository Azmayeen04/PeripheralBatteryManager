"""Versioned, validated local configuration with atomic writes."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


CONFIG_VERSION = 9


@dataclass
class AppSettings:
    config_version: int = CONFIG_VERSION
    # The timeout controls how long a non-connected device remains in the live list.
    stale_retention_minutes: int = 5
    # None means permanent retention. Default is 30 days, adjustable by the user.
    history_retention_days: Optional[int] = 30
    tray_display_mode: str = "individual"  # individual or combined; both are supported
    show_tray: bool = True
    show_device_names_in_tray: bool = True
    show_detailed_tooltips: bool = True
    show_taskbar: bool = False
    taskbar_side: str = "left"
    taskbar_x_offset: int = 0
    taskbar_y_offset: int = 0
    start_with_windows: bool = False
    show_wired_devices: bool = True
    show_offline_devices: bool = False
    # None means infer a stable laptop charge ceiling from repeated system-battery history.
    system_battery_charge_target_percent: Optional[int] = None
    poll_interval_seconds: int = 120
    bluetooth_poll_interval_seconds: int = 60
    low_battery_threshold: int = 20
    theme: str = "system"
    accent_color: str = "#9565F7"
    font_family: str = "Segoe UI"
    font_size: int = 12
    # Logical source size. v0.4.1 defaults to 128px rendered artwork; Windows
    # still controls the final notification-area slot dimensions.
    icon_size: int = 64
    notifications_enabled: bool = True
    charging_started_notifications: bool = True
    fully_charged_notifications: bool = True
    notification_cooldown_minutes: int = 60
    device_low_battery_thresholds: Dict[str, int] = field(default_factory=dict)
    disabled_notification_device_ids: List[str] = field(default_factory=list)
    device_order: List[str] = field(default_factory=list)
    hidden_device_ids: List[str] = field(default_factory=list)
    # Remember the optional compact navigation rail between launches.
    sidebar_collapsed: bool = False
    # Usage Insights is local-only and enabled by default; only coarse state intervals are stored.
    usage_tracking_enabled: bool = True
    usage_idle_minutes: int = 5

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Tuple["AppSettings", List[str]]:
        if not isinstance(raw, dict):
            raise ValueError("Configuration root must be a JSON object")
        warnings: List[str] = []
        version = raw.get("config_version", 1)
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError("config_version must be an integer")
        if version > CONFIG_VERSION:
            raise ValueError(
                f"Configuration version {version} is newer than supported version {CONFIG_VERSION}; "
                "refusing to overwrite it"
            )
        # Version 0/legacy settings are accepted with current defaults; explicit migrations
        # will be added here as the schema evolves.
        defaults = cls()
        values: Dict[str, Any] = {}
        # v0.3.x saved icon_size=24 and v0.4.0 used 48. Both defaults are
        # migrated to 64 in v0.4.1 (128px source image) with bolder glyph art.
        migrated_icon_size = raw.get("icon_size")
        if version < 4 and migrated_icon_size in (24, 48):
            raw = dict(raw)
            raw["icon_size"] = 64

        def bounded_int(key: str, minimum: int, maximum: int) -> None:
            value = raw.get(key, getattr(defaults, key))
            if isinstance(value, bool) or not isinstance(value, int):
                warnings.append(f"Ignored invalid {key}; using default")
                value = getattr(defaults, key)
            clamped = max(minimum, min(maximum, value))
            if clamped != value:
                warnings.append(f"Clamped {key} to {clamped}")
            values[key] = clamped

        bounded_int("stale_retention_minutes", 0, 1440)
        bounded_int("poll_interval_seconds", 15, 3600)
        bounded_int("bluetooth_poll_interval_seconds", 15, 3600)
        bounded_int("low_battery_threshold", 1, 100)
        bounded_int("font_size", 8, 24)
        bounded_int("icon_size", 48, 128)
        bounded_int("notification_cooldown_minutes", 0, 1440)
        bounded_int("taskbar_x_offset", -500, 500)
        bounded_int("taskbar_y_offset", -200, 200)
        bounded_int("usage_idle_minutes", 1, 60)

        retention = raw.get("history_retention_days", defaults.history_retention_days)
        if retention is not None and (
            isinstance(retention, bool) or not isinstance(retention, int) or retention < 1 or retention > 36500
        ):
            warnings.append("Ignored invalid history_retention_days; using 30 days")
            retention = defaults.history_retention_days
        values["history_retention_days"] = retention

        charge_target = raw.get("system_battery_charge_target_percent", defaults.system_battery_charge_target_percent)
        if charge_target is not None and (
            isinstance(charge_target, bool) or not isinstance(charge_target, int)
            or not 50 <= charge_target <= 100
        ):
            warnings.append("Ignored invalid system_battery_charge_target_percent; using automatic history-based detection")
            charge_target = defaults.system_battery_charge_target_percent
        values["system_battery_charge_target_percent"] = charge_target

        for key, allowed in {
            "tray_display_mode": {"individual", "combined"},
            "theme": {"system", "light", "dark"},
            "taskbar_side": {"left", "right"},
        }.items():
            value = raw.get(key, getattr(defaults, key))
            if not isinstance(value, str) or value not in allowed:
                warnings.append(f"Ignored invalid {key}; using default")
                value = getattr(defaults, key)
            values[key] = value

        accent_color = raw.get("accent_color", defaults.accent_color)
        allowed_accents = {"#9565F7", "#4F8CFF", "#18B6C5", "#61C96B", "#F0A33B", "#E65360", "#E34FA5", "#B9B5D7"}
        if not isinstance(accent_color, str) or accent_color.upper() not in allowed_accents:
            warnings.append("Ignored invalid accent_color; using the default purple accent")
            accent_color = defaults.accent_color
        values["accent_color"] = accent_color.upper()

        for key in (
            "show_tray", "show_device_names_in_tray", "show_detailed_tooltips",
            "start_with_windows", "show_wired_devices", "show_offline_devices",
            "notifications_enabled", "charging_started_notifications", "fully_charged_notifications",
            "sidebar_collapsed", "usage_tracking_enabled"
        ):
            value = raw.get(key, getattr(defaults, key))
            if not isinstance(value, bool):
                warnings.append(f"Ignored invalid {key}; using default")
                value = getattr(defaults, key)
            values[key] = value

        # v0.3.1's experimental child window caused a Windows taskbar freeze
        # on the user's desktop. Disable that surface even when upgrading an
        # existing settings.json that explicitly enabled it. Never instantiate
        # or probe the taskbar window from this recovery release.
        if raw.get("show_taskbar") is True:
            warnings.append("Taskbar display was disabled after a reported Windows shell freeze; tray-only safety mode is active")
        values["show_taskbar"] = False
        if not values["show_tray"]:
            warnings.append("Tray display is required in this safety release; show_tray was re-enabled")
            values["show_tray"] = True

        font_family = raw.get("font_family", defaults.font_family)
        if not isinstance(font_family, str) or not font_family.strip() or len(font_family) > 80:
            warnings.append("Ignored invalid font_family; using default")
            font_family = defaults.font_family
        values["font_family"] = font_family.strip()

        for key in ("device_order", "hidden_device_ids"):
            value = raw.get(key, [])
            if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
                warnings.append(f"Ignored invalid {key}; using an empty list")
                value = []
            values[key] = list(dict.fromkeys(value))[:1000]

        thresholds = raw.get("device_low_battery_thresholds", {})
        if not isinstance(thresholds, dict):
            warnings.append("Ignored invalid device_low_battery_thresholds; using an empty mapping")
            thresholds = {}
        clean_thresholds = {}
        for device_id, threshold in list(thresholds.items())[:1000]:
            if (isinstance(device_id, str) and 0 < len(device_id) <= 128
                    and isinstance(threshold, int) and not isinstance(threshold, bool)
                    and 1 <= threshold <= 100):
                clean_thresholds[device_id] = threshold
            else:
                warnings.append("Ignored an invalid per-device low-battery threshold")
        values["device_low_battery_thresholds"] = clean_thresholds

        disabled_ids = raw.get("disabled_notification_device_ids", [])
        if not isinstance(disabled_ids, list) or any(
            not isinstance(value, str) or not value or len(value) > 128 for value in disabled_ids
        ):
            warnings.append("Ignored invalid disabled_notification_device_ids; using an empty list")
            disabled_ids = []
        values["disabled_notification_device_ids"] = list(dict.fromkeys(disabled_ids))[:1000]

        values["config_version"] = CONFIG_VERSION
        return cls(**values), warnings


def remap_device_references(settings: AppSettings, aliases: Dict[str, str]) -> bool:
    """Move per-device settings to canonical IDs after a safe identity merge."""
    if not aliases:
        return False

    def remap_list(values: List[str]) -> List[str]:
        return list(dict.fromkeys(aliases.get(value, value) for value in values))

    settings.hidden_device_ids = remap_list(settings.hidden_device_ids)
    settings.device_order = remap_list(settings.device_order)
    settings.disabled_notification_device_ids = remap_list(settings.disabled_notification_device_ids)

    original_thresholds = dict(settings.device_low_battery_thresholds)
    thresholds: Dict[str, int] = {}
    for device_id, threshold in original_thresholds.items():
        canonical_id = aliases.get(device_id, device_id)
        # The canonical card's own override takes priority. If only merged alias
        # cards had overrides, retain the lowest (most protective) threshold.
        if canonical_id in original_thresholds:
            thresholds[canonical_id] = original_thresholds[canonical_id]
        elif canonical_id not in thresholds:
            thresholds[canonical_id] = threshold
        else:
            thresholds[canonical_id] = min(thresholds[canonical_id], threshold)
    settings.device_low_battery_thresholds = thresholds
    return True


def atomic_write_json(path: os.PathLike[str] | str, payload: Dict[str, Any]) -> None:
    """Write JSON safely using a temporary file in the destination directory."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def save_settings(path: os.PathLike[str] | str, settings: AppSettings) -> None:
    payload = asdict(settings)
    payload["config_version"] = CONFIG_VERSION
    atomic_write_json(path, payload)


def load_settings(path: os.PathLike[str] | str) -> Tuple[AppSettings, List[str]]:
    target = Path(path)
    if not target.exists():
        settings = AppSettings()
        save_settings(target, settings)
        return settings, []
    try:
        with target.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        settings, warnings = AppSettings.from_dict(raw)
        return settings, warnings
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        # Preserve malformed/newer files. Never silently replace a user's settings.
        return AppSettings(), [f"Could not load settings ({exc}); defaults are in use and the file was preserved"]
