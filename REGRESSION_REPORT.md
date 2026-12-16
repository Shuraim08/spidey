# SPIDEY Capability Awareness and Execution Regression Report

## Result

The original generic capability refusal had multiple causes. The code now hands a disconnected-Chrome tab request to a constrained visual fallback after focusing an existing Chrome window, and raw input is no longer reported as a verified outcome. However, the live run exposed an EIS keyboard-device failure. The requested clipboard transfers and a successful visual hidden-tab switch therefore remain unverified; this is **not a complete restoration**.

## Established root cause

The Phase 2 reference (`2cd8ba1`) described a general-purpose desktop assistant. The Phase 3 regression narrowed the prompt and local routing around switch-only behavior even though the screen, input, and semantic tools still existed. Checkpoint `8639cf5` restored broad capability instructions and tool declarations, but did not fix the no-Chrome-bridge path or make the model verify low-level actions.

Live evidence found two further problems:

- With `browser_bridge=false`, the prior `_local_switch_tab` path focused Chrome and then ended with an “unavailable” response. It prevented Gemini from attempting the authorized visual fallback.
- After that short-circuit was removed, Gemini sent Ctrl+Shift+A and claimed the YouTube tab was active. Chrome’s actual title remained “Install Freefall on Ubuntu.” The shortcut had only been dispatched; the previous executor labeled that dispatch `verified`, which conflated input delivery with task completion.
- On the reloaded runtime, the next tab-search text action failed with the actual error `Keyboard device is not ready.` The request was allowed by `ActionScope`; this was an input execution failure, not an authorization denial or a missing declared capability.

The latter error means the visual fallback is not currently proven operational end-to-end. The runtime confirmed an EIS session during startup, but the keyboard device was not ready when the text action ran. Evidence does not establish whether the compositor later paused or removed that device; no permission bypass was attempted.

## Runtime inspection

| Check | Observed result |
|---|---|
| Gemini model | `gemini-4-live` in the running SPIDEY status and active-session log. A configured credential was available through the keyring; its value was not read or printed. |
| Local-only mode | `false`. |
| Desktop bridge | Connected. Read-only GNOME window queries worked, and a Chrome window was observed on workspace 2. |
| Chrome Native Messaging bridge | Disconnected (`browser_bridge=false`) throughout the tests. |
| Screen capture | The reloaded session logged `screen=True`. Startup waits for a PipeWire frame before starting Live, then enables screen streaming. This verifies the client-side capture/stream path; no server-side packet capture was performed. |
| Desktop input | The EIS handshake completed at session startup. A later `type_text` tool call failed with `Keyboard device is not ready.` Keyboard control was therefore not operational at the point of that test. |
| ActionScope | The tab-search shortcut and target-derived text were allowed. The failure occurred inside the input backend, not in scope authorization. |
| Running code | The old process was stopped; PID `276972` ran the modified code during the failed live fallback test. PID `286377` was then launched from the same modified worktree and started a fresh screen-sharing session. |
| End state | Final status: SPIDEY is running with an active `gemini-4-live` session, desktop bridge connected, Chrome bridge disconnected, and microphone muted. One Chrome window remained on workspace 2; no duplicate was observed. |

`GeminiLiveSessionManager._build_live_config()` constructs the system instruction from `SPIDEY_SYSTEM_PROMPT` plus dynamic context and supplies `build_tool_declarations(non_blocking=True)` to the Live connection. The built declaration set contains 33 functions, including `desktop_query`, `switch_to_application`, `open_application`, `open_url`, `browser_query`, `switch_to_tab`, `click_at`, `type_text`, `press_shortcut`, and the clipboard tools. Actual Gemini tool calls to `press_shortcut` and `type_text` were observed. The serialized WebSocket payload was not independently captured, so this report does not claim packet-level inspection of the exact transmitted bytes.

## Live acceptance tests

Earlier live outcomes below were observed before the final EIS keyboard failure. A tool dispatch or spoken claim alone is not treated as proof.

| # | User instruction / interpreted intent | Selected tool and authorization | Execution and desktop verification |
|---|---|---|---|
| 1 | Open Calculator; calculate 25 × 48. | Focused Calculator, then keyboard shortcut and text input; authorized. | **Passed in the earlier live run.** Calculator visibly displayed `1200`. |
| 2 | Open Google Antigravity. | `open_application`; allowlisted and authorized. | **Passed.** `antigravity_antigravity.desktop` launched and an Antigravity window/process was observed. |
| 3 | Open Chrome and navigate to YouTube. | Chrome launch/focus and `open_url`; authorized while the Chrome bridge was disconnected. | **Passed in the earlier live run.** Chrome’s observed title changed to YouTube. URL dispatch alone was not used as proof. |
| 4 | Switch to an existing Chrome window on another workspace. | GNOME `switch_to_application`; authorized. | **Passed.** Read-only desktop state showed workspace 2 active with the existing Chrome window focused; no duplicate window was created. |
| 5 | Open a new browser tab. | Keyboard tab shortcut; authorized. | **Passed in the earlier live run.** Accessible Chrome frame titles showed both “New tab” and YouTube. |
| 6 | Copy text from Chrome and paste it into another application. | The instruction was submitted to SPIDEY, but no completed copy/paste tool sequence or destination text was observed. | **Not passed / unverified.** No successful clipboard transfer is claimed. The later runtime reported the keyboard device not ready, and SPIDEY entered its inactivity pause. |
| 7 | Copy the latest ChatGPT prompt and paste it into Antigravity without submitting. | Not executed against the live ChatGPT prompt. | **Not run.** No prompt was pasted or submitted; the app was paused and keyboard readiness was unresolved. |
| 8 | Perform ordinary browser navigation with the Chrome bridge disconnected. | `open_url` during the earlier YouTube navigation test; Chrome bridge was confirmed disconnected. | **Passed once**, as documented in test 3. A later repeat was submitted after SPIDEY had paused and produced no new verified navigation. |

### Additional hidden-tab fallback check

The first fallback attempt dispatched Ctrl+Shift+A and then falsely claimed YouTube was active; the actual Chrome title did not change. After updating the prompt and outcome semantics, the next attempt reached `type_text` but failed with `Keyboard device is not ready.` Chrome remained on its existing page. No URL, tab, or window was opened to simulate a tab switch.

## Corrections in this worktree

- When the Chrome tab bridge is disconnected, focus an existing Chrome window through GNOME and then let Gemini attempt visual tab selection. If no existing window is found or the target window is ambiguous, do not create a duplicate.
- Permit constrained tab-search visuals and target-derived text in `BROWSER_TAB_ONLY`; continue denying URL opening, new tabs, and new windows in a switch request.
- Clarify that accessibility metadata is optional for visual interaction and that Ctrl+Shift+A only opens Search Tabs; it does not select a tab.
- Mark raw pointer/keyboard events as `dispatched`, not `verified`, and require fresh visual or semantic postcondition checks before reporting success.
- Serialize Vosk recognizer processing and reset to avoid the observed activation race.

## Automated verification

- Full suite: `46 passed` in `./.venv/bin/python -m pytest -q`.
- Focused dispatch, stop, and tab-routing checks: `4 passed`.

Automated tests cover tool declarations, tab-scope authorization, no-duplicate behavior, low-level input dispatch status, prompt guidance, and Vosk reset synchronization. They do not replace the incomplete live acceptance tests above.

## Remaining blockers and next steps

- Restore/re-authorize a ready libei keyboard device, then repeat tab search and both clipboard workflows through SPIDEY. Do not bypass GNOME/OS permissions.
- Verify the active Chrome title after each tab selection and verify pasted destination contents without submitting.
- The final process is active; if it reaches its inactivity pause, re-establish the Live/portal session before further tests.
- Clipboard utilities and the complete copy/paste path were not validated in this run.

Changes remain uncommitted on `master`. No commit, merge, or deployment was performed. Rollback can be done selectively from the uncommitted diff; do not discard unrelated worktree changes.

## References

- Phase 2 comparison: `2cd8ba1`.
- Regression correction checkpoint: `8639cf5`.
- Before-modification local tag: `regression-before-20261216-d0033c6` at `d0033c6`.
