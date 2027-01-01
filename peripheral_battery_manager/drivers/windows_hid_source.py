"""Windows HID discovery plus exact, explicitly registered receiver readers."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from typing import Dict, List, Tuple
from uuid import NAMESPACE_URL, uuid5

from ..models import ConnectionState, ConnectionType, Device, DeviceEndpoint, DeviceKind
from .base import DriverContext, DriverRegistry
from ..services.contracts import PollBatch, PollResult
from ..identity import hid_identity_for_driver, stable_device_id


_QUERY_STATE_RETENTION_SECONDS = 24 * 60 * 60
_QUERY_STATE_MAX_ENTRIES = 2048
_MAX_QUERY_BACKOFF_SECONDS = 30 * 60
_MAX_QUERY_FAILURES = 32


def _safe_text(value, fallback: str = "") -> str:
    if value is None:
        return fallback
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[:256]
    return str(value)[:256]


def _path_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        return ""
    return value


def _path_group(path: str) -> str:
    # HID paths for sibling interfaces normally share the same device-instance
    # segment. Remove the interface number so GameSir's multiple collections can
    # be queried as one receiver, while retaining the per-device instance token.
    prefix = path.split("#{", 1)[0].casefold()
    prefix = re.sub(r"&mi_[0-9a-f]{2}", "", prefix)
    return prefix


def _opaque_id(value: str, prefix: str) -> str:
    return prefix + hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:32]


def _uuid(value: str) -> str:
    return str(uuid5(NAMESPACE_URL, "peripheral-battery-manager:" + value))


_USB_BUS_TYPE = 0x01  # hidapi HID_API_BUS_USB (hidapi >= 0.13)
_KNOWN_WIRELESS_RECEIVERS = {
    (0x373B, 0x1216),                         # VXE R1 NK 2.4G
    (0x0C45, 0xFDFD), (0x0C45, 0xFEFE),       # AJAZZ AK820 Pro SONiX receiver
    (0x3537, 0x1098), (0x3537, 0x1040), (0x3537, 0x100F),  # GameSir 2.4G
}


def _usb_hid_kind(usage_page: int, usage: int) -> DeviceKind | None:
    """Map only standard HID application collections for common peripherals."""
    if usage_page == 0x01:
        return {
            0x02: DeviceKind.MOUSE,
            0x04: DeviceKind.CONTROLLER,
            0x05: DeviceKind.CONTROLLER,
            0x06: DeviceKind.KEYBOARD,
        }.get(usage)
    if usage_page == 0x0B and usage == 0x05:  # Telephony: Headset
        return DeviceKind.HEADSET
    if usage_page == 0x0C and usage == 0x05:  # Consumer: Headphone
        return DeviceKind.HEADSET
    return None


def _looks_like_wireless_receiver(name: str, manufacturer: str = "") -> bool:
    text = (name + " " + manufacturer).casefold()
    return any(token in text for token in (
        "receiver", "dongle", "2.4g", "2.4 ghz", "wireless", "unifying",
        "lightspeed", "bolt receiver", "nano receiver", "bluetooth adapter",
    ))


def _usb_bus_type(raw: dict) -> int | None:
    value = raw.get("bus_type")
    if isinstance(value, str):
        normalized = value.casefold().replace("hid_api_bus_", "").strip()
        if normalized == "usb":
            return _USB_BUS_TYPE
        try:
            value = int(value, 0)
        except ValueError:
            return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class WindowsHIDSource:
    source_id = "windows-hid"

    def __init__(self, registry: DriverRegistry, interval_seconds: int = 120, hid_module=None) -> None:
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or interval_seconds < 15:
            raise ValueError("interval_seconds must be an integer of at least 15")
        self.registry = registry
        # Respect the slowest registered protocol's declared minimum poll interval.
        # This prevents a user-level faster setting from over-polling a receiver.
        driver_floor = max(
            (driver.capabilities.minimum_poll_interval_seconds for driver in registry.all()),
            default=15,
        )
        self.interval_seconds = max(interval_seconds, driver_floor)
        self._hid = hid_module
        # endpoint_id -> (next permitted query time, consecutive failures, last seen)
        self._query_schedule: Dict[str, Tuple[float, int, float]] = {}
        self._query_schedule_lock = threading.Lock()

    def _reserve_endpoint_query(self, endpoint_id: str, now: float, minimum_interval: int) -> bool:
        """Reserve one active reader query without allowing concurrent bypasses."""
        with self._query_schedule_lock:
            next_query_at, failures, _last_seen_at = self._query_schedule.get(
                endpoint_id, (0.0, 0, now)
            )
            if now < next_query_at:
                self._query_schedule[endpoint_id] = (next_query_at, failures, now)
                return False
            # Reserve before entering native HID I/O. A simultaneous diagnostic scan
            # cannot send a second command to the same receiver while this read runs.
            self._query_schedule[endpoint_id] = (
                now + float(minimum_interval), failures, now
            )
            return True

    def _complete_endpoint_query(
        self, endpoint_id: str, completed_at: float, minimum_interval: int, success: bool
    ) -> None:
        with self._query_schedule_lock:
            _next_query_at, failures, _last_seen_at = self._query_schedule.get(
                endpoint_id, (0.0, 0, completed_at)
            )
            if success:
                failures = 0
                delay = float(minimum_interval)
            else:
                failures = min(failures + 1, _MAX_QUERY_FAILURES)
                # First failure doubles the driver's interval. Repeated failures
                # back off to 30 minutes, but never below the driver's own minimum.
                maximum_delay = max(float(_MAX_QUERY_BACKOFF_SECONDS), float(minimum_interval))
                delay = min(
                    maximum_delay,
                    float(minimum_interval) * (2 ** min(failures, 10)),
                )
            self._query_schedule[endpoint_id] = (completed_at + delay, failures, completed_at)

    def _prune_query_schedule(self, now: float) -> None:
        """Keep scheduler memory bounded; only call after a successful enumeration."""
        with self._query_schedule_lock:
            stale_ids = [
                endpoint_id
                for endpoint_id, (_next, _failures, last_seen) in self._query_schedule.items()
                if now - last_seen > _QUERY_STATE_RETENTION_SECONDS
            ]
            for endpoint_id in stale_ids:
                self._query_schedule.pop(endpoint_id, None)
            overflow = len(self._query_schedule) - _QUERY_STATE_MAX_ENTRIES
            if overflow > 0:
                oldest_ids = sorted(
                    self._query_schedule.items(), key=lambda item: item[1][2]
                )[:overflow]
                for endpoint_id, _state in oldest_ids:
                    self._query_schedule.pop(endpoint_id, None)

    def _hid_api(self):
        if self._hid is not None:
            return self._hid
        try:
            import hid  # type: ignore
        except ImportError as exc:
            raise RuntimeError("HID support requires the 'hid' Python package") from exc
        return hid

    def scan(self) -> PollBatch:
        try:
            devices = self._hid_api().enumerate()
        except Exception as exc:
            return PollBatch(self.source_id, (), False, (f"HID enumeration failed: {exc}",))

        groups: Dict[Tuple[str, str], List[dict]] = {}
        selected_drivers = {}
        usb_groups: Dict[Tuple[int, int, str], List[dict]] = {}
        diagnostics = []
        # Record only coarse VID/PID and collection metadata for unsupported
        # interfaces. These candidates are never opened or queried; this helps
        # future protocol work without speculative hardware commands.
        unqueried_candidates = set()
        for raw in devices:
            try:
                path = _path_text(raw.get("path"))
                if not path:
                    continue
                vendor_id = int(raw.get("vendor_id", 0))
                product_id = int(raw.get("product_id", 0))
                interface_number = int(raw.get("interface_number", -1))
                usage_page = int(raw.get("usage_page", 0))
                usage = int(raw.get("usage", 0))
                # The current known protocols are receiver-side 2.4G interfaces.
                # Bluetooth HID collections are not probed by this source.
                bus_type = _usb_bus_type(raw)
                if (
                    bus_type == 0x02 or "BTHENUM" in path.upper()
                    or "BTHLE" in path.upper() or "BLUETOOTH" in path.upper()
                ):
                    continue
                endpoint_probe = DeviceEndpoint(
                    id="probe-endpoint", device_id="probe-device",
                    connection_type=ConnectionType.WIRELESS_2_4_GHZ,
                    hardware_id="probe-only", product_name=_safe_text(raw.get("product_string")),
                    manufacturer=_safe_text(raw.get("manufacturer_string")),
                    vendor_id=vendor_id, product_id=product_id,
                    interface_number=interface_number if interface_number >= 0 else None,
                    usage_page=usage_page, usage=usage,
                )
                driver = self.registry.select(endpoint_probe)
                if driver is None:
                    # Passive USB discovery: record common mouse/keyboard/gamepad/
                    # headset collections, but never open or query an unrecognized
                    # interface. Known 2.4 GHz receiver VID/PIDs and obvious dongle
                    # labels are excluded so a receiver is not shown as a wired peripheral.
                    kind = _usb_hid_kind(usage_page, usage)
                    product_name = _safe_text(raw.get("product_string")).strip()
                    manufacturer = _safe_text(raw.get("manufacturer_string")).strip()
                    usb_eligible = (
                        bus_type == _USB_BUS_TYPE and kind is not None
                        and 0 < vendor_id <= 0xFFFF and 0 < product_id <= 0xFFFF
                        and (vendor_id, product_id) not in _KNOWN_WIRELESS_RECEIVERS
                        and bool(product_name)
                        and not _looks_like_wireless_receiver(product_name, manufacturer)
                    )
                    if usb_eligible:
                        serial = _safe_text(raw.get("serial_number")).strip().casefold()
                        parent_key = ("serial:" + serial) if serial else ("path:" + _path_group(path))
                        usb_key = (vendor_id, product_id, parent_key)
                        usb_groups.setdefault(usb_key, []).append(raw)
                    elif 0 < vendor_id <= 0xFFFF and 0 < product_id <= 0xFFFF:
                        unqueried_candidates.add(
                            (vendor_id, product_id, max(0, usage_page), max(0, usage),
                             interface_number if interface_number >= 0 else -1)
                        )
                    continue
                serial = _safe_text(raw.get("serial_number")).strip().casefold()
                parent_key = ("serial:" + serial) if serial else ("path:" + _path_group(path))
                group_key = (driver.driver_id, parent_key)
                groups.setdefault(group_key, []).append(raw)
                selected_drivers[group_key] = driver
            except Exception as exc:
                diagnostics.append(f"Skipped malformed HID enumeration entry: {exc}")

        results = []
        preserved_endpoint_ids = []
        for (driver_id, parent_key), entries in groups.items():
            driver = selected_drivers[(driver_id, parent_key)]
            entries = sorted(
                entries,
                key=lambda item: (
                    int(item.get("interface_number", -1)),
                    int(item.get("usage_page", 0)), int(item.get("usage", 0)),
                ),
            )
            # Preserve the exact native path object returned by HIDAPI. On Windows,
            # hidapi's open_path API expects the original path bytes; decoding it to
            # Python str can make an otherwise valid receiver impossible to open.
            # Text conversion above is only for safe grouping/identity diagnostics.
            native_paths = []
            seen_path_keys = set()
            for item in entries:
                native_path = item.get("path")
                if not isinstance(native_path, (bytes, str)) or not native_path:
                    continue
                path_key = native_path if isinstance(native_path, bytes) else native_path.encode("utf-8", errors="replace")
                if path_key not in seen_path_keys:
                    seen_path_keys.add(path_key)
                    native_paths.append(native_path)
            paths = tuple(native_paths)
            if not paths:
                continue
            first = entries[0]
            vendor_id = int(first.get("vendor_id", 0))
            product_id = int(first.get("product_id", 0))
            interface_number = int(first.get("interface_number", -1))
            usage_page = int(first.get("usage_page", 0))
            usage = int(first.get("usage", 0))

            if driver_id == "vxe-r1-nk-2_4g":
                name, kind = "VXE R1 NK", DeviceKind.MOUSE
            elif driver_id == "ajazz-ak820-pro-sonix-2_4g":
                name, kind = "AJAZZ AK820 Pro", DeviceKind.KEYBOARD
            elif driver_id == "gamesir-nova-2-lite-2_4g":
                name, kind = "GameSir Nova 2 Lite", DeviceKind.CONTROLLER
            else:
                name, kind = _safe_text(first.get("product_string"), driver.display_name), DeviceKind.UNKNOWN

            # Device identity is physical and shared with a user-confirmed
            # Bluetooth alias. Endpoint identity remains tied to this exact HID
            # receiver/path, so multiple receivers are not collapsed into one
            # endpoint and protocol matching remains exact.
            endpoint_identity = f"hid:{driver_id}:{vendor_id:04x}:{product_id:04x}:{parent_key}"
            known_identity = hid_identity_for_driver(driver_id)
            device_id = (
                stable_device_id(known_identity.identity_key)
                if known_identity is not None else _uuid("device:" + endpoint_identity)
            )
            endpoint_id = _uuid("endpoint:" + endpoint_identity)
            endpoint = DeviceEndpoint(
                id=endpoint_id, device_id=device_id,
                connection_type=ConnectionType.WIRELESS_2_4_GHZ,
                hardware_id=_opaque_id(endpoint_identity, "hid-sha256:"),
                product_name=_safe_text(first.get("product_string"), name),
                manufacturer=_safe_text(first.get("manufacturer_string")) or None,
                vendor_id=vendor_id, product_id=product_id,
                interface_number=interface_number if interface_number >= 0 else None,
                usage_page=usage_page, usage=usage,
                state_evidence="Present HID receiver collection; peripheral response not yet checked",
            )
            device = Device(
                id=device_id, name=name, kind=kind,
                manufacturer=_safe_text(first.get("manufacturer_string")) or None,
                model=_safe_text(first.get("product_string"), name) or name,
            )
            minimum_interval = driver.capabilities.minimum_poll_interval_seconds
            query_started_at = time.monotonic()
            if not self._reserve_endpoint_query(endpoint.id, query_started_at, minimum_interval):
                preserved_endpoint_ids.append(endpoint.id)
                continue

            context = DriverContext(native_handles=paths)
            try:
                observation = driver.read_battery(endpoint, context)
                self._complete_endpoint_query(
                    endpoint.id, time.monotonic(), minimum_interval, observation is not None
                )
                if observation is None:
                    state = ConnectionState.UNKNOWN
                    evidence = "Receiver interface is present, but no valid battery/status response was received"
                else:
                    state = ConnectionState.CONNECTED
                    evidence = "A valid device battery/status response was received"
                results.append(PollResult(device, endpoint, observation, state, evidence, driver_id))
            except Exception as exc:
                self._complete_endpoint_query(
                    endpoint.id, time.monotonic(), minimum_interval, False
                )
                diagnostics.append(f"{driver_id} reader failed for one endpoint: {exc}")
                results.append(PollResult(
                    device, endpoint, None, ConnectionState.UNKNOWN,
                    "Receiver interface is present, but its reader failed; connection state is unknown", driver_id,
                ))

        usb_discovered = 0
        for (vendor_id, product_id, parent_key), entries in usb_groups.items():
            # One physical USB device can expose several HID collections. Keep one
            # device card and choose the most specific supported peripheral kind.
            kind_priority = {
                DeviceKind.CONTROLLER: 0, DeviceKind.HEADSET: 1,
                DeviceKind.KEYBOARD: 2, DeviceKind.MOUSE: 3,
            }
            classified = [
                (_usb_hid_kind(int(item.get("usage_page", 0)), int(item.get("usage", 0))), item)
                for item in entries
            ]
            classified = [(kind, item) for kind, item in classified if kind is not None]
            if not classified:
                continue
            kind, first = sorted(classified, key=lambda pair: kind_priority.get(pair[0], 99))[0]
            product_name = _safe_text(first.get("product_string")).strip()
            manufacturer = _safe_text(first.get("manufacturer_string")).strip() or None
            # Use an opaque deterministic identity; raw serial/path values remain
            # process-local and are never written to logs or support bundles.
            endpoint_identity = f"usb-hid:{vendor_id:04x}:{product_id:04x}:{parent_key}"
            device_id = _uuid("device:" + endpoint_identity)
            endpoint_id = _uuid("endpoint:" + endpoint_identity)
            kind_label = {
                DeviceKind.MOUSE: "Mouse", DeviceKind.KEYBOARD: "Keyboard",
                DeviceKind.CONTROLLER: "Controller", DeviceKind.HEADSET: "Headset",
            }[kind]
            name = product_name or f"USB {kind_label}"
            endpoint = DeviceEndpoint(
                id=endpoint_id, device_id=device_id, connection_type=ConnectionType.USB,
                hardware_id=_opaque_id(endpoint_identity, "usb-hid-sha256:"),
                product_name=product_name or name, manufacturer=manufacturer,
                vendor_id=vendor_id, product_id=product_id,
                interface_number=(int(first.get("interface_number", -1))
                                  if int(first.get("interface_number", -1)) >= 0 else None),
                usage_page=int(first.get("usage_page", 0)), usage=int(first.get("usage", 0)),
                connection_state=ConnectionState.CONNECTED,
                state_evidence=(
                    "Windows HIDAPI reports a present USB-bus interface; this device was "
                    "discovered from descriptors only and no battery/feature reports were read"
                ),
            )
            device = Device(
                id=device_id, name=name, kind=kind, manufacturer=manufacturer,
                model=product_name or name,
            )
            results.append(PollResult(
                device, endpoint, None, ConnectionState.CONNECTED,
                endpoint.state_evidence, "windows-usb-hid-discovery",
            ))
            usb_discovered += 1

        if usb_discovered:
            diagnostics.append(
                f"USB HID peripherals discovered: {usb_discovered}; metadata only, "
                "no battery or feature reports were queried"
            )

        if unqueried_candidates:
            candidates = sorted(unqueried_candidates)
            shown = candidates[:64]
            signature_text = "; ".join(
                f"{vid:04X}:{pid:04X} page {page:04X} usage {usage:04X}"
                for vid, pid, page, usage, _interface in shown
            )
            remainder = len(candidates) - len(shown)
            suffix = f"; plus {remainder} more" if remainder else ""
            diagnostics.append(
                f"Unqueried HID candidates: {len(candidates)} interface signature(s) "
                f"({signature_text}{suffix}). Metadata only; no battery or feature reports were read."
            )

        self._prune_query_schedule(time.monotonic())
        return PollBatch(
            self.source_id, tuple(results), True, tuple(diagnostics),
            tuple(preserved_endpoint_ids),
        )
