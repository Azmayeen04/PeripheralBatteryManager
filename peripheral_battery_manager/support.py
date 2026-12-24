"""Privacy-conscious, read-only support bundle generation."""
from __future__ import annotations

import json
import platform
from collections import Counter
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


_DEVICE_PATH_RE = re.compile(r"(?i)\\\\\?\\[^\s,;]+")
_DEVICE_INSTANCE_RE = re.compile(r"(?i)(?:\\\\\?\\)?(?:USB|HID|BTHENUM|BTHLE|PCI|ACPI)[#\\][^\s,;]+")
_SERIAL_RE = re.compile(r"(?i)\bserial(?:\s*(?:number|no|#))?\s*[:=]\s*[^\s,;]+")
_HID_SIG_RE = re.compile(r"(?i)\([0-9a-f]{4}:[0-9a-f]{4}[^)]*\)")
_LOCAL_PATH_RES = (
    re.compile(r'(?i)[A-Z]:\\(?:[^\\\s<>|\"?*]+\\)*[^\\\s<>|\"?*]+'),
    re.compile(r'\\\\[^\\\s]+\\[^\\\s]+(?:\\[^\\\s]+)*'),
    re.compile(r'/(?:home|Users)/[^/\s]+(?:/[^/\s]+)*'),
)

_RESOLVED_DIAGNOSTIC_MARKERS = (
    "ModuleNotFoundError: No module named 'webbrowser'",
)
_TIMESTAMPED_LOG_ENTRY = re.compile(r"(?m)(?=^\[\d{4}-\d{2}-\d{2}T[^\]]+\])")


def filter_resolved_diagnostic_entries(value: str) -> str:
    """Hide the known, fixed v0.33 creator-link import failure from old logs.

    The local log deliberately survives upgrades. This removes only complete
    timestamped entries matching the resolved fingerprint; new exceptions and
    unrelated historical diagnostics remain available for troubleshooting.
    """
    text = str(value or "")
    if not text:
        return ""
    entries = _TIMESTAMPED_LOG_ENTRY.split(text)
    kept = [entry for entry in entries if not any(marker in entry for marker in _RESOLVED_DIAGNOSTIC_MARKERS)]
    return "".join(kept)



def _safe_diagnostic(value) -> str:
    """Redact common Windows device paths, instance IDs and explicit serial fields."""
    text = str(value)[:1000]
    text = _DEVICE_PATH_RE.sub("[device-path-redacted]", text)
    text = _DEVICE_INSTANCE_RE.sub("[device-instance-redacted]", text)
    text = _SERIAL_RE.sub("serial=[redacted]", text)
    text = _HID_SIG_RE.sub("(hardware-signature-details-redacted)", text)
    for pattern in _LOCAL_PATH_RES:
        text = pattern.sub("[local path redacted]", text)
    return text[:500]


def _safe_source_health(source_health):
    safe = {}
    for source_id, raw in (source_health or {}).items():
        if not isinstance(raw, dict):
            continue
        safe[str(source_id)[:80]] = {
            str(key)[:80]: (_safe_diagnostic(value) if isinstance(value, str) else value)
            for key, value in raw.items()
            if isinstance(value, (str, int, float, bool)) or value is None
        }
    return safe



def _extract_hid_interface_signatures(source_health):
    """Keep non-unique VID/PID + HID usage descriptors, not device instance paths."""
    pattern = re.compile(
        r"(?i)([0-9a-f]{4}):([0-9a-f]{4})\s+page\s+([0-9a-f]{4})\s+usage\s+([0-9a-f]{4})"
    )
    found = set()
    for source_id, item in (source_health or {}).items():
        if str(source_id) != "windows-hid" or not isinstance(item, dict):
            continue
        diagnostic = str(item.get("last_diagnostic") or "")[:10000]
        for vendor, product, page, usage in pattern.findall(diagnostic):
            found.add((vendor.upper(), product.upper(), page.upper(), usage.upper()))
    return [
        {"vendor_id": vendor, "product_id": product, "usage_page": page, "usage": usage}
        for vendor, product, page, usage in sorted(found)
    ]


def _safe_nested(value):
    """Apply the diagnostic redactor to every nested string value."""
    if isinstance(value, str):
        return _safe_diagnostic(value)
    if isinstance(value, dict):
        return {str(key)[:100]: _safe_nested(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_nested(item) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return _safe_diagnostic(value)


def build_support_report(
    settings, snapshots: Iterable, errors=(), source_ids=(), source_health=None,
    database_health=None, runtime_health=None, ui_errors=(), support_request=None,
    performance_metrics=None, ui_diagnostics=None, reader_diagnostics=(), usage_diagnostics=None,
):
    devices = []
    visibility_rows = []
    hidden_tray_ids = set(getattr(settings, "hidden_device_ids", ()) or ())
    show_wired = bool(getattr(settings, "show_wired_devices", True))
    show_offline = bool(getattr(settings, "show_offline_devices", False))
    tray_enabled = bool(getattr(settings, "show_tray", True))
    for snap in snapshots:
        dev = snap.device
        obs = snap.latest_observation
        endpoints = []
        for ep in snap.endpoints:
            endpoints.append({
                "connection_type": ep.connection_type.value,
                "connection_state": ep.connection_state.value,
                "state_evidence": _safe_diagnostic(ep.state_evidence or "")[:240],
                "has_hardware_id": bool(ep.hardware_id),
            })
        wired_only = bool(snap.endpoints) and all(
            ep.connection_type.value in {"usb", "wired"} for ep in snap.endpoints
        )
        transport_allowed = show_wired or not wired_only
        active_or_retained = (
            snap.connection_state.value == "connected"
            or bool(snap.within_display_retention)
            or show_offline
        )
        show_dashboard = not bool(dev.hidden)
        show_in_tray = bool(dev.show_in_tray) and dev.id not in hidden_tray_ids
        dashboard_eligible = show_dashboard and transport_allowed and active_or_retained
        tray_eligible = (
            tray_enabled and show_in_tray and bool(dev.monitoring_enabled)
            and transport_allowed and active_or_retained
        )
        visibility_rows.append({
            "dashboard": show_dashboard,
            "tray": show_in_tray,
            "dashboard_eligible_now": dashboard_eligible,
            "tray_eligible_now": tray_eligible,
        })
        devices.append({
            "display_name": dev.display_name,
            "kind": dev.kind.value,
            "battery_percent": obs.level if obs else None,
            "charging_state": obs.charging_state.value if obs else "unknown",
            "battery_quality": obs.quality.value if obs else "unknown",
            "battery_age_seconds": snap.battery_age_seconds,
            "connection_state": snap.connection_state.value,
            "show_in_dashboard": show_dashboard,
            "show_in_tray": show_in_tray,
            "dashboard_eligible_now": dashboard_eligible,
            "tray_eligible_now": tray_eligible,
            "monitoring_enabled": bool(dev.monitoring_enabled),
            "endpoints": endpoints,
        })
    visibility_summary = {
        "device_count": len(visibility_rows),
        "dashboard_enabled": sum(row["dashboard"] for row in visibility_rows),
        "tray_enabled": sum(row["tray"] for row in visibility_rows),
        "both_enabled": sum(row["dashboard"] and row["tray"] for row in visibility_rows),
        "dashboard_only": sum(row["dashboard"] and not row["tray"] for row in visibility_rows),
        "tray_only": sum(row["tray"] and not row["dashboard"] for row in visibility_rows),
        "neither_enabled": sum(not row["dashboard"] and not row["tray"] for row in visibility_rows),
        "dashboard_eligible_now": sum(row["dashboard_eligible_now"] for row in visibility_rows),
        "tray_eligible_now": sum(row["tray_eligible_now"] for row in visibility_rows),
    }
    from . import __version__
    database = database_health or {"status": "not_collected"}
    # The bundle is intentionally a summary, not a database copy. Keep only the
    # explicitly documented scalar/list fields produced by BatteryDatabase.diagnostics.
    database = json.loads(json.dumps(database, default=str))
    interface_signatures = _extract_hid_interface_signatures(source_health)
    clean_errors = [_safe_diagnostic(e) for e in list(errors)[-50:]]
    clean_ui_errors = [_safe_diagnostic(e) for e in list(ui_errors)[-30:]]
    diagnostic_counts = Counter(
        _safe_diagnostic(item) for item in list(reader_diagnostics or ())[-200:]
        if str(item).strip()
    )
    unique_reader_diagnostics = list(diagnostic_counts.keys())[:50]
    reader_diagnostic_frequency = [
        {"message": message, "occurrences": diagnostic_counts[message]}
        for message in unique_reader_diagnostics
    ]
    try:
        from .startup import startup_entry_present
        startup_present = startup_entry_present()
    except Exception:
        startup_present = None
    return {
        "schema_version": 4,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "application": {"name": "Peripheral Battery Manager", "version": __version__},
        "environment": {"os": platform.system(), "os_release": platform.release(), "os_version": platform.version(), "python": platform.python_version(), "architecture": platform.machine()},
        "configuration": {
            "poll_interval_seconds": settings.poll_interval_seconds,
            "bluetooth_poll_interval_seconds": settings.bluetooth_poll_interval_seconds,
            "system_battery_poll_interval_seconds": 60,
            "stale_retention_minutes": settings.stale_retention_minutes,
            "history_retention_days": settings.history_retention_days,
            "tray_display_mode": settings.tray_display_mode,
            "show_tray": tray_enabled,
            "show_offline_devices": show_offline,
            "show_wired_devices": show_wired,
            "start_with_windows_setting": bool(settings.start_with_windows),
            "system_battery_charge_target_percent": getattr(settings, "system_battery_charge_target_percent", None),
        },
        "startup_diagnostics": {"pbm_run_value_present": startup_present},
        "sources": list(source_ids),
        "source_health": _safe_source_health(source_health),
        "polling_runtime": _safe_nested(runtime_health or {}),
        "performance": _safe_nested(performance_metrics or {"available": False, "reason": "Not sampled."}),
        "hardware_discovery": {
            "unqueried_hid_interface_signatures": interface_signatures,
            "note": "VID/PID and HID usage descriptors only. Unknown interfaces were not queried; no device-instance paths or serial numbers are included.",
        },
        "database_health": database,
        "devices": devices,
        "device_visibility": visibility_summary,
        "reader_errors": clean_errors,
        "ui_errors": clean_ui_errors,
        "ui_diagnostics": _safe_nested(ui_diagnostics or {}),
        # Safe tracker/API flags and last classifier reason only; no Usage
        # intervals, durations, timelines, or detailed input timestamps.
        "usage_tracking": _safe_nested(usage_diagnostics or {}),
        "reader_diagnostics": unique_reader_diagnostics,
        "reader_diagnostic_frequency": reader_diagnostic_frequency,
        "support_request": _safe_nested(support_request or {}),
        "privacy": {
            "hardware_ids_included": False, "interface_signatures_included": bool(interface_signatures),
            "serial_numbers_included": False, "user_paths_included": False,
            "database_included": False, "device_names_included": True,
            "note": "Device display names and battery percentages are included; review them before sharing. Per-device Dashboard/Tray visibility and current eligibility are included. Usage Insights intervals, totals, timelines and detailed input timestamps are never included; only API availability, coarse current-state flags, sample count and a fixed classifier reason are included for troubleshooting. Non-unique USB VID/PID and HID usage descriptors may identify the device model. Device-instance paths, serial numbers and per-device database IDs are not included.",
        },
    }


def _redact_crash_log(value: str) -> str:
    """Keep exception details while removing machine/user-specific absolute paths."""
    text = str(value)[-60000:]
    patterns = (
        r"(?i)[A-Z]:\\(?:[^\\\s<>|\"?*]+\\)*[^\\\s<>|\"?*]+",
        r"\\\\[^\\\s]+\\[^\\\s]+(?:\\[^\\\s]+)*",
        r"/(?:home|Users)/[^/\s]+(?:/[^/\s]+)*",
    )
    for pattern in patterns:
        text = re.sub(pattern, "[local path redacted]", text)
    return text[-60000:]


def write_support_bundle(path: Path, report: dict, *, crash_log: str = "") -> Path:
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean_report = dict(report)
    clean_crash_log = _redact_crash_log(filter_resolved_diagnostic_entries(crash_log)) if crash_log else ""
    clean_report["ui_crash_log_included"] = bool(clean_crash_log.strip())
    payload = json.dumps(clean_report, indent=2, ensure_ascii=False).encode("utf-8")
    readme = (
        "Peripheral Battery Manager support bundle\n\n"
        "This archive contains a sanitized diagnostic snapshot, not the local database.\n"
        "It includes window/page geometry and compact layout state to help diagnose rendering issues; card text itself is not exported here.\n"
        "Reader diagnostics are listed separately from actual reader/database failures.\n"
        "It includes SQLite integrity/count summaries, reader wall/CPU timing, process and Tk-thread CPU/memory samples, and non-unique HID interface signatures.\n"
        "Performance samples are grouped by PBM foreground-active, foreground-idle, visible-background, and hidden/minimized states and by active page. CPU intervals are attributed to the state/page at the end of each interval.\n"
        "Windows process I/O counters report process read/write operations and bytes; these include file/device I/O and are not physical-disk-only measurements. Per-process GPU engine utilization is not sampled.\n"
        "A one-second Tk event-loop delay monitor reports average, p95, peak, and delayed-callback counts by the observed PBM activity state.\n"
        "Per-page build, switch and refresh timings plus selected chart/render operation timings are included, grouped by the PBM activity state when sampled.\n"
        "A bounded UI exception log is included when available; local absolute paths are redacted from that log.\n"
        "Device-instance paths and serial numbers are not included.\n"
        "Device display names and battery percentages may be personal: review support_report.json before sharing.\n"
        "No device settings or firmware commands are issued by report generation.\n"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("support_report.json", payload)
        if clean_crash_log.strip():
            zf.writestr("ui_crash_log.txt", clean_crash_log.encode("utf-8", errors="replace"))
        zf.writestr("README.txt", readme)
    return path
