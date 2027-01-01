# Changelog

Notable user-facing changes. Older development history is omitted; this file records the stable 1.0 series.

## 1.0.9 — Peripheral-safe HID polling and regression hardening

- Enforced each known HID reader's minimum query interval per endpoint, including when a manual refresh wakes the polling worker.
- Added exponential retry backoff for repeated no-response and reader failures, capped at 30 minutes; a valid device response resets the failure count.
- Preserved endpoints found during complete HID enumeration when their next active query is not due, preventing intentional skips from becoming false `UNKNOWN` states.
- Added regression tests for polling cadence, retry recovery, known VXE/SONIX/GameSir protocol contracts, report validation, charging markers and HID handle cleanup.
- Extended pull-request CI to build and smoke-test the native Windows x64 runtime and retain a candidate artifact for physical validation.
- No new runtime dependencies, device protocols, configuration schema, database schema or UI features.

## 1.0.8 — Diagnostic capture timing correction and GitHub build pipeline

- Fixed a floating-point deadline boundary that could retain one extra CPU, memory and activity sample after the requested extended-diagnostics duration.
- Added a GitHub-hosted Windows x64 build that runs only after both Python test jobs pass; the runtime ZIP, build manifest and checksum are uploaded as a short-lived Actions artifact.
- Kept capture on the existing maintenance sampler; no new application timer, worker or polling was added.
- No change to normal battery monitoring, device discovery, settings or Usage classification.

## 1.0.7 — Conservative estimates and simplified Usage

- Removed a maintainer-specific Bluetooth-name classification exception; existing saved device categories are retained during rediscovery and AVRCP cleanup.
- Separated minimal Linux test dependencies from Windows build/runtime dependencies to keep CI lean.
- Battery rates use contiguous, same-endpoint observations and robust trend fitting. ETAs and learned profiles require stronger evidence; uncertain forecasts are withheld.
- Charging time-to-target requires evidence near the target to avoid extrapolating a low-charge rate through charge taper.
- Usage is simplified to **Active**, **Idle** and **Sleep**. Lock and screen-off periods count as Idle; uncertain periods remain coverage gaps.
- Improved Windows input-clock and display-state handling, Usage interval boundaries and the v7-to-v8 database migration.
- No new runtime dependency, polling worker, timer, browser extension or global input hook.
- Added an explicit MIT licence for PBM-owned source and project artwork, with separate third-party licence texts and provenance notes.
- Added a privacy-safe Windows build manifest and failure-log artifact upload to make dependency and CI failures easier to audit.
- Automated tests and source compilation passed in the development container. Native Windows build, installation and real-world validation remain pending.

## 1.0.6 — Usage and performance diagnostics

- Added Windows session lock notifications and improved Idle classification safeguards.
- Added lightweight CPU, memory and process-I/O sampling to the existing maintenance cycle.
- Kept detailed performance diagnostics opt-in and avoided adding workers or timers.

## 1.0.5 — High-DPI history charts

- Fixed Battery History and Device Details Y-axis spacing at high display scaling.
- Improved chart text measurement and regression coverage.

## 1.0.4 — Windows build compatibility

- Fixed PyWinRT dependency resolution for Python 3.14 and pinned compatible Windows media-control packages.
- Added build-time package consistency and import checks.

## 1.0.3 — History, Usage and navigation fixes

- Improved long-range Battery History for sparse data and prevented charts from inventing readings across gaps.
- Added Usage CSV export and clarified Usage chart labels.
- Fixed compact-sidebar icon clipping and improved Windows media API diagnostics.

## 1.0.2 — Long-range history

- Added 30-day and one-year Battery History ranges with bounded database-side sampling.
- Expanded Usage details and moved input/media/power-state sampling off the UI thread.

## 1.0.1 — Usage Insights

- Added local Usage Insights, inactivity detection and Windows media-session recognition.
- Added direction-specific battery rates and persistent estimate profiles.

## 1.0.0 — First stable source baseline

- Established the Dashboard, Battery History, tray experience, notifications and per-user Windows installer.
- Kept live battery readings separate from restored historical values and preserved user settings/history during upgrades.
