# PBM 1.0.7 estimation and Usage design notes

This note records the external design references considered for v1.0.7 and the decisions PBM made to keep monitoring accurate, local and lightweight.

## Usage tracking

### Reference pattern

ActivityWatch's Windows/macOS AFK detector uses the operating system's time-since-last-input facility and a configurable inactivity threshold. Its browser watcher can additionally mark a session active when the selected browser tab is audible. This is a useful separation: basic AFK detection is small and platform-based; app/browser-specific evidence is an optional extra watcher.

### PBM decision

PBM uses Windows `GetLastInputInfo` as its primary signal, with the user's five-minute default inactivity threshold. It uses `GetTickCount64` and modular DWORD arithmetic because Microsoft documents that `GetLastInputInfo` is session-specific and its timestamps are not guaranteed to be monotonically increasing. A modular result beyond half the DWORD range is ambiguous (it can represent an out-of-order/future timestamp), so PBM treats it as unavailable and leaves a coverage gap instead of misclassifying it as weeks of Idle time.

PBM's visible states are deliberately limited to:

- **Active** — recent input, or positive playback evidence exposed by Windows SMTC.
- **Idle** — the machine is awake but the inactivity threshold has elapsed; lock and display-off are also Idle conditions.
- **Sleep** — an event-bounded Windows suspend interval.

An unknown/unavailable or ambiguous out-of-order input timestamp closes the previous interval at its last confirmed sample and leaves a coverage gap. The v7-to-v8 state/profile migration is transactional so invalid legacy rows cannot leave a partially rebuilt Usage table. PBM does not backfill or invent a fourth state.

SMTC only exposes apps that integrate with SystemMediaTransportControls. PBM therefore uses a recognized playing session as positive Active evidence, but does not treat an empty/unavailable session list as proof that no playback exists. PBM intentionally does not add an ActivityWatch-style browser extension, app/window title watcher, URL collection, global keyboard/mouse hook or audio-content capture. Those could detect more media activity, but would expand the privacy surface and runtime footprint. Consequently, some browser/player activity (especially muted video or apps without SMTC support) cannot be reliably recognized by this privacy-limited tracker.

For display state PBM registers `GUID_SESSION_DISPLAY_STATUS`, which Microsoft specifies for interactive user-mode applications, instead of `GUID_CONSOLE_DISPLAY_STATE`. Lock/unlock uses session notifications as supporting context, not a separate displayed category.

## Battery estimates

### Reference pattern

BatteryInfoView documents periodic battery-status logging and displays current charge/discharge rate and remaining-time estimates. Its documented remaining-time calculation is based on recent capacity change. This supports PBM's use of real, timestamped battery observations and user-inspectable history rather than synthetic readings.

### PBM decision

PBM avoids relying on a single short interval. Its estimator:

- uses real battery-percentage observations and robust, recency-weighted regression;
- understands quantized percentage reporting and requires multiple real transitions;
- uses only the latest contiguous history segment for one endpoint;
- rejects long gaps and unstable trends;
- distinguishes a measured rate from a trustworthy ETA;
- stores learned profiles by physical device, endpoint and direction;
- validates later predictions against actual readings and only then applies a damped calibration correction.

Charging is treated separately from discharging. Because lithium-ion charging includes a constant-voltage/tapering phase near the voltage ceiling, a low-state-of-charge rate is not projected all the way to the target. PBM may show charging speed while withholding time-to-target until it has a separate credible trend near the target.

## External references

- ActivityWatch FAQ, including its AFK and optional browser-audio behavior: https://docs.activitywatch.net/en/latest/faq.html
- Microsoft `GetLastInputInfo`: https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getlastinputinfo
- Microsoft Power Setting GUIDs, including `GUID_SESSION_DISPLAY_STATUS`: https://learn.microsoft.com/en-us/windows/win32/power/power-setting-guids
- Microsoft `GlobalSystemMediaTransportControlsSessionManager`: https://learn.microsoft.com/en-us/uwp/api/windows.media.control.globalsystemmediatransportcontrolssessionmanager
- BatteryInfoView: https://www.nirsoft.net/utils/battery_information_view.html
- Battery University, BU-409 Charging Lithium-ion: https://www.batteryuniversity.com/article/bu-409-charging-lithium-ion
