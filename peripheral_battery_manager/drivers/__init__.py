"""Hardware-provider contracts and the first opt-in read-only providers."""

from .base import (
    BatteryDriver, DriverCapabilities, DriverContext, DriverRegistry, DriverVerification,
)
from .known_hid import (
    AjazzAk820ProDriver, GameSirNova2Lite2GDriver, VxeR1NKDriver, create_known_hid_registry,
)

__all__ = [
    "BatteryDriver", "DriverCapabilities", "DriverContext", "DriverRegistry",
    "DriverVerification", "VxeR1NKDriver", "AjazzAk820ProDriver",
    "GameSirNova2Lite2GDriver", "create_known_hid_registry",
]
