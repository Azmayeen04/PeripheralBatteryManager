"""Peripheral Battery Manager - Wave 1 foundation.

This package contains the modular device model, read-only Windows readers, local
history storage, independent polling services, and a Windows notification-area tray UI with a minimal device dashboard, dedicated battery history charts, and editable local settings.
Windows battery/charging alerts are included. Taskbar integration remains disabled;
automatic startup is an explicit, per-user opt-in.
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
