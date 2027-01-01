"""Independent, fault-isolated polling workers for Windows discovery sources."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import replace
from typing import Deque, Iterable, Optional, Protocol, Tuple

from ..device_manager import DeviceManager
from ..models import ConnectionState, ConnectionType, DeviceEventType
from ..storage.database import BatteryDatabase
from .contracts import PollBatch


class PollingSource(Protocol):
    source_id: str
    interval_seconds: int

    def scan(self) -> PollBatch:
        """Run one bounded source scan and return normalized results."""


class PollingService:
    """Runs each source on its own worker, isolating reader failures.

    The UI never calls HID or cfgmgr32 directly. Sources publish normalized results;
    the service updates the in-memory model and local SQLite database.
    """

    def __init__(
        self,
        manager: DeviceManager,
        database: BatteryDatabase,
        sources: Iterable[PollingSource],
        history_retention_days: Optional[int] = 30,
        system_battery_source=None,
    ) -> None:
        self.manager = manager
        self.database = database
        self.sources = tuple(sources)
        self.system_battery_source = system_battery_source
        self.health_sources = self.sources + ((system_battery_source,) if system_battery_source is not None else ())
        ids = [source.source_id for source in self.health_sources]
        if len(ids) != len(set(ids)):
            raise ValueError("Polling source_id values must be unique")
        for source in self.health_sources:
            if not isinstance(source.interval_seconds, int) or isinstance(source.interval_seconds, bool) or source.interval_seconds < 5:
                raise ValueError(f"Invalid polling interval for source {source.source_id}")

        self._stop = threading.Event()
        self._wake_events = {source.source_id: threading.Event() for source in self.health_sources}
        self._threads: list[threading.Thread] = []
        self._system_battery_available: Optional[bool] = None
        self._lock = threading.RLock()
        self._apply_lock = threading.RLock()
        self._history_lock = threading.Lock()
        self._errors: Deque[str] = deque(maxlen=200)
        self._diagnostics: Deque[str] = deque(maxlen=200)
        self._source_health = {
            source.source_id: {
                "scans": 0, "completed": 0, "failures": 0, "diagnostics": 0,
                "last_duration_ms": None, "last_scan_duration_ms": None,
                "last_apply_duration_ms": None,
                "last_scan_cpu_ms": None, "last_apply_cpu_ms": None,
                "average_scan_cpu_ms_20": None, "average_apply_cpu_ms_20": None,
                "average_duration_ms_20": None,
                "max_duration_ms_20": None, "last_result_count": None,
                "last_scan_at": None, "last_error": None, "last_diagnostic": None,
            }
            for source in self.health_sources
        }
        self._last_persisted: dict[str, tuple[int, str, object]] = {}
        self._duration_samples = {source.source_id: deque(maxlen=20) for source in self.health_sources}
        self._scan_cpu_samples = {source.source_id: deque(maxlen=20) for source in self.health_sources}
        self._apply_cpu_samples = {source.source_id: deque(maxlen=20) for source in self.health_sources}
        self._ever_started = False
        self._history_retention_days = history_retention_days
        self._last_prune_monotonic = 0.0
        self._prune_history(force=True)
        self._restore_from_database()

    def _restore_from_database(self) -> None:
        """Restore identities/history, but never assume a device survived app restart."""
        for device in self.database.list_devices():
            self.manager.register_device(device)
            for saved_endpoint in self.database.endpoints_for_device(device.id):
                restored_endpoint = replace(
                    saved_endpoint,
                    connection_state=ConnectionState.UNKNOWN,
                    state_evidence="Application restarted; connection must be revalidated",
                    last_contact_at=None,
                    # Preserve last_active_at for the five-minute display-retention decision.
                )
                self.manager.register_endpoint(restored_endpoint)
            latest = self.database.latest_observation(device.id)
            if latest is not None and self.manager.get_endpoint(latest.endpoint_id) is not None:
                self.manager.restore_observation(latest)
                self._last_persisted[device.id] = (
                    int(latest.level), latest.charging_state.value, latest.observed_at
                )

    @property
    def errors(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._errors)

    @property
    def diagnostics(self) -> Tuple[str, ...]:
        """Return non-failure reader diagnostics separately from actual errors."""
        with self._lock:
            return tuple(self._diagnostics)

    @property
    def source_health(self) -> dict:
        """Return a detached, read-only snapshot of per-source scan diagnostics."""
        with self._lock:
            return {key: dict(value) for key, value in self._source_health.items()}

    @property
    def source_ids(self) -> tuple[str, ...]:
        return tuple(source.source_id for source in self.health_sources)

    @property
    def system_battery_available(self) -> Optional[bool]:
        with self._lock:
            return self._system_battery_available

    def runtime_diagnostics(self) -> dict:
        """Describe polling worker state without touching any hardware or database rows."""
        with self._lock:
            thread_by_name = {thread.name: thread for thread in self._threads}
            workers = []
            for source in self.health_sources:
                name = f"PBM-{source.source_id}"
                thread = thread_by_name.get(name)
                item = dict(self._source_health[source.source_id])
                item.update({
                    "source_id": source.source_id,
                    "configured_interval_seconds": int(source.interval_seconds),
                    "worker_alive": bool(thread and thread.is_alive()),
                    "worker_state": (
                        "running" if thread and thread.is_alive()
                        else "stopped" if self._ever_started else "not_started"
                    ),
                })
                workers.append(item)
            return {
                "workers_started": self._ever_started,
                "stop_requested": self._stop.is_set(),
                "worker_count": len(workers),
                "workers_alive": sum(1 for worker in workers if worker["worker_alive"]),
                "sources": workers,
                "system_battery_available": self._system_battery_available,
            }

    def _record_source_scan(
        self, source_id: str, started: float, *, result_count=None, diagnostics=(),
        scan_duration_ms=None, apply_duration_ms=None,
        scan_cpu_ms=None, apply_cpu_ms=None, error=None,
    ) -> None:
        from datetime import datetime, timezone
        finished = time.perf_counter()
        total_ms = round((finished - started) * 1000.0, 1)
        with self._lock:
            item = self._source_health.get(source_id)
            if item is None:
                return
            item["scans"] += 1
            item["last_duration_ms"] = total_ms
            item["last_scan_duration_ms"] = (
                round(scan_duration_ms, 1) if scan_duration_ms is not None else None
            )
            item["last_apply_duration_ms"] = (
                round(apply_duration_ms, 1) if apply_duration_ms is not None else None
            )
            item["last_scan_cpu_ms"] = round(max(0.0, scan_cpu_ms), 2) if scan_cpu_ms is not None else None
            item["last_apply_cpu_ms"] = round(max(0.0, apply_cpu_ms), 2) if apply_cpu_ms is not None else None
            if scan_cpu_ms is not None:
                cpu_samples = self._scan_cpu_samples[source_id]
                cpu_samples.append(max(0.0, float(scan_cpu_ms)))
                item["average_scan_cpu_ms_20"] = round(sum(cpu_samples) / len(cpu_samples), 2)
            if apply_cpu_ms is not None:
                cpu_samples = self._apply_cpu_samples[source_id]
                cpu_samples.append(max(0.0, float(apply_cpu_ms)))
                item["average_apply_cpu_ms_20"] = round(sum(cpu_samples) / len(cpu_samples), 2)
            samples = self._duration_samples[source_id]
            samples.append(total_ms)
            item["average_duration_ms_20"] = round(sum(samples) / len(samples), 1)
            item["max_duration_ms_20"] = round(max(samples), 1)
            item["last_result_count"] = result_count
            item["last_scan_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if error is None:
                item["completed"] += 1
                item["last_error"] = None
                item["diagnostics"] += len(diagnostics)
                item["last_diagnostic"] = "; ".join(str(value) for value in diagnostics)[:5000] or None
            else:
                item["failures"] += 1
                item["last_error"] = f"{type(error).__name__}: {error}"[:300]

    def _error(self, message: str) -> None:
        with self._lock:
            self._errors.append(message[:1000])

    def _diagnostic(self, message: str) -> None:
        with self._lock:
            self._diagnostics.append(message[:1000])

    def scan_once(self) -> Tuple[str, ...]:
        """Scan all sources once; useful for diagnostics and one-shot CLI checks."""
        new_errors = []
        for source in self.sources:
            started = time.perf_counter()
            scan_cpu_ms = apply_cpu_ms = None
            try:
                scan_cpu_started = time.thread_time()
                batch = source.scan()
                scan_cpu_ms = (time.thread_time() - scan_cpu_started) * 1000.0
                scan_ms = (time.perf_counter() - started) * 1000.0
                if not isinstance(batch, PollBatch):
                    raise TypeError(f"{source.source_id} returned a non-PollBatch result")
                apply_started = time.perf_counter()
                apply_cpu_started = time.thread_time()
                self._apply_batch(batch)
                apply_cpu_ms = (time.thread_time() - apply_cpu_started) * 1000.0
                apply_ms = (time.perf_counter() - apply_started) * 1000.0
                # Reader diagnostics (for example, metadata-only unknown HID
                # candidates) are not failures. They are retained separately.
                self._record_source_scan(
                    source.source_id, started, result_count=len(batch.results), diagnostics=batch.diagnostics,
                    scan_duration_ms=scan_ms, apply_duration_ms=apply_ms,
                    scan_cpu_ms=scan_cpu_ms, apply_cpu_ms=apply_cpu_ms,
                )
            except Exception as exc:
                self._record_source_scan(
                    source.source_id, started, scan_cpu_ms=scan_cpu_ms,
                    apply_cpu_ms=apply_cpu_ms, error=exc,
                )
                message = f"{source.source_id} scan failed: {type(exc).__name__}: {exc}"
                self._error(message)
                new_errors.append(message)
        if self.system_battery_source is not None:
            started = time.perf_counter()
            try:
                reading = self.system_battery_source.read()
                if reading is not None:
                    self.database.record_system_battery_sample(reading)
                with self._lock:
                    self._system_battery_available = reading is not None
                self._record_source_scan(
                    self.system_battery_source.source_id, started,
                    result_count=1 if reading is not None else 0,
                    scan_duration_ms=(time.perf_counter() - started) * 1000.0,
                    apply_duration_ms=0.0,
                )
            except Exception as exc:
                self._record_source_scan(self.system_battery_source.source_id, started, error=exc)
                message = f"{self.system_battery_source.source_id} scan failed: {type(exc).__name__}: {exc}"
                self._error(message)
                new_errors.append(message)
        return tuple(new_errors)

    def _apply_batch(self, batch: PollBatch) -> None:
        with self._apply_lock:
            self._apply_batch_locked(batch)

    def _apply_batch_locked(self, batch: PollBatch) -> None:
        self._prune_history()
        # A complete enumeration can intentionally skip a due-later reader query.
        # Such endpoints are still physically present and must not be marked UNKNOWN.
        seen_endpoint_ids = set(batch.preserved_endpoint_ids)
        endpoints_to_persist: dict[str, object] = {}
        observations_to_persist = []
        for diagnostic in batch.diagnostics:
            self._diagnostic(f"{batch.source_id}: {diagnostic}")

        for result in batch.results:
            seen_endpoint_ids.add(result.endpoint.id)
            existing_device = self.manager.get_device(result.device.id)
            existing_endpoint = self.manager.get_endpoint(result.endpoint.id)

            # A paired-but-disconnected Bluetooth node on a first scan is not
            # evidence that the peripheral is currently in use. Do not register
            # every stale Windows pairing as a device card. If the device was
            # previously observed while connected, keep its record and update its
            # explicit disconnected state so the normal retention clock applies.
            if (
                result.connection_state == ConnectionState.DISCONNECTED
                and result.observation is None
                and existing_device is None
                and existing_endpoint is None
            ):
                continue

            if existing_device is None:
                self.manager.register_device(result.device)
                self.database.save_device(result.device)
            # Do not overwrite user names, visibility or per-device options on every scan.
            if existing_endpoint is None:
                self.manager.register_endpoint(result.endpoint)

            if result.observation is not None:
                accepted = self.manager.record_observation(result.observation)
                if accepted and result.observation.level is not None:
                    # Defer the sample insert until after newly discovered or
                    # updated endpoints have been committed. battery_samples
                    # references endpoints, so inserting it first violates the
                    # SQLite foreign key on a device's first Bluetooth scan.
                    observations_to_persist.append(result.observation)
            else:
                self.manager.set_endpoint_state(
                    result.endpoint.id, result.connection_state, result.state_evidence
                )

            current_endpoint = self.manager.get_endpoint(result.endpoint.id)
            if current_endpoint is not None and current_endpoint != existing_endpoint:
                endpoints_to_persist[current_endpoint.id] = current_endpoint

        # A complete HID enumeration that no longer sees a known receiver is evidence
        # that the endpoint is absent, not evidence that the peripheral is switched off.
        if batch.complete and batch.source_id == "windows-hid":
            for endpoint in self.manager.list_endpoints():
                if (
                    endpoint.hardware_id.startswith(("hid-sha256:", "usb-hid-sha256:"))
                    and endpoint.connection_type in (ConnectionType.WIRELESS_2_4_GHZ, ConnectionType.USB)
                    and endpoint.id not in seen_endpoint_ids
                ):
                    self.manager.set_endpoint_state(
                        endpoint.id, ConnectionState.UNKNOWN,
                        "Previously known HID receiver/interface is absent from the current enumeration",
                    )
                    current_endpoint = self.manager.get_endpoint(endpoint.id)
                    if current_endpoint is not None and current_endpoint != endpoint:
                        endpoints_to_persist[current_endpoint.id] = current_endpoint

        # Windows' present-device list can omit a Bluetooth node entirely after a
        # disconnect. Treat absence as UNKNOWN, not as proof of power-off, and allow
        # the independent five-minute last-active retention clock to expire it.
        if batch.complete and batch.source_id == "windows-bluetooth-properties":
            for endpoint in self.manager.list_endpoints():
                if (
                    endpoint.hardware_id.startswith("winbt-sha256:")
                    and endpoint.connection_type == ConnectionType.BLUETOOTH
                    and endpoint.id not in seen_endpoint_ids
                ):
                    self.manager.set_endpoint_state(
                        endpoint.id, ConnectionState.UNKNOWN,
                        "Previously known Bluetooth device node is absent from the current present-device list",
                    )
                    current_endpoint = self.manager.get_endpoint(endpoint.id)
                    if current_endpoint is not None and current_endpoint != endpoint:
                        endpoints_to_persist[current_endpoint.id] = current_endpoint

        failed_endpoint_ids = set()
        if endpoints_to_persist:
            items = tuple(endpoints_to_persist.values())
            try:
                self.database.save_endpoints(items)
            except Exception as batch_exc:
                # Isolate a malformed endpoint so one bad row cannot prevent other
                # valid endpoints in the same scan from being persisted.
                self._error(f"Endpoint batch save failed; retrying individual endpoints: {batch_exc}")
                for endpoint in items:
                    try:
                        self.database.save_endpoint(endpoint)
                    except Exception as exc:
                        failed_endpoint_ids.add(endpoint.id)
                        self._error(f"Could not persist endpoint {endpoint.id}: {exc}")

        # Persist battery samples only after their endpoint rows exist. An endpoint
        # that failed its isolated save must not generate a sample that will fail
        # the same foreign-key constraint again. Keep failures isolated per sample
        # so one problematic observation cannot suppress the remaining scan events.
        for observation in observations_to_persist:
            if observation.endpoint_id in failed_endpoint_ids:
                continue
            try:
                self._persist_history_if_due(observation)
            except Exception as exc:
                self._error(
                    f"Could not persist battery sample for {observation.device_id}: {exc}"
                )
        self._persist_pending_events()

    def _persist_history_if_due(self, observation) -> None:
        with self._history_lock:
            previous = self._last_persisted.get(observation.device_id)
            now = observation.observed_at
            current_key = (int(observation.level), observation.charging_state.value)
            should_store = previous is None
            if previous is not None:
                old_level, old_charging, old_time = previous
                changed = (old_level, old_charging) != current_key
                elapsed = (now - old_time).total_seconds()
                should_store = changed or elapsed >= 300
            if should_store:
                self.database.record_observation(observation)
                self._last_persisted[observation.device_id] = (
                    int(observation.level), observation.charging_state.value, now
                )
        self._prune_history()

    def _prune_history(self, force: bool = False) -> None:
        if self._history_retention_days is None:
            return
        current = time.monotonic()
        if force or current - self._last_prune_monotonic >= 86400:
            try:
                self.database.prune_history(self._history_retention_days)
                self._last_prune_monotonic = current
            except Exception as exc:
                self._error(f"History retention cleanup failed: {exc}")

    def _persist_pending_events(self) -> None:
        # Battery percentages live in battery_samples; don't duplicate every sample
        # as an event row. Persist all meaningful transitions from this source batch
        # in one SQLite transaction instead of one connection per transition.
        events = tuple(
            event for event in self.manager.drain_events()
            if event.event_type != DeviceEventType.BATTERY_READING
        )
        if not events:
            return
        try:
            self.database.record_events(events)
        except Exception as batch_exc:
            # Preserve fault isolation: if one event is invalid, retry the rest
            # individually rather than silently losing every event in the batch.
            self._error(f"Event batch save failed; retrying individual events: {batch_exc}")
            for event in events:
                try:
                    self.database.record_event(event)
                except Exception as exc:
                    self._error(f"Could not persist {event.event_type.value} event: {exc}")

    def set_history_retention_days(self, retention_days: Optional[int]) -> None:
        """Change local history retention immediately and prune once if needed."""
        if retention_days is not None and (
            isinstance(retention_days, bool) or not isinstance(retention_days, int)
            or not 1 <= retention_days <= 36500
        ):
            raise ValueError("retention_days must be None or an integer from 1 to 36500")
        self._history_retention_days = retention_days
        self._last_prune_monotonic = 0.0
        self._prune_history(force=True)

    def start(self) -> None:
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        if self._threads:
            return
        self._stop.clear()
        self._ever_started = True
        for source in self.sources:
            thread = threading.Thread(
                target=self._worker, args=(source,), name=f"PBM-{source.source_id}", daemon=True
            )
            thread.start()
            self._threads.append(thread)
        if self.system_battery_source is not None:
            thread = threading.Thread(
                target=self._system_battery_worker,
                name=f"PBM-{self.system_battery_source.source_id}", daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def _worker(self, source: PollingSource) -> None:
        wake = self._wake_events[source.source_id]
        # Scan immediately on start, then sleep on an event rather than spin.
        while not self._stop.is_set():
            started = time.perf_counter()
            scan_cpu_ms = apply_cpu_ms = None
            try:
                scan_cpu_started = time.thread_time()
                batch = source.scan()
                scan_cpu_ms = (time.thread_time() - scan_cpu_started) * 1000.0
                scan_ms = (time.perf_counter() - started) * 1000.0
                if not isinstance(batch, PollBatch):
                    raise TypeError(f"{source.source_id} returned a non-PollBatch result")
                apply_started = time.perf_counter()
                apply_cpu_started = time.thread_time()
                self._apply_batch(batch)
                apply_cpu_ms = (time.thread_time() - apply_cpu_started) * 1000.0
                apply_ms = (time.perf_counter() - apply_started) * 1000.0
                self._record_source_scan(
                    source.source_id, started, result_count=len(batch.results), diagnostics=batch.diagnostics,
                    scan_duration_ms=scan_ms, apply_duration_ms=apply_ms,
                    scan_cpu_ms=scan_cpu_ms, apply_cpu_ms=apply_cpu_ms,
                )
            except Exception as exc:
                self._record_source_scan(
                    source.source_id, started, scan_cpu_ms=scan_cpu_ms,
                    apply_cpu_ms=apply_cpu_ms, error=exc,
                )
                self._error(f"{source.source_id} worker recovered from {type(exc).__name__}: {exc}")
            wake.wait(source.interval_seconds)
            wake.clear()

    def _system_battery_worker(self) -> None:
        source = self.system_battery_source
        if source is None:
            return
        wake = self._wake_events[source.source_id]
        while not self._stop.is_set():
            started = time.perf_counter()
            scan_cpu_ms = apply_cpu_ms = None
            try:
                scan_cpu_started = time.thread_time()
                reading = source.read()
                scan_cpu_ms = (time.thread_time() - scan_cpu_started) * 1000.0
                apply_cpu_started = time.thread_time()
                if reading is not None:
                    self.database.record_system_battery_sample(reading)
                apply_cpu_ms = (time.thread_time() - apply_cpu_started) * 1000.0
                with self._lock:
                    self._system_battery_available = reading is not None
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._record_source_scan(
                    source.source_id, started,
                    result_count=1 if reading is not None else 0,
                    scan_duration_ms=elapsed_ms, apply_duration_ms=0.0,
                    scan_cpu_ms=scan_cpu_ms, apply_cpu_ms=apply_cpu_ms,
                )
            except Exception as exc:
                with self._lock:
                    self._system_battery_available = False
                self._record_source_scan(
                    source.source_id, started, scan_cpu_ms=scan_cpu_ms,
                    apply_cpu_ms=apply_cpu_ms, error=exc,
                )
                self._error(f"{source.source_id} worker recovered from {type(exc).__name__}: {exc}")
            wake.wait(source.interval_seconds)
            wake.clear()

    def wake(self, source_id: Optional[str] = None) -> None:
        if source_id is None:
            for event in self._wake_events.values():
                event.set()
        elif source_id in self._wake_events:
            self._wake_events[source_id].set()
        else:
            raise KeyError(f"Unknown polling source: {source_id}")

    def stop(self, timeout_per_worker: float = 10.0) -> None:
        self._stop.set()
        self.wake()
        for thread in self._threads:
            thread.join(timeout=max(0.1, timeout_per_worker))
        still_alive_threads = [thread for thread in self._threads if thread.is_alive()]
        still_alive = [thread.name for thread in still_alive_threads]
        self._threads = still_alive_threads
        if still_alive:
            self._error("Polling workers did not stop within timeout: " + ", ".join(still_alive))
        self._persist_pending_events()

    def snapshots(self, include_hidden: bool = False):
        return self.manager.list_snapshots(include_hidden=include_hidden)

    def close(self) -> None:
        self.stop()
        self.database.close()
