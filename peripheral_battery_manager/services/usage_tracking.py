"""Private, local laptop-use tracking using Windows input, media and power state.

Only coarse state intervals are stored. No key content, pointer coordinates,
media metadata, app identity, website data, or screenshots are collected.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Optional


class _WindowsPowerEventMonitor:
    """Event-driven display/suspend monitor using documented Windows broadcasts."""

    WM_POWERBROADCAST = 0x0218
    WM_WTSSESSION_CHANGE = 0x02B1
    WM_DESTROY = 0x0002
    PBT_APMSUSPEND = 0x0004
    PBT_APMRESUMEAUTOMATIC = 0x0012
    PBT_APMRESUMESUSPEND = 0x0007
    PBT_POWERSETTINGCHANGE = 0x8013
    WTS_SESSION_LOCK = 0x7
    WTS_SESSION_UNLOCK = 0x8
    NOTIFY_FOR_THIS_SESSION = 0
    DEVICE_NOTIFY_WINDOW_HANDLE = 0
    HWND_MESSAGE = ctypes.c_void_p(-3)
    DISPLAY_STATE_GUID = uuid.UUID("2B84C20E-AD23-4DDF-93DB-05FFBD7EFCA5")  # GUID_SESSION_DISPLAY_STATUS

    def __init__(self, on_display: Callable[[str], None], on_sleep_start: Callable[[datetime], None],
                 on_sleep_end: Callable[[datetime], None],
                 on_session_lock: Callable[[bool], None]) -> None:
        self.on_display = on_display
        self.on_sleep_start = on_sleep_start
        self.on_sleep_end = on_sleep_end
        self.on_session_lock = on_session_lock
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._stop_requested = False
        self.available = False
        self.session_notifications_available = False
        self._error: Optional[str] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_requested = False
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run, name="PBM-Windows-Power-Events", daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=1.5)

    def stop(self, *, wait: bool = True) -> None:
        self._stop_requested = True
        thread_id = self._thread_id
        if thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(thread_id, 0x0012, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if wait and thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        if thread is None or not thread.is_alive():
            self._thread = None
            self._thread_id = None
            self.available = False

    def _run(self) -> None:
        user32 = None
        notification = None
        try:
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
                ]

            class WNDCLASSW(ctypes.Structure):
                pass

            WNDPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            )
            WNDCLASSW._fields_ = [
                ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", ctypes.c_void_p),
                ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
            ]

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = ctypes.c_int
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.RegisterPowerSettingNotification.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), wintypes.DWORD]
            user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
            user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
            user32.UnregisterPowerSettingNotification.restype = wintypes.BOOL
            wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
            wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
            wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
            wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            kernel32.GetCurrentThreadId.argtypes = []
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            self._thread_id = int(kernel32.GetCurrentThreadId())
            class_name = f"PBMUsagePowerWindow_{uuid.uuid4().hex}"
            display_guid = GUID()
            ctypes.memmove(ctypes.byref(display_guid), self.DISPLAY_STATE_GUID.bytes_le, 16)

            def wndproc(hwnd, message, wparam, lparam):
                try:
                    if message == self.WM_POWERBROADCAST:
                        if int(wparam) == self.PBT_APMSUSPEND:
                            self.on_sleep_start(datetime.now(timezone.utc))
                            return 1
                        if int(wparam) in (self.PBT_APMRESUMEAUTOMATIC, self.PBT_APMRESUMESUSPEND):
                            self.on_sleep_end(datetime.now(timezone.utc))
                            return 1
                        if int(wparam) == self.PBT_POWERSETTINGCHANGE and lparam:
                            # POWERBROADCAST_SETTING is GUID (16 bytes), DWORD
                            # DataLength, then the payload. The display state is a DWORD.
                            address = int(lparam)
                            raw_guid = ctypes.string_at(address, 16)
                            if raw_guid == self.DISPLAY_STATE_GUID.bytes_le:
                                data_length = ctypes.c_uint32.from_address(address + 16).value
                                if data_length >= 4:
                                    state = ctypes.c_uint32.from_address(address + 20).value
                                    if state == 0:
                                        self.on_display("off")
                                    elif state in (1, 2):
                                        self.on_display("on")
                            return 1
                        return 1
                    if message == self.WM_WTSSESSION_CHANGE:
                        if int(wparam) == self.WTS_SESSION_LOCK:
                            self.on_session_lock(True)
                        elif int(wparam) == self.WTS_SESSION_UNLOCK:
                            self.on_session_lock(False)
                        return 0
                    if message == self.WM_DESTROY:
                        return 0
                except Exception:
                    # A power callback must never escape through the native WndProc.
                    return 1
                return user32.DefWindowProcW(hwnd, message, wparam, lparam)

            callback = WNDPROC(wndproc)
            window_class = WNDCLASSW()
            window_class.lpfnWndProc = callback
            window_class.hInstance = kernel32.GetModuleHandleW(None)
            window_class.lpszClassName = class_name
            atom = user32.RegisterClassW(ctypes.byref(window_class))
            if not atom:
                raise ctypes.WinError(ctypes.get_last_error())
            hwnd = user32.CreateWindowExW(
                0, class_name, class_name, 0, 0, 0, 0, 0,
                self.HWND_MESSAGE, None, window_class.hInstance, None,
            )
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            notification = user32.RegisterPowerSettingNotification(
                hwnd, ctypes.byref(display_guid), self.DEVICE_NOTIFY_WINDOW_HANDLE,
            )
            self.available = bool(notification)
            try:
                self.session_notifications_available = bool(
                    wtsapi32.WTSRegisterSessionNotification(hwnd, self.NOTIFY_FOR_THIS_SESSION)
                )
            except Exception:
                # Power/display notifications remain useful if WTS lock events
                # are unavailable on a particular Windows configuration.
                self.session_notifications_available = False
            self._ready.set()
            message = wintypes.MSG()
            while not self._stop_requested:
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
            if notification:
                user32.UnregisterPowerSettingNotification(notification)
            if self.session_notifications_available:
                try:
                    wtsapi32.WTSUnRegisterSessionNotification(hwnd)
                except Exception:
                    pass
            user32.DestroyWindow(hwnd)
        except Exception as exc:
            self._error = type(exc).__name__
            self.available = False
            self.session_notifications_available = False
            self._ready.set()
        finally:
            self._thread_id = None
            self.available = False
            self.session_notifications_available = False


class UsageTracker:
    """Samples coarse local usage states; missing observations remain uncounted."""

    SAMPLE_GAP_LIMIT_SECONDS = 45.0
    MEDIA_POLL_SECONDS = 10.0
    MEDIA_RETRY_SECONDS = 30.0
    MEDIA_REQUEST_TIMEOUT_SECONDS = 5.0

    def __init__(self, database, settings) -> None:
        self.database = database
        self.settings = settings
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._media_thread: Optional[threading.Thread] = None
        self._media_playing = False
        self._media_available = False
        self._media_checked = False
        self._media_error: Optional[str] = None
        self._last_sample_at: Optional[datetime] = None
        self._sleep_started_at: Optional[datetime] = None
        self._display_state: Optional[str] = None
        self._session_locked_state: Optional[bool] = None
        self._last_input_available = False
        self._last_input_recent = False
        self._last_session_lock_available = False
        self._last_sample_state: Optional[str] = None
        self._last_sample_reason = "not_sampled_yet"
        self._sample_count = 0
        self._closed = False
        self._win32 = None
        self._power_monitor: Optional[_WindowsPowerEventMonitor] = None
        if os.name == "nt":
            try:
                from ctypes import wintypes
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

                class LASTINPUTINFO(ctypes.Structure):
                    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

                user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
                user32.GetLastInputInfo.restype = wintypes.BOOL
                # GetLastInputInfo returns a 32-bit tick value. Use GetTickCount64
                # and compare its low 32 bits, matching the robust Windows AFK
                # approach used by ActivityWatch; this avoids uptime rollover bugs.
                kernel32.GetTickCount64.argtypes = []
                kernel32.GetTickCount64.restype = ctypes.c_ulonglong
                user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                user32.OpenInputDesktop.restype = wintypes.HANDLE
                user32.GetUserObjectInformationW.argtypes = [
                    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD),
                ]
                user32.GetUserObjectInformationW.restype = wintypes.BOOL
                user32.CloseDesktop.argtypes = [wintypes.HANDLE]
                user32.CloseDesktop.restype = wintypes.BOOL
                self._win32 = (ctypes, user32, kernel32, LASTINPUTINFO)
                self._power_monitor = _WindowsPowerEventMonitor(
                    self._on_display_state, self._on_sleep_start, self._on_sleep_end,
                    self._on_session_lock_state,
                )
            except Exception:
                self._win32 = None
                self._power_monitor = None

    @staticmethod
    async def _read_media_playback() -> tuple[bool, bool]:
        """Compatibility helper used by tests; reads playback status, never metadata."""
        try:
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager,
                GlobalSystemMediaTransportControlsSessionPlaybackStatus,
            )
            manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()
            return UsageTracker._sessions_playing(
                manager.get_sessions(), GlobalSystemMediaTransportControlsSessionPlaybackStatus,
            ), True
        except Exception:
            return False, False

    @staticmethod
    def _sessions_playing(sessions, playback_status_type) -> bool:
        playing_value = playback_status_type.PLAYING
        for session in sessions:
            try:
                status = session.get_playback_info().playback_status
                status_text = str(status).casefold()
                status_value = getattr(status, "value", status)
                try:
                    numeric_playing = int(status_value) == 4
                except (TypeError, ValueError):
                    numeric_playing = False
                if status == playing_value or numeric_playing or "playing" in status_text:
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _safe_media_error(exc: BaseException) -> str:
        """Return a support-safe reason without paths, titles or media metadata."""
        if isinstance(exc, ModuleNotFoundError):
            missing = str(getattr(exc, "name", "") or "WinRT media module")[:100]
            return f"module unavailable: {missing}"
        return type(exc).__name__

    def _set_media_status(
        self, playing: bool, available: bool, error: Optional[BaseException] = None,
    ) -> None:
        with self._lock:
            self._media_playing = bool(playing)
            self._media_available = bool(available)
            self._media_checked = True
            if error is not None:
                self._media_error = self._safe_media_error(error)
            elif available:
                # Clear a prior failure only after a real successful API check.
                self._media_error = None

    async def _media_worker_async(self) -> None:
        """Keep one WinRT loop/manager and sample Usage off the Tk thread."""
        manager = None
        retry_at = 0.0
        while not self._stop_event.is_set():
            if self._power_monitor is not None:
                self._power_monitor.start()
            delay = self.MEDIA_POLL_SECONDS
            try:
                if manager is None and time.monotonic() >= retry_at:
                    from winrt.windows.media.control import (
                        GlobalSystemMediaTransportControlsSessionManager,
                        GlobalSystemMediaTransportControlsSessionPlaybackStatus,
                    )
                    # A stalled WinRT activation must not block input/idle
                    # classification indefinitely. SMTC is only a positive
                    # playback signal; a missing result does not block the
                    # input-based Active/Idle classifier.
                    manager = await asyncio.wait_for(
                        GlobalSystemMediaTransportControlsSessionManager.request_async(),
                        timeout=self.MEDIA_REQUEST_TIMEOUT_SECONDS,
                    )
                    status_type = GlobalSystemMediaTransportControlsSessionPlaybackStatus
                if manager is None:
                    self._set_media_status(False, False)
                else:
                    sessions = manager.get_sessions()
                    playing = self._sessions_playing(sessions, status_type)
                    self._set_media_status(playing, True)
            except Exception as exc:
                manager = None
                retry_at = time.monotonic() + self.MEDIA_RETRY_SECONDS
                self._set_media_status(False, False, error=exc)
            # Sampling the Windows input/lock/display state and SQLite interval
            # occurs on this worker, not in the UI's 10-second refresh callback.
            self.sample()
            for _ in range(max(1, int(delay))):
                if self._stop_event.is_set():
                    return
                await asyncio.sleep(1.0)

    def _media_worker(self) -> None:
        try:
            asyncio.run(self._media_worker_async())
        except Exception as exc:
            self._set_media_status(False, False, error=exc)

    def start(self) -> None:
        if self._closed or self._win32 is None:
            return
        if not bool(getattr(self.settings, "usage_tracking_enabled", True)):
            self._stop_monitors(wait=False)
            self.stop_recording()
            return
        with self._lock:
            if self._media_thread is not None and self._media_thread.is_alive():
                return
            self._stop_event.clear()
            self._media_playing = False
            self._media_available = False
            self._media_checked = False
            self._media_error = None
            self._media_thread = threading.Thread(
                target=self._media_worker, name="PBM-Media-Playback-Monitor", daemon=True,
            )
            self._media_thread.start()

    def ensure_running(self) -> None:
        """Lightweight settings check; safe to call from the UI refresh loop."""
        if not self._closed:
            self.start()

    @staticmethod
    def _input_idle_seconds(current_tick64: int, last_input_tick32: int) -> Optional[float]:
        """Compute a modular DWORD delta, rejecting ambiguous future timestamps.

        GetLastInputInfo can report a timestamp that is not monotonic. If modular
        subtraction produces more than half the DWORD range, the result is
        ambiguous: it may represent a timestamp slightly ahead of the current
        tick rather than weeks of inactivity. Return unknown and leave a coverage
        gap instead of incorrectly classifying that period as Idle.
        """
        current_tick32 = int(current_tick64) & 0xFFFFFFFF
        elapsed_ms = (current_tick32 - int(last_input_tick32)) & 0xFFFFFFFF
        if elapsed_ms >= 0x80000000:
            return None
        return elapsed_ms / 1000.0

    def _last_input_age_seconds(self) -> Optional[float]:
        if self._win32 is None:
            return None
        try:
            ctypes_module, user32, kernel32, last_input_type = self._win32
            info = last_input_type()
            info.cbSize = ctypes_module.sizeof(last_input_type)
            if not user32.GetLastInputInfo(ctypes_module.byref(info)):
                return None
            current_tick64 = int(kernel32.GetTickCount64())
            return self._input_idle_seconds(current_tick64, int(info.dwTime))
        except Exception:
            return None

    def _session_locked(self) -> Optional[bool]:
        """Return lock state from the active input desktop, or None if unavailable."""
        if self._win32 is None:
            return None
        ctypes_module, user32, _kernel32, _last_input_type = self._win32
        # OpenInputDesktop fails rather than guessing when the current process
        # cannot inspect the active interactive desktop.
        desktop = user32.OpenInputDesktop(0, False, 0x0001)
        if not desktop:
            return None
        try:
            needed = ctypes_module.c_uint32(0)
            user32.GetUserObjectInformationW(desktop, 2, None, 0, ctypes_module.byref(needed))
            if needed.value <= 0 or needed.value > 4096:
                return None
            buffer = ctypes_module.create_unicode_buffer(max(2, needed.value // ctypes_module.sizeof(ctypes_module.c_wchar)))
            if not user32.GetUserObjectInformationW(
                desktop, 2, ctypes_module.byref(buffer), needed.value, ctypes_module.byref(needed),
            ):
                return None
            name = buffer.value.casefold()
            locked = name != "default"
            with self._lock:
                self._session_locked_state = locked
            return locked
        finally:
            user32.CloseDesktop(desktop)

    def _on_session_lock_state(self, locked: bool) -> None:
        """Receive authoritative lock/unlock notifications for this session."""
        with self._lock:
            self._session_locked_state = bool(locked)

    def _resolve_session_locked(self) -> Optional[bool]:
        """Prefer a fresh input-desktop query, then use WTS event state."""
        try:
            queried = self._session_locked()
        except Exception:
            queried = None
        if queried is not None:
            with self._lock:
                self._last_session_lock_available = True
            return queried
        wts_available = bool(
            self._power_monitor is not None
            and self._power_monitor.session_notifications_available
        )
        with self._lock:
            # A cached lock state is trustworthy only while Windows has an
            # active WTS notification subscription to keep it current.
            cached = self._session_locked_state if wts_available else None
            self._last_session_lock_available = cached is not None
            return cached

    def _set_sample_result(self, state: Optional[str], reason: str, current: datetime) -> None:
        with self._lock:
            self._last_sample_state = state
            self._last_sample_reason = reason
            self._last_sample_at = current
            if state is not None:
                self._sample_count += 1

    def _on_display_state(self, state: str) -> None:
        if state in {"on", "off"}:
            with self._lock:
                self._display_state = state
    
    def _on_sleep_start(self, observed_at: datetime) -> None:
        # Serialize the power transition with the worker's state write so a
        # sample cannot overlap the event-bounded Sleep interval.
        with self._lock:
            self._sleep_started_at = observed_at
            try:
                self.database.close_usage_segment()
            except Exception:
                pass

    def _on_sleep_end(self, observed_at: datetime) -> None:
        with self._lock:
            started_at = self._sleep_started_at
            self._sleep_started_at = None
            # Do not assume the display is on after resume. Keep the display
            # signal unknown until Windows broadcasts a state or input occurs.
            self._display_state = None
            if started_at is not None and observed_at > started_at:
                try:
                    self.database.record_usage_interval("sleep", started_at, observed_at)
                except Exception:
                    pass

    def _stop_monitors(self, *, wait: bool = True) -> None:
        self._stop_event.set()
        thread = self._media_thread
        if wait and thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.25)
        if thread is None or not thread.is_alive():
            self._media_thread = None
        if self._power_monitor is not None:
            self._power_monitor.stop(wait=wait)
        with self._lock:
            self._media_playing = False
            self._media_available = False
            self._media_checked = False
            self._media_error = None

    def sample(self, now: Optional[datetime] = None) -> Optional[str]:
        """Record only Active, Idle or event-confirmed Sleep.

        Input inactivity is the primary signal. A positive Windows media-session
        result may extend Active time, but an empty/unavailable SMTC session list
        is never treated as proof of playback absence and never blocks Idle.
        Lock and screen-off are Idle conditions, not separate Usage categories.
        """
        if self._closed or self._win32 is None:
            return None
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("Usage timestamps must be timezone-aware")
        if not bool(getattr(self.settings, "usage_tracking_enabled", True)):
            self._stop_monitors(wait=False)
            self.stop_recording()
            self._set_sample_result(None, "tracking_disabled", current)
            return None
        if threading.current_thread() is not self._media_thread:
            self.start()

        age = self._last_input_age_seconds()
        idle_minutes = int(getattr(self.settings, "usage_idle_minutes", 5) or 5)
        recent_input = age is not None and age < idle_minutes * 60.0
        with self._lock:
            self._last_input_available = age is not None
            self._last_input_recent = recent_input
            # Power callbacks and sample writes share this lock so a sample cannot
            # overlap an event-bounded Sleep interval.
            if self._sleep_started_at is not None:
                self._last_sample_state = "sleep"
                self._last_sample_reason = "suspend_event_active"
                self._last_sample_at = current
                return None
            media_playing = self._media_playing
            media_checked = self._media_checked
            media_available = self._media_available
            display_state = self._display_state

        # If the primary input clock cannot be queried, do not extend the previous
        # interval or guess. Close it at its last confirmed sample and leave a gap.
        if age is None:
            self.stop_recording()
            self._set_sample_result(None, "input_timestamp_unavailable", current)
            return None

        locked = self._resolve_session_locked()
        if locked is True or display_state == "off":
            state = "idle"
            reason = "locked_or_display_off"
        elif recent_input:
            state = "active"
            reason = "recent_input"
            with self._lock:
                self._display_state = "on"
        elif (
            media_checked and media_available and media_playing
            and locked is False and display_state != "off"
        ):
            # Positive SMTC playback is useful evidence (e.g. supported media
            # players). A missing session is not evidence that playback is absent.
            state = "active"
            reason = "recognized_media_playback"
        else:
            # Idle is intentionally simple: awake, no recent input, and no
            # independently confirmed active signal. Media API readiness is not
            # required for the ordinary five-minute inactivity classifier.
            state = "idle"
            reason = "input_idle_threshold_reached"
            if display_state is None:
                with self._lock:
                    self._display_state = "on"

        try:
            self.database.record_usage_state(
                state, current, gap_limit_seconds=self.SAMPLE_GAP_LIMIT_SECONDS,
            )
        except Exception as exc:
            self.stop_recording()
            self._set_sample_result(None, f"database_write_failed:{type(exc).__name__}", current)
            return None
        self._set_sample_result(state, reason, current)
        return state

    def stop_recording(self) -> None:
        """Close at the last confirmed sample, not at an unobserved later time."""
        try:
            self.database.close_usage_segment()
        except Exception:
            pass

    def diagnostics(self) -> dict:
        """Expose monitor availability only; never include usage intervals or totals."""
        with self._lock:
            return {
                "enabled": bool(getattr(self.settings, "usage_tracking_enabled", True)),
                "windows_input_available": self._win32 is not None,
                "media_api_checked": self._media_checked,
                "media_api_available": self._media_available if self._media_checked else None,
                "media_api_error": self._media_error if self._media_checked else None,
                "media_playing": self._media_playing if self._media_checked and self._media_available else None,
                "power_notifications_available": (
                    self._power_monitor.available if self._power_monitor is not None else False
                ),
                "session_notifications_available": (
                    self._power_monitor.session_notifications_available
                    if self._power_monitor is not None else False
                ),
                "input_timestamp_available": self._last_input_available,
                "recent_input": self._last_input_recent if self._last_input_available else None,
                "session_lock_state_available": self._last_session_lock_available,
                "session_locked": self._session_locked_state if self._last_session_lock_available else None,
                "display_state": self._display_state,
                "sleep_active": self._sleep_started_at is not None,
                "last_sample_state": self._last_sample_state,
                "last_sample_reason": self._last_sample_reason,
                "sample_count": self._sample_count,
            }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_monitors()
        self.stop_recording()
