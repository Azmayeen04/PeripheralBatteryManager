"""Contracts shared by discovery sources and the polling coordinator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Tuple

from ..models import BatteryObservation, ConnectionState, Device, DeviceEndpoint


@dataclass(frozen=True)
class PollResult:
    device: Device
    endpoint: DeviceEndpoint
    observation: Optional[BatteryObservation]
    connection_state: ConnectionState = ConnectionState.UNKNOWN
    state_evidence: str = "No explicit connection evidence"
    driver_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.observation is not None:
            if self.observation.device_id != self.device.id or self.observation.endpoint_id != self.endpoint.id:
                raise ValueError("Observation identity must match its poll result device and endpoint")
        if self.endpoint.device_id != self.device.id:
            raise ValueError("Endpoint must belong to the poll result device")


@dataclass(frozen=True)
class PollBatch:
    source_id: str
    results: Tuple[PollResult, ...] = field(default_factory=tuple)
    complete: bool = True
    diagnostics: Tuple[str, ...] = field(default_factory=tuple)
    # Endpoints present in this complete enumeration whose active query was not due.
    preserved_endpoint_ids: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.source_id:
            raise ValueError("source_id is required")
        if not isinstance(self.complete, bool):
            raise TypeError("complete must be bool")
