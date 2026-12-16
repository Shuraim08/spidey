# SPIDEY v1.0 Risk Matrix

| Area | Mitigation | Status |
|---|---|---|
| Browser bridge unavailable/disconnected | Native X11 visual fallback (`browser_query`, `switch_to_tab`, `open_browser_tab`, `open_url`) | **CONFIRMED AND FIXED** |
| False barge-in cancelling desktop ops | `trigger_barge_in` decoupled from `_cancel_gen` & `executor.interrupt` | **CONFIRMED AND FIXED** |
| Stale `_step_cursor` takeover error | Reset `_step_cursor = None` in `set_turn_context()` | **CONFIRMED AND FIXED** |
| Partial voice `CHAT_ONLY` & `OPEN_APP` blocks | Partial voice turns default to `FULL_ASSISTANT`; `OPEN_APP` allows GUI tools | **CONFIRMED AND FIXED** |
| Stale Gemini capabilities | `CapabilityRegistry` + `notify_capabilities_changed()` on toggles & reconnects | **CONFIRMED AND FIXED** |
| Hardcoded click targets | Dynamic AT-SPI2 (`atspi_helper.py`) + `xwininfo` window geometry | **CONFIRMED AND FIXED** |
| Screen lock & consequential actions | `snap.locked` blocks mutations; `requires_confirmation` + `ApprovalStore` retained | **PREVIOUSLY FIXED AND RETESTED** |
| Live human mic & personal ChatGPT → Antigravity | Ready for user session verification via `spidey voice` | **REQUIRES HUMAN VERIFICATION** |
