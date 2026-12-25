"""SQLite persistence for devices, endpoints, battery samples, and events."""

from __future__ import annotations

import csv
import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Iterator, List, Optional, Sequence

from ..identity import persisted_name_identity, stable_device_id
from ..models import (
    BatteryObservation, BatteryQuality, ChargingState, ConnectionState, ConnectionType, Device, DeviceEndpoint,
    DeviceEvent, DeviceEventType, DeviceKind, utc_now,
)


SCHEMA_VERSION = 8
SYSTEM_BATTERY_DEVICE_ID = "windows-system-battery"


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _dt(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True)
class HistorySample:
    id: int
    device_id: str
    endpoint_id: str
    level: int
    charging_state: str
    source: str
    quality: str
    observed_at: datetime
    raw_value: Optional[int]
    raw_max: Optional[int]


@dataclass(frozen=True)
class SystemBatteryHistorySample:
    id: int
    device_id: str
    endpoint_id: str
    level: int
    charging_state: str
    source: str
    quality: str
    observed_at: datetime
    raw_value: Optional[int]
    raw_max: Optional[int]
    ac_line_status: int
    battery_flag: int
    remaining_seconds: Optional[int]
    full_seconds: Optional[int]


class BatteryDatabase:
    """Small stdlib-only SQLite store. A new connection is used per operation."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            current = int(db.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema {current} is newer than supported {SCHEMA_VERSION}; refusing downgrade"
                )
            if current == 0:
                db.executescript(
                    """
                    CREATE TABLE devices (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        manufacturer TEXT,
                        model TEXT,
                        custom_name TEXT,
                        custom_icon TEXT,
                        hidden INTEGER NOT NULL DEFAULT 0 CHECK(hidden IN (0,1)),
                        monitoring_enabled INTEGER NOT NULL DEFAULT 1 CHECK(monitoring_enabled IN (0,1)),
                        show_in_tray INTEGER NOT NULL DEFAULT 1 CHECK(show_in_tray IN (0,1)),
                        show_in_taskbar INTEGER NOT NULL DEFAULT 1 CHECK(show_in_taskbar IN (0,1)),
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE endpoints (
                        id TEXT PRIMARY KEY,
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        connection_type TEXT NOT NULL,
                        hardware_id TEXT NOT NULL,
                        product_name TEXT,
                        manufacturer TEXT,
                        vendor_id INTEGER,
                        product_id INTEGER,
                        interface_number INTEGER,
                        usage_page INTEGER,
                        usage INTEGER,
                        connection_state TEXT NOT NULL,
                        state_evidence TEXT NOT NULL,
                        last_contact_at TEXT,
                        last_active_at TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX idx_endpoints_device ON endpoints(device_id);
                    CREATE TABLE battery_samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
                        level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 100),
                        charging_state TEXT NOT NULL,
                        source TEXT NOT NULL,
                        quality TEXT NOT NULL,
                        observed_at TEXT NOT NULL,
                        raw_value INTEGER,
                        raw_max INTEGER
                    );
                    CREATE INDEX idx_samples_device_time ON battery_samples(device_id, observed_at);
                    CREATE TABLE device_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        endpoint_id TEXT REFERENCES endpoints(id) ON DELETE SET NULL,
                        event_type TEXT NOT NULL,
                        occurred_at TEXT NOT NULL,
                        details TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX idx_events_device_time ON device_events(device_id, occurred_at);
                    PRAGMA user_version = 1;
                    """
                )
                current = 1
            if current == 1:
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS notification_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        alert_type TEXT NOT NULL,
                        notified_at TEXT NOT NULL,
                        battery_level INTEGER CHECK(battery_level IS NULL OR battery_level BETWEEN 0 AND 100)
                    );
                    CREATE INDEX IF NOT EXISTS idx_notification_device_type_time
                    ON notification_log(device_id, alert_type, notified_at);
                    PRAGMA user_version = 2;
                    """
                )
                current = 2
            if current == 2:
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS system_battery_samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 100),
                        charging_state TEXT NOT NULL,
                        ac_line_status INTEGER NOT NULL,
                        battery_flag INTEGER NOT NULL,
                        observed_at TEXT NOT NULL,
                        remaining_seconds INTEGER,
                        full_seconds INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS idx_system_battery_time
                    ON system_battery_samples(observed_at);
                    PRAGMA user_version = 3;
                    """
                )
                current = 3
            if current == 3:
                # Prediction history is additive. Existing device, endpoint,
                # battery, event and settings data is never rewritten.
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS battery_estimates (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
                        direction TEXT NOT NULL CHECK(direction IN ('discharge','charge')),
                        observed_at TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        starting_level INTEGER NOT NULL CHECK(starting_level BETWEEN 0 AND 100),
                        rate_per_hour REAL NOT NULL CHECK(rate_per_hour > 0 AND rate_per_hour <= 100),
                        estimated_minutes INTEGER NOT NULL CHECK(estimated_minutes > 0),
                        confidence TEXT NOT NULL,
                        resolution_step INTEGER NOT NULL DEFAULT 1 CHECK(resolution_step BETWEEN 1 AND 25),
                        estimator_version INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE INDEX IF NOT EXISTS idx_estimates_device_direction_time
                    ON battery_estimates(device_id, endpoint_id, direction, created_at);
                    CREATE TABLE IF NOT EXISTS battery_estimate_checks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        estimate_id INTEGER NOT NULL REFERENCES battery_estimates(id) ON DELETE CASCADE,
                        checkpoint_minutes INTEGER NOT NULL CHECK(checkpoint_minutes IN (15,30,60,120)),
                        predicted_level REAL NOT NULL CHECK(predicted_level BETWEEN 0 AND 100),
                        actual_level INTEGER CHECK(actual_level IS NULL OR actual_level BETWEEN 0 AND 100),
                        actual_at TEXT,
                        absolute_error REAL,
                        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','evaluated','missed')),
                        UNIQUE(estimate_id, checkpoint_minutes)
                    );
                    CREATE INDEX IF NOT EXISTS idx_estimate_checks_status
                    ON battery_estimate_checks(status, estimate_id);
                    PRAGMA user_version = 4;
                    """
                )
                current = 4
            if current == 4:
                # Usage is intentionally independent from device/battery history.
                # Only coarse Usage-state intervals are retained; no input or media metadata.
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS usage_segments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        state TEXT NOT NULL CHECK(state IN ('active','idle')),
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        last_seen_at TEXT NOT NULL,
                        CHECK(ended_at IS NULL OR ended_at >= started_at)
                    );
                    CREATE INDEX IF NOT EXISTS idx_usage_segments_time
                    ON usage_segments(started_at, ended_at);
                    PRAGMA user_version = 5;
                    """
                )
                current = 5
            if current == 5:
                # Persist the best recent direction-specific rate so reconnects
                # and sparse readings can reuse it while the live state matches.
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS battery_rate_profiles (
                        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                        endpoint_id TEXT NOT NULL REFERENCES endpoints(id) ON DELETE CASCADE,
                        direction TEXT NOT NULL CHECK(direction IN ('discharge','charge')),
                        rate_per_hour REAL NOT NULL CHECK(rate_per_hour > 0 AND rate_per_hour <= 100),
                        confidence TEXT NOT NULL,
                        resolution_step INTEGER NOT NULL DEFAULT 1 CHECK(resolution_step BETWEEN 1 AND 25),
                        sample_count INTEGER NOT NULL DEFAULT 0 CHECK(sample_count >= 0),
                        last_observed_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY(device_id, endpoint_id, direction)
                    );
                    CREATE INDEX IF NOT EXISTS idx_rate_profiles_recent
                    ON battery_rate_profiles(device_id, direction, last_observed_at);
                    PRAGMA user_version = 6;
                    """
                )
                current = 6
            if current == 6:
                # Expand coarse Usage states without touching existing Active/Idle
                # intervals. The migration is additive to battery/device history.
                db.executescript(
                    """
                    DROP INDEX IF EXISTS idx_usage_segments_time;
                    ALTER TABLE usage_segments RENAME TO usage_segments_v6;
                    CREATE TABLE usage_segments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        state TEXT NOT NULL CHECK(state IN ('active','idle','locked','screen_off','sleep')),
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        last_seen_at TEXT NOT NULL,
                        CHECK(ended_at IS NULL OR ended_at >= started_at)
                    );
                    INSERT INTO usage_segments(id,state,started_at,ended_at,last_seen_at)
                    SELECT id,state,started_at,ended_at,last_seen_at FROM usage_segments_v6;
                    DROP TABLE usage_segments_v6;
                    CREATE INDEX idx_usage_segments_time ON usage_segments(started_at, ended_at);
                    PRAGMA user_version = 7;
                    """
                )
                current = 7
            if current == 7:
                # v1.0.7 collapses Locked and Screen-off into Idle. Their exact
                # durations are preserved; historical state labels are normalized
                # without touching battery samples, device identities or settings.
                # The reference level prevents a learned rate from being reused at
                # a materially different battery percentage (especially while charging).
                columns = {
                    str(row[1]) for row in db.execute("PRAGMA table_info(battery_rate_profiles)").fetchall()
                }
                # Keep the profile-column addition and Usage-table rebuild in one
                # explicit transaction. sqlite3.executescript() commits a pending
                # transaction before running its script, which would otherwise
                # leave a half-applied v7->v8 migration if the rebuild failed.
                db.execute("BEGIN IMMEDIATE")
                if "reference_level" not in columns:
                    db.execute(
                        "ALTER TABLE battery_rate_profiles ADD COLUMN reference_level INTEGER "
                        "NOT NULL DEFAULT 0 CHECK(reference_level BETWEEN 0 AND 100)"
                    )
                db.execute("DROP INDEX IF EXISTS idx_usage_segments_time")
                db.execute("ALTER TABLE usage_segments RENAME TO usage_segments_v7")
                db.execute(
                    """CREATE TABLE usage_segments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        state TEXT NOT NULL CHECK(state IN ('active','idle','sleep')),
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        last_seen_at TEXT NOT NULL,
                        CHECK(ended_at IS NULL OR ended_at >= started_at)
                    )"""
                )
                db.execute(
                    """INSERT INTO usage_segments(id,state,started_at,ended_at,last_seen_at)
                    SELECT id,
                           CASE WHEN state IN ('locked','screen_off') THEN 'idle' ELSE state END,
                           started_at,ended_at,last_seen_at
                    FROM usage_segments_v7"""
                )
                db.execute("DROP TABLE usage_segments_v7")
                db.execute("CREATE INDEX idx_usage_segments_time ON usage_segments(started_at, ended_at)")
                db.execute("PRAGMA user_version = 8")
                current = 8

    def merge_known_device_aliases(self) -> dict[str, str]:
        """Merge the explicit, user-confirmed duplicate names into physical devices.

        This is intentionally not fuzzy matching. It only applies the curated
        aliases in identity.py (AJAZZ, VXE, GameSir and QCY) and folds legacy
        AVRCP service-only cards into their parent device. Endpoints, samples,
        events and notification cooldown history are retained under the canonical
        device ID. Returns old_device_id -> canonical_device_id for settings migration.
        """
        from collections import defaultdict

        aliases: dict[str, str] = {}
        with self._connection() as db:
            rows = db.execute("SELECT * FROM devices ORDER BY created_at, id").fetchall()
            groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
            identities = {}
            for row in rows:
                identity = persisted_name_identity(row["name"])
                if identity is None:
                    continue
                groups[identity.identity_key].append(row)
                identities[identity.identity_key] = identity

            # Create a consistent SQLite backup before the first identity rewrite.
            # If the backup cannot be made, abort before modifying any records.
            requires_merge = any(
                row["id"] != stable_device_id(identity_key)
                for identity_key, candidates in groups.items()
                for row in candidates
            )
            if requires_merge:
                backup_path = self.path.with_name(
                    self.path.stem + ".pre-v0_4_2-identity-merge.sqlite"
                )
                if not backup_path.exists():
                    backup_db = sqlite3.connect(str(backup_path), timeout=5.0)
                    try:
                        db.backup(backup_db)
                    finally:
                        backup_db.close()

            for identity_key, candidates in groups.items():
                identity = identities[identity_key]
                target_id = stable_device_id(identity_key)
                by_id = {row["id"]: row for row in candidates}
                if target_id not in by_id:
                    # Generic AVRCP service rows resolve to the pre-existing base
                    # Bluetooth device ID, but the base name itself is not an alias.
                    # Include that row so its preferences and history stay primary.
                    existing_target = db.execute(
                        "SELECT * FROM devices WHERE id = ?", (target_id,)
                    ).fetchone()
                    if existing_target is not None:
                        candidates = candidates + [existing_target]
                        by_id[target_id] = existing_target
                target_row = by_id.get(target_id)
                hidden_values = [bool(row["hidden"]) for row in candidates]
                # An AVRCP-only service row may have no useful category cue in
                # its parent friendly name. Keep an established saved category
                # rather than downgrading that physical device to OTHER/UNKNOWN.
                saved_specific_kind = next(
                    (
                        row["kind"]
                        for row in sorted(candidates, key=lambda item: item["id"] != target_id)
                        if row["kind"] not in ("other", "unknown")
                    ),
                    None,
                )
                resolved_kind = identity.kind.value
                if resolved_kind in ("other", "unknown") and saved_specific_kind is not None:
                    resolved_kind = saved_specific_kind

                merged_values = {
                    "name": identity.display_name,
                    "kind": resolved_kind,
                    "manufacturer": next((row["manufacturer"] for row in candidates if row["manufacturer"]), None),
                    "model": next((row["model"] for row in candidates if row["model"]), None),
                    "custom_name": next((row["custom_name"] for row in candidates if row["custom_name"]), None),
                    "custom_icon": next((row["custom_icon"] for row in candidates if row["custom_icon"]), None),
                    # A merged device remains visible if any of its old cards was visible.
                    "hidden": int(all(hidden_values)),
                    "monitoring_enabled": int(any(bool(row["monitoring_enabled"]) for row in candidates)),
                    "show_in_tray": int(any(bool(row["show_in_tray"]) for row in candidates)),
                    "show_in_taskbar": int(any(bool(row["show_in_taskbar"]) for row in candidates)),
                    "sort_order": min(int(row["sort_order"]) for row in candidates),
                    "created_at": min(row["created_at"] for row in candidates),
                    "updated_at": max(row["updated_at"] for row in candidates),
                }
                db.execute(
                    """INSERT INTO devices
                    (id,name,kind,manufacturer,model,custom_name,custom_icon,hidden,
                     monitoring_enabled,show_in_tray,show_in_taskbar,sort_order,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                      name=excluded.name, kind=excluded.kind,
                      manufacturer=COALESCE(devices.manufacturer, excluded.manufacturer),
                      model=COALESCE(devices.model, excluded.model),
                      custom_name=COALESCE(devices.custom_name, excluded.custom_name),
                      custom_icon=COALESCE(devices.custom_icon, excluded.custom_icon),
                      hidden=excluded.hidden,
                      monitoring_enabled=excluded.monitoring_enabled,
                      show_in_tray=excluded.show_in_tray,
                      show_in_taskbar=excluded.show_in_taskbar,
                      sort_order=excluded.sort_order,
                      created_at=excluded.created_at,
                      updated_at=excluded.updated_at""",
                    (
                        target_id, merged_values["name"], merged_values["kind"],
                        merged_values["manufacturer"], merged_values["model"],
                        merged_values["custom_name"], merged_values["custom_icon"],
                        merged_values["hidden"], merged_values["monitoring_enabled"],
                        merged_values["show_in_tray"], merged_values["show_in_taskbar"],
                        merged_values["sort_order"], merged_values["created_at"],
                        merged_values["updated_at"],
                    ),
                )

                merged_count = 0
                for row in candidates:
                    old_id = row["id"]
                    if old_id == target_id:
                        continue
                    # Insert target first, then move all foreign-key children before
                    # deleting the old row. Endpoint IDs remain unchanged.
                    for table in ("endpoints", "battery_samples", "device_events", "notification_log"):
                        db.execute(f"UPDATE {table} SET device_id = ? WHERE device_id = ?", (target_id, old_id))
                    db.execute("DELETE FROM devices WHERE id = ?", (old_id,))
                    aliases[old_id] = target_id
                    merged_count += 1

                # Even a single legacy alias may need a new canonical ID.
                if merged_count or any(row["id"] != target_id for row in candidates):
                    db.execute(
                        "INSERT INTO device_events(device_id, endpoint_id, event_type, occurred_at, details) "
                        "VALUES (?,?,?,?,?)",
                        (
                            target_id, None, "registered", _iso(utc_now()),
                            f"Merged {merged_count} legacy duplicate/service record(s) into {identity.display_name}",
                        ),
                    )
        return aliases

    def save_device(self, device: Device) -> None:
        self.save_devices((device,))

    def save_devices(self, devices: Sequence[Device]) -> None:
        """Atomically save a batch of device preference updates.

        A single transaction prevents a validation/database error midway through
        a multi-device Settings save from leaving only some devices updated.
        """
        items = tuple(devices)
        if not items:
            return
        if any(not isinstance(device, Device) for device in items):
            raise TypeError("save_devices accepts Device instances only")
        with self._connection() as db:
            for device in items:
                db.execute(
                    """INSERT INTO devices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                      name=excluded.name, kind=excluded.kind, manufacturer=excluded.manufacturer,
                      model=excluded.model, custom_name=excluded.custom_name, custom_icon=excluded.custom_icon,
                      hidden=excluded.hidden, monitoring_enabled=excluded.monitoring_enabled,
                      show_in_tray=excluded.show_in_tray, show_in_taskbar=excluded.show_in_taskbar,
                      sort_order=excluded.sort_order, updated_at=excluded.updated_at""",
                    (
                        device.id, device.name, device.kind.value, device.manufacturer, device.model,
                        device.custom_name, device.custom_icon, int(device.hidden), int(device.monitoring_enabled),
                        int(device.show_in_tray), int(device.show_in_taskbar), device.sort_order,
                        _iso(device.created_at), _iso(device.updated_at),
                    ),
                )

    def get_device(self, device_id: str) -> Optional[Device]:
        with self._connection() as db:
            row = db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
        if row is None:
            return None
        return Device(
            id=row["id"], name=row["name"], kind=DeviceKind(row["kind"]),
            manufacturer=row["manufacturer"], model=row["model"],
            custom_name=row["custom_name"], custom_icon=row["custom_icon"],
            hidden=bool(row["hidden"]), monitoring_enabled=bool(row["monitoring_enabled"]),
            show_in_tray=bool(row["show_in_tray"]), show_in_taskbar=bool(row["show_in_taskbar"]),
            sort_order=int(row["sort_order"]), created_at=_dt(row["created_at"]),
            updated_at=_dt(row["updated_at"]),
        )

    def list_devices(self) -> List[Device]:
        with self._connection() as db:
            rows = db.execute("SELECT id FROM devices ORDER BY sort_order, name COLLATE NOCASE").fetchall()
        return [device for row in rows if (device := self.get_device(row["id"])) is not None]

    def endpoints_for_device(self, device_id: str) -> List[DeviceEndpoint]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM endpoints WHERE device_id = ? ORDER BY id", (device_id,)
            ).fetchall()
        return [
            DeviceEndpoint(
                id=row["id"], device_id=row["device_id"],
                connection_type=ConnectionType(row["connection_type"]), hardware_id=row["hardware_id"],
                product_name=row["product_name"], manufacturer=row["manufacturer"],
                vendor_id=row["vendor_id"], product_id=row["product_id"],
                interface_number=row["interface_number"], usage_page=row["usage_page"], usage=row["usage"],
                connection_state=ConnectionState(row["connection_state"]),
                state_evidence=row["state_evidence"],
                last_contact_at=_dt(row["last_contact_at"]), last_active_at=_dt(row["last_active_at"]),
                created_at=_dt(row["created_at"]),
            )
            for row in rows
        ]

    def list_events(
        self, device_id: str, limit: int = 10000, newest: bool = False,
        since: Optional[datetime] = None, until: Optional[datetime] = None,
    ) -> List[DeviceEvent]:
        if not 1 <= limit <= 1_000_000:
            raise ValueError("limit must be between 1 and 1,000,000")
        clauses = ["device_id = ?"]
        params: list[object] = [device_id]
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(_iso(since))
        if until is not None:
            clauses.append("occurred_at <= ?")
            params.append(_iso(until))
        params.append(limit)
        where_sql = " AND ".join(clauses)
        with self._connection() as db:
            if newest:
                rows = db.execute(
                    f"SELECT * FROM (SELECT * FROM device_events WHERE {where_sql} "
                    "ORDER BY occurred_at DESC, id DESC LIMIT ?) "
                    "ORDER BY occurred_at ASC, id ASC",
                    params,
                ).fetchall()
            else:
                rows = db.execute(
                    f"SELECT * FROM device_events WHERE {where_sql} ORDER BY occurred_at ASC, id ASC LIMIT ?",
                    params,
                ).fetchall()
        return [
            DeviceEvent(
                device_id=row["device_id"], endpoint_id=row["endpoint_id"],
                event_type=DeviceEventType(row["event_type"]), occurred_at=_dt(row["occurred_at"]),
                details=row["details"],
            )
            for row in rows
        ]

    def save_endpoint(self, endpoint: DeviceEndpoint) -> None:
        """Save one endpoint while preserving the endpoint-to-device identity guard."""
        self.save_endpoints((endpoint,))

    def save_endpoints(self, endpoints: Sequence[DeviceEndpoint]) -> None:
        """Atomically persist all endpoint changes produced by one source scan.

        Batching avoids opening and committing a separate SQLite transaction for
        every endpoint in a multi-device scan. The immutable endpoint IDs remain
        bound to their original physical device IDs.
        """
        by_id: dict[str, DeviceEndpoint] = {}
        for endpoint in endpoints:
            if not isinstance(endpoint, DeviceEndpoint):
                raise TypeError("save_endpoints accepts DeviceEndpoint instances only")
            previous = by_id.get(endpoint.id)
            if previous is not None and previous.device_id != endpoint.device_id:
                raise ValueError("An endpoint id cannot be reassigned to another physical device")
            by_id[endpoint.id] = endpoint
        items = tuple(by_id.values())
        if not items:
            return

        with self._connection() as db:
            for endpoint in items:
                existing = db.execute(
                    "SELECT device_id FROM endpoints WHERE id = ?", (endpoint.id,)
                ).fetchone()
                if existing is not None and existing["device_id"] != endpoint.device_id:
                    raise ValueError("An endpoint id cannot be reassigned to another physical device")
            db.executemany(
                """INSERT INTO endpoints VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                  connection_type=excluded.connection_type, hardware_id=excluded.hardware_id,
                  product_name=excluded.product_name, manufacturer=excluded.manufacturer,
                  vendor_id=excluded.vendor_id, product_id=excluded.product_id,
                  interface_number=excluded.interface_number, usage_page=excluded.usage_page,
                  usage=excluded.usage, connection_state=excluded.connection_state,
                  state_evidence=excluded.state_evidence, last_contact_at=excluded.last_contact_at,
                  last_active_at=excluded.last_active_at""",
                [
                    (
                        endpoint.id, endpoint.device_id, endpoint.connection_type.value, endpoint.hardware_id,
                        endpoint.product_name, endpoint.manufacturer, endpoint.vendor_id, endpoint.product_id,
                        endpoint.interface_number, endpoint.usage_page, endpoint.usage, endpoint.connection_state.value,
                        endpoint.state_evidence, _iso(endpoint.last_contact_at) if endpoint.last_contact_at else None,
                        _iso(endpoint.last_active_at) if endpoint.last_active_at else None, _iso(endpoint.created_at),
                    )
                    for endpoint in items
                ],
            )

    def record_observation(self, observation: BatteryObservation) -> Optional[int]:
        # Unknown percentages are not chart samples. The event can still be recorded separately.
        if observation.level is None:
            return None
        with self._connection() as db:
            cursor = db.execute(
                """INSERT INTO battery_samples
                (device_id, endpoint_id, level, charging_state, source, quality, observed_at, raw_value, raw_max)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    observation.device_id, observation.endpoint_id, observation.level,
                    observation.charging_state.value, observation.source, observation.quality.value,
                    _iso(observation.observed_at), observation.raw_value, observation.raw_max,
                ),
            )
            sample_id = int(cursor.lastrowid)
            self._evaluate_estimate_checks(
                db, observation.device_id, observation.endpoint_id,
                observation.level, observation.observed_at,
            )
            return sample_id

    @staticmethod
    def _evaluate_estimate_checks(
        db: sqlite3.Connection, device_id: str, endpoint_id: str,
        actual_level: int, observed_at: datetime,
    ) -> int:
        """Match a real reading to due prediction checkpoints in the same endpoint."""
        rows = db.execute(
            """SELECT c.id, c.checkpoint_minutes, e.observed_at
               FROM battery_estimate_checks AS c
               JOIN battery_estimates AS e ON e.id = c.estimate_id
               WHERE e.device_id = ? AND e.endpoint_id = ?
                 AND c.status = 'pending' AND e.observed_at <= ?
            """,
            (device_id, endpoint_id, _iso(observed_at)),
        ).fetchall()
        grace = timedelta(minutes=15)
        eligible = []
        for row in rows:
            start_at = _dt(row["observed_at"])
            checkpoint = start_at + timedelta(minutes=int(row["checkpoint_minutes"]))
            if observed_at < checkpoint:
                continue
            if observed_at <= checkpoint + grace:
                eligible.append((abs((observed_at - checkpoint).total_seconds()), int(row["id"])))
            else:
                db.execute(
                    "UPDATE battery_estimate_checks SET status = 'missed' WHERE id = ? AND status = 'pending'",
                    (int(row["id"]),),
                )
        # A real sample may be close to two adjacent checkpoints (e.g. a 30-minute
        # poll gap). Assign it only to the nearest checkpoint; counting it twice
        # would overweight one measurement in the calibration and accuracy data.
        if not eligible:
            return 0
        _distance, selected_id = min(eligible)
        db.execute(
            """UPDATE battery_estimate_checks
               SET actual_level = ?, actual_at = ?, absolute_error = ABS(? - predicted_level),
                   status = 'evaluated'
               WHERE id = ? AND status = 'pending'
            """,
            (int(actual_level), _iso(observed_at), int(actual_level), selected_id),
        )
        for _distance, other_id in eligible:
            if other_id != selected_id:
                db.execute(
                    "UPDATE battery_estimate_checks SET status = 'missed' WHERE id = ? AND status = 'pending'",
                    (other_id,),
                )
        return 1

    def record_battery_estimate(
        self, *, device_id: str, endpoint_id: str, direction: str,
        observed_at: datetime, starting_level: int, rate_per_hour: float,
        estimated_minutes: float, confidence: str, resolution_step: int = 1,
        created_at: Optional[datetime] = None, minimum_interval_minutes: int = 30,
    ) -> Optional[int]:
        """Persist a displayed forecast and sparse future checkpoints.

        A device/direction is throttled to one forecast per 30 minutes. Checkpoints
        are evaluated later against real samples; no synthetic battery readings
        are inserted into the user's battery history.
        """
        if direction not in {"discharge", "charge"}:
            raise ValueError("direction must be 'discharge' or 'charge'")
        if not device_id or not endpoint_id:
            raise ValueError("device_id and endpoint_id are required")
        if isinstance(starting_level, bool) or not isinstance(starting_level, int) or not 0 <= starting_level <= 100:
            raise ValueError("starting_level must be an integer from 0 to 100")
        rate = float(rate_per_hour)
        horizon = float(estimated_minutes)
        if not math.isfinite(rate) or not 0 < rate <= 100:
            raise ValueError("rate_per_hour must be finite and between 0 and 100")
        if not math.isfinite(horizon) or horizon <= 0:
            raise ValueError("estimated_minutes must be a positive finite number")
        if isinstance(resolution_step, bool) or not isinstance(resolution_step, int) or not 1 <= resolution_step <= 25:
            raise ValueError("resolution_step must be an integer from 1 to 25")
        if not isinstance(minimum_interval_minutes, int) or not 1 <= minimum_interval_minutes <= 1440:
            raise ValueError("minimum_interval_minutes must be from 1 to 1440")
        confidence = str(confidence)[:40]
        recorded_at = created_at or utc_now()
        observed_text = _iso(observed_at)
        recorded_text = _iso(recorded_at)
        checkpoints = []
        for minutes in (15, 30, 60, 120):
            if minutes >= horizon:
                continue
            movement = rate * minutes / 60.0
            predicted = starting_level - movement if direction == "discharge" else starting_level + movement
            if not 0.0 < predicted < 100.0:
                continue
            checkpoints.append((minutes, round(predicted, 2)))
        if not checkpoints:
            return None

        with self._connection() as db:
            latest_sample = db.execute(
                "SELECT endpoint_id, level, observed_at FROM battery_samples "
                "WHERE device_id = ? ORDER BY observed_at DESC, id DESC LIMIT 1",
                (device_id,),
            ).fetchone()
            if (
                latest_sample is None
                or latest_sample["endpoint_id"] != endpoint_id
                or int(latest_sample["level"]) != starting_level
                or latest_sample["observed_at"] != observed_text
            ):
                return None
            previous = db.execute(
                """SELECT created_at FROM battery_estimates
                   WHERE device_id = ? AND endpoint_id = ? AND direction = ?
                   ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (device_id, endpoint_id, direction),
            ).fetchone()
            if previous is not None:
                elapsed = (recorded_at - _dt(previous["created_at"])).total_seconds()
                if 0 <= elapsed < minimum_interval_minutes * 60:
                    return None
            cursor = db.execute(
                """INSERT INTO battery_estimates
                   (device_id, endpoint_id, direction, observed_at, created_at,
                    starting_level, rate_per_hour, estimated_minutes, confidence,
                    resolution_step, estimator_version)
                   VALUES (?,?,?,?,?,?,?,?,?,?,1)
                """,
                (
                    device_id, endpoint_id, direction, observed_text, recorded_text,
                    starting_level, rate, max(1, int(round(horizon))), confidence, resolution_step,
                ),
            )
            estimate_id = int(cursor.lastrowid)
            db.executemany(
                "INSERT INTO battery_estimate_checks "
                "(estimate_id, checkpoint_minutes, predicted_level, status) VALUES (?,?,?,'pending')",
                [(estimate_id, minutes, predicted) for minutes, predicted in checkpoints],
            )
            return estimate_id

    def estimate_rate_calibration(
        self, device_id: str, direction: str, endpoint_id: Optional[str] = None,
    ) -> dict:
        """Return a damped per-device speed correction once real outcomes exist.

        Calibration is deliberately gated by eight useful checkpoints across at
        least three separate forecasts. Small movements below the observed device
        resolution are ignored so coarse 5/10-point gauges do not create noise.
        """
        if direction not in {"discharge", "charge"}:
            raise ValueError("direction must be 'discharge' or 'charge'")
        with self._connection() as db:
            if endpoint_id:
                rows = db.execute(
                    """SELECT e.id AS estimate_id, e.starting_level, e.resolution_step,
                              e.direction, c.predicted_level, c.actual_level
                       FROM battery_estimate_checks AS c
                       JOIN battery_estimates AS e ON e.id = c.estimate_id
                       WHERE e.device_id = ? AND e.endpoint_id = ? AND e.direction = ?
                         AND c.status = 'evaluated' AND c.actual_level IS NOT NULL
                       ORDER BY c.actual_at DESC, c.id DESC LIMIT 120
                    """,
                    (device_id, endpoint_id, direction),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT e.id AS estimate_id, e.starting_level, e.resolution_step,
                              e.direction, c.predicted_level, c.actual_level
                       FROM battery_estimate_checks AS c
                       JOIN battery_estimates AS e ON e.id = c.estimate_id
                       WHERE e.device_id = ? AND e.direction = ? AND c.status = 'evaluated'
                         AND c.actual_level IS NOT NULL
                       ORDER BY c.actual_at DESC, c.id DESC LIMIT 120
                    """,
                    (device_id, direction),
                ).fetchall()
        ratios = []
        estimate_ids = set()
        for row in rows:
            start = int(row["starting_level"])
            expected_delta = abs(float(row["predicted_level"]) - start)
            actual_level = int(row["actual_level"])
            actual_delta = abs(actual_level - start)
            resolution = int(row["resolution_step"])
            minimum = max(2.0, float(resolution))
            if expected_delta < minimum or actual_delta < minimum:
                continue
            moved_correctly = actual_level < start if direction == "discharge" else actual_level > start
            if not moved_correctly:
                continue
            ratio = actual_delta / expected_delta
            if 0.5 <= ratio <= 2.0:
                ratios.append(ratio)
                estimate_ids.add(int(row["estimate_id"]))
        factor = 1.0
        median_ratio = None
        if len(ratios) >= 8 and len(estimate_ids) >= 3:
            median_ratio = float(median(ratios))
            factor = max(0.80, min(1.20, 1.0 + (median_ratio - 1.0) * 0.5))
        return {
            "factor": round(factor, 4),
            "checkpoint_count": len(ratios),
            "forecast_count": len(estimate_ids),
            "median_observed_to_predicted_movement": round(median_ratio, 4) if median_ratio is not None else None,
            "calibrated": factor != 1.0,
        }

    def estimate_accuracy_diagnostics(self) -> dict:
        """Summarize local prediction outcomes without exposing device identifiers."""
        result = {"predictions": 0, "pending": 0, "evaluated": 0, "missed": 0, "by_direction": {}}
        with self._connection() as db:
            result["predictions"] = int(db.execute("SELECT COUNT(*) FROM battery_estimates").fetchone()[0])
            for row in db.execute(
                "SELECT status, COUNT(*) AS count FROM battery_estimate_checks GROUP BY status"
            ).fetchall():
                result[str(row["status"])] = int(row["count"])
            for direction in ("discharge", "charge"):
                rows = db.execute(
                    """SELECT c.absolute_error, c.estimate_id
                       FROM battery_estimate_checks AS c
                       JOIN battery_estimates AS e ON e.id = c.estimate_id
                       WHERE e.direction = ? AND c.status = 'evaluated'
                         AND c.absolute_error IS NOT NULL
                    """,
                    (direction,),
                ).fetchall()
                errors = [float(row["absolute_error"]) for row in rows]
                result["by_direction"][direction] = {
                    "evaluated": len(errors),
                    "forecast_count": len({int(row["estimate_id"]) for row in rows}),
                    "mean_absolute_error_pp": round(sum(errors) / len(errors), 2) if errors else None,
                    "median_absolute_error_pp": round(float(median(errors)), 2) if errors else None,
                }
        return result

    def record_event(self, event: DeviceEvent) -> int:
        with self._connection() as db:
            cursor = db.execute(
                "INSERT INTO device_events(device_id, endpoint_id, event_type, occurred_at, details) VALUES (?,?,?,?,?)",
                (
                    event.device_id, event.endpoint_id, event.event_type.value,
                    _iso(event.occurred_at), event.details[:1000],
                ),
            )
            return int(cursor.lastrowid)

    def record_events(self, events: Sequence[DeviceEvent]) -> int:
        """Persist a batch of state-transition events in one transaction."""
        items = tuple(events)
        if any(not isinstance(event, DeviceEvent) for event in items):
            raise TypeError("record_events accepts DeviceEvent instances only")
        if not items:
            return 0
        with self._connection() as db:
            db.executemany(
                "INSERT INTO device_events(device_id, endpoint_id, event_type, occurred_at, details) VALUES (?,?,?,?,?)",
                [
                    (
                        event.device_id, event.endpoint_id, event.event_type.value,
                        _iso(event.occurred_at), event.details[:1000],
                    )
                    for event in items
                ],
            )
        return len(items)

    def latest_observation(self, device_id: str) -> Optional[BatteryObservation]:
        """Return the latest numeric battery sample without implying the device is online."""
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM battery_samples WHERE device_id = ? ORDER BY observed_at DESC, id DESC LIMIT 1",
                (device_id,),
            ).fetchone()
        if row is None:
            return None
        return BatteryObservation(
            device_id=row["device_id"], endpoint_id=row["endpoint_id"], level=int(row["level"]),
            charging_state=ChargingState(row["charging_state"]), source=row["source"],
            quality=BatteryQuality(row["quality"]), observed_at=_dt(row["observed_at"]),
            raw_value=row["raw_value"], raw_max=row["raw_max"],
        )

    def history(
        self,
        device_id: str,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        limit: int = 10000,
        newest: bool = False,
    ) -> List[HistorySample]:
        if not 1 <= limit <= 1_000_000:
            raise ValueError("limit must be between 1 and 1,000,000")
        clauses = ["device_id = ?"]
        params: list[object] = [device_id]
        if since is not None:
            clauses.append("observed_at >= ?")
            params.append(_iso(since))
        if until is not None:
            clauses.append("observed_at <= ?")
            params.append(_iso(until))
        params.append(limit)
        with self._connection() as db:
            where_sql = " AND ".join(clauses)
            if newest:
                # Select the latest bounded window, then return it chronologically
                # so graph segmentation and regression keep their expected order.
                rows = db.execute(
                    f"SELECT * FROM (SELECT * FROM battery_samples WHERE {where_sql} "
                    "ORDER BY observed_at DESC, id DESC LIMIT ?) "
                    "ORDER BY observed_at ASC, id ASC",
                    params,
                ).fetchall()
            else:
                rows = db.execute(
                    f"SELECT * FROM battery_samples WHERE {where_sql} ORDER BY observed_at ASC, id ASC LIMIT ?",
                    params,
                ).fetchall()
        return [
            HistorySample(
                int(row["id"]), row["device_id"], row["endpoint_id"], int(row["level"]),
                row["charging_state"], row["source"], row["quality"],
                _dt(row["observed_at"]), row["raw_value"], row["raw_max"],
            )
            for row in rows
        ]

    def history_windowed(
        self, device_id: str, since: datetime, until: Optional[datetime] = None,
        *, maximum: int = 1600,
    ) -> List[HistorySample]:
        """Return bounded, whole-window chart samples using first/last/min/max per bucket.

        Unlike ``history(..., newest=True)``, this preserves the complete selected
        timeline for long views instead of silently showing only the newest 12k rows.
        Per-endpoint boundaries, battery extrema, and charging-state transitions are
        retained so the chart does not flatten meaningful changes.
        """
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("History range start must be timezone-aware")
        end = until or utc_now()
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("History range end must be timezone-aware")
        if end <= since:
            return []
        if not 100 <= maximum <= 20000:
            raise ValueError("maximum must be between 100 and 20,000")
        start_text, end_text = _iso(since), _iso(end)
        span_seconds = max(1.0, (end - since).total_seconds())
        with self._connection() as db:
            endpoint_count = int(db.execute(
                "SELECT COUNT(DISTINCT endpoint_id) FROM battery_samples "
                "WHERE device_id = ? AND observed_at >= ? AND observed_at <= ?",
                (device_id, start_text, end_text),
            ).fetchone()[0] or 1)
            bucket_count = max(25, maximum // max(5, 5 * endpoint_count))
            bucket_seconds = max(1.0, span_seconds / bucket_count)
            rows = db.execute(
                """WITH scoped AS (
                       SELECT *, CAST((julianday(observed_at)-julianday(?))*86400.0/? AS INTEGER) AS bucket
                       FROM battery_samples
                       WHERE device_id = ? AND observed_at >= ? AND observed_at <= ?
                   ), ranked AS (
                       SELECT *,
                         ROW_NUMBER() OVER (PARTITION BY endpoint_id,bucket ORDER BY observed_at,id) AS first_rank,
                         ROW_NUMBER() OVER (PARTITION BY endpoint_id,bucket ORDER BY observed_at DESC,id DESC) AS last_rank,
                         ROW_NUMBER() OVER (PARTITION BY endpoint_id,bucket ORDER BY level,observed_at,id) AS min_rank,
                         ROW_NUMBER() OVER (PARTITION BY endpoint_id,bucket ORDER BY level DESC,observed_at,id) AS max_rank,
                         ROW_NUMBER() OVER (PARTITION BY endpoint_id,bucket,charging_state ORDER BY observed_at,id) AS state_first_rank
                       FROM scoped
                   )
                   SELECT id,device_id,endpoint_id,level,charging_state,source,quality,observed_at,raw_value,raw_max
                   FROM ranked
                   WHERE first_rank=1 OR last_rank=1 OR min_rank=1 OR max_rank=1 OR state_first_rank=1
                   ORDER BY observed_at,id""",
                (start_text, bucket_seconds, device_id, start_text, end_text),
            ).fetchall()
        return [
            HistorySample(
                int(row["id"]), row["device_id"], row["endpoint_id"], int(row["level"]),
                row["charging_state"], row["source"], row["quality"],
                _dt(row["observed_at"]), row["raw_value"], row["raw_max"],
            )
            for row in rows
        ]

    def prune_history(self, retention_days: Optional[int], now: Optional[datetime] = None) -> int:
        """Delete old battery samples and events. None means keep history permanently."""
        if retention_days is None:
            return 0
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 36500:
            raise ValueError("retention_days must be None or an integer from 1 to 36500")
        current = now or utc_now()
        cutoff = _iso(current - timedelta(days=retention_days))
        with self._connection() as db:
            a = db.execute("DELETE FROM battery_samples WHERE observed_at < ?", (cutoff,)).rowcount
            b = db.execute("DELETE FROM device_events WHERE occurred_at < ?", (cutoff,)).rowcount
            c = db.execute("DELETE FROM system_battery_samples WHERE observed_at < ?", (cutoff,)).rowcount
            d = db.execute("DELETE FROM battery_estimates WHERE observed_at < ?", (cutoff,)).rowcount
            return int(a + b + c + d)

    def save_battery_rate_profile(
        self, device_id: str, endpoint_id: str, direction: str, rate_per_hour: float,
        confidence: str, resolution_step: int, sample_count: int,
        last_observed_at: datetime, updated_at: Optional[datetime] = None,
        reference_level: int = 0,
    ) -> None:
        """Upsert a validated direction-specific rate profile for one endpoint."""
        if direction not in {"discharge", "charge"}:
            raise ValueError("Rate direction must be charge or discharge")
        rate = float(rate_per_hour)
        if not math.isfinite(rate) or not 0 < rate <= 100:
            raise ValueError("Rate must be finite and between 0 and 100 percentage points/hour")
        if not 1 <= int(resolution_step) <= 25 or int(sample_count) < 12:
            raise ValueError("Rate profiles require a validated trend with at least twelve samples")
        if str(confidence) not in {"moderate trend", "stronger trend"}:
            raise ValueError("Only moderate or stronger trends may be saved as learned profiles")
        if isinstance(reference_level, bool) or not 0 <= int(reference_level) <= 100:
            raise ValueError("reference_level must be between 0 and 100")
        stamp = _iso(updated_at or utc_now())
        observed = _iso(last_observed_at)
        with self._connection() as db:
            db.execute(
                """INSERT INTO battery_rate_profiles
                (device_id,endpoint_id,direction,rate_per_hour,confidence,resolution_step,
                 sample_count,last_observed_at,updated_at,reference_level) VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(device_id,endpoint_id,direction) DO UPDATE SET
                  rate_per_hour=excluded.rate_per_hour, confidence=excluded.confidence,
                  resolution_step=excluded.resolution_step, sample_count=excluded.sample_count,
                  last_observed_at=excluded.last_observed_at, updated_at=excluded.updated_at,
                  reference_level=excluded.reference_level""",
                (device_id, endpoint_id, direction, rate, str(confidence)[:80],
                 int(resolution_step), int(sample_count), observed, stamp, int(reference_level)),
            )

    def battery_rate_profile(self, device_id: str, endpoint_id: str, direction: str) -> Optional[dict]:
        if direction not in {"discharge", "charge"}:
            return None
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM battery_rate_profiles WHERE device_id=? AND endpoint_id=? AND direction=?",
                (device_id, endpoint_id, direction),
            ).fetchone()
        if row is None:
            return None
        return {
            "device_id": row["device_id"], "endpoint_id": row["endpoint_id"],
            "direction": row["direction"], "rate_per_hour": float(row["rate_per_hour"]),
            "confidence": str(row["confidence"]), "resolution_step": int(row["resolution_step"]),
            "sample_count": int(row["sample_count"]),
            "reference_level": int(row["reference_level"] or 0),
            "last_observed_at": _dt(row["last_observed_at"]), "updated_at": _dt(row["updated_at"]),
        }

    def record_usage_state(
        self, state: str, observed_at: Optional[datetime] = None, *, gap_limit_seconds: float = 45.0,
    ) -> None:
        """Append or extend one coarse Usage-state interval.

        A long unobserved gap (for example sleep, forced shutdown, or a stalled
        app) is not backfilled: the prior interval ends at its last confirmed sample.
        """
        if state not in {"active", "idle", "sleep"}:
            raise ValueError("Unsupported Usage state")
        if gap_limit_seconds < 1:
            raise ValueError("gap_limit_seconds must be at least one second")
        current = observed_at or utc_now()
        stamp = _iso(current)
        with self._connection() as db:
            row = db.execute(
                "SELECT id,state,started_at,last_seen_at FROM usage_segments "
                "WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                previous_at = _dt(row["last_seen_at"])
                elapsed = (current - previous_at).total_seconds() if previous_at else float("inf")
                if elapsed < 0:
                    # Wall clock moved backwards. Do not make a negative/overlapping segment.
                    db.execute(
                        "UPDATE usage_segments SET ended_at=last_seen_at WHERE id=?", (int(row["id"]),)
                    )
                    row = None
                elif elapsed > gap_limit_seconds:
                    db.execute(
                        "UPDATE usage_segments SET ended_at=last_seen_at WHERE id=?", (int(row["id"]),)
                    )
                    row = None
                elif row["state"] == state:
                    db.execute(
                        "UPDATE usage_segments SET last_seen_at=? WHERE id=?", (stamp, int(row["id"]))
                    )
                    return
                else:
                    db.execute(
                        "UPDATE usage_segments SET ended_at=?, last_seen_at=? WHERE id=?",
                        (stamp, stamp, int(row["id"])),
                    )
                    row = None
            if row is None:
                db.execute(
                    "INSERT INTO usage_segments(state,started_at,ended_at,last_seen_at) VALUES (?,?,NULL,?)",
                    (state, stamp, stamp),
                )

    def record_usage_interval(self, state: str, started_at: datetime, ended_at: datetime) -> None:
        """Insert an event-bounded Usage interval such as system sleep."""
        if state not in {"active", "idle", "sleep"}:
            raise ValueError("Unsupported Usage state")
        if (started_at.tzinfo is None or started_at.utcoffset() is None
                or ended_at.tzinfo is None or ended_at.utcoffset() is None):
            raise ValueError("Usage timestamps must be timezone-aware")
        if ended_at <= started_at:
            return
        start_text, end_text = _iso(started_at), _iso(ended_at)
        with self._connection() as db:
            db.execute(
                "INSERT INTO usage_segments(state,started_at,ended_at,last_seen_at) VALUES (?,?,?,?)",
                (state, start_text, end_text, end_text),
            )

    def close_usage_segment(self) -> None:
        """Close an open interval at the last timestamp actually sampled."""
        with self._connection() as db:
            row = db.execute(
                "SELECT id,last_seen_at FROM usage_segments WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                db.execute(
                    "UPDATE usage_segments SET ended_at=last_seen_at WHERE id=?", (int(row["id"]),)
                )

    def usage_segments(
        self, since: datetime, until: Optional[datetime] = None, *, limit: int = 200000,
    ) -> List[dict]:
        """Return clipped-source intervals overlapping a UTC-aware time range."""
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("Usage range start must be timezone-aware")
        end = until or utc_now()
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("Usage range end must be timezone-aware")
        if end <= since:
            return []
        if not 1 <= limit <= 1_000_000:
            raise ValueError("limit must be between 1 and 1,000,000")
        start_text, end_text = _iso(since), _iso(end)
        with self._connection() as db:
            rows = db.execute(
                "SELECT id,state,started_at,COALESCE(ended_at,last_seen_at) AS effective_end "
                "FROM usage_segments WHERE started_at < ? AND COALESCE(ended_at,last_seen_at) > ? "
                "ORDER BY started_at,id LIMIT ?",
                (end_text, start_text, limit),
            ).fetchall()
        result = []
        for row in rows:
            started = _dt(row["started_at"])
            finished = _dt(row["effective_end"])
            clipped_start = max(started, since)
            clipped_end = min(finished, end)
            seconds = max(0.0, (clipped_end - clipped_start).total_seconds())
            if seconds:
                result.append({
                    "id": int(row["id"]), "state": str(row["state"]),
                    "started_at": clipped_start, "ended_at": clipped_end,
                    "duration_seconds": seconds,
                })
        return result

    def export_csv(self, device_id: str, destination: str | Path) -> int:
        samples = self.history(device_id, limit=1_000_000)
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["timestamp_utc", "device_id", "endpoint_id", "battery_percent", "charging_state", "source", "quality", "raw_value", "raw_max"]
            )
            for sample in samples:
                writer.writerow(
                    [
                        _iso(sample.observed_at), sample.device_id, sample.endpoint_id, sample.level,
                        sample.charging_state, sample.source, sample.quality, sample.raw_value, sample.raw_max,
                    ]
                )
        return len(samples)

    def record_system_battery_sample(self, reading, minimum_interval_seconds: int = 300) -> Optional[int]:
        """Persist a laptop battery sample on change or at a five-minute heartbeat."""
        from ..services.windows_system_battery import SYSTEM_BATTERY_DEVICE_ID
        if not 0 <= int(reading.level) <= 100:
            raise ValueError("System battery level must be between 0 and 100")
        if minimum_interval_seconds < 0:
            raise ValueError("minimum_interval_seconds cannot be negative")
        with self._connection() as db:
            previous = db.execute(
                "SELECT * FROM system_battery_samples ORDER BY observed_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if previous is not None:
                previous_key = (
                    int(previous["level"]), str(previous["charging_state"]),
                    int(previous["ac_line_status"]), int(previous["battery_flag"]),
                )
                current_key = (
                    int(reading.level), reading.charging_state.value,
                    int(reading.ac_line_status), int(reading.battery_flag),
                )
                elapsed = (reading.observed_at - _dt(previous["observed_at"])).total_seconds()
                if previous_key == current_key and elapsed < minimum_interval_seconds:
                    return None
            cursor = db.execute(
                "INSERT INTO system_battery_samples "
                "(level, charging_state, ac_line_status, battery_flag, observed_at, remaining_seconds, full_seconds) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    int(reading.level), reading.charging_state.value,
                    int(reading.ac_line_status), int(reading.battery_flag), _iso(reading.observed_at),
                    reading.remaining_seconds, reading.full_seconds,
                ),
            )
            return int(cursor.lastrowid)

    @staticmethod
    def _system_battery_sample_from_row(row) -> SystemBatteryHistorySample:
        from ..services.windows_system_battery import SYSTEM_BATTERY_DEVICE_ID, SYSTEM_BATTERY_ENDPOINT_ID
        return SystemBatteryHistorySample(
            int(row["id"]), SYSTEM_BATTERY_DEVICE_ID, SYSTEM_BATTERY_ENDPOINT_ID,
            int(row["level"]), str(row["charging_state"]), "windows-system-battery", "reported",
            _dt(row["observed_at"]), int(row["level"]), 100,
            int(row["ac_line_status"]), int(row["battery_flag"]),
            row["remaining_seconds"], row["full_seconds"],
        )

    def latest_system_battery_sample(self) -> Optional[SystemBatteryHistorySample]:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM system_battery_samples ORDER BY observed_at DESC, id DESC LIMIT 1"
            ).fetchone()
        return self._system_battery_sample_from_row(row) if row else None

    def has_system_battery_history(self) -> bool:
        with self._connection() as db:
            row = db.execute("SELECT 1 FROM system_battery_samples LIMIT 1").fetchone()
        return row is not None

    def system_battery_history(
        self, since: Optional[datetime] = None, until: Optional[datetime] = None,
        limit: int = 12000, newest: bool = True,
    ) -> List[SystemBatteryHistorySample]:
        if not 1 <= limit <= 1_000_000:
            raise ValueError("limit must be between 1 and 1,000,000")
        clauses = []
        params: list[object] = []
        if since is not None:
            clauses.append("observed_at >= ?")
            params.append(_iso(since))
        if until is not None:
            clauses.append("observed_at <= ?")
            params.append(_iso(until))
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._connection() as db:
            if newest:
                rows = db.execute(
                    "SELECT * FROM (SELECT * FROM system_battery_samples" + where_sql +
                    " ORDER BY observed_at DESC, id DESC LIMIT ?) ORDER BY observed_at ASC, id ASC",
                    params,
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM system_battery_samples" + where_sql +
                    " ORDER BY observed_at ASC, id ASC LIMIT ?", params,
                ).fetchall()
        return [self._system_battery_sample_from_row(row) for row in rows]

    def system_battery_history_windowed(
        self, since: datetime, until: Optional[datetime] = None, *, maximum: int = 1600,
    ) -> List[SystemBatteryHistorySample]:
        """Return bounded whole-window laptop battery samples for long charts."""
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("History range start must be timezone-aware")
        end = until or utc_now()
        if end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("History range end must be timezone-aware")
        if end <= since:
            return []
        if not 100 <= maximum <= 20000:
            raise ValueError("maximum must be between 100 and 20,000")
        start_text, end_text = _iso(since), _iso(end)
        span_seconds = max(1.0, (end - since).total_seconds())
        bucket_seconds = max(1.0, span_seconds / max(25, maximum // 5))
        with self._connection() as db:
            rows = db.execute(
                """WITH scoped AS (
                       SELECT *, CAST((julianday(observed_at)-julianday(?))*86400.0/? AS INTEGER) AS bucket
                       FROM system_battery_samples WHERE observed_at >= ? AND observed_at <= ?
                   ), ranked AS (
                       SELECT *,
                         ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY observed_at,id) AS first_rank,
                         ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY observed_at DESC,id DESC) AS last_rank,
                         ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY level,observed_at,id) AS min_rank,
                         ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY level DESC,observed_at,id) AS max_rank,
                         ROW_NUMBER() OVER (PARTITION BY bucket,charging_state ORDER BY observed_at,id) AS state_first_rank
                       FROM scoped
                   )
                   SELECT * FROM ranked
                   WHERE first_rank=1 OR last_rank=1 OR min_rank=1 OR max_rank=1 OR state_first_rank=1
                   ORDER BY observed_at,id""",
                (start_text, bucket_seconds, start_text, end_text),
            ).fetchall()
        return [self._system_battery_sample_from_row(row) for row in rows]

    def export_system_battery_csv(self, destination: str | Path) -> int:
        samples = self.system_battery_history(limit=1_000_000, newest=False)
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow([
                "timestamp_utc", "battery_percent", "charging_state", "ac_line_status",
                "battery_flag", "remaining_seconds", "full_seconds",
            ])
            for sample in samples:
                writer.writerow([
                    _iso(sample.observed_at), sample.level, sample.charging_state,
                    sample.ac_line_status, sample.battery_flag,
                    sample.remaining_seconds, sample.full_seconds,
                ])
        return len(samples)

    def last_notification_at(self, device_id: str, alert_type: str) -> Optional[datetime]:
        """Return the last successful local notification time for cooldown checks."""
        with self._connection() as db:
            row = db.execute(
                "SELECT notified_at FROM notification_log WHERE device_id = ? AND alert_type = ? "
                "ORDER BY notified_at DESC, id DESC LIMIT 1",
                (device_id, alert_type),
            ).fetchone()
        return _dt(row["notified_at"]) if row else None

    def record_notification(
        self, device_id: str, alert_type: str, notified_at: datetime, battery_level: Optional[int] = None
    ) -> int:
        if not alert_type or len(alert_type) > 40:
            raise ValueError("alert_type must contain 1-40 characters")
        if battery_level is not None and (
            isinstance(battery_level, bool) or not isinstance(battery_level, int)
            or not 0 <= battery_level <= 100
        ):
            raise ValueError("battery_level must be 0-100 or None")
        with self._connection() as db:
            cursor = db.execute(
                "INSERT INTO notification_log(device_id, alert_type, notified_at, battery_level) "
                "VALUES (?,?,?,?)",
                (device_id, alert_type, _iso(notified_at), battery_level),
            )
            return int(cursor.lastrowid)

    def diagnostics(self) -> dict:
        """Return a read-only, privacy-safe health snapshot of the local SQLite store.

        This intentionally runs only when the user requests diagnostics. quick_check
        examines the database pages; it is not part of the background polling loop.
        No user paths, device IDs, hardware IDs, or device names are returned.
        """
        import time
        from datetime import datetime, timezone

        started = time.perf_counter()
        result = {
            "status": "unknown",
            "schema_version": None,
            "sqlite_version": sqlite3.sqlite_version,
            "journal_mode": None,
            "integrity_check": "not_run",
            "foreign_key_violations": None,
            "table_counts": {},
            "history": {},
            "storage_bytes": {},
            "page_count": None,
            "page_size_bytes": None,
            "free_pages": None,
            "issues": [],
        }
        try:
            with self._connection() as db:
                result["schema_version"] = int(db.execute("PRAGMA user_version").fetchone()[0])
                result["journal_mode"] = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                result["integrity_check"] = str(db.execute("PRAGMA quick_check(1)").fetchone()[0])
                fk_rows = db.execute("PRAGMA foreign_key_check").fetchall()
                result["foreign_key_violations"] = len(fk_rows)
                for table in (
                    "devices", "endpoints", "battery_samples", "device_events",
                    "notification_log", "system_battery_samples", "battery_estimates",
                    "battery_estimate_checks", "battery_rate_profiles",
                ):
                    result["table_counts"][table] = int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                now = datetime.now(timezone.utc)
                cutoff_24h = _iso(now - timedelta(hours=24))
                cutoff_7d = _iso(now - timedelta(days=7))
                row = db.execute(
                    "SELECT COUNT(*) AS total, MIN(observed_at) AS oldest, MAX(observed_at) AS newest, "
                    "SUM(CASE WHEN observed_at >= ? THEN 1 ELSE 0 END) AS last_24h, "
                    "SUM(CASE WHEN observed_at >= ? THEN 1 ELSE 0 END) AS last_7d "
                    "FROM battery_samples",
                    (cutoff_24h, cutoff_7d),
                ).fetchone()
                newest = _dt(row["newest"]) if row["newest"] else None
                result["history"] = {
                    "total_samples": int(row["total"] or 0),
                    "oldest_sample_utc": row["oldest"],
                    "newest_sample_utc": row["newest"],
                    "samples_last_24h": int(row["last_24h"] or 0),
                    "samples_last_7d": int(row["last_7d"] or 0),
                    "latest_sample_age_seconds": (
                        max(0, round((now - newest).total_seconds(), 1)) if newest else None
                    ),
                }
                system_row = db.execute(
                    "SELECT COUNT(*) AS total, MIN(observed_at) AS oldest, MAX(observed_at) AS newest, "
                    "SUM(CASE WHEN observed_at >= ? THEN 1 ELSE 0 END) AS last_24h, "
                    "SUM(CASE WHEN observed_at >= ? THEN 1 ELSE 0 END) AS last_7d "
                    "FROM system_battery_samples", (cutoff_24h, cutoff_7d),
                ).fetchone()
                system_newest = _dt(system_row["newest"]) if system_row["newest"] else None
                result["system_battery_history"] = {
                    "total_samples": int(system_row["total"] or 0),
                    "oldest_sample_utc": system_row["oldest"],
                    "newest_sample_utc": system_row["newest"],
                    "samples_last_24h": int(system_row["last_24h"] or 0),
                    "samples_last_7d": int(system_row["last_7d"] or 0),
                    "latest_sample_age_seconds": (
                        max(0, round((now - system_newest).total_seconds(), 1)) if system_newest else None
                    ),
                }
                result["page_count"] = int(db.execute("PRAGMA page_count").fetchone()[0])
                result["page_size_bytes"] = int(db.execute("PRAGMA page_size").fetchone()[0])
                result["free_pages"] = int(db.execute("PRAGMA freelist_count").fetchone()[0])
            result["estimation_accuracy"] = self.estimate_accuracy_diagnostics()
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(self.path) + suffix)
                try:
                    result["storage_bytes"]["database" if not suffix else suffix[1:]] = (
                        candidate.stat().st_size if candidate.exists() else 0
                    )
                except OSError:
                    result["storage_bytes"]["database" if not suffix else suffix[1:]] = None
            if result["integrity_check"].lower() != "ok":
                result["issues"].append("SQLite quick_check reported a problem")
            if result["foreign_key_violations"]:
                result["issues"].append("SQLite foreign-key check reported a problem")
            result["status"] = "healthy" if not result["issues"] else "attention"
        except Exception as exc:
            result["status"] = "error"
            result["issues"].append(f"Database diagnostics failed: {type(exc).__name__}")
        result["check_duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        return result

    def close(self) -> None:
        """Compatibility no-op; connections are scoped to individual operations."""
        return None
