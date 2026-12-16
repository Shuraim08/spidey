# SPIDEY Critical Desktop-Control Regression Report

## Established root cause

The Phase 3 implementation did not remove the Wayland/libei input backend, PipeWire screen capture, or desktop tool declarations. The regression was caused primarily by the Phase 3 model policy and routing layer becoming too restrictive:

- The Gemini system prompt replaced the Phase 2 general desktop-operating instructions with switch-only rules.
- It told the model never to launch applications or open URLs in switch requests, but did not clearly restore equivalent positive instructions for ordinary open, navigation, search, typing, clicking, scrolling, clipboard, and multi-step operations.
- Phase 3 `ActionScopeKind` allowed `FULL_ASSISTANT` mutations, but the current prompt and local routing reduced ordinary navigation to ambiguous or switch-centric interpretations.
- The Chrome and GNOME bridges were treated as if they could replace visual control instead of supplementing it.
- The strict application allowlist omitted the installed Google Antigravity desktop entry.
- Clipboard copy/paste was not exposed as a direct safe function declaration, although visual Ctrl+C/Ctrl+V control remained possible.

No evidence established that ordinary desktop control was disabled globally. The live session, tool declarations, desktop permissions, and local input backend remain separate concerns.

## Phase 2 versus Phase 3

Phase 2 supplied a broader Gemini prompt that described SPIDEY as an active desktop assistant with mouse, keyboard, screen, launch, URL, task, and continuation capabilities.

Phase 3 added valuable workspace, window, browser-tab, task, safety, and generation-gating improvements, but also narrowed the Gemini prompt and routing language around existing-window/tab switching. The native input, URL, application, and screen tools were retained, so the correction is to restore general-purpose instructions and declarations without removing the stricter safeguards.

## Corrections implemented

- Restored explicit Gemini instructions for opening applications, URLs, browser tabs, search, clicking, typing, scrolling, copying, pasting, and multi-step desktop work.
- Added routing guidance distinguishing existing-window switching, existing-tab switching, opening URLs, opening new tabs/windows, and visual website interaction.
- Preserved switch-only scopes so switching never implicitly launches or duplicates.
- Preserved native `xdg-open`, libei mouse/keyboard, PipeWire frame, and Wayland control as the ordinary fallback.
- Added `open_browser_tab`, `search_web`, `read_clipboard`, `copy_selected_text`, `write_clipboard`, and `paste_from_clipboard` function declarations and execution paths.
- Added Google Antigravity to the desktop application allowlist for the installed desktop entries.
- Added prompt and tool-declaration regression tests.

## Automated verification

Final automated result:

- `44 passed` in `./.venv/bin/python -m pytest -q`

Focused desktop/security suite:

- `19 passed` in `./.venv/bin/python -m pytest -q tests/test_ubuntu_sky.py tests/test_phase3_desktop_and_security.py`

These tests verify declarations, scope boundaries, control-off behavior, coordinate normalization, Antigravity allowlisting, and existing desktop security behavior.

## Live verification

Live Gemini desktop acceptance verification could not be performed in this session because no Gemini API credential is configured. The environment also could not provide a real authenticated Gemini Live session or visually observed desktop actions.

The user-facing live checks required by the regression request remain:

- Open Google and search.
- Open YouTube in a new tab.
- Navigate to a URL.
- Click, scroll, and download.
- Switch existing Chrome windows and ChatGPT tabs.
- Open a new Chrome window.
- Repeat navigation with the Chrome bridge disconnected.
- Perform the ChatGPT-to-Antigravity copy/paste workflow.
- Open Calculator, VS Code, Antigravity, and Chrome and verify real desktop state.

No live result is claimed by this report.

## Remaining limitations

- Clipboard helpers require `wl-copy` and `wl-paste` tools in the live Wayland environment.
- Opening a browser tab in an arbitrary browser still depends on native browser focus and Ctrl+T/Ctrl+L behavior.
- Download completion must be verified by observing the browser and the destination, not by tool dispatch alone.
- Existing-tab switching requires the Chrome bridge for exact hidden-tab discovery; without it, visual Chrome switching remains available and must not silently create duplicates.

## Checkpoints

- Before-modification checkpoint: local tag `regression-before-20261216-d0033c6` at `d0033c6`.
- Final local Git checkpoint: will be recorded in the commit that contains this report and the correction.
