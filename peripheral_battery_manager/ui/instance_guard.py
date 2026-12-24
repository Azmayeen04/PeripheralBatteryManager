"""Windows single-instance guard and legacy-widget conflict detection."""

from __future__ import annotations

import ctypes


NEW_MUTEX_NAME = "Local\\PeripheralBatteryManager_SingleInstance"
LEGACY_MUTEX_NAME = "Local\\TaskbarBatteryWidget_SingleInstance"
SYNCHRONIZE = 0x00100000
ERROR_ALREADY_EXISTS = 183


class InstanceAlreadyRunning(RuntimeError):
    pass


class WindowsInstanceGuard:
    """Hold a named mutex and refuse overlap with the v3.13 legacy monitor."""

    def __init__(self):
        if __import__("os").name != "nt":
            raise OSError("The instance guard is Windows-only")
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        self._kernel32.CreateMutexW.restype = ctypes.c_void_p
        self._kernel32.OpenMutexW.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_wchar_p]
        self._kernel32.OpenMutexW.restype = ctypes.c_void_p
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel32.CloseHandle.restype = ctypes.c_int

        legacy = self._kernel32.OpenMutexW(SYNCHRONIZE, 0, LEGACY_MUTEX_NAME)
        if legacy:
            self._kernel32.CloseHandle(legacy)
            raise InstanceAlreadyRunning(
                "The v3.13 battery widget is still running. Exit it from its tray menu "
                "before starting Peripheral Battery Manager, to avoid querying the same receivers twice."
            )

        ctypes.set_last_error(0)
        handle = self._kernel32.CreateMutexW(None, 0, NEW_MUTEX_NAME)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error(), "Could not establish the application instance lock")
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self._kernel32.CloseHandle(handle)
            raise InstanceAlreadyRunning("Peripheral Battery Manager is already running.")
        self.handle = handle

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        if handle:
            self._kernel32.CloseHandle(handle)
            self.handle = None
