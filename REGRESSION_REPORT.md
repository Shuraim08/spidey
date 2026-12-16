# SPIDEY Desktop Control & Keyboard Reliability Regression Report

## Phase 4 X11 Update (2026-12-16)

- **Resolved on Xorg (X11):** On Ubuntu 24.04 GNOME Shell 46 Xorg (`DISPLAY=:0`, `2880×1800`), general-purpose desktop control (mouse movement/clicking, Unicode clipboard-backed typing, keyboard shortcuts, workspace switching, non-duplicating existing-window activation, browser tab/URL navigation, and 20× consecutive cross-application clipboard/keyboard rounds) is restored and verified via `ubuntu_sky/x11_backend.py`, `ubuntu_sky/desktop_tools.py`, `poc/12_x11_native.py`, and `poc/13_phase4_x11_live_acceptance.py`.
- **Multiline ChatGPT → Editor transfer:** Verified copying a multiline prompt from an isolated Chrome `/chatgpt` mock tab into `gnome-text-editor` and a disposable VS Code scratch buffer (kept unsubmitted), while verifying non-duplicating `open_application("Google Antigravity")` focus activation without touching the user's live Antigravity composer.
- **Wayland `libei` status:** Preserved in `ubuntu_sky/screen_pipewire.py` / `ubuntu_sky/desktop_bridge.py` (`59 passed` automated suite); not re-run live on Wayland during Phase 4 because the host is running Xorg.
- See [PHASE4_X11_REPORT.md](PHASE4_X11_REPORT.md) for complete benchmarks and test tables.

---

# SPIDEY libei Keyboard Reliability Regression Report (Historical Phase 3)

## Result

**Not resolved end-to-end.** The native input lifecycle has been hardened and its automated checks pass, but no post-change live keyboard task reached a verified desktop result. In particular, the required ChatGPT-to-Antigravity transfer was not run and must not be reported as successful.

## Established native-input failure and correction

The reported live error was `Keyboard device is not ready.` Actual `press_shortcut` and `type_text` calls had reached the input backend; the failure was not an ActionScope denial or a missing Gemini function declaration.

Comparison with Phase 2 (`2cd8ba1`) found that the native C and portal setup already contained the same latent polling/lifecycle weakness. The Python dispatcher regularly called `sky_ei_poll_and_dispatch(ctx, 0)`, while the C implementation skipped `poll()` for a zero timeout. Consequently, the libei fd was not serviced on that path, so asynchronous device pause/resume and readiness transitions could be missed. The previous operation path also treated absent, paused, and disconnected devices alike instead of waiting for a legitimate resume event.

The checkpointed correction (`b7a2370`) now:

- Polls and dispatches libei events for zero-timeout checks.
- Tracks keyboard and pointer device states independently and wakes bounded readiness waits on state changes.
- Revalidates the device before dispatch, returns specific readiness/disconnection errors, and does not replay a press after reconnect.
- Tracks pressed keys/buttons so a release can be attempted after resume and during close; release errors are no longer silently discarded.
- Closes partially acquired portal resources and assigns startup resources early enough for cleanup.

An earlier interrupted Calculator attempt left a long expression beginning with repeated `5`s. That is evidence of a failed/interrupted action, not proof of the exact key-release failure mechanism; the screen did not show `1200`.

## Runtime and status discrepancy

| Component | Evidence and what the status means |
|---|---|
| Gemini Live | The configured model is `gemini-4-live`. The UI text `Connected (gemini-4-live)` is emitted when the Live session supervisor connects; it reports the Gemini connection, not desktop-control health. |
| Runtime state / IPC | IPC `state` is the cached `_current_state` updated by status signals. It is not a direct composite health check. A current-process verification at 19:08 found no `ubuntu_sky.app` process, no control socket, and an offline state file. The user-reported connected label therefore could not be tied to a live process at that time; a stale label is plausible but not proven. No restart was attempted after that verification. |
| Desktop bridge | `desktop_bridge` reports the GNOME Shell extension connection. It is separate from the RemoteDesktop portal and does not prove that EIS or PipeWire is ready. |
| RemoteDesktop portal / libei | The portal session and `WaylandInputController` are separate objects. Per-device keyboard/pointer readiness is available in the controller and was logged at session start, but is not included in the public IPC status. The latest recorded startup at 19:03 showed keyboard and pointer devices ready; this does not prove they remained ready afterward. |
| PipeWire | If the portal returns a PipeWire stream, startup waits for a first frame before the Live session starts. The log's `screen=True` records the requested setting, not ongoing frame freshness or Gemini receipt; neither is exposed in IPC. No server-side frame receipt was observed. |
| Browser bridge / local-only | The browser bridge was disconnected and local-only mode was false in the last live status. |
| Permissions | The user confirmed no GNOME permission dialog was visible. No OS permission was bypassed. |

These components are tracked separately internally, but the floating label and status IPC do not expose enough independent state to distinguish a live Gemini socket from a valid portal session, fresh PipeWire frames, or ready keyboard devices. The current connected/dormant discrepancy is therefore not fully reconciled by runtime evidence.

## Live acceptance tests

No claim of success is based on a verbal model response or event dispatch alone.

| # | Instruction / intent | Tool and authorization | Observed execution and verification |
|---|---|---|---|
| 1 | Open Calculator and calculate 25 × 48. | A prompt asking to use the current Calculator window received a response that no active Calculator window was available; no keyboard tool attempt was evidenced. A later “open Calculator” prompt hit the local open-app route instead of completing the requested keyboard task. | **Not passed.** A second Calculator process/window was observed; only the test-created window was closed. The original Calculator remained. Its accessible expression fields were empty, and `1200` was never verified. |
| 2 | Open Antigravity and type a harmless sentence. | Not attempted in this live run. | **Not run.** |
| 3 | Open Chrome and navigate to YouTube. | Not attempted in this live run. | **Not run.** |
| 4 | Switch to an existing Chrome window on another workspace. | Not attempted in this live run. A separate setup request to switch to Calculator was mis-targeted by the local route: it returned candidate `A`, `appId=code_code.desktop`, `createdWindows=0`. | **Not passed / not a Chrome test.** The mis-targeting is evidence that the existing-window lookup needs further investigation. |
| 5 | Type into an application after workspace switching. | Not attempted. | **Not run.** |
| 6 | Copy/paste between Chrome and Antigravity. | Not attempted. | **Not run.** |
| 7 | Repeat keyboard operations after Gemini reconnection. | A new Live session startup was logged with keyboard and pointer readiness. No keyboard operation was performed afterward. | **Not passed / unverified.** |
| 8 | Repeat keyboard operations after inactivity and reactivation. | An inactivity timeout occurred; one subsequent session startup logged all input devices ready. After a later timeout, `voice` requests remained dormant/disconnected; a later startup logged readiness, but no keyboard operation followed. | **Not passed.** No post-reactivation keyboard operation was verified. |
| 9 | Verify emergency stop and explicitly authorized reactivation. | Not attempted. | **Not run.** |
| 10 | Copy the latest ChatGPT development prompt into Antigravity without submitting. | Not attempted. | **Not run — principal acceptance criterion remains unmet.** |

The Chrome Native Messaging bridge remained disconnected during this investigation. Ordinary visual browser navigation was not re-verified.

## Automated verification

- Full suite: `50 passed` (`.venv/bin/python -m pytest -q`).
- Native libei bridge compiled with `-Wall -Wextra`.
- Python `compileall` and `git diff --check` passed.

These checks do not replace the required live acceptance tests.

## Checkpoints and next steps

- Phase 2 reference: `2cd8ba1`.
- Regression-correction reference: `8639cf5`.
- Local native-input checkpoint: `b7a2370`.
- Do not declare the regression resolved until the live ChatGPT-to-Antigravity prompt transfer succeeds and the destination contents are independently verified without submission.
- Before any future restart, verify the process, its IPC peer, and state-file timestamp. Do not infer pending consent from a disconnected bridge, and do not restart repeatedly.
- Capture independent runtime values for Gemini connection, portal-session validity, PipeWire latest-frame age, and each libei device before/after workspace switches, inactivity, and stop/reactivation.
- Continue the remaining acceptance tests through the running SPIDEY application; record tool attempts, authorization, exact failures, and desktop postconditions.
