"""Read-only battery-driver interface and deterministic provider registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional, Tuple

from ..models import BatteryObservation, ConnectionState, ConnectionType, DeviceEndpoint


class DriverVerification(str, Enum):
    HARDWARE_VERIFIED = "hardware_verified"
    COMMUNITY_CONFIRMED = "community_confirmed"
    PROTOCOL_DOCUMENTED = "protocol_documented"
    EXPERIMENTAL = "experimental"


@dataclass(frozen=True)
class DriverCapabilities:
    battery_percentage: bool = True
    charging_state: bool = False
    explicit_connection_state: bool = False
    supported_transports: Tuple[ConnectionType, ...] = (ConnectionType.UNKNOWN,)
    minimum_poll_interval_seconds: int = 60
    requires_user_consent: bool = False

    def __post_init__(self) -> None:
        for field_name in ("battery_percentage", "charging_state", "explicit_connection_state", "requires_user_consent"):
            if not isinstance(getattr(self, field_name), bool):
                raise TypeError(f"{field_name} must be bool")
        if isinstance(self.minimum_poll_interval_seconds, bool) or not isinstance(self.minimum_poll_interval_seconds, int):
            raise TypeError("minimum_poll_interval_seconds must be an integer")
        if self.minimum_poll_interval_seconds < 5:
            raise ValueError("minimum_poll_interval_seconds must be at least 5")
        if not isinstance(self.supported_transports, tuple) or any(
            not isinstance(value, ConnectionType) for value in self.supported_transports
        ):
            raise TypeError("supported_transports must be a tuple of ConnectionType values")


@dataclass(frozen=True)
class DriverContext:
    """Ephemeral native handles for one scan; never serialize these to disk or logs."""

    native_handles: Tuple[Any, ...] = field(default_factory=tuple, repr=False, compare=False)
    metadata: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)


class BatteryDriver(ABC):
    """Base contract for device-specific and generic battery providers.

    Implementations must be read-only. `read_battery` may send a documented status
    query report, but must not configure, pair, reset, update firmware, or write
    persistent device settings. It returns None when no valid response is available.
    """

    driver_id = "abstract"
    display_name = "Abstract driver"
    priority = 0
    capabilities = DriverCapabilities()
    verification_status = DriverVerification.EXPERIMENTAL
    verification_notes = "Not yet verified on physical hardware"

    @abstractmethod
    def matches(self, endpoint: DeviceEndpoint) -> bool:
        """Return True only for an exact, documented compatible endpoint."""

    @abstractmethod
    def read_battery(
        self, endpoint: DeviceEndpoint, context: Optional[DriverContext] = None
    ) -> Optional[BatteryObservation]:
        """Return a validated observation or None. Must not fabricate a percentage."""

    def read_connection_state(self, endpoint: DeviceEndpoint) -> Tuple[ConnectionState, str]:
        """Return UNKNOWN unless the provider has explicit state evidence."""
        return ConnectionState.UNKNOWN, "This driver has no explicit connection-state signal"


class DriverRegistry:
    """Holds provider instances and selects by explicit match and priority."""

    def __init__(self) -> None:
        self._drivers: Dict[str, BatteryDriver] = {}

    def register(self, driver: BatteryDriver) -> None:
        if not isinstance(driver, BatteryDriver):
            raise TypeError("driver must implement BatteryDriver")
        if not driver.driver_id or driver.driver_id == "abstract":
            raise ValueError("driver must have a stable, non-abstract driver_id")
        if driver.driver_id in self._drivers:
            raise ValueError(f"Driver already registered: {driver.driver_id}")
        self._drivers[driver.driver_id] = driver

    def matching(self, endpoint: DeviceEndpoint) -> Tuple[BatteryDriver, ...]:
        matches = []
        for driver in self._drivers.values():
            try:
                if driver.matches(endpoint):
                    matches.append(driver)
            except Exception:
                # A bad probe must not prevent other providers from being checked.
                continue
        return tuple(sorted(matches, key=lambda item: item.priority, reverse=True))

    def select(self, endpoint: DeviceEndpoint) -> Optional[BatteryDriver]:
        matches = self.matching(endpoint)
        if not matches:
            return None
        top_priority = matches[0].priority
        top = [driver for driver in matches if driver.priority == top_priority]
        # Ambiguous top-priority matches are deliberately not guessed.
        return top[0] if len(top) == 1 else None

    def all(self) -> Tuple[BatteryDriver, ...]:
        return tuple(sorted(self._drivers.values(), key=lambda item: (-item.priority, item.driver_id)))
