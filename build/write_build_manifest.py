#!/usr/bin/env python3
"""Write a privacy-safe inventory of the isolated PBM Windows build environment."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from importlib import metadata
from pathlib import Path
from typing import Any


def _distribution_record(distribution: metadata.Distribution) -> dict[str, Any]:
    package_metadata = distribution.metadata
    project_urls = sorted(package_metadata.get_all("Project-URL") or [])
    license_files = sorted(package_metadata.get_all("License-File") or [])
    license_expression = package_metadata.get("License-Expression")
    legacy_license = package_metadata.get("License")
    return {
        "name": package_metadata.get("Name") or distribution.name,
        "version": distribution.version,
        "license_expression": license_expression or None,
        "license": legacy_license if legacy_license and legacy_license.strip() not in {"", "UNKNOWN"} else None,
        "license_files": license_files,
        "project_urls": project_urls,
    }


def create_manifest(app_version: str, requirements_file: Path) -> dict[str, Any]:
    requirements_bytes = requirements_file.read_bytes()
    packages = [_distribution_record(item) for item in metadata.distributions()]
    packages.sort(key=lambda item: (str(item["name"]).casefold(), str(item["version"])))
    return {
        "manifest_schema": 1,
        "application": "Peripheral Battery Manager",
        "application_version": app_version,
        "build_environment": {
            "os": platform.system(),
            "os_release": platform.release(),
            "os_version": platform.version(),
            "architecture": platform.machine(),
            "python_implementation": platform.python_implementation(),
            "python_version": platform.python_version(),
            "python_bits": 64 if sys.maxsize > 2**32 else 32,
        },
        "requirements": {
            "file": requirements_file.name,
            "sha256": hashlib.sha256(requirements_bytes).hexdigest(),
        },
        "packages": packages,
        "privacy_note": "No host name, account name, user directory or absolute interpreter path is collected.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-version", required=True)
    parser.add_argument("--requirements", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    if not args.requirements.is_file():
        parser.error(f"requirements file not found: {args.requirements}")

    manifest = create_manifest(args.app_version, args.requirements)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Build manifest written: {args.output.name}")
    print(f"Recorded {len(manifest['packages'])} installed distributions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
