# Contributing

PBM is a local-first Windows application. Keep changes small, measurable and compatible with existing settings, device identities, battery history and installation behavior.

## Reporting an issue

Include the PBM and Windows versions, the affected device/connection type, reproduction steps and expected versus actual behavior. Do not upload raw support bundles, databases, logs or screenshots containing personal information to public issues. Review and sanitize diagnostics first.

## Development setup

Use 64-bit Python 3.13 or 3.14. On Windows, install CPython with Tcl/Tk. From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r build/requirements-windows.txt
python -m compileall -q .
python -m unittest discover -s tests -v
```

The Windows build dependencies are intentionally separate from the lightweight Linux test environment. Linux tests use mocked hardware readers and do not need PyInstaller, HID development headers or PyWinRT. Install `xvfb`, then run:

```bash
python -m pip install --upgrade pip
python -m pip install -r build/requirements-test.txt
python -m compileall -q .
xvfb-run -a python -X faulthandler -m unittest discover -s tests -v
```

GUI tests need a desktop display. GitHub Actions runs the test suite on Python 3.13 and 3.14 under Xvfb for pull requests, pushes to `main`, version tags and manual runs. After both test jobs pass, a Windows runner builds the x64 runtime, runs the frozen-executable smoke check, and uploads the ZIP, build manifest and SHA-256 checksum. Pull-request artifacts are candidate builds for physical testing; they do not create releases. On version tags, CI validates the artifact and creates or updates a draft GitHub Release; the draft is never published automatically.

## Code and testing guidelines

- Keep changes focused. Avoid unrelated UI or architecture redesigns.
- Preserve saved settings, history, device identities, database migrations and installer/uninstaller behavior.
- Never display cached or historical battery values as fresh live readings.
- Do not send experimental battery or feature-report commands to unidentified HID interfaces. New device readers need an identified protocol, safe read-only behavior and regression tests.
- Keep Windows device access and Tk widget operations on their appropriate threads.
- Avoid new runtime dependencies, polling workers or timers unless they are necessary and justified.
- Add or update regression tests for behavior changes. Distinguish automated test results from native Windows validation.

## Building and releasing

For local Windows build diagnostics, run `powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\build\Build_PBM_Windows.ps1` from the repository root using 64-bit Python 3.13 or 3.14 with Tcl/Tk. The builder creates an isolated environment under the user's Local AppData folder. The recommended maintainer path remains the GitHub Actions Windows build, which uses the same checked-in PowerShell builder after both Python test jobs pass.

Before a release:

1. Update `peripheral_battery_manager.__version__` and `CHANGELOG.md` together. Ensure `build/requirements-windows.txt` remains pinned to the exact dependency set validated for the Windows build.
2. Push the change to `main`; confirm the Python 3.13 and 3.14 test jobs pass.
3. Confirm the dependent Windows x64 build job passes and uploads exactly one runtime ZIP, one build manifest and one SHA-256 checksum.
4. Test fresh installation, upgrade, settings/history preservation and uninstall on a primary Windows PC.
5. Test the same runtime ZIP on a second Windows PC.
6. Check normal-use CPU and memory over a representative period; do not use Support-page or extended diagnostics as a substitute for normal-use measurements.
7. Complete the third-party review for the exact Python, Tcl/Tk, wheel and native components included in the frozen executable. In particular, verify the LGPL requirements for the bundled `pystray` component and the selected HIDAPI licence.
8. After acceptance, create a version tag on a commit already present on `main` and matching the application version, for example `v1.0.9`. GitHub rejects tags from other commits or with a mismatched version, then runs the tests and Windows build again, verifies the manifest and checksum, and creates a draft GitHub Release. Review the draft and its assets before publishing it manually. The draft-release job does not publish releases automatically.

GitHub's automatically generated source archive is not the PBM runtime installer. The Actions artifact (and later the attached GitHub Release asset) is the ordinary user's download.

Do not commit generated executables, runtime ZIPs, build manifests, support bundles, databases, private logs, local settings or credentials. Do not claim device compatibility until a real battery source has been verified.
