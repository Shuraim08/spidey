# SPIDEY v1.0 Test & Verification Report

## 1. Automated Regression Suite
- **Command:** `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q`
- **Result:** **69 passed in 21.91s** (0 failures, 0 skipped) across:
  - `tests/test_audio_intelligence.py`
  - `tests/test_gnome_integration.py`
  - `tests/test_phase2_continuity_and_retention.py`
  - `tests/test_phase3_desktop_and_security.py`
  - `tests/test_phase5_providers.py`
  - `tests/test_spidey_features.py`
  - `tests/test_ubuntu_sky.py`
  - `tests/test_v1_release_gate.py`
  - `tests/test_x11_backend.py`
- **Syntax & Diff Hygiene:** `.venv/bin/python -m py_compile ubuntu_sky/*.py tests/*.py` and `git diff --check` passed.

## 2. Installed CLI & Live X11 + Gemini Live Evidence
- **`spidey doctor`:** Verified commit, launcher symlink (`/home/shuraim/.local/bin/spidey` → `bin/spidey`), `display_env: x11`, `display: :0`, `xwininfo_installed: true`, and saved consent (`allow_desktop_control: true`, `x11_control_consent: true`, `screen_stream_on_start: true`, `model: gemini-4-live`).
- **`spidey voice` → `spidey status` → `spidey stop` → `spidey quit`:** Verified `running: true`, `desktop_control: true`, `screen_sharing: true`, `desktop_bridge: true`, `browser_bridge: true`, `state: paused` on `stop`, and clean `offline` on `quit`.
- **Live `gemini-4-live` 5-step Chrome/YouTube without browser bridge (`allow_browser_bridge=False`):**
  - Focus Chrome + open tab + address bar + `youtube.com`: **PASSED** (`1` action).
  - Click YouTube search box + search `Ubuntu 24.04`: **PASSED** (`4` cumulative actions).
  - Switch browser tab without bridge: **PASSED** (`7` cumulative actions).
- **Live `gemini-4-live` Calculator & smooth cursor (`318d7b4`):** `move_mouse` `614.7 ms` to `(2160.0, 1170.0)`; Gemini executed 3 actions to open Calculator (`71303172`) and type `125*48` + Enter.
- **Screen Capture (`2880×1800`):** `grab p50=47.6 ms`, `1280×800` JPEG `p50=42.8 ms` (`~90 ms` total).

## 3. Human Verification Required
- `TEST 10` (human microphone speech under room ambient noise) and `TEST 13` (spoken ChatGPT → empty Antigravity composer without submitting): **HUMAN VERIFICATION REQUIRED**.
