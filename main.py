"""Peripheral Battery Manager entry point."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from peripheral_battery_manager import __version__
from peripheral_battery_manager.config import load_settings, remap_device_references, save_settings
from peripheral_battery_manager.models import ConnectionState, ConnectionType
from peripheral_battery_manager.storage import BatteryDatabase


def _default_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "PeripheralBatteryManager"
    return Path.home() / "AppData" / "Local" / "PeripheralBatteryManager"


def _show_in_scan_listing(snapshot) -> bool:
    if snapshot.within_display_retention:
        return True
    return any(
        endpoint.connection_type == ConnectionType.WIRELESS_2_4_GHZ
        and endpoint.state_evidence.startswith("Receiver interface is present")
        for endpoint in snapshot.endpoints
    )


def _format_snapshot(snapshot, show_expired_last_value: bool = False) -> str:
    """Format a scan result without presenting an expired value as usable battery data.

    A receiver can remain physically present after its peripheral stops responding.
    Such a receiver is still listed for diagnostics, but by default a cached reading
    older than the configured display-retention window is suppressed. Users who
    explicitly enable offline-device display may opt to see that historical value.
    """
    device = snapshot.device
    observation = snapshot.latest_observation
    expired_outside_retention = (
        snapshot.is_battery_stale
        and not snapshot.within_display_retention
        and not show_expired_last_value
    )
    if expired_outside_retention:
        battery = "battery not available (last value expired)"
    elif observation is None or observation.level is None:
        battery = "battery not available"
    else:
        battery = f"{observation.level}%"
        if snapshot.is_battery_stale:
            battery += " (last known)"
        if observation.charging_state.value == "charging" and not snapshot.is_battery_stale:
            battery += " (charging)"
        elif observation.charging_state.value == "full" and not snapshot.is_battery_stale:
            battery += " (full)"
    age = (
        "unknown age" if snapshot.battery_age_seconds is None
        else f"last reading {int(snapshot.battery_age_seconds)}s ago"
    )
    return (
        f"{device.display_name}: {battery} | {snapshot.connection_state.value} | {age}"
        f" | {snapshot.connection_evidence}"
    )


def run_scan_once(settings, database: BatteryDatabase) -> int:
    if os.name != "nt":
        print("--scan-once requires Windows 10/11.", file=sys.stderr)
        return 2
    from peripheral_battery_manager.services.windows_factory import create_windows_polling_service

    service = create_windows_polling_service(settings, database)
    try:
        errors = service.scan_once()
        snapshots = tuple(
            snapshot for snapshot in service.snapshots(include_hidden=True)
            if _show_in_scan_listing(snapshot)
        )
        print(f"Peripheral Battery Manager v{__version__} — one-shot read-only scan")
        if not snapshots:
            print("No supported device endpoints detected.")
        for snapshot in snapshots:
            print(_format_snapshot(snapshot, show_expired_last_value=settings.show_offline_devices))
        if errors:
            print("\nDiagnostics:")
            for error in errors:
                print("-", error)
        print("\nNo tray UI or startup registration was changed.")
        return 0
    finally:
        service.close()


def run_desktop(settings, settings_path: Path, database: BatteryDatabase) -> int:
    if os.name != "nt":
        print("The desktop tray application requires Windows 10/11.", file=sys.stderr)
        return 2
    from peripheral_battery_manager.services.windows_factory import create_windows_polling_service
    from peripheral_battery_manager.ui.instance_guard import InstanceAlreadyRunning, WindowsInstanceGuard
    from peripheral_battery_manager.ui.tray_app import run_tray_application

    try:
        instance_guard = WindowsInstanceGuard()
    except InstanceAlreadyRunning as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Could not establish the application instance lock: {exc}", file=sys.stderr)
        return 2

    service = None
    try:
        service = create_windows_polling_service(settings, database)
        run_tray_application(settings, settings_path, service, database)
        return 0
    except RuntimeError as exc:
        if service is not None:
            service.close()
        print(str(exc), file=sys.stderr)
        return 2
    except Exception:
        if service is not None:
            service.close()
        raise
    finally:
        instance_guard.close()


def main() -> int:
    # PyInstaller --windowed leaves stdout/stderr unset. Keep CLI maintenance
    # modes safe and silent in a frozen GUI build instead of raising when a
    # diagnostic print targets a missing console stream.
    if getattr(sys, "frozen", False):
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
    parser = argparse.ArgumentParser(description="Local Windows battery monitoring for supported peripherals")
    parser.add_argument("--data-dir", type=Path, default=_default_data_dir())
    parser.add_argument("--check", action="store_true", help="Initialize local settings/database and exit; no hardware access")
    parser.add_argument("--scan-once", action="store_true", help="Run one read-only scan of integrated Windows sources")
    parser.add_argument("--support-wizard", action="store_true", help="Run a guided read-only device diagnostic and create a support bundle")
    parser.add_argument("--support-report", type=Path, help="Write a sanitized support ZIP to this path (performs one read-only scan)")
    parser.add_argument("--version", action="version", version=f"Peripheral Battery Manager {__version__}")
    args = parser.parse_args()

    args.data_dir.mkdir(parents=True, exist_ok=True)
    settings_path = args.data_dir / "settings.json"
    settings, warnings = load_settings(settings_path)
    database = BatteryDatabase(args.data_dir / "battery_history.db")
    # One-time, transactional cleanup of previously duplicated alias/AVRCP cards.
    # The migration keeps historical samples, endpoints, events and notification logs.
    try:
        device_id_aliases = database.merge_known_device_aliases()
        if remap_device_references(settings, device_id_aliases):
            settings_backup = settings_path.with_name("settings.pre-v0_4_2-identity-merge.json")
            if settings_path.exists() and not settings_backup.exists():
                shutil.copy2(settings_path, settings_backup)
            save_settings(settings_path, settings)
    except Exception:
        database.close()
        raise
    try:
        if args.support_wizard or args.support_report:
            if os.name != "nt":
                print("Support diagnostics require Windows 10/11.", file=sys.stderr)
                return 2
            from peripheral_battery_manager.services.windows_factory import create_windows_polling_service
            from peripheral_battery_manager.support import build_support_report, write_support_bundle
            service = create_windows_polling_service(settings, database)
            try:
                print(f"Peripheral Battery Manager v{__version__} — read-only support wizard")
                support_request = {}
                if args.support_wizard:
                    print("Step 1/3: Tell us which peripheral needs support (press Enter to skip).")
                    try:
                        support_request["device_model"] = input("Device brand/model: ").strip()[:120]
                        support_request["connection_type"] = input("Connection (Bluetooth / 2.4G receiver / USB / other): ").strip()[:60]
                        support_request["symptom"] = input("What is not working? ").strip()[:500]
                    except (EOFError, KeyboardInterrupt):
                        print("Input skipped; continuing with an automatic diagnostic.")
                print("Step 2/3: Checking integrated Windows battery sources (read-only)...")
                errors = service.scan_once()
                print("Step 3/3: Summarizing detected devices and reader responses...")
                report = build_support_report(
                    settings, service.snapshots(include_hidden=True), errors,
                    service.source_ids, service.source_health,
                    database_health=database.diagnostics(),
                    runtime_health=service.runtime_diagnostics(),
                    support_request=support_request,
                    reader_diagnostics=service.diagnostics,
                )
                output = args.support_report or (args.data_dir / "support_bundle.zip")
                write_support_bundle(output, report)
                print(f"Diagnostic bundle created: {output}")
                print(f"Devices summarized: {len(report['devices'])}; reader errors: {len(errors)}; reader diagnostics: {len(service.diagnostics)}")
                print("Review support_report.json inside the ZIP before sharing; device display names are included.")
                print("No device settings, firmware, tray startup, or Windows startup registration was changed.")
                return 0
            finally:
                service.close()
        if args.scan_once:
            return run_scan_once(settings, database)
        if not args.check:
            return run_desktop(settings, settings_path, database)

        print(f"Peripheral Battery Manager v{__version__}")
        print(f"Data directory: {args.data_dir}")
        print(f"Stale-device display retention: {settings.stale_retention_minutes} minute(s)")
        print(
            "History retention: "
            + ("permanent" if settings.history_retention_days is None else f"{settings.history_retention_days} day(s)")
        )
        print(f"Tray presentation modes: individual and combined (selected: {settings.tray_display_mode})")
        for warning in warnings:
            print(f"Warning: {warning}")
        print("Local foundation initialized successfully. No hardware was queried.")
        return 0
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
