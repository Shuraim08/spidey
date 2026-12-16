# SPIDEY Phase 3 Implementation & Verification Report

Updated: 2026-12-16

## 1. Executive Summary

Phase 3 desktop control, authenticated local IPC, browser Native Messaging bridge, task/action safety, and live Gemini verification are implemented and verified in isolated tests on Ubuntu 24.04 GNOME Shell 46 (Wayland):

- **Unit & fake-device suite (`U01–U08`, `S01`, Phase 1/2 regressions)**: **42 passed in 17.49s** (`pytest -v` in isolated temp XDG dirs).
- **Real nested GNOME Shell 46 Wayland (`G01–G05`, `P01`)**: **all 6 passed** (`G01` 30/30 `p95=191.9ms`, `G02` passed against identical `desktopService.js` SHA-256 `44c421289...` in Copilot's `--only G02` run, `G03` 10/10, `G04` pass, `G05` 10/10 reloads / 11 unique epochs, `P01` pass).
- **Browser Native Messaging host & tab routing (`B01–B02`)**: **both passed** using the real `bin/spidey-browser-host` stdio executable, real `browser.sock`, real GNOME Shell 46, and real isolated Google Chrome window (`B01` 20/20 `p95=10.7ms`). The Chrome MV3 service worker itself was simulated because branded **Google Chrome `159.0.8154.58`** blocks `--load-extension` CLI sideloading.
- **Live `gemini-4-live` + PipeWire AEC/VAD (`L01`, `poc/07`)**: **passed** (`TTFA` 407 ms / 439 ms, `0` false barge-ins with synthetic fan noise, HI/UR/EN code-switch, synthetic sustained barge-in flushed, live `emergency_stop` flushed in `6.17ms`, `local_only_mode` blocked cloud connection).
- **Installed GNOME extension**: backed up and synced byte-for-byte with repo `gnome_extension/spidey@local/`. **Active desktop session reload (log out/in) is still needed** before testing inside the logged-in host session, because GNOME Shell 46 caches ESM modules per session.

No remote `git push`, paid dependency, Xorg fallback, `wmctrl`/`xdotool`, Chrome debugging port, OpenAI SDK, or forced compositor restart was used.

## 2. Production Changes in This Resumed Run

| File | Change | Reason |
|---|---|---|
| `ubuntu_sky/desktop_bridge.py` | `BrowserTabInfo.ref` now uses `self.profile_id` instead of `self.profile_alias` | Prevents tab-key collisions when multiple Chrome profiles share alias `"chrome"`. |
| `ubuntu_sky/browser_host.py` | `detect_chrome_nmh_dirs`, `install_native_messaging_host`, `uninstall_native_messaging_host` honor `XDG_CONFIG_HOME` | Supports isolated testing and custom XDG config directories cleanly without touching `~/.config/google-chrome`. |
| `gnome_extension/spidey@local/` → `~/.local/share/gnome-shell/extensions/spidey@local/` | Synced installed extension after backup (SHA-256 matched) | Installed `desktopService.js` lacked the `_serviceActionDepth` transition hold already present in repo `9fb1544`. |
| `poc/10_browser_bridge_e2e.py` | Added real `bin/spidey-browser-host` + `browser.sock` + GNOME Shell 46 E2E runner | Exercises `B01–B02` with exact Chrome 32-bit native-endian JSON framing. |
| `poc/11_phase3_live_gemini.py` | Added compact live `gemini-4-live` & `local_only_mode` probe | Fresh quota-conscious `L01` and `P04` evidence. |

Previously completed Phase 3 modules (`security.py`, `desktop_state.py`, `desktop_bridge.py`, `intent_router.py`, `desktop_tools.py`, `desktopService.js`, `chrome_extension/`, `input_ei.py`, `task_manager.py`, `conversation_manager.py`, `gemini_live.py`, `screen_pipewire.py`) were preserved without rewriting.

## 3. Acceptance Test Matrix

| ID | Status | Evidence & Scope |
|---|---|---|
| **U01** | **pass** | `test_u01_switch_window_unavailable_nomatch_ambiguous_disabled_stopped` (`pytest -v`, fake device) |
| **U02** | **pass** | `test_u02_immutable_switch_scope_blocks_creation_proposals_and_duplicates` (`pytest -v`, fake device) |
| **U03** | **pass** | `test_u03_handle_stability_sticky_provisional_and_background_apps` (`pytest -v`, fake device) |
| **U04** | **pass** | `test_u04_stop_preempts_queued_executing_confirm_delayed_and_audio_100x` (`pytest -v`, 100x scheduling) |
| **U05** | **pass** | `test_u05_split_verification_no_false_checkpoint_and_bound_one_use_approval` (`pytest -v`) |
| **U06** | **pass** | `test_u06_multilingual_turn_table_unicode_matras_and_speculative_repairs` (`pytest -v`) |
| **U07** | **pass** | `test_u07_protocol_framing_control_off_unmapped_keymap_and_hostile_lookalikes` (`pytest -v`) |
| **U08** | **pass** | `test_u08_and_s01_audio_boundary_race_fix_share_cutoff_and_local_only` (`pytest -v`) |
| **S01** | **pass** | Covered in `test_u08_and_s01...` + `test_real_desktop_and_browser_unix_bridge_hmac_handshake` + `P04` live check |
| **G01** | **pass** | `poc/09_gnome46_integration.py --skip G02`: **30/30** (`p50=127.9ms`, `p95=191.9ms`, `max=201.2ms`, `failures=[]`; target p95 ≤ 750 ms) |
| **G02** | **pass** | Copilot `poc/09_gnome46_integration.py --only G02` against identical `desktopService.js` SHA-256 `44c421289...`: MRU `10/10`, workspace override `10/10`, previous Chrome `10/10`, already-active `10/10`, minimized restore `1/1`, modal block `1/1`, maximized observed, tie `ambiguous` |
| **G03** | **pass** | `poc/09_gnome46_integration.py --skip G02`: `10/10` cycles, nonexistent `#99` rejected, `create_workspace=true`, `workspaces_only_on_primary=true` |
| **G04** | **pass** | `poc/09_gnome46_integration.py --skip G02`: `closed_zero_launch=true`, `open_status="verified"` (1 win), `repeat_status="already_active"` (1 win), `new_window_status="verified"` (2 wins), `single_window_probe="not_found"` |
| **G05** | **pass** | `poc/09_gnome46_integration.py --skip G02`: `10/10` reloads, `11` unique epochs, `stale_handle_status="stale"`, `offline_switch_status="verified"` |
| **B01** | **pass (scoped)** | `poc/10_browser_bridge_e2e.py`: **20/20** (`p50=8.5ms`, `p95=10.7ms`, `max=12.5ms`, `createdWindows=0`) via real `bin/spidey-browser-host` + `browser.sock` + GNOME Shell 46 + isolated Chrome. MV3 worker mocked due to Chrome 159 blocking `--load-extension`. |
| **B02** | **pass (scoped)** | `poc/10_browser_bridge_e2e.py`: NMH manifest isolated, lookalike & incognito excluded, multi-profile refs distinct, tab replacement `42→99` verified, disconnect returned honest hidden-tabs fallback, reconnect verified. |
| **L01** | **pass (synthetic audio + live API)** | `poc/11_phase3_live_gemini.py`: `google-genai 3.10.0`, `gemini-4-live` (`aec=True`, `client_vad=True`), EN+fan `TTFA=407ms` `false_barge=0`, HI/UR/EN `TTFA=439ms`, synthetic sustained barge-in flushed, live `emergency_stop` `flush_ms=6.17`, `ERRORS=[]`. |
| **H01–H02** | **not run** | Requires real human microphone speech, room noise, and physical user takeover/steering in the live desktop session. |
| **P01** | **pass** | `poc/09_gnome46_integration.py --skip G02`: non-reactive `circle`, `note`, `clear_one`, `clear_all` verified with `focus_pre == focus_mid`. |
| **P02** | **not run** | Interactive live visual edit steering on a disposable editable chart requires an active interactive desktop session. |
| **P03** | **pass (coordinator)** | 30x direct `GenerationCoordinator.trigger_stop`: `p50=1.57µs`, `p95=3.14µs`, `max=11.09µs`; live `gemini-4-live` flush `6.17ms`. Double-Escape global capture is restricted by Wayland security without keylogging. |
| **P04** | **pass (local-only & baseline)** | `local_only_mode` blocked Gemini connection; baseline Python RSS `86.0 MB`; live extended 1 FPS video profiling not run headlessly. |

## 4. Checksums & Backups

- Installed extension backup: `~/.local/share/spidey-phase3-backups/extension_pre_sync_20261216/spidey@local`
- Earlier baseline backup: `~/.local/share/spidey-phase3-backups/20261216_baseline`
- Verified identical SHA-256 (repo ↔ `~/.local/share/gnome-shell/extensions/spidey@local/`):
  - `desktopService.js`: `44c421289a283386471dc90a43150b37ffe656e9548463e52ff8506a36cc73be`
  - `extension.js`: `20e223b3ae67e4b5875f97e6398cbc635a99d4dbd24c0c407c13b0d37158d5b4`
- Verified CLI identical: `bin/spidey` ↔ `/home/shuraim/.local/bin/spidey`.
- Rollback: copy `~/.local/share/spidey-phase3-backups/extension_pre_sync_20261216/spidey@local` back to `~/.local/share/gnome-shell/extensions/spidey@local` and run `git revert` on any unwanted local commit.

## 5. Honest Limitations & Next Manual Steps

1. **Reload GNOME Shell once (log out/in)** so the active desktop loads the synced `desktopService.js`.
2. **Optional Chrome tab bridge in your personal profile**: open `chrome://extensions`, enable Developer mode, click **Load unpacked** → `/home/shuraim/Desktop/BABU/projects /Ubuntu-Sky/chrome_extension`, copy the 32-character extension ID, and run `python3 -m ubuntu_sky.browser_host --install <EXTENSION_ID>`. Grant optional `tabs` or `https://chatgpt.com/*` access inside the extension popup when ready.
3. **Human conversation & physical desktop acceptance (`H01–H02`, `P02`)**: speak naturally in EN/HI/UR, test real interruptions and room noise, and try `"Show me where dark mode is"` / `"Turn it on"` in your live desktop session.
4. **Minimal acceptance demo once logged back in**: keep Chrome open on workspace 1 (with an existing ChatGPT tab if Chrome extension is installed), switch to workspace 3, launch `spidey`, and say or type `"Spidey, switch back to Chrome"` (or `"Spidey, switch back to ChatGPT"`).
5. **Wayland / provider limits**: GNOME Shell 46 caches ESM modules per login; double-Escape global capture is not exposed without prohibited keylogging (`Ctrl+Alt+Space` / red STOP / panel stop / `spidey stop` provide immediate protection); Chrome 159 requires manual unpacked loading for `chrome_extension/`.
