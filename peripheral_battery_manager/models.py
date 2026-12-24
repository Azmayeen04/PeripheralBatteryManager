"""Canonical domain models shared by every UI and hardware provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional, Tuple
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_aware(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


class DeviceKind(str, Enum):
    MOUSE = "mouse"
    KEYBOARD = "keyboard"
    HEADSET = "headset"
    EARBUDS = "earbuds"
    CONTROLLER = "controller"
    MICROPHONE = "microphone"
    SPEAKER = "speaker"
    WEBCAM = "webcam"
    SMARTWATCH = "smartwatch"
    PHONE = "phone"
    TRACKER = "tracker"
    DISPLAY = "display"
    SMART_HOME = "smart_home"
    OTHER = "other"
    UNKNOWN = "unknown"


class ConnectionType(str, Enum):
    BLUETOOTH = "bluetooth"
    BLUETOOTH_LE = "bluetooth_le"
    WIRELESS_2_4_GHZ = "2.4ghz"
    USB = "usb"
    WIRED = "wired"
    WINDOWS = "windows"
    UNKNOWN = "unknown"


class ConnectionState(str, Enum):
    CONNECTED = "connected"
    ASLEEP = "asleep"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"


def connection_state_label(state: ConnectionState | str) -> str:
    """Return a concise user-facing connection label.

    Internally DISCONNECTED remains the precise state value used by polling,
    filtering and history. In the UI, Offline describes the device's relation
    to this PC without implying that the device itself is powered off.
    """
    raw = getattr(state, "value", state)
    labels = {
        "connected": "Connected",
        "asleep": "Asleep",
        "disconnected": "Offline",
        "unknown": "Unknown",
        "unavailable": "Unavailable",
    }
    return labels.get(str(raw), str(raw or "unknown").replace("_", " ").title())


class ChargingState(str, Enum):
    CHARGING = "charging"
    DISCHARGING = "discharging"
    FULL = "full"
    NOT_CHARGING = "not_charging"
    UNKNOWN = "unknown"


class BatteryQuality(str, Enum):
    VERIFIED = "verified"
    REPORTED = "reported"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class DeviceEventType(str, Enum):
    REGISTERED = "registered"
    ENDPOINT_ADDED = "endpoint_added"
    CONNECTED = "connected"
    ASLEEP = "asleep"
    DISCONNECTED = "disconnected"
    CONNECTION_UNKNOWN = "connection_unknown"
    BATTERY_READING = "battery_reading"
    CHARGING_STARTED = "charging_started"
    CHARGING_STOPPED = "charging_stopped"
    FULLY_CHARGED = "fully_charged"
    READER_ERROR = "reader_error"
    RENAMED = "renamed"
    HIDDEN = "hidden"
    SHOWN = "shown"


@dataclass(frozen=True)
class Device:
    """A physical peripheral. Identity is independent of its current transport."""

    id: str = field(default_factory=lambda: str(uuid4()))
    name: str = "Unknown device"
    kind: DeviceKind = DeviceKind.UNKNOWN
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    custom_name: Optional[str] = None
    custom_icon: Optional[str] = None
    # `hidden` is the Dashboard visibility preference only. Tray visibility is
    # independently controlled by `show_in_tray`.
    hidden: bool = False
    monitoring_enabled: bool = True
    show_in_tray: bool = True
    show_in_taskbar: bool = True
    sort_order: int = 0
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError("Device id must be a non-empty string")
        if not self.name or not isinstance(self.name, str):
            raise ValueError("Device name must be a non-empty string")
        if not isinstance(self.kind, DeviceKind):
            raise TypeError("kind must be a DeviceKind")
        if isinstance(self.sort_order, bool) or not isinstance(self.sort_order, int):
            raise TypeError("sort_order must be an integer")
        for field_name in ("hidden", "monitoring_enabled", "show_in_tray", "show_in_taskbar"):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be bool")
        for field_name in ("manufacturer", "model", "custom_name", "custom_icon"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{field_name} must be a string or None")
        object.__setattr__(self, "created_at", ensure_aware(self.created_at, "created_at"))
        object.__setattr__(self, "updated_at", ensure_aware(self.updated_at, "updated_at"))

    @property
    def display_name(self) -> str:
        return self.custom_name.strip() if self.custom_name and self.custom_name.strip() else self.name


@dataclass(frozen=True)
class DeviceEndpoint:
    """A communication path/interface belonging to one physical device.

    `hardware_id` should be a locally stable identifier. Avoid storing Bluetooth
    addresses or serial numbers unless the provider genuinely needs them.
    """

    id: str
    device_id: str
    connection_type: ConnectionType
    hardware_id: str
    product_name: Optional[str] = None
    manufacturer: Optional[str] = None
    vendor_id: Optional[int] = None
    product_id: Optional[int] = None
    interface_number: Optional[int] = None
    usage_page: Optional[int] = None
    usage: Optional[int] = None
    connection_state: ConnectionState = ConnectionState.UNKNOWN
    state_evidence: str = "No connection evidence yet"
    last_contact_at: Optional[datetime] = None
    last_active_at: Optional[datetime] = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for field_name in ("id", "device_id", "hardware_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{field_name} must be a non-empty string")
        if not isinstance(self.connection_type, ConnectionType):
            raise TypeError("connection_type must be a ConnectionType")
        if not isinstance(self.connection_state, ConnectionState):
            raise TypeError("connection_state must be a ConnectionState")
        for field_name in ("vendor_id", "product_id", "interface_number", "usage_page", "usage"):
            value = getattr(self, field_name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError(f"{field_name} must be a non-negative integer or None")
        for field_name in ("last_contact_at", "last_active_at", "created_at"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, ensure_aware(value, field_name))


@dataclass(frozen=True)
class BatteryObservation:
    """One actual battery observation. `level=None` means no percentage was read."""

    device_id: str
    endpoint_id: str
    level: Optional[int]
    charging_state: ChargingState = ChargingState.UNKNOWN
    source: str = "unknown"
    quality: BatteryQuality = BatteryQuality.UNKNOWN
    observed_at: datetime = field(default_factory=utc_now)
    raw_value: Optional[int] = None
    raw_max: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.device_id or not self.endpoint_id:
            raise ValueError("device_id and endpoint_id are required")
        if self.level is not None:
            if isinstance(self.level, bool) or not isinstance(self.level, int):
                raise TypeError("level must be an integer from 0 to 100, or None")
            if not 0 <= self.level <= 100:
                raise ValueError("level must be between 0 and 100")
        if not isinstance(self.charging_state, ChargingState):
            raise TypeError("charging_state must be a ChargingState")
        if not isinstance(self.quality, BatteryQuality):
            raise TypeError("quality must be a BatteryQuality")
        if not self.source or not isinstance(self.source, str):
            raise ValueError("source must be a non-empty string")
        for field_name in ("raw_value", "raw_max"):
            value = getattr(self, field_name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError(f"{field_name} must be a non-negative integer or None")
        if self.raw_value is not None and self.raw_max is not None and self.raw_value > self.raw_max:
            raise ValueError("raw_value cannot exceed raw_max")
        object.__setattr__(self, "observed_at", ensure_aware(self.observed_at, "observed_at"))


@dataclass(frozen=True)
class DeviceEvent:
    device_id: str
    event_type: DeviceEventType
    occurred_at: datetime = field(default_factory=utc_now)
    endpoint_id: Optional[str] = None
    details: str = ""

    def __post_init__(self) -> None:
        if not self.device_id:
            raise ValueError("device_id is required")
        if not isinstance(self.event_type, DeviceEventType):
            raise TypeError("event_type must be a DeviceEventType")
        if self.endpoint_id == "":
            raise ValueError("endpoint_id must be None or non-empty")
        object.__setattr__(self, "occurred_at", ensure_aware(self.occurred_at, "occurred_at"))


@dataclass(frozen=True)
class DeviceSnapshot:
    device: Device
    endpoints: Tuple[DeviceEndpoint, ...]
    connection_state: ConnectionState
    connection_evidence: str
    latest_observation: Optional[BatteryObservation]
    last_active_at: Optional[datetime]
    battery_age_seconds: Optional[float]
    is_battery_stale: bool
    within_display_retention: bool
