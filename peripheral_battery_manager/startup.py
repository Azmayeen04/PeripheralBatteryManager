"""Opt-in, per-user Windows startup registration.

Only the application's own Run value is created or removed. No elevation,
services, scheduled tasks, or machine-wide registry locations are used.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "PeripheralBatteryManager"


def build_startup_command(
    script_path: Optional[os.PathLike[str] | str] = None,
    python_executable: Optional[os.PathLike[str] | str] = None,
) -> str:
    """Build a correctly quoted Windows Run command, preferring pythonw.exe."""
    executable = Path(python_executable or sys.executable).expanduser().resolve()
    # In a PyInstaller build the executable is the application; passing it a
    # second time as a script argument would make Windows startup fail.
    if getattr(sys, "frozen", False) and python_executable is None:
        return subprocess.list2cmdline([str(executable)])
    script = Path(script_path or sys.argv[0]).expanduser().resolve()
    if executable.name.casefold() == "python.exe":
        windowless = executable.with_name("pythonw.exe")
        if windowless.is_file():
            executable = windowless
    return subprocess.list2cmdline([str(executable), str(script)])


def set_startup_enabled(
    enabled: bool,
    *,
    script_path: Optional[os.PathLike[str] | str] = None,
    python_executable: Optional[os.PathLike[str] | str] = None,
) -> None:
    """Enable or disable startup for the current Windows user only."""
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    if os.name != "nt":
        raise OSError("Automatic startup registration is available only on Windows")
    if enabled and script_path is None:
        # The entry point is main.py at the project root. sys.argv[0] is more
        # reliable than the current working directory for editable installs.
        script_path = Path(sys.argv[0]).resolve()
    import winreg  # Windows-only standard library module

    access = winreg.KEY_SET_VALUE | getattr(winreg, "KEY_WOW64_64KEY", 0)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
        if enabled:
            command = build_startup_command(script_path, python_executable)
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def startup_command_for_current_app() -> str:
    """Return the command that will be registered for the current main.py."""
    return build_startup_command(Path(sys.argv[0]).resolve())


def startup_entry_present() -> bool | None:
    """Return whether PBM's own Run value exists; never expose its command line."""
    if os.name != "nt":
        return None
    import winreg
    access = winreg.KEY_QUERY_VALUE | getattr(winreg, "KEY_WOW64_64KEY", 0)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
            winreg.QueryValueEx(key, RUN_VALUE)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return None
