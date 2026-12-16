# SPIDEY Phase 3 Handover

Updated: 2026-12-16

## Recovered repository state

- Repository: `Ubuntu-Sky`, branch `master`.
- Phase 2 baseline: `2cd8ba1` (`Checkpoint: SPIDEY Phase 2 baseline before Phase 3`).
- Local Phase 3 source checkpoint: `9fb1544` (`Checkpoint: SPIDEY Phase 3 handover state`).
- The handover checkpoint captured the existing modified and untracked Phase 3 implementation before this continuation. It did not include `.env`, databases, runtime state, or private configuration. A credential-pattern scan found no embedded key or private-key patterns in the changed files.
- The worktree was clean immediately after that checkpoint. Subsequent changes are the isolated G02 runner and the Phase 3 handover/report documentation.
- No standalone Phase 3 specification or saved `G02_TRACE` was found in the repository. `DEVELOPMENT.md`, `README.md`, `CHANGELOG.md`, `TEST_REPORT.md`, the Phase 3 tests, and `poc/09_gnome46_integration.py` are the available project evidence. The supplied development brief is the only full Phase 3 requirements source available in this handover.

## Recovered implementation

The Phase 3 implementation was already substantial and was preserved, not rewritten:

- Mutter/GNOME Shell window and workspace snapshots, focus history, activation verification, and extension integration: `gnome_extension/spidey@local/desktopService.js`.
- Typed state, candidate ranking, dynamic workspace identity, authenticated local desktop IPC, and action routing: `ubuntu_sky/desktop_state.py`, `ubuntu_sky/desktop_bridge.py`, `ubuntu_sky/desktop_tools.py`, `ubuntu_sky/intent_router.py`.
- Mutation policy, one-use approval, cancellation generations, and request serialization: `ubuntu_sky/security.py`.
- Optional private Chrome tab bridge and scoped Manifest V3 extension: `ubuntu_sky/browser_host.py`, `chrome_extension/`.
- Conversation turn, language, task continuity, audio and retention work remains in the Phase 2/3 Python modules; relevant regression coverage is in `tests/test_phase2_continuity_and_retention.py` and `tests/test_phase3_desktop_and_security.py`.

The Phase 3 automated tests cover U01–U08, S01, desktop IPC authentication, action scoping, candidate identity and ambiguity, multilingual turn intent, and audio cancellation boundaries. The nested compositor PoC contains G01–G05 and P01 scenarios.

## G02 investigation

- No earlier `G02_TRACE` or prior task record was available locally.
- The current GNOME Shell service already records eligible external focus changes, excludes SPIDEY windows from desktop candidates, records previous focus before an explicit activation, and updates MRU only after activation is verified.
- The historical failure could not be reproduced from the supplied local evidence, so its original root cause is **not established**. No speculative `desktopService.js` fix was made.
- Added `--only G02` to `poc/09_gnome46_integration.py`. This runs the G02 scenario in a temporary `dbus-run-session`/headless GNOME Shell environment with isolated runtime/config/data and Chrome profile directories. It skips unrelated G01 and later scenarios; its G02 assertions are unchanged. A temporary Qt Wayland window supplies the non-Chrome focus target because GTK fixture applications could not open the isolated display in this environment.
- Current reproduction passed: MRU selection 10/10, explicit workspace override 10/10, previous Chrome window 10/10, already-active 10/10, minimized restore 1/1, modal blocking 1/1, maximized state observed, and equal-rank tie returned `ambiguous`.
- The trace showed Chrome windows gaining recency ranks after verified activation and the previous-window handle changing with focus, consistent with the assertions. This validates current G02 behavior; it does not prove what caused the earlier report.

## Verification completed

| Check | Result | Scope |
|---|---|---|
| `.venv/bin/pytest -q` | **42 passed** | Local unit/component tests; includes mocked/fake-device Phase 3 coverage |
| `.venv/bin/pytest -q tests/test_phase3_desktop_and_security.py` | **9 passed** | Focused Phase 3 unit and mocked IPC/security tests |
| `.venv/bin/python -u poc/09_gnome46_integration.py --only G02` | **Passed** | Nested GNOME Shell 46 + Chrome G02 scenario; not the logged-in user session |
| `.venv/bin/python -m py_compile poc/09_gnome46_integration.py` | **Passed** | PoC syntax |
| `node --check gnome_extension/spidey@local/desktopService.js` | **Passed** | JavaScript syntax |

The complete G01–G05/P01 nested PoC was not run to completion. The original fixture setup could not observe `gnome-text-editor` / `gnome-calculator` windows because those GTK applications failed to open the headless display. No user desktop restart, logout, shell reload, or live Gemini API request was performed.

## Remaining work / limitations

1. Establish the historical G02 failure cause if the original trace becomes available; current code passes the isolated reproduction.
2. Run G01, G03–G05 and P01 acceptance cases in a supported nested GNOME test environment. Keep the existing assertions strict.
3. Validate browser tab permission prompting and native-messaging interactions in Chrome; the local security/unit tests are not a live Chrome test.
4. Perform logged-in GNOME Wayland validation only with explicit coordination; no session changes are made automatically.
5. Live Gemini, live microphone/speaker, synthetic audio integration, and genuine human conversation were not exercised in this continuation. Phase 2 results in `TEST_REPORT.md` are historical reports, not a fresh run.

## Resume instructions

- Start the assistant with `./run.sh` from the repository or `spidey` after installation; approve the normal Wayland portal dialogs when prompted.
- Run all local tests with `.venv/bin/pytest -q`.
- Run only G02 safely in an isolated nested compositor with `.venv/bin/python -u poc/09_gnome46_integration.py --only G02`.
- The G02 command uses temporary directories and terminates its spawned compositor/app processes. It does not restart or log out the active desktop.
- The source-preservation checkpoint is `9fb1544`; the continuation implementation/report checkpoint is `d17e1cf` (`Checkpoint: SPIDEY Phase 3 continuation and verification`), also recorded in `PHASE3_REPORT.md`.
