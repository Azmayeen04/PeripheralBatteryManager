"""Pure helpers for device display preferences."""
from __future__ import annotations

from typing import Iterable, Sequence

from ..models import ConnectionState, ConnectionType, Device, DeviceSnapshot

WIRED_CONNECTIONS = {ConnectionType.USB, ConnectionType.WIRED}


def is_wired_only(snapshot: DeviceSnapshot) -> bool:
    """True only when every known endpoint is a physical wired transport.

    Unknown endpoints and mixed wired/wireless devices are not classified as
    wired-only, preventing a USB-capable Bluetooth peripheral from disappearing
    merely because one of its endpoints is wired.
    """
    endpoints = tuple(snapshot.endpoints)
    return bool(endpoints) and all(ep.connection_type in WIRED_CONNECTIONS for ep in endpoints)


def dashboard_visible_snapshots(snapshots: Iterable[DeviceSnapshot], settings) -> tuple[DeviceSnapshot, ...]:
    """Return snapshots enabled for the Dashboard, independent of tray visibility.

    ``Device.hidden`` is the persisted Dashboard visibility preference. It must
    not be used by the tray selector: a device may intentionally be tray-only.
    """
    return tuple(
        snapshot for snapshot in snapshots
        if not snapshot.device.hidden
        and (getattr(settings, "show_wired_devices", True) or not is_wired_only(snapshot))
    )



def connected_first_dashboard_snapshots(snapshots: Iterable[DeviceSnapshot]) -> tuple[DeviceSnapshot, ...]:
    """Stably group currently connected devices before all non-connected devices.

    The input sequence is already the user's saved device order (DeviceManager
    and the database both preserve ``sort_order``).  This is deliberately a
    stable partition, not a re-sort: relative ordering within the Connected and
    Offline groups must remain exactly as the user arranged it in Settings.
    Unknown and asleep states are not treated as currently connected.
    """
    ordered = tuple(snapshots)
    connected = tuple(
        snapshot for snapshot in ordered
        if snapshot.connection_state == ConnectionState.CONNECTED
    )
    offline = tuple(
        snapshot for snapshot in ordered
        if snapshot.connection_state != ConnectionState.CONNECTED
    )
    return connected + offline

def ordered_devices(devices: Iterable[Device], preferred_ids: Sequence[str] = ()) -> list[Device]:
    """Order devices by explicit IDs first, then their stored sort order/name."""
    items = list(devices)
    rank = {device_id: index for index, device_id in enumerate(preferred_ids)}
    return sorted(
        items,
        key=lambda device: (
            0 if device.id in rank else 1,
            rank.get(device.id, device.sort_order),
            device.sort_order,
            device.display_name.casefold(),
        ),
    )


def moved_device_order(device_ids: Sequence[str], device_id: str, direction: int) -> list[str]:
    """Return a reordered copy after moving one ID by one slot (-1 or +1)."""
    if direction not in (-1, 1):
        raise ValueError("direction must be -1 or +1")
    result = list(device_ids)
    try:
        index = result.index(device_id)
    except ValueError:
        return result
    target = index + direction
    if not 0 <= target < len(result):
        return result
    result[index], result[target] = result[target], result[index]
    return result


def reordered_device_order(device_ids: Sequence[str], device_id: str, target_index: int) -> list[str]:
    """Move one device ID to a target slot, as used by drag-and-drop ordering."""
    result = list(device_ids)
    try:
        source_index = result.index(device_id)
    except ValueError:
        return result
    if not result:
        return result
    target_index = max(0, min(len(result) - 1, int(target_index)))
    value = result.pop(source_index)
    result.insert(target_index, value)
    return result
