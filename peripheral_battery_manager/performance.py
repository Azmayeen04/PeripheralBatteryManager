"""Low-overhead process and activity-aware resource diagnostics for PBM."""
from __future__ import annotations

import ctypes
import os
import time
from datetime import datetime, timezone
from collections import deque
from ctypes import wintypes


class _FILETIME(ctypes.Structure):
    _fields_ = (("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD))


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    )


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = (
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    )


def _filetime_value(value: _FILETIME) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def _percentile(values, percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    index = max(0, min(len(ordered) - 1, int(round((len(ordered) - 1) * percentile))))
    return round(ordered[index], 2)


def summarize_event_loop_samples(samples) -> dict:
    """Summarize (activity_state, delay_ms) samples without external packages."""
    rows = tuple(samples)
    delays = [max(0.0, float(delay)) for _state, delay in rows]

    def summarize(values):
        if not values:
            return {
                "samples": 0, "average_delay_ms": None, "p95_delay_ms": None,
                "peak_delay_ms": None, "over_50ms": 0, "over_100ms": 0,
                "over_250ms": 0,
            }
        return {
            "samples": len(values),
            "average_delay_ms": round(sum(values) / len(values), 2),
            "p95_delay_ms": _percentile(values, 0.95),
            "peak_delay_ms": round(max(values), 2),
            "over_50ms": sum(value > 50 for value in values),
            "over_100ms": sum(value > 100 for value in values),
            "over_250ms": sum(value > 250 for value in values),
        }

    by_state = {}
    for state in sorted({state for state, _delay in rows}):
        by_state[state] = summarize([
            max(0.0, float(delay)) for sample_state, delay in rows if sample_state == state
        ])
    return {"overall": summarize(delays), "by_activity_state": by_state}


class ProcessPerformanceSampler:
    """Sample process resources and attribute intervals to observed UI activity.

    Called from PBM's existing maintenance tick; it creates no worker thread.
    CPU percentages represent percent of one logical core. A process CPU interval
    is attributed to the app state observed at the end of that interval. Because
    sampling is periodic, short state changes between samples are approximate.
    """

    # Process counters are sampled at roughly ten-second intervals by the
    # existing maintenance tick. If PBM itself has been paused (for example,
    # the laptop slept) for longer than three expected intervals, the elapsed
    # CPU/I/O delta is not representative of a short rolling window and must
    # not be attributed to the state observed after sampling resumes.
    SAMPLE_INTERVAL_SECONDS = 10.0
    MAX_CONTIGUOUS_SAMPLE_GAP_SECONDS = 30.0
    SHORT_WINDOW_SECONDS = 60.0
    LONG_WINDOW_SECONDS = 600.0

    def __init__(self) -> None:
        self._previous_cpu_ticks: int | None = None
        self._previous_monotonic: float | None = None
        self._previous_ui_thread_cpu: float | None = None
        # Store monotonic timestamps with each value. This makes the reported
        # 60s/600s metrics actual time windows rather than assumptions based
        # on a sample count. Sampling piggybacks PBM's existing maintenance
        # tick; costly grouping and event-loop probes are still on-demand.
        self._cpu_samples: deque[tuple[float, float]] = deque(maxlen=61)
        self._ui_thread_cpu_samples: deque[tuple[float, float]] = deque(maxlen=61)
        self._working_set_samples: deque[tuple[float, float]] = deque(maxlen=61)
        self._private_memory_samples: deque[tuple[float, float]] = deque(maxlen=61)
        self._activity_samples: deque[dict] = deque(maxlen=61)
        self._io_samples: deque[dict] = deque(maxlen=61)
        self._previous_io_counts: dict[str, int] | None = None
        self._kernel32 = None
        self._psapi = None
        self._extended_capture = None
        self._completed_extended_capture = None

    def _clear_rolling_samples(self) -> None:
        """Drop old rolling data when diagnostic sampling resumes after a gap."""
        self._cpu_samples.clear()
        self._ui_thread_cpu_samples.clear()
        self._working_set_samples.clear()
        self._private_memory_samples.clear()
        self._activity_samples.clear()
        self._io_samples.clear()

    @staticmethod
    def _sample_interval(now: float, previous: float | None) -> tuple[float | None, float | None]:
        """Return (usable interval, excluded gap); ignore non-positive intervals."""
        if previous is None:
            return None, None
        elapsed = float(now) - float(previous)
        if elapsed <= 0.0:
            return None, None
        if elapsed > ProcessPerformanceSampler.MAX_CONTIGUOUS_SAMPLE_GAP_SECONDS:
            return None, elapsed
        return elapsed, None

    @staticmethod
    def _samples_in_window(samples, now: float, window_seconds: float) -> tuple:
        """Filter timestamped (monotonic_time, value) rows to a real time window."""
        lower_bound = float(now) - float(window_seconds)
        return tuple(
            (float(sample_time), float(value))
            for sample_time, value in samples
            if lower_bound <= float(sample_time) <= float(now)
        )

    @staticmethod
    def _sample_window_span(samples) -> float:
        if len(samples) < 2:
            return 0.0
        return max(0.0, float(samples[-1][0]) - float(samples[0][0]))

    @staticmethod
    def _sample_window_average(samples, required_seconds: float) -> float | None:
        if not samples or ProcessPerformanceSampler._sample_window_span(samples) < required_seconds:
            return None
        return round(sum(float(value) for _sample_time, value in samples) / len(samples), 3)

    def start_extended_capture(self, duration_seconds: int = 3600) -> bool:
        """Start an on-demand longer capture using the existing 10s sampler.

        No timer, worker, hardware poll or additional OS query is created.
        Samples are held in bounded memory and summarized once the window ends.
        """
        if self._extended_capture is not None:
            return False
        duration = int(duration_seconds)
        if not 60 <= duration <= 7200:
            raise ValueError("Extended diagnostic duration must be 60–7,200 seconds")
        self._completed_extended_capture = None
        self._extended_capture = {
            "started_monotonic": time.monotonic(),
            "started_at_utc": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": duration,
            "cpu": deque(maxlen=max(8, duration // 10 + 5)),
            "ui_cpu": deque(maxlen=max(8, duration // 10 + 5)),
            "working_set": deque(maxlen=max(8, duration // 10 + 5)),
            "private_memory": deque(maxlen=max(8, duration // 10 + 5)),
            "activity": deque(maxlen=max(8, duration // 10 + 5)),
            "io": deque(maxlen=max(8, duration // 10 + 5)),
        }
        return True

    @property
    def extended_capture_active(self) -> bool:
        return self._extended_capture is not None

    def cancel_extended_capture(self) -> bool:
        if self._extended_capture is None:
            return False
        self._extended_capture = None
        self._completed_extended_capture = None
        return True

    def consume_completed_extended_capture(self) -> dict | None:
        result = self._completed_extended_capture
        self._completed_extended_capture = None
        return result

    def _record_extended_capture_sample(
        self, *, now: float, cpu_percent, ui_cpu_percent, working_set_mb: float,
        private_memory_mb: float, activity_sample: dict, io_sample: dict | None,
    ) -> None:
        capture = self._extended_capture
        if capture is None:
            return
        if cpu_percent is not None:
            capture["cpu"].append(float(cpu_percent))
        if ui_cpu_percent is not None:
            capture["ui_cpu"].append(float(ui_cpu_percent))
        capture["working_set"].append(float(working_set_mb))
        capture["private_memory"].append(float(private_memory_mb))
        capture["activity"].append(dict(activity_sample))
        if io_sample is not None:
            capture["io"].append(dict(io_sample))
        elapsed = max(0.0, now - capture["started_monotonic"])
        # Monotonic timestamps are floats. A sample scheduled exactly at the
        # requested deadline can subtract to a value infinitesimally below the
        # integer duration (for example 59.999999999 instead of 60). Treat a
        # sub-microsecond rounding difference as reaching the deadline so the
        # capture does not accidentally retain one extra maintenance sample.
        if elapsed + 1e-6 >= capture["duration_seconds"]:
            self._finish_extended_capture(elapsed)

    def _finish_extended_capture(self, elapsed_seconds: float) -> None:
        capture = self._extended_capture
        if capture is None:
            return
        cpu = tuple(capture["cpu"])
        ui_cpu = tuple(capture["ui_cpu"])
        working = tuple(capture["working_set"])
        private = tuple(capture["private_memory"])
        activity = tuple(capture["activity"])
        io_rows = tuple(capture["io"])
        self._completed_extended_capture = {
            "status": "completed",
            "started_at_utc": capture["started_at_utc"],
            "duration_seconds": round(elapsed_seconds, 1),
            "requested_duration_seconds": capture["duration_seconds"],
            "process_cpu": {
                "samples": len(cpu),
                "average_one_core_percent": round(sum(cpu) / len(cpu), 3) if cpu else None,
                "p95_one_core_percent": _percentile(cpu, 0.95),
                "peak_one_core_percent": round(max(cpu), 3) if cpu else None,
            },
            "ui_thread_cpu": {
                "samples": len(ui_cpu),
                "average_one_core_percent": round(sum(ui_cpu) / len(ui_cpu), 3) if ui_cpu else None,
                "p95_one_core_percent": _percentile(ui_cpu, 0.95),
                "peak_one_core_percent": round(max(ui_cpu), 3) if ui_cpu else None,
            },
            "memory": {
                "samples": len(working),
                "working_set_current_mb": round(working[-1], 2) if working else None,
                "working_set_average_mb": round(sum(working) / len(working), 2) if working else None,
                "working_set_median_mb": _percentile(working, 0.50),
                "working_set_p95_mb": _percentile(working, 0.95),
                "working_set_peak_mb": round(max(working), 2) if working else None,
                "working_set_change_mb": round(working[-1] - working[0], 2) if len(working) > 1 else None,
                "private_memory_current_mb": round(private[-1], 2) if private else None,
                "private_memory_average_mb": round(sum(private) / len(private), 2) if private else None,
                "private_memory_median_mb": _percentile(private, 0.50),
                "private_memory_p95_mb": _percentile(private, 0.95),
                "private_memory_peak_mb": round(max(private), 2) if private else None,
                "private_memory_change_mb": round(private[-1] - private[0], 2) if len(private) > 1 else None,
            },
            "process_io": self.summarize_io_samples(io_rows),
            "activity_by_state": self.summarize_activity_samples(activity),
            "activity_by_page_and_state": self.summarize_activity_by_page_and_state(activity),
            "sample_interval_seconds": 10,
            "note": "On-demand capture reuses PBM's existing maintenance sampler; it adds no worker or polling.",
        }
        self._extended_capture = None

    @staticmethod
    def summarize_activity_samples(samples) -> dict:
        """Aggregate process/UI CPU and memory by app interaction state."""
        buckets: dict[str, dict] = {}
        for sample in samples:
            state = str(sample.get("state") or "unknown")
            bucket = buckets.setdefault(state, {
                "samples": 0, "cpu_intervals": 0, "measured_wall_seconds": 0.0,
                "process_cpu_seconds": 0.0, "ui_thread_cpu_seconds": 0.0,
                "working_set_total_mb": 0.0, "working_set_peak_mb": 0.0,
                "private_memory_total_mb": 0.0,
            })
            bucket["samples"] += 1
            working = float(sample.get("working_set_mb") or 0.0)
            private = float(sample.get("private_memory_mb") or 0.0)
            bucket["working_set_total_mb"] += working
            bucket["working_set_peak_mb"] = max(bucket["working_set_peak_mb"], working)
            bucket["private_memory_total_mb"] += private
            interval = max(0.0, float(sample.get("interval_seconds") or 0.0))
            if interval > 0.0:
                bucket["cpu_intervals"] += 1
                bucket["measured_wall_seconds"] += interval
                bucket["process_cpu_seconds"] += max(0.0, float(sample.get("process_cpu_seconds") or 0.0))
                bucket["ui_thread_cpu_seconds"] += max(0.0, float(sample.get("ui_thread_cpu_seconds") or 0.0))

        result = {}
        for state, bucket in buckets.items():
            count = bucket["samples"]
            wall = bucket["measured_wall_seconds"]
            result[state] = {
                "samples": count,
                "cpu_intervals": bucket["cpu_intervals"],
                "measured_wall_seconds": round(wall, 1),
                "process_cpu_average_percent": round(bucket["process_cpu_seconds"] / wall * 100.0, 3) if wall else None,
                "ui_thread_cpu_average_percent": round(bucket["ui_thread_cpu_seconds"] / wall * 100.0, 3) if wall else None,
                "working_set_average_mb": round(bucket["working_set_total_mb"] / count, 2) if count else None,
                "working_set_peak_mb": round(bucket["working_set_peak_mb"], 2),
                "private_memory_average_mb": round(bucket["private_memory_total_mb"] / count, 2) if count else None,
            }
        return result

    @staticmethod
    def summarize_io_samples(samples) -> dict:
        """Summarize process I/O counter deltas without calling the OS.

        Windows process I/O counters include file/device I/O and are not a
        physical-disk-only measurement. Keep that distinction explicit in the
        support report.
        """
        rows = tuple(samples)
        seconds = sum(max(0.0, float(row.get("interval_seconds") or 0.0)) for row in rows)
        read_bytes = sum(max(0, int(row.get("read_bytes") or 0)) for row in rows)
        write_bytes = sum(max(0, int(row.get("write_bytes") or 0)) for row in rows)
        read_ops = sum(max(0, int(row.get("read_operations") or 0)) for row in rows)
        write_ops = sum(max(0, int(row.get("write_operations") or 0)) for row in rows)
        return {
            "samples": len(rows),
            "measured_seconds": round(seconds, 1),
            "read_bytes": read_bytes,
            "write_bytes": write_bytes,
            "read_operations": read_ops,
            "write_operations": write_ops,
            "read_bytes_per_second": round(read_bytes / seconds, 2) if seconds > 0 else None,
            "write_bytes_per_second": round(write_bytes / seconds, 2) if seconds > 0 else None,
        }

    @staticmethod
    def summarize_activity_by_page_and_state(samples) -> dict:
        """Group the bounded CPU/memory samples by page and activity state."""
        groups: dict[tuple[str, str], list[dict]] = {}
        for sample in samples:
            key = (
                str(sample.get("active_page") or "unknown")[:40],
                str(sample.get("state") or "unknown")[:40],
            )
            groups.setdefault(key, []).append(sample)
        result = {}
        for (page, state), rows in groups.items():
            result[f"{page}|{state}"] = ProcessPerformanceSampler.summarize_activity_samples(rows).get(state, {})
        return result

    def sample(self, activity_context: dict | None = None, *, include_details: bool = True) -> dict:
        if os.name != "nt":
            return {"available": False, "reason": "Windows process counters are unavailable on this platform."}
        try:
            # Load the two Windows libraries once; subsequent samples only
            # read process counters and do not repeatedly resolve DLLs.
            if self._kernel32 is None:
                self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if self._psapi is None:
                self._psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32 = self._kernel32
            psapi = self._psapi
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            process = kernel32.GetCurrentProcess()
            creation, exit_time, kernel_time, user_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            kernel32.GetProcessTimes.argtypes = (
                wintypes.HANDLE,
                ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            )
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            if not kernel32.GetProcessTimes(
                process, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel_time), ctypes.byref(user_time),
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            counters = _PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(counters)
            psapi.GetProcessMemoryInfo.argtypes = (
                wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD,
            )
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if not psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                raise ctypes.WinError(ctypes.get_last_error())

            # GetProcessIoCounters is a cheap per-process Windows query. It
            # provides cumulative read/write operations and transfer bytes;
            # these include file/device I/O and must not be labelled as
            # physical disk throughput.
            current_io_counts = None
            try:
                io_counts = _IO_COUNTERS()
                kernel32.GetProcessIoCounters.argtypes = (
                    wintypes.HANDLE, ctypes.POINTER(_IO_COUNTERS),
                )
                kernel32.GetProcessIoCounters.restype = wintypes.BOOL
                if kernel32.GetProcessIoCounters(process, ctypes.byref(io_counts)):
                    current_io_counts = {
                        "read_bytes": int(io_counts.ReadTransferCount),
                        "write_bytes": int(io_counts.WriteTransferCount),
                        "read_operations": int(io_counts.ReadOperationCount),
                        "write_operations": int(io_counts.WriteOperationCount),
                        "other_bytes": int(io_counts.OtherTransferCount),
                        "other_operations": int(io_counts.OtherOperationCount),
                    }
            except Exception:
                current_io_counts = None

            now = time.monotonic()
            cpu_ticks = _filetime_value(kernel_time) + _filetime_value(user_time)
            cpu_percent = None
            ui_thread_cpu_percent = None
            interval = None
            excluded_gap_seconds = None
            ui_thread_cpu_seconds = 0.0
            process_cpu_seconds = 0.0
            ui_thread_now = time.thread_time()
            if self._previous_cpu_ticks is not None:
                interval, excluded_gap_seconds = self._sample_interval(now, self._previous_monotonic)
                if excluded_gap_seconds is not None:
                    # Do not blend a long app/sleep pause into a short CPU,
                    # memory, I/O or activity window.
                    self._clear_rolling_samples()
                elif interval is not None:
                    process_cpu_seconds = max(0, cpu_ticks - self._previous_cpu_ticks) / 10_000_000.0
                    cpu_percent = round((process_cpu_seconds / interval) * 100.0, 3)
                    self._cpu_samples.append((now, cpu_percent))
                    if self._previous_ui_thread_cpu is not None:
                        ui_thread_cpu_seconds = max(0.0, ui_thread_now - self._previous_ui_thread_cpu)
                        ui_thread_cpu_percent = round((ui_thread_cpu_seconds / interval) * 100.0, 3)
                        self._ui_thread_cpu_samples.append((now, ui_thread_cpu_percent))
            io_sample = None
            if current_io_counts is not None:
                if self._previous_io_counts is not None and interval is not None and interval > 0:
                    io_sample = {
                        "interval_seconds": interval,
                        "sample_monotonic": now,
                        "read_bytes": max(0, current_io_counts["read_bytes"] - self._previous_io_counts["read_bytes"]),
                        "write_bytes": max(0, current_io_counts["write_bytes"] - self._previous_io_counts["write_bytes"]),
                        "read_operations": max(0, current_io_counts["read_operations"] - self._previous_io_counts["read_operations"]),
                        "write_operations": max(0, current_io_counts["write_operations"] - self._previous_io_counts["write_operations"]),
                    }
                    self._io_samples.append(io_sample)
                self._previous_io_counts = current_io_counts

            self._previous_cpu_ticks = cpu_ticks
            self._previous_monotonic = now
            self._previous_ui_thread_cpu = ui_thread_now

            working_set_mb = int(counters.WorkingSetSize) / (1024.0 * 1024.0)
            private_memory_mb = int(counters.PrivateUsage) / (1024.0 * 1024.0)
            self._working_set_samples.append((now, working_set_mb))
            self._private_memory_samples.append((now, private_memory_mb))
            context = dict(activity_context or {})
            state = str(context.get("state") or "unknown")
            active_page = str(context.get("active_page") or "unknown")[:40]
            activity_sample = {
                "state": state,
                "active_page": active_page,
                "interval_seconds": interval or 0.0,
                "sample_monotonic": now,
                "process_cpu_seconds": process_cpu_seconds,
                "ui_thread_cpu_seconds": ui_thread_cpu_seconds,
                "working_set_mb": working_set_mb,
                "private_memory_mb": private_memory_mb,
            }
            self._activity_samples.append(activity_sample)
            if self._extended_capture is not None:
                self._record_extended_capture_sample(
                    now=now, cpu_percent=cpu_percent, ui_cpu_percent=ui_thread_cpu_percent,
                    working_set_mb=working_set_mb, private_memory_mb=private_memory_mb,
                    activity_sample=activity_sample, io_sample=io_sample,
                )
            # The raw bounded samples are collected on the normal maintenance
            # cadence, but costly groupings/sorts are only built when Support is
            # open or a user explicitly requests a support bundle. This keeps
            # normal Dashboard use lighter without losing diagnostic history.
            if include_details:
                recent_activity = tuple(
                    sample for sample in self._activity_samples
                    if now - float(sample.get("sample_monotonic", now)) <= self.LONG_WINDOW_SECONDS
                )
                recent_io = tuple(
                    sample for sample in self._io_samples
                    if now - float(sample.get("sample_monotonic", now)) <= self.LONG_WINDOW_SECONDS
                )
                activity_summary = self.summarize_activity_samples(recent_activity)
                page_state_summary = self.summarize_activity_by_page_and_state(recent_activity)
                io_summary = self.summarize_io_samples(recent_io)
            else:
                recent_activity = tuple(
                    sample for sample in self._activity_samples
                    if now - float(sample.get("sample_monotonic", now)) <= self.LONG_WINDOW_SECONDS
                )
                activity_summary = None
                page_state_summary = None
                io_summary = None

            recent_cpu_60s = self._samples_in_window(self._cpu_samples, now, self.SHORT_WINDOW_SECONDS)
            recent_ui_cpu_60s = self._samples_in_window(self._ui_thread_cpu_samples, now, self.SHORT_WINDOW_SECONDS)
            recent_cpu_600s = self._samples_in_window(self._cpu_samples, now, self.LONG_WINDOW_SECONDS)
            recent_ui_cpu_600s = self._samples_in_window(self._ui_thread_cpu_samples, now, self.LONG_WINDOW_SECONDS)
            recent_working_set_600s = self._samples_in_window(self._working_set_samples, now, self.LONG_WINDOW_SECONDS)
            recent_private_memory_600s = self._samples_in_window(self._private_memory_samples, now, self.LONG_WINDOW_SECONDS)
            cpu_60s_span = self._sample_window_span(recent_cpu_60s)
            cpu_600s_span = self._sample_window_span(recent_cpu_600s)
            memory_600s_span = self._sample_window_span(recent_working_set_600s)
            private_memory_600s_span = self._sample_window_span(recent_private_memory_600s)
            cpu_60s_average = self._sample_window_average(recent_cpu_60s, self.SHORT_WINDOW_SECONDS)
            ui_cpu_60s_average = self._sample_window_average(recent_ui_cpu_60s, self.SHORT_WINDOW_SECONDS)
            cpu_600s_average = self._sample_window_average(recent_cpu_600s, self.LONG_WINDOW_SECONDS)
            ui_cpu_600s_average = self._sample_window_average(recent_ui_cpu_600s, self.LONG_WINDOW_SECONDS)
            if cpu_600s_span >= self.LONG_WINDOW_SECONDS and recent_cpu_600s:
                cpu_600s_peak = round(max(value for _stamp, value in recent_cpu_600s), 3)
            else:
                cpu_600s_peak = None
            if memory_600s_span >= self.LONG_WINDOW_SECONDS and recent_working_set_600s:
                working_set_average = round(sum(value for _stamp, value in recent_working_set_600s) / len(recent_working_set_600s), 2)
                working_set_peak = round(max(value for _stamp, value in recent_working_set_600s), 2)
            else:
                working_set_average = None
                working_set_peak = None
            if private_memory_600s_span >= self.LONG_WINDOW_SECONDS and recent_private_memory_600s:
                private_memory_average = round(sum(value for _stamp, value in recent_private_memory_600s) / len(recent_private_memory_600s), 2)
                private_memory_peak = round(max(value for _stamp, value in recent_private_memory_600s), 2)
            else:
                private_memory_average = None
                private_memory_peak = None
            window_ready = (
                cpu_600s_span >= self.LONG_WINDOW_SECONDS
                and memory_600s_span >= self.LONG_WINDOW_SECONDS
            )
            cpu_target_status = (
                "warming up" if not window_ready else
                "within target" if cpu_600s_average is not None and cpu_600s_average <= 0.5 else
                "above target"
            )
            working_set_peak_status = (
                "warming up" if working_set_peak is None else
                "within target" if working_set_peak <= 60.0 else
                "above target"
            )
            working_set_average_status = (
                "warming up" if working_set_average is None else
                "within target" if working_set_average <= 60.0 else
                "above target"
            )
            # Preserve the existing key as the conservative peak-based status.
            working_set_target_status = working_set_peak_status

            return {
                "available": True,
                "cpu_one_core_percent": cpu_percent,
                "cpu_one_core_60s_avg_percent": cpu_60s_average,
                "cpu_one_core_600s_avg_percent": cpu_600s_average,
                "cpu_one_core_600s_peak_percent": cpu_600s_peak,
                "cpu_samples_in_60s_average": len(recent_cpu_60s),
                "cpu_samples_in_600s_average": len(recent_cpu_600s),
                "cpu_average_window_seconds": round(cpu_600s_span, 1),
                "cpu_interval_seconds": round(interval, 2) if interval is not None else None,
                "sampling_interval_seconds": self.SAMPLE_INTERVAL_SECONDS,
                "sampling_policy": "Lightweight process counters piggyback PBM's existing 10-second maintenance tick; detailed grouping and event-loop timing remain on-demand.",
                "diagnostic_sampling_gap_excluded_seconds": round(excluded_gap_seconds, 1) if excluded_gap_seconds is not None else None,
                "cpu_basis": "percent of one logical core",
                "ui_thread_cpu_percent": ui_thread_cpu_percent,
                "ui_thread_cpu_60s_avg_percent": ui_cpu_60s_average,
                "ui_thread_cpu_600s_avg_percent": ui_cpu_600s_average,
                "ui_thread_cpu_samples": len(recent_ui_cpu_600s),
                "working_set_mb": round(working_set_mb, 2),
                "private_memory_mb": round(private_memory_mb, 2),
                "working_set_mb_600s_avg": working_set_average,
                "working_set_mb_600s_median": _percentile([value for _stamp, value in recent_working_set_600s], 0.50) if working_set_average is not None else None,
                "working_set_mb_600s_p95": _percentile([value for _stamp, value in recent_working_set_600s], 0.95) if working_set_average is not None else None,
                "working_set_mb_600s_peak": working_set_peak,
                "private_memory_mb_600s_avg": private_memory_average,
                "private_memory_mb_600s_median": _percentile([value for _stamp, value in recent_private_memory_600s], 0.50) if private_memory_average is not None else None,
                "private_memory_mb_600s_p95": _percentile([value for _stamp, value in recent_private_memory_600s], 0.95) if private_memory_average is not None else None,
                "private_memory_mb_600s_peak": private_memory_peak,
                "working_set_change_mb_600s": round(recent_working_set_600s[-1][1] - recent_working_set_600s[0][1], 2) if working_set_average is not None else None,
                "private_memory_change_mb_600s": round(recent_private_memory_600s[-1][1] - recent_private_memory_600s[0][1], 2) if private_memory_average is not None else None,
                "memory_samples_in_600s_average": len(recent_working_set_600s),
                "diagnostic_detail_available": bool(include_details),
                "process_io": {
                    "available": current_io_counts is not None,
                    "cumulative_read_bytes": current_io_counts.get("read_bytes") if current_io_counts else None,
                    "cumulative_write_bytes": current_io_counts.get("write_bytes") if current_io_counts else None,
                    "cumulative_read_operations": current_io_counts.get("read_operations") if current_io_counts else None,
                    "cumulative_write_operations": current_io_counts.get("write_operations") if current_io_counts else None,
                    "sampled_window": io_summary,
                    "scope_note": "Windows process I/O counters include file/device I/O; they are not physical-disk-only throughput.",
                },
                "gpu_usage": {
                    "available": False,
                    "reason": "Per-process GPU engine utilization is not sampled. PBM uses standard Tk 2D widgets/canvases and does not run GPU compute or a 3D rendering workload; Windows handles final desktop composition.",
                },
                "activity_context": {
                    "current_state": state,
                    "window_state": str(context.get("window_state") or "unknown"),
                    "window_visible": bool(context.get("window_visible", False)),
                    "window_foreground": bool(context.get("window_foreground", False)),
                    "recent_interaction": bool(context.get("recent_interaction", False)),
                    "seconds_since_pbm_interaction": context.get("seconds_since_interaction"),
                    "interaction_recency_seconds": 60,
                    "sample_interval_seconds": round(interval, 2) if interval is not None else None,
                    "samples_last_10m": len(recent_activity),
                    "by_state_last_10m": activity_summary,
                    "by_page_and_state_last_10m": page_state_summary,
                    "excluded_sampling_gap_seconds": round(excluded_gap_seconds, 1) if excluded_gap_seconds is not None else None,
                    "details_available": bool(include_details),
                    "details_note": None if include_details else "Detailed grouping is deferred until Support is opened or a support bundle is exported.",
                    "classification_note": (
                        "foreground_active means PBM is foreground with PBM input in the last 60 seconds; "
                        "foreground_idle means it is foreground without recent PBM input; "
                        "visible_background means visible but another process is foreground; "
                        "hidden_or_minimized means the PBM window is not visible. CPU intervals are assigned "
                        "to the state observed at the interval end."
                    ),
                },
                "resource_targets": {
                    "cpu_one_core_percent": 0.5,
                    "working_set_mb": 60.0,
                    "window_seconds": 600,
                    "window_ready": window_ready,
                    "cpu_status": cpu_target_status,
                    "working_set_status": working_set_target_status,
                    "working_set_peak_status": working_set_peak_status,
                    "working_set_average_status": working_set_average_status,
                    "working_set_current_status": "within target" if working_set_mb <= 60.0 else "above target",
                },
            }
        except Exception as exc:
            return {"available": False, "reason": f"{type(exc).__name__}: {str(exc)[:180]}"}
