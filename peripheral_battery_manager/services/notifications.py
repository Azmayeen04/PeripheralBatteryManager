"""Transition-based, local Windows notification policy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
from typing import Optional, Sequence

from ..config import AppSettings
from ..models import ChargingState, ConnectionState, DeviceSnapshot


@dataclass(frozen=True)
class BatteryAlert:
    device_id: str
    alert_type: str
    title: str
    message: str
    battery_level: Optional[int]
    created_at: datetime


class NotificationEngine:
    """Creates non-repeating alerts from fresh device state transitions.

    The engine never polls hardware. Successful delivery is recorded in SQLite,
    allowing low-battery cooldowns to survive application restarts.
    """

    def __init__(self, settings: AppSettings, database) -> None:
        self.settings = settings
        self.database = database
        self._charging: dict[str, ChargingState] = {}
        self._low_episode: set[str] = set()
        self._pending: dict[tuple[str, str], BatteryAlert] = {}
        # Notification history is immutable from PBM's perspective while this
        # single-instance app is running, except for writes made below. Cache
        # recent lookups to avoid opening a SQLite connection every UI tick for
        # every connected device. A short TTL still observes external changes.
        self._notification_time_cache: dict[tuple[str, str], tuple[Optional[datetime], float]] = {}
        self._notification_cache_ttl_seconds = 30.0

    def _last_notification_at(self, device_id: str, alert_type: str) -> Optional[datetime]:
        key = (device_id, alert_type)
        now_mono = time.monotonic()
        cached = self._notification_time_cache.get(key)
        if cached is not None and now_mono - cached[1] < self._notification_cache_ttl_seconds:
            return cached[0]
        # Do not cache exceptions: callers retain their existing fail-closed
        # behavior and can retry when the local database becomes available.
        value = self.database.last_notification_at(device_id, alert_type)
        self._notification_time_cache[key] = (value, now_mono)
        return value

    def _remember_notification_at(self, device_id: str, alert_type: str, when: datetime) -> None:
        self._notification_time_cache[(device_id, alert_type)] = (when, time.monotonic())

    def _threshold(self, device_id: str) -> int:
        return self.settings.device_low_battery_thresholds.get(
            device_id, self.settings.low_battery_threshold
        )

    def _low_cooldown_elapsed(self, device_id: str, now: datetime) -> bool:
        cooldown = self.settings.notification_cooldown_minutes
        try:
            last = self._last_notification_at(device_id, "low_battery")
            if cooldown <= 0:
                # Zero means one alert per low-battery episode, including across
                # restarts. A persisted recovery marker re-arms the next episode.
                recovered = self._last_notification_at(device_id, "low_battery_recovered")
                return last is None or (recovered is not None and recovered > last)
        except Exception:
            # Fail closed for repeat alerts if persistence is temporarily unavailable.
            return False
        return last is None or now - last >= timedelta(minutes=cooldown)

    def _record_low_recovery_if_needed(
        self, device_id: str, now: datetime, level: Optional[int]
    ) -> None:
        """Persist a recovery edge once so a zero-cooldown episode survives restarts."""
        try:
            last_low = self._last_notification_at(device_id, "low_battery")
            if last_low is None:
                return
            last_recovery = self._last_notification_at(device_id, "low_battery_recovered")
            if last_recovery is None or last_recovery <= last_low:
                self.database.record_notification(
                    device_id, "low_battery_recovered", now, level
                )
                self._remember_notification_at(device_id, "low_battery_recovered", now)
        except Exception:
            # A failed recovery write cannot safely re-arm the low alert.
            return

    def evaluate(
        self, snapshots: Sequence[DeviceSnapshot], now: Optional[datetime] = None
    ) -> tuple[BatteryAlert, ...]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        current = current.astimezone(timezone.utc)
        if not self.settings.notifications_enabled:
            self._pending.clear()
            self._low_episode.clear()
        disabled_ids = set(self.settings.disabled_notification_device_ids)
        for disabled_id in disabled_ids:
            self._low_episode.discard(disabled_id)
        for pending_key in tuple(self._pending):
            if pending_key[0] in disabled_ids:
                self._pending.pop(pending_key, None)
        def queue_alert(alert: BatteryAlert) -> None:
            key = (alert.device_id, alert.alert_type)
            if key not in self._pending:
                self._pending[key] = alert

        eligible_device_ids = set()
        for snapshot in snapshots:
            device = snapshot.device
            if not device.monitoring_enabled:
                continue
            observation = snapshot.latest_observation
            if (
                observation is None or observation.level is None or snapshot.is_battery_stale
                or snapshot.connection_state != ConnectionState.CONNECTED
            ):
                continue

            device_id = device.id
            eligible_device_ids.add(device_id)
            level = observation.level
            charging = observation.charging_state
            enabled = self.settings.notifications_enabled and device_id not in disabled_ids
            threshold = self._threshold(device_id)

            # Low alerts are one per low-battery episode. Re-arm only after the
            # level recovers at least five percentage points above its threshold.
            # Charging suppresses low alerts and cancels an undelivered low alert.
            if charging in (ChargingState.CHARGING, ChargingState.FULL):
                self._pending.pop((device_id, "low_battery"), None)
                self._record_low_recovery_if_needed(device_id, current, level)
                self._low_episode.discard(device_id)
            elif level >= min(100, threshold + 5):
                self._record_low_recovery_if_needed(device_id, current, level)
                self._low_episode.discard(device_id)
                self._pending.pop((device_id, "low_battery"), None)
            elif level <= threshold:
                if enabled:
                    was_in_low_episode = device_id in self._low_episode
                    self._low_episode.add(device_id)
                    cooldown = self.settings.notification_cooldown_minutes
                    repeat_due = was_in_low_episode and cooldown > 0
                    if (not was_in_low_episode or repeat_due) and self._low_cooldown_elapsed(device_id, current):
                        queue_alert(BatteryAlert(
                            device_id, "low_battery", "Low battery",
                            f"{device.display_name} is at {level}% (alert threshold {threshold}%).",
                            level, current,
                        ))
                else:
                    self._pending.pop((device_id, "low_battery"), None)

            previous = self._charging.get(device_id)
            if charging != ChargingState.UNKNOWN:
                self._charging[device_id] = charging
                if enabled and self.settings.notifications_enabled:
                    if (
                        self.settings.charging_started_notifications
                        and charging == ChargingState.CHARGING
                        and previous in (ChargingState.DISCHARGING, ChargingState.NOT_CHARGING)
                    ):
                        queue_alert(BatteryAlert(
                            device_id, "charging_started", "Charging started",
                            f"{device.display_name} is now charging.", level, current,
                        ))
                    elif (
                        self.settings.fully_charged_notifications
                        and charging == ChargingState.FULL
                        and previous in (ChargingState.CHARGING, ChargingState.DISCHARGING,
                                         ChargingState.NOT_CHARGING)
                    ):
                        queue_alert(BatteryAlert(
                            device_id, "fully_charged", "Fully charged",
                            f"{device.display_name} is fully charged.", level, current,
                        ))
        # Drop queued alerts if the device is no longer fresh/connected, or was
        # muted before the tray backend accepted delivery. This prevents a stale
        # low-battery balloon appearing after a device has gone offline.
        for pending_key in tuple(self._pending):
            if pending_key[0] not in eligible_device_ids or pending_key[0] in disabled_ids:
                self._pending.pop(pending_key, None)
        # A reconnect after a gap starts a new connected low-battery episode.
        # Persisted cooldowns prevent spam when a prior alert was already delivered.
        for device_id in tuple(self._low_episode):
            if device_id not in eligible_device_ids or device_id in disabled_ids:
                self._low_episode.discard(device_id)
        # Retry still-relevant pending alerts on subsequent UI ticks if Windows
        # or the tray backend was not ready when the transition was detected.
        if not self.settings.notifications_enabled:
            return ()
        return tuple(self._pending.values())

    def mark_delivered(self, alert: BatteryAlert) -> None:
        """Persist cooldown/audit state only after the tray backend accepts delivery."""
        key = (alert.device_id, alert.alert_type)
        self._pending.pop(key, None)
        self.database.record_notification(
            alert.device_id, alert.alert_type, alert.created_at, alert.battery_level
        )
        self._remember_notification_at(alert.device_id, alert.alert_type, alert.created_at)
