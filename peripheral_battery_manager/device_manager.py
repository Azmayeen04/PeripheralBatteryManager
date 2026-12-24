"""In-memory registry and conservative connection/retention evaluation."""

from __future__ import annotations

from datetime import datetime, timedelta
from threading import RLock
from collections import deque
from typing import Deque, Dict, Iterable, Optional, Tuple

from .models import (
    BatteryObservation,
    ChargingState,
    ConnectionState,
    Device,
    DeviceEndpoint,
    DeviceEvent,
    DeviceEventType,
    DeviceSnapshot,
    utc_now,
)


class DeviceManagerError(RuntimeError):
    pass


class DeviceManager:
    """Owns canonical device and endpoint records.

    Endpoints are linked only through an explicit device_id. Names and partial hardware
    identifiers are never used to merge devices automatically.
    """

    def __init__(self, stale_retention_minutes: int = 5) -> None:
        if isinstance(stale_retention_minutes, bool) or not isinstance(stale_retention_minutes, int):
            raise TypeError("stale_retention_minutes must be an integer")
        if not 0 <= stale_retention_minutes <= 1440:
            raise ValueError("stale_retention_minutes must be between 0 and 1440")
        self._retention = timedelta(minutes=stale_retention_minutes)
        self._devices: Dict[str, Device] = {}
        self._endpoints: Dict[str, DeviceEndpoint] = {}
        self._latest: Dict[str, BatteryObservation] = {}
        # Only a percentage observed by a live reader in this process may be
        # presented as current. Restored DB values remain historical context.
        self._fresh_level_devices: set[str] = set()
        self._last_charging: Dict[str, ChargingState] = {}
        # Bounded so a caller that forgets to drain events cannot grow RAM forever.
        self._events: Deque[DeviceEvent] = deque(maxlen=5000)
        self._lock = RLock()

    def set_stale_retention_minutes(self, minutes: int) -> None:
        """Update the live-list retention interval without restarting the manager."""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= 1440:
            raise ValueError("minutes must be an integer from 0 to 1440")
        with self._lock:
            self._retention = timedelta(minutes=minutes)

    def register_device(self, device: Device) -> None:
        if not isinstance(device, Device):
            raise TypeError("device must be a Device")
        with self._lock:
            is_new = device.id not in self._devices
            self._devices[device.id] = device
            if is_new:
                self._events.append(DeviceEvent(device.id, DeviceEventType.REGISTERED))

    def register_endpoint(self, endpoint: DeviceEndpoint) -> None:
        if not isinstance(endpoint, DeviceEndpoint):
            raise TypeError("endpoint must be a DeviceEndpoint")
        with self._lock:
            if endpoint.device_id not in self._devices:
                raise DeviceManagerError(f"Unknown device id: {endpoint.device_id}")
            existing = self._endpoints.get(endpoint.id)
            if existing and existing.device_id != endpoint.device_id:
                raise DeviceManagerError("An endpoint cannot be reassigned implicitly to another device")
            is_new = existing is None
            self._endpoints[endpoint.id] = endpoint
            if is_new:
                self._events.append(
                    DeviceEvent(endpoint.device_id, DeviceEventType.ENDPOINT_ADDED, endpoint_id=endpoint.id)
                )

    def get_device(self, device_id: str) -> Optional[Device]:
        with self._lock:
            return self._devices.get(device_id)

    def get_endpoint(self, endpoint_id: str) -> Optional[DeviceEndpoint]:
        with self._lock:
            return self._endpoints.get(endpoint_id)

    def list_endpoints(self) -> Tuple[DeviceEndpoint, ...]:
        with self._lock:
            return tuple(self._endpoints.values())

    def restore_observation(self, observation: BatteryObservation) -> None:
        """Restore historical context without treating it as a live session reading."""
        with self._lock:
            endpoint = self._require_endpoint(observation.endpoint_id)
            if endpoint.device_id != observation.device_id:
                raise DeviceManagerError("Observation device_id does not match its endpoint")
            previous = self._latest.get(observation.device_id)
            if observation.level is not None and (
                previous is None or observation.observed_at >= previous.observed_at
            ):
                self._latest[observation.device_id] = observation
            self._last_charging[observation.device_id] = observation.charging_state

    def set_endpoint_state(
        self,
        endpoint_id: str,
        state: ConnectionState,
        evidence: str,
        observed_at: Optional[datetime] = None,
    ) -> None:
        if not isinstance(state, ConnectionState):
            raise TypeError("state must be a ConnectionState")
        timestamp = observed_at or utc_now()
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        timestamp = timestamp.astimezone(utc_now().tzinfo)
        with self._lock:
            endpoint = self._require_endpoint(endpoint_id)
            if endpoint.last_contact_at is not None and timestamp < endpoint.last_contact_at:
                return  # Ignore out-of-order status callbacks.
            previous_state = endpoint.connection_state
            previous_evidence = endpoint.state_evidence
            last_active = endpoint.last_active_at
            # Only positive connection evidence or an explicit sleep transition refreshes
            # the visibility-retention clock. Repeated UNKNOWN/DISCONNECTED polls do not.
            if state == ConnectionState.CONNECTED or (
                state == ConnectionState.ASLEEP and previous_state != ConnectionState.ASLEEP
            ):
                last_active = timestamp
            updated = DeviceEndpoint(
                **{
                    **endpoint.__dict__,
                    "connection_state": state,
                    "state_evidence": (evidence or "No evidence supplied")[:500],
                    "last_contact_at": timestamp,
                    "last_active_at": last_active,
                }
            )
            self._endpoints[endpoint_id] = updated
            if state != ConnectionState.CONNECTED:
                aggregate_state, _aggregate_evidence = self._aggregate_state(
                    ep for ep in self._endpoints.values() if ep.device_id == endpoint.device_id
                )
                if aggregate_state != ConnectionState.CONNECTED:
                    self._fresh_level_devices.discard(endpoint.device_id)
            if previous_state != state or previous_evidence != updated.state_evidence:
                event_type = {
                    ConnectionState.CONNECTED: DeviceEventType.CONNECTED,
                    ConnectionState.ASLEEP: DeviceEventType.ASLEEP,
                    ConnectionState.DISCONNECTED: DeviceEventType.DISCONNECTED,
                }.get(state, DeviceEventType.CONNECTION_UNKNOWN)
                self._events.append(
                    DeviceEvent(endpoint.device_id, event_type, timestamp, endpoint_id, updated.state_evidence)
                )

    def record_observation(self, observation: BatteryObservation) -> bool:
        """Store a current observation; ignore late callbacks that would roll state back."""
        with self._lock:
            endpoint = self._require_endpoint(observation.endpoint_id)
            if endpoint.device_id != observation.device_id:
                raise DeviceManagerError("Observation device_id does not match its endpoint")
            if endpoint.last_contact_at is not None and observation.observed_at < endpoint.last_contact_at:
                return False
            previous_state = endpoint.connection_state
            previous_charging = self._last_charging.get(observation.device_id, ChargingState.UNKNOWN)
            if observation.level is not None:
                previous = self._latest.get(observation.device_id)
                if previous is None or observation.observed_at >= previous.observed_at:
                    self._latest[observation.device_id] = observation
                    self._fresh_level_devices.add(observation.device_id)
            self._last_charging[observation.device_id] = observation.charging_state
            # A valid response, even without a percentage, proves the endpoint is responding.
            self._endpoints[endpoint.id] = DeviceEndpoint(
                **{
                    **endpoint.__dict__,
                    "connection_state": ConnectionState.CONNECTED,
                    "state_evidence": "A valid device response was received",
                    "last_contact_at": observation.observed_at,
                    "last_active_at": observation.observed_at,
                }
            )
            if previous_state != ConnectionState.CONNECTED:
                self._events.append(
                    DeviceEvent(
                        observation.device_id, DeviceEventType.CONNECTED,
                        observation.observed_at, observation.endpoint_id,
                        "A valid device response was received",
                    )
                )
            if observation.charging_state == ChargingState.CHARGING and previous_charging != ChargingState.CHARGING:
                self._events.append(
                    DeviceEvent(observation.device_id, DeviceEventType.CHARGING_STARTED,
                                observation.observed_at, observation.endpoint_id)
                )
            elif previous_charging == ChargingState.CHARGING and observation.charging_state not in (
                ChargingState.CHARGING, ChargingState.UNKNOWN
            ):
                self._events.append(
                    DeviceEvent(observation.device_id, DeviceEventType.CHARGING_STOPPED,
                                observation.observed_at, observation.endpoint_id)
                )
            if observation.charging_state == ChargingState.FULL and previous_charging != ChargingState.FULL:
                self._events.append(
                    DeviceEvent(observation.device_id, DeviceEventType.FULLY_CHARGED,
                                observation.observed_at, observation.endpoint_id)
                )
            self._events.append(
                DeviceEvent(
                    observation.device_id,
                    DeviceEventType.BATTERY_READING,
                    observation.observed_at,
                    observation.endpoint_id,
                    "Battery percentage received" if observation.level is not None else "Device responded without a percentage",
                )
            )
            return True

    def rename_device(self, device_id: str, custom_name: Optional[str]) -> None:
        with self._lock:
            device = self._require_device(device_id)
            if custom_name is not None and (not custom_name.strip() or len(custom_name) > 100):
                raise ValueError("custom_name must be None or 1-100 non-whitespace characters")
            self._devices[device_id] = Device(
                **{**device.__dict__, "custom_name": custom_name.strip() if custom_name else None, "updated_at": utc_now()}
            )
            self._events.append(DeviceEvent(device_id, DeviceEventType.RENAMED, details="Device name changed"))

    def set_hidden(self, device_id: str, hidden: bool) -> None:
        if not isinstance(hidden, bool):
            raise TypeError("hidden must be bool")
        with self._lock:
            device = self._require_device(device_id)
            self._devices[device_id] = Device(**{**device.__dict__, "hidden": hidden, "updated_at": utc_now()})
            self._events.append(
                DeviceEvent(device_id, DeviceEventType.HIDDEN if hidden else DeviceEventType.SHOWN)
            )

    def get_snapshot(self, device_id: str, now: Optional[datetime] = None) -> DeviceSnapshot:
        current = now or utc_now()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        current = current.astimezone(utc_now().tzinfo)
        with self._lock:
            device = self._require_device(device_id)
            endpoints = tuple(ep for ep in self._endpoints.values() if ep.device_id == device_id)
            observation = self._latest.get(device_id)
            state, evidence = self._aggregate_state(endpoints)
            active_times = [ep.last_active_at for ep in endpoints if ep.last_active_at is not None]
            last_active = max(active_times) if active_times else None
            age = max(0.0, (current - observation.observed_at).total_seconds()) if observation else None
            stale = (
                age is None or age > self._retention.total_seconds()
                or device_id not in self._fresh_level_devices
            )
            retained = state == ConnectionState.CONNECTED or (
                last_active is not None and current - last_active <= self._retention
            )
            return DeviceSnapshot(
                device=device,
                endpoints=endpoints,
                connection_state=state,
                connection_evidence=evidence,
                latest_observation=observation,
                last_active_at=last_active,
                battery_age_seconds=age,
                is_battery_stale=stale,
                within_display_retention=retained,
            )

    def list_snapshots(self, now: Optional[datetime] = None, include_hidden: bool = False) -> Tuple[DeviceSnapshot, ...]:
        with self._lock:
            ids = list(self._devices)
        snapshots = [self.get_snapshot(device_id, now) for device_id in ids]
        return tuple(
            sorted(
                (s for s in snapshots if include_hidden or not s.device.hidden),
                key=lambda s: (s.device.sort_order, s.device.display_name.casefold()),
            )
        )

    def drain_events(self) -> Tuple[DeviceEvent, ...]:
        with self._lock:
            result = tuple(self._events)
            self._events.clear()
            return result

    def _require_device(self, device_id: str) -> Device:
        try:
            return self._devices[device_id]
        except KeyError as exc:
            raise DeviceManagerError(f"Unknown device id: {device_id}") from exc

    def _require_endpoint(self, endpoint_id: str) -> DeviceEndpoint:
        try:
            return self._endpoints[endpoint_id]
        except KeyError as exc:
            raise DeviceManagerError(f"Unknown endpoint id: {endpoint_id}") from exc

    @staticmethod
    def _aggregate_state(endpoints: Iterable[DeviceEndpoint]) -> Tuple[ConnectionState, str]:
        items = tuple(endpoints)
        if not items:
            return ConnectionState.UNAVAILABLE, "No endpoint has been registered"

        # A complete Windows enumeration can prove that a previously known
        # receiver/device node is no longer present. Keep that endpoint-level
        # state UNKNOWN for diagnostics, but do not let it override a separate
        # Bluetooth endpoint that Windows explicitly reports disconnected.
        # The aggregate answers the practical question: is any known path
        # currently connected to this PC?
        absent_markers = (
            "receiver/interface is absent from the current enumeration",
            "Bluetooth device node is absent from the current present-device list",
        )

        def confirmed_absent(endpoint: DeviceEndpoint) -> bool:
            if endpoint.connection_state != ConnectionState.UNKNOWN:
                return False
            evidence = (endpoint.state_evidence or "").casefold()
            return any(marker.casefold() in evidence for marker in absent_markers)

        for wanted in (ConnectionState.CONNECTED, ConnectionState.UNKNOWN, ConnectionState.ASLEEP):
            matches = [
                ep for ep in items
                if ep.connection_state == wanted
                and not (wanted == ConnectionState.UNKNOWN and confirmed_absent(ep))
            ]
            if matches:
                evidence = "; ".join(dict.fromkeys(ep.state_evidence for ep in matches if ep.state_evidence))
                return wanted, evidence or wanted.value

        if all(
            ep.connection_state == ConnectionState.DISCONNECTED or confirmed_absent(ep)
            for ep in items
        ):
            if any(confirmed_absent(ep) for ep in items):
                return ConnectionState.DISCONNECTED, (
                    "No known connection path is currently present or connected"
                )
            return ConnectionState.DISCONNECTED, "All known endpoints report disconnected"
        return ConnectionState.UNAVAILABLE, "No endpoint is currently available"
