"""Read-only Windows Bluetooth battery-property source (cfgmgr32).

This ports the property-based approach already working in v3.13. It does not send
Bluetooth/HID commands. Windows may expose headset batteries on System / Hands-Free
AG nodes, so those are intentionally included alongside Bluetooth-class nodes.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
from ctypes import wintypes

from ..models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState,
    ConnectionType, Device, DeviceEndpoint,
)
from ..services.contracts import PollBatch, PollResult
from ..identity import bluetooth_identity, is_avrcp_transport, stable_device_id, stable_endpoint_id


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8),
    ]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


def _guid(data1: int, data2: int, data3: int, data4: tuple[int, ...]) -> _GUID:
    return _GUID(data1, data2, data3, (ctypes.c_ubyte * 8)(*data4))


PKEY_BATTERY = _DEVPROPKEY(
    _guid(0x104EA319, 0x6EE2, 0x4701, (0xBD, 0x47, 0x8D, 0xDB, 0xF4, 0x25, 0xBB, 0xE5)), 2
)
PKEY_IS_CONNECTED = _DEVPROPKEY(
    _guid(0x83DA6326, 0x97A6, 0x4088, (0x94, 0x53, 0xA1, 0x92, 0x3F, 0x57, 0x3B, 0x29)), 15
)
PKEY_FRIENDLY_NAME = _DEVPROPKEY(
    _guid(0xA45C254E, 0xDF1C, 0x4EFD, (0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0)), 14
)
PKEY_CLASS = _DEVPROPKEY(
    _guid(0xA45C254E, 0xDF1C, 0x4EFD, (0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0)), 9
)

CR_SUCCESS = 0
CR_BUFFER_SMALL = 0x1A
CM_GETIDLIST_FILTER_PRESENT = 0x00000100


def _opaque_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:32]



def build_bluetooth_results(groups: dict[str, list[dict]]) -> tuple[PollResult, ...]:
    """Normalize grouped Windows Bluetooth/HFP nodes into canonical device results."""
    poll_results = []
    for group_key, nodes in groups.items():
        # AVRCP devnodes expose media-control services, not separate physical
        # peripherals. Filter them even when callers supply an unfiltered group.
        candidate_name = str(nodes[0].get("name", "")) if nodes else ""
        if is_avrcp_transport(candidate_name):
            continue

        connected_nodes = [node for node in nodes if node["connected"] is True]
        all_explicitly_disconnected = bool(nodes) and all(node["connected"] is False for node in nodes)
        if connected_nodes:
            state = ConnectionState.CONNECTED
            evidence = "Windows reports at least one matching Bluetooth endpoint as connected"
        elif all_explicitly_disconnected:
            state = ConnectionState.DISCONNECTED
            evidence = "Windows reports all present matching Bluetooth endpoints as disconnected"
        else:
            state = ConnectionState.UNKNOWN
            evidence = "Windows did not provide a definitive Bluetooth connection state"

        base_name = nodes[0]["name"]
        # Preserve v3.13's known-good preference for Hands-Free AG battery values.
        battery_nodes = [node for node in nodes if node["battery"] is not None]
        battery_nodes.sort(key=lambda node: (not node["is_hfp"], node["class"] != "System"))
        chosen_battery = battery_nodes[0] if battery_nodes else None

        has_audio_profile = any(bool(node.get("is_hfp")) for node in nodes)
        identity = bluetooth_identity(base_name, audio_profile=has_audio_profile)
        if identity is None:
            continue
        # Physical identity is shared with the exact HID driver for the same
        # user-confirmed peripheral. Endpoint identity remains transport-specific.
        device_id = stable_device_id(identity.identity_key)
        endpoint_identity = "windows-bluetooth-name:" + group_key
        endpoint_id = stable_endpoint_id(endpoint_identity)
        endpoint = DeviceEndpoint(
            id=endpoint_id, device_id=device_id, connection_type=ConnectionType.BLUETOOTH,
            hardware_id="winbt-sha256:" + _opaque_hash(endpoint_identity),
            product_name=base_name, connection_state=state, state_evidence=evidence,
        )
        device = Device(id=device_id, name=identity.display_name, kind=identity.kind)
        observation = None
        if chosen_battery is not None and state == ConnectionState.CONNECTED:
            level = int(chosen_battery["battery"])
            observation = BatteryObservation(
                device_id=device_id, endpoint_id=endpoint_id, level=level,
                charging_state=ChargingState.UNKNOWN, source="windows-bt-battery-property",
                quality=BatteryQuality.REPORTED, raw_value=level, raw_max=100,
            )
        poll_results.append(PollResult(
            device, endpoint, observation, state, evidence, "windows-bt-battery-property"
        ))
    return tuple(poll_results)

class WindowsBluetoothBatterySource:
    source_id = "windows-bluetooth-properties"

    def __init__(self, interval_seconds: int = 60) -> None:
        if os.name != "nt" or not hasattr(ctypes, "WinDLL"):
            raise RuntimeError("Windows Bluetooth property access is available only on Windows")
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or interval_seconds < 15:
            raise ValueError("interval_seconds must be an integer of at least 15")
        self.interval_seconds = interval_seconds
        self._cfg = ctypes.WinDLL("cfgmgr32", use_last_error=True)
        self._configure_api()

    def _configure_api(self) -> None:
        cfg = self._cfg
        cfg.CM_Get_Device_ID_List_SizeW.argtypes = [ctypes.POINTER(ctypes.c_ulong), wintypes.LPCWSTR, ctypes.c_ulong]
        cfg.CM_Get_Device_ID_List_SizeW.restype = ctypes.c_ulong
        cfg.CM_Get_Device_ID_ListW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WCHAR), ctypes.c_ulong, ctypes.c_ulong]
        cfg.CM_Get_Device_ID_ListW.restype = ctypes.c_ulong
        cfg.CM_Locate_DevNodeW.argtypes = [ctypes.POINTER(ctypes.c_ulong), wintypes.LPCWSTR, ctypes.c_ulong]
        cfg.CM_Locate_DevNodeW.restype = ctypes.c_ulong
        cfg.CM_Get_DevNode_PropertyW.argtypes = [
            ctypes.c_ulong, ctypes.POINTER(_DEVPROPKEY), ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong,
        ]
        cfg.CM_Get_DevNode_PropertyW.restype = ctypes.c_ulong

    def _property(self, dev_inst: int, key: _DEVPROPKEY, expected: str):
        prop_type, size = ctypes.c_ulong(), ctypes.c_ulong(0)
        result = self._cfg.CM_Get_DevNode_PropertyW(
            dev_inst, ctypes.byref(key), ctypes.byref(prop_type), None, ctypes.byref(size), 0
        )
        if result != CR_BUFFER_SMALL or size.value <= 0 or size.value > 65536:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        result = self._cfg.CM_Get_DevNode_PropertyW(
            dev_inst, ctypes.byref(key), ctypes.byref(prop_type), buffer, ctypes.byref(size), 0
        )
        if result != CR_SUCCESS:
            return None
        if expected == "string" and prop_type.value == 0x12:
            usable = size.value - (size.value % 2)
            value = buffer.raw[:usable].decode("utf-16-le", errors="replace").rstrip("\0")
            return value[:256] or None
        if expected == "bool" and prop_type.value == 0x11 and size.value >= 1:
            return buffer.raw[0] != 0
        if expected == "int":
            if prop_type.value == 0x07 and size.value >= 4:
                return int.from_bytes(buffer.raw[:4], "little")
            if prop_type.value == 0x03 and size.value >= 1:
                return int(buffer.raw[0])
        return None

    @staticmethod
    def _parse_multisz(buffer, length: int) -> list[str]:
        values, current = [], []
        for index in range(length):
            char = buffer[index]
            if char == "\0":
                if current:
                    values.append("".join(current))
                    current = []
                elif values:
                    break
            else:
                current.append(char)
        return values

    def scan(self) -> PollBatch:
        length = ctypes.c_ulong(0)
        flags = CM_GETIDLIST_FILTER_PRESENT
        result = self._cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(length), None, flags)
        if result != CR_SUCCESS or not length.value or length.value > 1_000_000:
            return PollBatch(self.source_id, (), result == CR_SUCCESS,
                             ("No present Windows device-node list was available",))
        buffer = (wintypes.WCHAR * length.value)()
        result = self._cfg.CM_Get_Device_ID_ListW(None, buffer, length, flags)
        if result != CR_SUCCESS:
            return PollBatch(self.source_id, (), False, (f"Windows device-node enumeration failed: {result}",))

        groups: dict[str, list[dict]] = {}
        diagnostics = []
        for instance_id in self._parse_multisz(buffer, length.value):
            try:
                dev_inst = ctypes.c_ulong()
                if self._cfg.CM_Locate_DevNodeW(ctypes.byref(dev_inst), instance_id, 0) != CR_SUCCESS:
                    continue
                name = self._property(dev_inst.value, PKEY_FRIENDLY_NAME, "string")
                if not name:
                    continue
                device_class = self._property(dev_inst.value, PKEY_CLASS, "string") or "?"
                is_hfp = device_class == "System" and name.endswith(" Hands-Free AG")
                if device_class != "Bluetooth" and not is_hfp:
                    continue
                base_name = name[:-len(" Hands-Free AG")] if is_hfp else name
                if is_avrcp_transport(base_name):
                    continue
                connected = self._property(dev_inst.value, PKEY_IS_CONNECTED, "bool")
                battery = self._property(dev_inst.value, PKEY_BATTERY, "int")
                if battery is not None and not 0 <= battery <= 100:
                    battery = None
                groups.setdefault(base_name.casefold(), []).append({
                    "name": base_name, "instance_id": instance_id, "dev_inst": dev_inst.value,
                    "class": device_class, "is_hfp": is_hfp, "connected": connected, "battery": battery,
                })
            except Exception as exc:
                diagnostics.append(f"Skipped one Windows Bluetooth node: {type(exc).__name__}: {exc}")

        poll_results = build_bluetooth_results(groups)

        return PollBatch(self.source_id, poll_results, True, tuple(diagnostics))
