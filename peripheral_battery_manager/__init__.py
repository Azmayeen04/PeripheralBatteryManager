"""Peripheral Battery Manager application package.

PBM provides read-only Windows device readers, local battery history, independent
polling services, a system-tray dashboard, notifications and optional Usage Insights.
Settings and history remain local to the Windows user.
"""

__version__ = "1.0.7"

from .models import (
    BatteryObservation,
    BatteryQuality,
    ChargingState,
    ConnectionState,
    ConnectionType,
    Device,
    DeviceEndpoint,
    DeviceEvent,
    DeviceEventType,
    DeviceKind,
    DeviceSnapshot,
)

__all__ = [
    "BatteryObservation",
    "BatteryQuality",
    "ChargingState",
    "ConnectionState",
    "ConnectionType",
    "Device",
    "DeviceEndpoint",
    "DeviceEvent",
    "DeviceEventType",
    "DeviceKind",
    "DeviceSnapshot",
]
