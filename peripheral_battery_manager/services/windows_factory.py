"""Build the initial Windows-only sources and exact known-device drivers."""

from __future__ import annotations

from ..config import AppSettings
from ..device_manager import DeviceManager
from ..drivers.known_hid import create_known_hid_registry
from ..drivers.windows_bluetooth import WindowsBluetoothBatterySource
from ..drivers.windows_hid_source import WindowsHIDSource
from ..storage.database import BatteryDatabase
from .windows_system_battery import WindowsSystemBatterySource
from .polling import PollingService


def create_windows_polling_service(settings: AppSettings, database: BatteryDatabase) -> PollingService:
    registry = create_known_hid_registry()
    manager = DeviceManager(stale_retention_minutes=settings.stale_retention_minutes)
    hid_source = WindowsHIDSource(registry, interval_seconds=settings.poll_interval_seconds)
    bluetooth_source = WindowsBluetoothBatterySource(
        interval_seconds=settings.bluetooth_poll_interval_seconds
    )
    return PollingService(
        manager, database, (hid_source, bluetooth_source),
        history_retention_days=settings.history_retention_days,
        system_battery_source=WindowsSystemBatterySource(),
    )
