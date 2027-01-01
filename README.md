# Peripheral Battery Manager

Peripheral Battery Manager (PBM) is a local Windows application that monitors battery levels for supported mice, keyboards, headsets, controllers and the laptop itself. It provides a dashboard, system-tray display, battery history, notifications and optional Usage Insights.

> **Version:** 1.0.9 source candidate. Native Windows installation and real-device validation are still required before this version should be treated as a final release.

## Features

- Reads battery information from supported Windows, Bluetooth and HID interfaces. Unsupported HID interfaces are not probed with experimental commands.
- Shows live battery levels only when a fresh reading is available. Historical values remain identified as historical.
- Displays drain or charging rates and time estimates only when the available readings support them. Unreliable ETAs are withheld.
- Provides battery history, tray icons and configurable low/charging/full notifications.
- Optional, local Usage Insights with three states: **Active**, **Idle** and **Sleep**. Uncertain periods remain uncovered rather than being guessed.

## Usage tracking and privacy

Usage Insights is based primarily on time since the last Windows keyboard or mouse input. Recognized Windows media playback can count as Active, but Windows does not expose every browser or media player through its media-session API. PBM therefore does not claim to detect all playback or human attention. It does not collect keystrokes, pointer coordinates, app names, window titles, URLs, screenshots or audio content.

Battery history, settings and Usage intervals are stored locally in the user's PBM data folder. Usage intervals and totals are not included in support bundles. See [the design notes](docs/ESTIMATION_AND_USAGE.md) for implementation details and references.

## Build and download on GitHub

The repository contains source code and build scripts, not a prebuilt executable. GitHub Actions handles the automated tests and Windows build so a maintainer does not need to build the installer on a personal computer.

On pull requests, pushes to `main`, version-tag pushes and manual workflow runs, GitHub first runs the full test suite on Python 3.13 and 3.14 under Ubuntu/Xvfb. Only after both test jobs pass does a Windows runner build the x64 application, run the builder's frozen-executable smoke check, create the minimal runtime ZIP and write a build manifest and SHA-256 checksum. The workflow uploads those files as the `PBM-Windows-x64-<commit>` artifact. Pull-request artifacts are test candidates only and do not create releases. On a `vX.Y.Z` tag pointing to a commit already on `main`, CI verifies that the tag matches the application version, validates the downloaded artifact and checksum, then creates or updates a **draft GitHub Release**. A maintainer must review and publish that draft manually; CI never publishes a public release automatically.

To download it, open the repository's **Actions** tab, select the successful **PBM regression tests** run for the commit you want, and download the artifact from the run summary. You must be signed in with read access if the repository is private. Workflow artifacts expire after the configured 14-day retention period. Version tags create draft Releases with the installer, manifest and checksum; publish the draft only after Windows installation, device tests and third-party redistribution checks are accepted. GitHub's automatically generated source archive is not the PBM runtime installer.

The generated **Runtime installer ZIP** contains only `PeripheralBatteryManager.exe`, `Install_PBM.bat` and `installer/Install_PBM.ps1`. The build manifest and checksum are separate downloads, not part of the installer. The installed application folder contains `PeripheralBatteryManager.exe`, `Uninstall_PBM.bat` and the hidden supporting `Uninstall_PBM.ps1`. The installed application does not require Python on the target PC.

For maintainers who need to diagnose or reproduce a Windows build locally, install 64-bit CPython 3.13 or 3.14 with Tcl/Tk and run `powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\build\Build_PBM_Windows.ps1` from the repository root. This is optional; the recommended build-and-download path is GitHub Actions.

## Development and tests

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development environment, test commands and Windows release checks. The automated test suite is in `tests/`; Linux CI uses the minimal `build/requirements-test.txt` dependency set and runs on Python 3.13 and 3.14.

## Project files

- `peripheral_battery_manager/` — application code.
- `assets/` — application and device icons used at runtime.
- `build/` and `installer/` — Windows packaging and installation tools.
- `tests/` — automated regression and UI tests.
- `docs/` — focused technical design notes.
- `.github/workflows/` — automated test and Windows build workflow.

## Project status

PBM is designed to remain local, lightweight and conservative: preserving existing settings and battery history, avoiding unverified device protocols, and withholding estimates or Usage classifications when the evidence is insufficient. See [CHANGELOG.md](CHANGELOG.md) for version history.

## Licence

PBM original source code and PBM-created artwork are licensed under the [MIT License](LICENSE). Third-party dependencies retain their own licences; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and the `licenses/` directory.

Version 1.0.9 remains a source candidate. Do not create a release tag or publish a draft until GitHub Actions passes on both supported Python versions and the Windows build, the exact candidate is installed and physically tested on two Windows PCs, normal-use CPU and memory are measured, and redistribution requirements for the frozen executable's third-party components are reviewed.
