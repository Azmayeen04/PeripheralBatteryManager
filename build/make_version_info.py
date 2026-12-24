from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from peripheral_battery_manager import __version__  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate PyInstaller Windows version metadata from PBM's package version."
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", __version__)
    if not match:
        raise SystemExit(f"Unsupported application version: {__version__!r}")
    version = tuple(int(part) for part in match.groups()) + (0,)
    version_tuple = ", ".join(str(part) for part in version)
    content = f'''# Generated from peripheral_battery_manager.__version__; do not edit by hand.
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({version_tuple}),
    prodvers=({version_tuple}),
    mask=0x3F,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0),
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Peripheral Battery Manager'),
          StringStruct('FileDescription', 'Peripheral Battery Manager'),
          StringStruct('FileVersion', '{__version__}'),
          StringStruct('InternalName', 'PeripheralBatteryManager'),
          StringStruct('OriginalFilename', 'PeripheralBatteryManager.exe'),
          StringStruct('ProductName', 'Peripheral Battery Manager'),
          StringStruct('ProductVersion', '{__version__}'),
        ],
      ),
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])]),
  ],
)
'''
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(content, encoding="utf-8")
    print(f"Windows executable metadata generated for PBM {__version__}: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
