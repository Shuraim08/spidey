# SPIDEY v1.0 Progress Tracker

- **Branch:** `phase4-x11`
- **Classification:** `RELEASE CANDIDATE — HUMAN VERIFICATION REQUIRED`
- **Completed Work:**
  - Native X11 backend (`X11Connection`, `X11WindowManager`, `X11InputController`, `X11ScreenCapture`, `QtClipboardBroker`), Wayland backend preserved.
  - Centralized `CapabilityRegistry` (`ubuntu_sky/capabilities.py`) synced across App, UI, CLI (`spidey status` / `spidey doctor`), and Gemini Live (`_runtime_capability_summary`, `notify_capabilities_changed`).
  - Dynamic AT-SPI2 target locator (`ubuntu_sky/atspi_helper.py`) + `xwininfo` window geometry for visible `+` new-tab, address-bar, and GNOME launcher result clicking.
  - Eliminated browser-bridge dependency (`browser_query`, `switch_to_tab`, `open_url` fall back to native X11 visual interaction automatically).
  - Decoupled voice barge-in from desktop task cancellation (`GenerationCoordinator.trigger_barge_in`) and fixed `_step_cursor` reset across turns and `OPEN_APP` / partial voice `ActionScope`.
  - Expanded JARVIS × Spider-Man capability telemetry strip & active-task progress banner in `ubuntu_sky/ui.py`, plus `spidey doctor` in `bin/spidey`.
- **Verified Tests:** `69 passed in 21.91s` (`pytest`), `py_compile`, `git diff --check`, `spidey doctor`, live `SpideyApp` + `gemini-4-live` 5-step Chrome/YouTube test without browser bridge (`7` actions), live `spidey voice` / `stop` / `quit` lifecycle.
- **Remaining Tasks / Next Action:** User human-voice acceptance (`TEST 10` room noise & `TEST 13` real ChatGPT → Antigravity voice workflow) via `spidey voice`.
