# SPIDEY Phase 3 Handover

Updated: 2026-12-16 (Antigravity resumed after Copilot checkpoint `ef0ceb4`)

## Repository & checkpoint history

- Repository: `/home/shuraim/Desktop/BABU/projects /Ubuntu-Sky`, branch `master` (local only; never pushed).
- `2cd8ba1` — Phase 2 baseline before Phase 3.
- `9fb1544` — Original Phase 3 source preservation (including `_serviceActionDepth` transition hold in `desktopService.js`).
- `d17e1cf` — Copilot continuation and `--only G02` verification.
- `ef0ceb4` — Copilot continuation checkpoint reference doc.
- `eb86980` — Antigravity resume checkpoint preserving Copilot's uncommitted `poc/09_gnome46_integration.py` edits (`--skip G02` and Qt Wayland fixture).

## Completed in this resumed run

1. **Nested GNOME Shell 46 integration (`G01`, `G03`, `G04`, `G05`, `P01`)**:
   - Executed `.venv/bin/python -m py_compile poc/09_gnome46_integration.py && .venv/bin/python -u poc/09_gnome46_integration.py --skip G02` → **exit 0, all 5 passed** (`G01` 30/30 `p50=127.9ms` `p95=191.9ms` `max=201.2ms`; `G03` 10/10 cycles; `G04` closed-zero-launch / open=1 / repeat=`already_active` / new_window=2; `P01` non-reactive circle/note/`clear_one`/`clear_all`, zero focus theft; `G05` 10/10 reloads, 11 unique epochs, stale rejected, offline switch verified).
   - Copilot's `--only G02` run (`d17e1cf`) already passed against the identical `desktopService.js` SHA-256 (`44c421289a283386471dc90a43150b37ffe656e9548463e52ff8506a36cc73be`), which was unchanged since `9fb1544`.
2. **Installed GNOME Shell extension synchronized safely**:
   - Backed up previous installed copy to `~/.local/share/spidey-phase3-backups/extension_pre_sync_20261216/spidey@local` (mode `700`).
   - Copied repo `gnome_extension/spidey@local/` → `~/.local/share/gnome-shell/extensions/spidey@local/`.
   - Verified `diff -rq` identical, SHA-256 match for `desktopService.js` (`44c421289a...`) and `extension.js` (`20e223b3ae...`), and CLI `/home/shuraim/.local/bin/spidey` identical to `bin/spidey`.
   - `gnome-extensions info spidey@local` shows `Enabled: Yes`, `State: ACTIVE`.
   - **No logout or Shell restart was performed.** Because GNOME Shell 46 caches ESM modules per session, log out and log back in once to load the updated `desktopService.js` into the active desktop session.
   - `$XDG_RUNTIME_DIR/spidey/` is empty while SPIDEY's Python app is stopped (expected; `desktop.sock` and `browser.sock` are created by the running SPIDEY app).
3. **Browser awareness & Native Messaging host fixes (`B01–B02`)**:
   - Fixed `BrowserTabInfo.ref` in `ubuntu_sky/desktop_bridge.py` to key by `profile_id` instead of `profile_alias` so multiple Chrome profiles sharing alias `"chrome"` never collide.
   - Fixed `detect_chrome_nmh_dirs`, `install_native_messaging_host`, and `uninstall_native_messaging_host` in `ubuntu_sky/browser_host.py` to honor `XDG_CONFIG_HOME` instead of hard-coding `~/.config`.
   - Added `poc/10_browser_bridge_e2e.py` exercising the real `bin/spidey-browser-host` stdio executable (32-bit native-endian framing), real `browser.sock`, real headless GNOME Shell 46, and real isolated Google Chrome window on Workspace 1: **`B01` 20/20 (`p50=8.5ms`, `p95=10.7ms`, `max=12.5ms`)** and **`B02` passed**.
   - Confirmed empirically that branded **Google Chrome `159.0.8154.58`** ignores `--load-extension` even with `--disable-features=DisableLoadExtensionCommandLineSwitch`; personal Chrome profile was untouched.
4. **Live Gemini (`gemini-4-live`), PipeWire AEC/VAD, STOP, privacy, and regression suite**:
   - Added quota-conscious `poc/11_phase3_live_gemini.py`: `P04` `local_only_mode` blocked cloud connection; live `gemini-4-live` (`aec=True`, `client_vad=True`) passed 4 turns (`EN` + synthetic fan noise `TTFA=407ms`, `false_barge=0`; `HI/UR/EN` code-switch `TTFA=439ms`; synthetic sustained barge-in confirmed & flushed; live `emergency_stop` flushed in `6.17ms`; `ERRORS=[]`).
   - `.venv/bin/python poc/07_audio_aec_vad.py` passed (`90` 20 ms frames, `false_barge_ins=0`, `adaptive_noise_floor=0.00150`).
   - `P03` direct `GenerationCoordinator.trigger_stop` (30x): `p50=1.57µs`, `p95=3.14µs`, `max=11.09µs`. Baseline RSS `86.0 MB`.
   - Isolated `.venv/bin/pytest -v`: **`42 passed in 17.49s`**.

## Remaining user-only / honest gaps

1. **Session reload**: Log out and back in once so the active GNOME Shell 46 loads the newly synced `desktopService.js`.
2. **Manual Chrome extension install (optional tab bridge)**: Load `chrome_extension/` via `chrome://extensions` → Developer mode → **Load unpacked**, then run `bin/spidey-browser-host --install <32-char-id>` (or `python3 -m ubuntu_sky.browser_host --install <id>`).
3. **Human microphone & UI steering tests (`H01–H02`, `P02`)**: Not run automatically (require real human speech, ambient noise, and interactive desktop steering in the live session).
4. **Extended 1 FPS live screen-share profiling (`P04`)**: Not run in headless mode without an interactive portal ScreenCast grant.

See [PHASE3_REPORT.md](PHASE3_REPORT.md) and [TEST_REPORT.md](TEST_REPORT.md) for the full ID-by-ID status table and rollback instructions.
