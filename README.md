# Peripheral Battery Manager

Peripheral Battery Manager (PBM) is a local Windows application that monitors battery levels for supported mice, keyboards, headsets, controllers and the laptop itself. It provides a dashboard, system-tray display, battery history, notifications and optional Usage Insights.

> **Version:** 1.0.7 source candidate. Native Windows build, installation and real-device validation are still required before this version should be treated as a final release.

## Features

- Reads battery information from supported Windows, Bluetooth and HID interfaces. Unsupported HID interfaces are not probed with experimental commands.
- Shows live battery levels only when a fresh reading is available. Historical values remain identified as historical.
- Displays drain or charging rates and time estimates only when the available readings support them. Unreliable ETAs are withheld.
- Provides battery history, tray icons and configurable low/charging/full notifications.
- Optional, local Usage Insights with three states: **Active**, **Idle** and **Sleep**. Uncertain periods remain uncovered rather than being guessed.

## Usage tracking and privacy

Usage Insights is based primarily on time since the last Windows keyboard or mouse input. Recognized Windows media playback can count as Active, but Windows does not expose every browser or media player through its media-session API. PBM therefore does not claim to detect all playback or human attention. It does not collect keystrokes, pointer coordinates, app names, window titles, URLs, screenshots or audio content.

Battery history, settings and Usage intervals are stored locally in the user's PBM data folder. Usage intervals and totals are not included in support bundles. See [the design notes](docs/ESTIMATION_AND_USAGE.md) for implementation details and references.

## Install or build on Windows

The repository contains source code and build scripts, not a prebuilt executable.

Requirements:

- Windows 10 or 11, 64-bit.
- 64-bit CPython 3.13 or 3.14 with Tcl/Tk.
- Internet access for the first build so the isolated build environment can install its dependencies.

From the repository root, run:

```bat
Install_PBM.bat
```

The script prepares the Windows executable and opens the installer. The resulting runtime ZIP is written under `release/`. The installed application does not require Python to be installed on the target PC.

The release **Source/Build Kit** is a separate, lean source package and does not include the automated tests. The optional **QA Test Suite** archive can be extracted into that package when you want to run the tests. The Windows build creates a **Runtime installer ZIP** containing the application executable and installer files. The installed application folder contains `PeripheralBatteryManager.exe`, `Uninstall_PBM.bat` and the hidden supporting `Uninstall_PBM.ps1`.

## Development and tests

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development environment, test commands and Windows release checks. The automated test suite is in `tests/` and runs in GitHub Actions on Python 3.13 and 3.14.

## Project files

- `peripheral_battery_manager/` — application code.
- `assets/` — application and device icons used at runtime.
- `build/` and `installer/` — Windows packaging and installation tools.
- `tests/` — automated regression and UI tests.
- `docs/` — focused technical design notes.
- `.github/workflows/` — automated test workflow.

## Project status

PBM is designed to remain local, lightweight and conservative: preserving existing settings and battery history, avoiding unverified device protocols, and withholding estimates or Usage classifications when the evidence is insufficient. See [CHANGELOG.md](CHANGELOG.md) for version history.

The repository is private while the maintainer verifies third-party dependency and asset licensing. No project license has been selected yet; do not redistribute this source or make the repository public until that review is complete. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
