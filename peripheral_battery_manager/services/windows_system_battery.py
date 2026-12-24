"""Read the built-in Windows battery through GetSystemPowerStatus.

This reader uses the documented Windows power-status API only. It does not
inspect device nodes, WMI, HID reports, or vendor-specific interfaces.
"""
from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from ..models import ChargingState

SYSTEM_BATTERY_SOURCE_ID = "windows-system-battery"
SYSTEM_BATTERY_DEVICE_ID = "windows-system-battery"
SYSTEM_BATTERY_ENDPOINT_ID = "windows-system-battery"


@dataclass(frozen=True)
class SystemBatteryReading:
    level: int
    charging_state: ChargingState
    ac_line_status: int
    battery_flag: int
    observed_at: datetime
    remaining_seconds: Optional[int] = None
    full_seconds: Optional[int] = None


def normalize_power_status(
    ac_line_status: int,
    battery_flag: int,
    battery_percent: int,
    battery_life_seconds: int = 0xFFFFFFFF,
    battery_full_seconds: int = 0xFFFFFFFF,
    *,
    observed_at: Optional[datetime] = None,
) -> Optional[SystemBatteryReading]:
    """Convert SYSTEM_POWER_STATUS fields to a validated battery reading."""
    if int(battery_flag) == 0x80:  # BATTERY_FLAG_NO_BATTERY; 0xFF means unknown, not absent.
        return None
    if isinstance(battery_percent, bool) or not 0 <= int(battery_percent) <= 100:
        return None  # 255 means the percentage is unknown.

    percent = int(battery_percent)
    ac = int(ac_line_status)
    flags = int(battery_flag)
    if flags != 0xFF and flags & 0x08:  # BATTERY_FLAG_UNKNOWN must not be decoded as charging.
        charging = ChargingState.CHARGING
    elif percent >= 100 and ac == 1:
        charging = ChargingState.FULL
    elif ac == 0:
        charging = ChargingState.DISCHARGING
    elif ac == 1:
        charging = ChargingState.NOT_CHARGING
    else:
        charging = ChargingState.UNKNOWN

    def valid_seconds(value: int) -> Optional[int]:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if 0 <= number < 0xFFFFFFFF else None

    timestamp = observed_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    return SystemBatteryReading(
        level=percent,
        charging_state=charging,
        ac_line_status=ac,
        battery_flag=flags,
        observed_at=timestamp.astimezone(timezone.utc),
        remaining_seconds=valid_seconds(battery_life_seconds),
        full_seconds=valid_seconds(battery_full_seconds),
    )


class WindowsSystemBatterySource:
    """Low-overhead, read-only Windows laptop battery source."""

    source_id = SYSTEM_BATTERY_SOURCE_ID
    interval_seconds = 60

    def read(self) -> Optional[SystemBatteryReading]:
        if os.name != "nt":
            raise OSError("Windows system battery status is available only on Windows")

        from ctypes import wintypes

        class SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", wintypes.BYTE),
                ("BatteryFlag", wintypes.BYTE),
                ("BatteryLifePercent", wintypes.BYTE),
                ("SystemStatusFlag", wintypes.BYTE),
                ("BatteryLifeTime", wintypes.DWORD),
                ("BatteryFullLifeTime", wintypes.DWORD),
            ]

        status = SYSTEM_POWER_STATUS()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_status = kernel32.GetSystemPowerStatus
        get_status.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
        get_status.restype = wintypes.BOOL
        if not get_status(ctypes.byref(status)):
            error = ctypes.get_last_error()
            raise OSError(error, "GetSystemPowerStatus failed")
        return normalize_power_status(
            int(status.ACLineStatus), int(status.BatteryFlag),
            int(status.BatteryLifePercent), int(status.BatteryLifeTime),
            int(status.BatteryFullLifeTime),
        )
