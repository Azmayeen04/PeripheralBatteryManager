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

GUI tests need a desktop display. GitHub Actions runs the test suite on Python 3.13 and 3.14 under Xvfb. After both matrix jobs pass on a push to `main` or a manual run, a Windows runner builds the x64 runtime and uploads the ZIP, build manifest and SHA-256 checksum as a workflow artifact.

## Code and testing guidelines

- Keep changes focused. Avoid unrelated UI or architecture redesigns.
- Preserve saved settings, history, device identities, database migrations and installer/uninstaller behavior.
- Never display cached or historical battery values as fresh live readings.
- Do not send experimental battery or feature-report commands to unidentified HID interfaces. New device readers need an identified protocol, safe read-only behavior and regression tests.
- Keep Windows device access and Tk widget operations on their appropriate threads.
- Avoid new runtime dependencies, polling workers or timers unless they are necessary and justified.
- Add or update regression tests for behavior changes. Distinguish automated test results from native Windows validation.

## Building and releasing

The root `Install_PBM.bat` is the optional local build-and-install entry point for Windows 10/11 x64. It uses 64-bit Python 3.13 or 3.14 with Tcl/Tk and creates an isolated build environment under the user's Local AppData folder. The recommended maintainer path is the GitHub Actions Windows build, which uses the same checked-in PowerShell builder after both Python test jobs pass.

Before a release:

1. Update `peripheral_battery_manager.__version__` and `CHANGELOG.md` together.
2. Push the change to `main`; confirm the Python 3.13 and 3.14 test jobs pass.
3. Confirm the dependent Windows x64 build job passes and uploads exactly one runtime ZIP, one build manifest and one SHA-256 checksum.
4. Download the workflow artifact while signed in to GitHub and verify its checksum. Workflow artifacts expire after 14 days, so do not use them as permanent release storage.
5. Test fresh installation, upgrade, settings/history preservation and uninstall on a primary Windows PC.
6. Test the same runtime ZIP on a second Windows PC.
7. Check normal-use CPU and memory over a representative period; do not use Support-page or extended diagnostics as a substitute for normal-use measurements.
8. Complete the third-party review for the exact Python, Tcl/Tk, wheel and native components included in the frozen executable. In particular, verify the LGPL requirements for the bundled `pystray` component. Publish a GitHub Release only after these checks are complete.

GitHub's automatically generated source archive is not the PBM runtime installer. The Actions artifact (and later the attached GitHub Release asset) is the ordinary user's download.

Do not commit generated executables, runtime ZIPs, build manifests, support bundles, databases, private logs, local settings or credentials. Do not claim device compatibility until a real battery source has been verified.
