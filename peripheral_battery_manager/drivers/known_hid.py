"""Known read-only HID battery protocols transferred from the v3.13 baseline.

Only the exact device signatures below are eligible. The DS4-compatible Bluetooth
experiment is intentionally not included because it failed on the user's controller.
"""

from __future__ import annotations

import time
from typing import Callable, Optional, Sequence

from ..models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionType, DeviceEndpoint,
)
from .base import BatteryDriver, DriverCapabilities, DriverContext, DriverVerification


def _hid_module():
    try:
        import hid  # type: ignore
    except ImportError as exc:
        raise RuntimeError("HID support requires the 'hid' Python package") from exc
    return hid


def transact_path(
    path: object,
    output: bytes,
    accept: Callable[[bytes], bool],
    timeout: float = 1.0,
    hid_module=None,
) -> Optional[bytes]:
    """Send one known battery-status query; drain and wait loops are bounded."""
    if timeout <= 0:
        return None
    hid_api = hid_module or _hid_module()
    handle = None
    try:
        handle = hid_api.device()
        handle.open_path(path)
        handle.set_nonblocking(1)
        for _ in range(64):
            if not handle.read(65):
                break
        handle.set_nonblocking(0)
        written = handle.write(list(output))
        if written is not None and written <= 0:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            wait_ms = max(1, min(200, int((deadline - time.monotonic()) * 1000)))
            reply = handle.read(65, wait_ms)
            if reply:
                payload = bytes(reply)
                if accept(payload):
                    return payload
    except Exception:
        # Match the v3.13 behavior: one inaccessible HID collection must not block
        # other paths belonging to the same receiver or another device provider.
        return None
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
    return None


def vxe_request() -> bytes:
    request = bytearray(64)
    request[0], request[2], request[5], request[6], request[7] = 0x08, 0x72, 0x01, 0x07, 0x01
    return bytes(request)


def vxe_valid(reply: bytes) -> bool:
    return (
        len(reply) >= 10 and reply[0] == 0x08 and reply[1] == 0x72
        and reply[5] == 0x07 and reply[7] <= 100
    )


def sonix_request() -> bytes:
    payload = [0] * 32
    payload[0], payload[1] = 0x20, 0x01
    payload[31] = sum(payload[:31]) & 0xFF
    return bytes([0] + payload)


def sonix_valid(reply: bytes) -> bool:
    return len(reply) >= 4 and reply[0] == 0x20 and reply[1] == 0x01


GAMESIR_REQUEST = bytes((0x00, 0x01, 0x01))


def gamesir_valid(reply: bytes) -> bool:
    return len(reply) >= 19 and reply[0] == 0x01 and (reply[18] <= 100 or reply[18] == 0xFF)


class _ContextHIDDriver(BatteryDriver):
    def _paths(self, context: Optional[DriverContext]) -> Sequence[object]:
        return context.native_handles if context else ()


class VxeR1NKDriver(_ContextHIDDriver):
    driver_id = "vxe-r1-nk-2_4g"
    display_name = "VXE R1 NK 2.4G"
    priority = 100
    capabilities = DriverCapabilities(
        battery_percentage=True, charging_state=True, explicit_connection_state=False,
        supported_transports=(ConnectionType.WIRELESS_2_4_GHZ,), minimum_poll_interval_seconds=60,
    )
    verification_status = DriverVerification.HARDWARE_VERIFIED
    verification_notes = "Verified on the user's VXE R1 NK receiver; exact interface 2, FF05:0001 protocol."

    def matches(self, endpoint: DeviceEndpoint) -> bool:
        return (
            endpoint.vendor_id == 0x373B and endpoint.product_id == 0x1216
            and endpoint.interface_number == 2 and endpoint.usage_page == 0xFF05
            and endpoint.usage == 0x0001
            and endpoint.connection_type == ConnectionType.WIRELESS_2_4_GHZ
        )

    def read_battery(self, endpoint: DeviceEndpoint, context: Optional[DriverContext] = None) -> Optional[BatteryObservation]:
        paths = self._paths(context)
        if not paths:
            return None
        for path in paths[:4]:
            reply = transact_path(path, vxe_request(), vxe_valid, 1.0)
            if reply:
                return BatteryObservation(
                    endpoint.device_id, endpoint.id, int(reply[7]),
                    ChargingState.CHARGING if reply[3] == 0x3B else ChargingState.DISCHARGING,
                    self.driver_id, BatteryQuality.VERIFIED, raw_value=int(reply[7]), raw_max=100,
                )
        return None


class AjazzAk820ProDriver(_ContextHIDDriver):
    driver_id = "ajazz-ak820-pro-sonix-2_4g"
    display_name = "AJAZZ AK820 Pro 2.4G"
    priority = 100
    capabilities = DriverCapabilities(
        battery_percentage=False, charging_state=False, explicit_connection_state=False,
        supported_transports=(ConnectionType.WIRELESS_2_4_GHZ,), minimum_poll_interval_seconds=60,
    )
    verification_status = DriverVerification.EXPERIMENTAL
    verification_notes = (
        "The receiver/interface and SONiX response were observed on the user's PC, but the "
        "battery level byte returned 0. Numeric percentage decoding remains unverified."
    )

    def matches(self, endpoint: DeviceEndpoint) -> bool:
        return (
            endpoint.vendor_id == 0x0C45 and endpoint.product_id in (0xFDFD, 0xFEFE)
            and endpoint.interface_number == 3 and endpoint.usage_page == 0xFF60
            and endpoint.usage == 0x0061
            and endpoint.connection_type == ConnectionType.WIRELESS_2_4_GHZ
        )

    def read_battery(self, endpoint: DeviceEndpoint, context: Optional[DriverContext] = None) -> Optional[BatteryObservation]:
        paths = self._paths(context)
        if not paths:
            return None
        reply = None
        # The older tool made two bounded attempts; preserve that behavior.
        for _attempt in range(2):
            reply = transact_path(paths[0], sonix_request(), sonix_valid, 0.6)
            if reply is not None:
                break
        if reply is None:
            return None
        raw_value = int(reply[3])
        # This interface is recognized, but its battery byte has not been
        # decoded/verified as a percentage. Keep the response evidence without
        # exposing the byte as a fabricated battery level.
        return BatteryObservation(
            endpoint.device_id, endpoint.id, None,
            ChargingState.UNKNOWN, self.driver_id, BatteryQuality.UNKNOWN,
            raw_value=raw_value, raw_max=None,
        )


class GameSirNova2Lite2GDriver(_ContextHIDDriver):
    driver_id = "gamesir-nova-2-lite-2_4g"
    display_name = "GameSir Nova 2 Lite 2.4G"
    priority = 100
    capabilities = DriverCapabilities(
        battery_percentage=True, charging_state=True, explicit_connection_state=False,
        supported_transports=(ConnectionType.WIRELESS_2_4_GHZ,), minimum_poll_interval_seconds=90,
    )
    verification_status = DriverVerification.PROTOCOL_DOCUMENTED
    verification_notes = (
        "Uses the known 3537 vendor battery-status query. The user's current physical "
        "controller was not available for independent 2.4G verification during this integration."
    )

    def matches(self, endpoint: DeviceEndpoint) -> bool:
        return (
            endpoint.vendor_id == 0x3537 and endpoint.product_id in (0x1098, 0x1040, 0x100F)
            and endpoint.usage_page == 0xFF7A
            and endpoint.connection_type == ConnectionType.WIRELESS_2_4_GHZ
        )

    def read_battery(self, endpoint: DeviceEndpoint, context: Optional[DriverContext] = None) -> Optional[BatteryObservation]:
        paths = self._paths(context)
        if not paths:
            return None
        deadline = time.monotonic() + 6.0
        for path in paths[:16]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            reply = transact_path(path, GAMESIR_REQUEST, gamesir_valid, min(1.0, remaining))
            if not reply:
                continue
            raw_level = int(reply[18])
            is_charging = raw_level == 0xFF
            level = None if is_charging else raw_level
            return BatteryObservation(
                endpoint.device_id, endpoint.id, level,
                ChargingState.CHARGING if is_charging else ChargingState.DISCHARGING,
                self.driver_id, BatteryQuality.UNKNOWN,
                raw_value=raw_level, raw_max=None if is_charging else 100,
            )
        return None


def create_known_hid_registry():
    """Create the initial registry; unsupported devices are deliberately not guessed."""
    from .base import DriverRegistry

    registry = DriverRegistry()
    registry.register(VxeR1NKDriver())
    registry.register(AjazzAk820ProDriver())
    registry.register(GameSirNova2Lite2GDriver())
    return registry
