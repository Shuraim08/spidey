#!/usr/bin/env python3
"""Phase 4 integrated X11 + Gemini Live real-world acceptance suite.

Executes real X11 window/workspace management, XTest mouse/keyboard/clipboard
operations, 2880x1800 screen capture, and live Gemini Live (`gemini-4-live`)
tool/session verification on the active Xorg session (`DISPLAY=:0`), using
disposable test windows and a temporary Chrome profile so the user's personal
Chrome profile and active Antigravity composer are never altered.
"""

from __future__ import annotations

import http.server
import json
import os
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

from PySide6 import QtCore, QtWidgets

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ubuntu_sky.app import QtClipboardBroker
from ubuntu_sky.audio_dsp import AudioIntelligenceProcessor
from ubuntu_sky.audio_io import AudioPlayback
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import ActionScope, ActionScopeKind, GenerationCoordinator
from ubuntu_sky.task_manager import PersistentTaskManager
from ubuntu_sky.x11_backend import (
    X11Connection,
    X11InputController,
    X11Monitor,
    X11ScreenCapture,
    X11WindowManager,
)

MULTILINE_PROMPT = (
    "SPIDEY Phase 4 X11 Transfer Check:\n"
    "1. Verify Chrome -> clipboard -> editor multiline fidelity.\n"
    "2. Keep composer unsubmitted for manual review."
)


LINK_HIT = threading.Event()


class _TestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/target"):
            LINK_HIT.set()
            html = (
                "<!doctype html><html><head><title>SPIDEY_LINK_VERIFIED</title></head>"
                "<body style='font-family:sans-serif;padding:40px'><h1>SPIDEY_LINK_VERIFIED</h1></body></html>"
            )
        elif self.path.startswith("/chatgpt"):
            escaped = MULTILINE_PROMPT.replace("&", "&amp;").replace("<", "&lt;")
            html = (
                "<!doctype html><html><head><title>ChatGPT Mock Conversation</title></head>"
                "<body style='margin:0;padding:40px;font-family:sans-serif'>"
                "<h2>ChatGPT Prompt</h2>"
                f"<textarea id='p' style='position:fixed;inset:10vh 5vw;width:90vw;height:80vh;font-size:16px' autofocus>{escaped}</textarea>"
                "<script>window.onload=()=>{const el=document.getElementById('p');el.focus();el.select();};</script>"
                "</body></html>"
            )
        else:
            html = (
                "<!doctype html><html><head><title>SPIDEY_LINK_START</title></head>"
                "<body style='margin:0;display:flex;align-items:center;justify-content:center;height:100vh'>"
                "<a id='go' href='/target' style='position:fixed;inset:0;width:100vw;height:100vh;display:flex;align-items:center;justify-content:center;font-size:48px;background:#25231F;color:#F3ECE1;text-decoration:none'>"
                "SPIDEY_TEST_LINK</a>"
                "</body></html>"
            )
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        return


def _wait_until(pred, timeout_s: float = 10.0, step_s: float = 0.15):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        val = pred()
        if val:
            return val
        time.sleep(step_s)
    return None


def _win_center_norm(_conn: X11Connection, win_id: str) -> tuple[int, int]:
    try:
        out = subprocess.check_output(["xwininfo", "-id", str(win_id)], text=True, timeout=2)
        vals: Dict[str, int] = {}
        for line in out.splitlines():
            line = line.strip()
            for k in ("Absolute upper-left X:", "Absolute upper-left Y:", "Width:", "Height:"):
                if line.startswith(k):
                    vals[k] = int(line.split(":", 1)[1].strip())
        cx = vals["Absolute upper-left X:"] + vals["Width:"] * 0.5
        cy = vals["Absolute upper-left Y:"] + vals["Height:"] * 0.55
        return max(10, min(990, int(cx * 1000 / 2880))), max(10, min(990, int(cy * 1000 / 1800)))
    except Exception:
        return (500, 500)


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)

    # Start local HTTP test server
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _TestHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    conn = X11Connection(os.environ.get("DISPLAY", ":0"))
    wm = X11WindowManager(conn)
    snap_initial = wm.snapshot()
    orig_focus = snap_initial.focus
    orig_ws = snap_initial.active_ws_number

    screens = qt_app.screens()
    monitors = [
        X11Monitor(
            s.name(),
            (s.geometry().x(), s.geometry().y(), s.geometry().width(), s.geometry().height()),
            (s.geometry().x(), s.geometry().y(), s.geometry().width(), s.geometry().height()),
            float(s.devicePixelRatio() or 1.0),
        )
        for s in screens
    ]
    broker = QtClipboardBroker(qt_app)
    orig_clipboard = broker.snapshot()

    td = tempfile.mkdtemp(prefix="spidey_p4_live_")
    chrome_prof = os.path.join(td, "chrome_prof")
    os.makedirs(chrome_prof, mode=0o700, exist_ok=True)
    Path(chrome_prof, "First Run").write_text("", encoding="utf-8")
    scratch_file = os.path.join(td, "spidey_vscode_scratch.txt")
    Path(scratch_file).write_text("", encoding="utf-8")

    coord = GenerationCoordinator()
    bridge = DesktopBridgeServer(enforce_shell_dbus_pid=False)
    # Run without overwriting live runtime sockets by using router + X11 native backend directly
    router = IntentRouter(bridge, coord, native_desktop=wm, allow_desktop_control=True)

    def _paste_x11(text: str, cancel_ev: Any) -> None:
        snap_cb = broker.snapshot()
        try:
            broker.write_text(text)
            if cancel_ev is not None and cancel_ev.is_set():
                raise InterruptedError("cancelled")
            input_ctrl.hotkey(["ctrl", "v"])
            time.sleep(0.15)
        finally:
            if broker.read_text() == text:
                broker.restore(snap_cb)

    input_ctrl = X11InputController(conn, monitors, paste_text=_paste_x11)
    cap = X11ScreenCapture(conn.display_name, fps=1.0, cursor_position=lambda: tuple(float(v) for v in conn.pointer()))
    cap.start()
    cap.wait_for_frame(timeout_sec=5.0)

    mem = MemoryStore(Path(td) / "mem.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)
    conv = ConversationTurnManager(base_eot_ms=900, adaptive_eot=True)
    executor = DesktopActionExecutor(
        input_ctrl,
        cap,
        task_manager=tm,
        bridge=bridge,
        router=router,
        coordinator=coord,
        allow_desktop_control=True,
        require_confirm_consequential=True,
        clipboard_read=broker.read_text,
        clipboard_write=broker.write_text,
        screen_bounds=input_ctrl.logical_bounds,
    )

    spawned_procs: List[subprocess.Popen[Any]] = []
    results: Dict[str, Any] = {}

    def run_exec(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        # Run executor in worker thread while pumping Qt events so QtClipboardBroker signals complete!
        box: Dict[str, Any] = {}
        done = threading.Event()
        tid = coord.begin_user_turn()
        tok = coord.make_token(turn_id=tid, timeout_sec=12.0)

        def worker() -> None:
            try:
                box["res"] = executor.execute(
                    tool,
                    args,
                    token=tok,
                    scope=ActionScope(kind=ActionScopeKind.FULL_ASSISTANT, trusted_text="acceptance"),
                )
            except BaseException as exc:
                box["err"] = repr(exc)
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        while not done.is_set():
            qt_app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
            time.sleep(0.01)
        return box.get("res") or {"status": "error", "error": box.get("err")}

    def pump_sleep(sec: float) -> None:
        end = time.monotonic() + sec
        while time.monotonic() < end:
            qt_app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
            time.sleep(0.01)

    try:
        # ------------------------------------------------------------------
        # 1. Calculator: Open Calculator & compute 125 * 48 = 6000
        # ------------------------------------------------------------------
        before_ids = {w.id for w in wm.snapshot().windows}
        calc_p = subprocess.Popen(["gnome-calculator"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spawned_procs.append(calc_p)
        calc_win = _wait_until(
            lambda: next((w for w in wm.snapshot().windows if w.id not in before_ids and "calc" in ((w.app_id or "") + " " + w.wm_class).lower()), None),
            timeout_s=8.0,
        )
        assert calc_win is not None, "Calculator window did not appear"
        wm.activate_window(calc_win.id)
        pump_sleep(0.6)
        run_exec("write_clipboard", {"text": "125*48", "paste": True})
        pump_sleep(0.2)
        run_exec("press_key", {"key": "enter"})
        pump_sleep(0.5)
        r_copy = run_exec("copy_selected_text", {})
        calc_val = (r_copy.get("text") or "").strip().replace(",", "")
        results["01_calculator_125x48"] = {"status": "pass" if calc_val == "6000" else "fail", "observed": calc_val}
        print("01_calculator_125x48:", results["01_calculator_125x48"], flush=True)
        calc_p.terminate()

        # ------------------------------------------------------------------
        # 2. Open/focus Google Antigravity without duplicate
        # ------------------------------------------------------------------
        ag_before = [w for w in wm.snapshot().windows if "antigrav" in ((w.app_id or "") + " " + w.title).lower()]
        r_ag = run_exec("open_application", {"app": "Google Antigravity"})
        ag_after = [w for w in wm.snapshot().windows if "antigrav" in ((w.app_id or "") + " " + w.title).lower()]
        results["02_open_antigravity"] = {
            "status": "pass" if (r_ag.get("status") in ("verified", "already_active") and len(ag_after) == len(ag_before)) else "fail",
            "result": r_ag,
            "count_before": len(ag_before),
            "count_after": len(ag_after),
        }
        print("02_open_antigravity:", results["02_open_antigravity"], flush=True)

        # ------------------------------------------------------------------
        # 3. Open VS Code (with disposable scratch file)
        # ------------------------------------------------------------------
        before_ids = {w.id for w in wm.snapshot().windows}
        vsc_p = subprocess.Popen(["code", "--new-window", scratch_file], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spawned_procs.append(vsc_p)
        vsc_win = _wait_until(
            lambda: next((w for w in wm.snapshot().windows if w.id not in before_ids and "code" in ((w.app_id or "") + " " + w.wm_class).lower()), None),
            timeout_s=12.0,
        )
        results["03_open_vscode"] = {"status": "pass" if vsc_win is not None else "fail", "window": vsc_win.id if vsc_win else None}
        print("03_open_vscode:", results["03_open_vscode"], flush=True)

        # ------------------------------------------------------------------
        # 4-7. Isolated Chrome: link click, YouTube tab, Google search
        # ------------------------------------------------------------------
        before_ids = {w.id for w in wm.snapshot().windows}
        ch_p = subprocess.Popen(
            [
                "google-chrome",
                f"--user-data-dir={chrome_prof}",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-position=0,0",
                "--window-size=2880,1800",
                "--new-window",
                f"http://127.0.0.1:{port}/link",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spawned_procs.append(ch_p)
        ch_win = _wait_until(
            lambda: next((w for w in wm.snapshot().windows if w.id not in before_ids and "chrome" in ((w.app_id or "") + " " + w.wm_class).lower()), None),
            timeout_s=10.0,
        )
        assert ch_win is not None, "Isolated Chrome test window did not appear"
        wm.activate_window(ch_win.id)
        _wait_until(
            lambda: any(w.id == ch_win.id and "SPIDEY_LINK_START" in w.title for w in wm.snapshot().windows),
            timeout_s=5.0,
        )
        pump_sleep(0.8)
        cx, cy = _win_center_norm(conn, ch_win.id)
        r_click = run_exec("click_at", {"x": cx, "y": cy, "button": "left"})
        link_ok = bool(_wait_until(
            lambda: LINK_HIT.is_set() or any(w.id == ch_win.id and "SPIDEY_LINK_VERIFIED" in w.title for w in wm.snapshot().windows),
            timeout_s=8.0,
        ))
        if not link_ok:
            cur_titles = [(w.id, w.title) for w in wm.snapshot().windows if w.id == ch_win.id]
            print("07_debug_ch_win:", cur_titles, "active:", wm.connection.active_window(), "link_hit:", LINK_HIT.is_set(), flush=True)
        results["07_click_hyperlink"] = {"status": "pass" if link_ok else "fail", "click_res": r_click}
        print("07_click_hyperlink:", results["07_click_hyperlink"], flush=True)

        # New tab to YouTube & Google search inside isolated Chrome window
        wm.activate_window(ch_win.id)
        pump_sleep(0.2)
        r_yt = run_exec("open_browser_tab", {"url": "https://www.youtube.com"})
        pump_sleep(0.8)
        wm.activate_window(ch_win.id)
        pump_sleep(0.2)
        r_search = run_exec("open_browser_tab", {"url": "https://www.google.com/search?q=Ubuntu+24.04"})
        pump_sleep(0.8)
        results["05_youtube_tab_and_06_google_search"] = {
            "status": "pass" if (r_yt.get("status") == "ok" and r_search.get("status") == "ok") else "fail",
            "youtube": r_yt,
            "google_search": r_search,
        }
        print("05_06_browser_nav:", results["05_youtube_tab_and_06_google_search"], flush=True)

        # ------------------------------------------------------------------
        # 8-9. Switch workspace & switch to existing Chrome without duplicate
        # ------------------------------------------------------------------
        cur_ws = wm.snapshot().active_ws_number
        target_ws = 0 if cur_ws != 0 else 1
        r_ws1 = wm.switch_workspace(target_ws)
        r_ws2 = wm.switch_workspace(cur_ws)
        results["09_workspace_switch"] = {
            "status": "pass" if (r_ws1.get("status") == "verified" and r_ws2.get("status") == "verified") else "fail",
            "to": r_ws1,
            "back": r_ws2,
        }
        print("09_workspace_switch:", results["09_workspace_switch"], flush=True)

        if orig_focus:
            wm.activate_window(orig_focus)
            pump_sleep(0.25)
        chrome_count_before = len([w for w in wm.snapshot().windows if "chrome" in ((w.app_id or "") + " " + w.wm_class).lower()])
        r_sw_ch = wm.activate_window(ch_win.id)
        chrome_count_after = len([w for w in wm.snapshot().windows if "chrome" in ((w.app_id or "") + " " + w.wm_class).lower()])
        results["08_switch_chrome_no_dup"] = {
            "status": "pass" if (r_sw_ch.get("status") == "verified" and chrome_count_after == chrome_count_before) else "fail",
            "res": r_sw_ch,
            "count": chrome_count_after,
        }
        print("08_switch_chrome_no_dup:", results["08_switch_chrome_no_dup"], flush=True)

        # ------------------------------------------------------------------
        # 10-12. Copy multiline prompt from mock ChatGPT tab -> Text Editor & VS Code composer
        # ------------------------------------------------------------------
        wm.activate_window(ch_win.id)
        pump_sleep(0.4)
        run_exec("press_shortcut", {"keys": ["ctrl", "l"]})
        pump_sleep(0.25)
        run_exec("write_clipboard", {"text": f"http://127.0.0.1:{port}/chatgpt", "paste": True})
        pump_sleep(0.25)
        run_exec("press_key", {"key": "enter"})
        _wait_until(
            lambda: any(w.id == ch_win.id and "ChatGPT Mock" in w.title for w in wm.snapshot().windows),
            timeout_s=8.0,
        )
        pump_sleep(0.7)
        cx, cy = _win_center_norm(conn, ch_win.id)
        run_exec("click_at", {"x": cx, "y": cy, "button": "left"})
        pump_sleep(0.2)
        run_exec("press_shortcut", {"keys": ["ctrl", "a"]})
        pump_sleep(0.2)
        copied = run_exec("copy_selected_text", {})
        copied_ok = (copied.get("text") or "").strip() == MULTILINE_PROMPT
        if not copied_ok:
            print("10_12_debug_copied:", repr(copied), "ch_title:", [w.title for w in wm.snapshot().windows if w.id == ch_win.id], flush=True)

        # Launch Text Editor & paste
        before_ids = {w.id for w in wm.snapshot().windows}
        ed_p = subprocess.Popen(["gnome-text-editor", "--new-window"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        spawned_procs.append(ed_p)
        ed_win = _wait_until(
            lambda: next(
                (
                    w
                    for w in wm.snapshot().windows
                    if w.id not in before_ids
                    and ("text-editor" in ((w.app_id or "") + " " + w.wm_class).lower() or "texteditor" in ((w.app_id or "") + " " + w.wm_class).lower())
                ),
                None,
            ),
            timeout_s=8.0,
        )
        assert ed_win is not None, "Text Editor window did not appear"
        wm.activate_window(ed_win.id)
        pump_sleep(1.2)
        run_exec("paste_from_clipboard", {})
        pump_sleep(0.25)
        run_exec("press_shortcut", {"keys": ["ctrl", "a"]})
        ed_verify = run_exec("copy_selected_text", {})
        ed_ok = (ed_verify.get("text") or "").strip() == MULTILINE_PROMPT

        # Also paste into VS Code scratch editor without submitting
        vsc_ok = False
        if vsc_win is not None:
            wm.activate_window(vsc_win.id)
            pump_sleep(0.8)
            run_exec("write_clipboard", {"text": copied.get("text") or "", "paste": True})
            pump_sleep(0.4)
            run_exec("press_shortcut", {"keys": ["ctrl", "a"]})
            pump_sleep(0.15)
            vsc_verify = run_exec("copy_selected_text", {})
            vsc_ok = (vsc_verify.get("text") or "").strip() == MULTILINE_PROMPT

        results["10_12_chatgpt_to_editors"] = {
            "status": "pass" if (copied_ok and ed_ok and vsc_ok) else "fail",
            "copied_from_chatgpt": copied_ok,
            "text_editor_verified": ed_ok,
            "vscode_scratch_verified": vsc_ok,
        }
        print("10_12_chatgpt_to_editors:", results["10_12_chatgpt_to_editors"], flush=True)

        # ------------------------------------------------------------------
        # 13. 20x cross-application clipboard & keyboard reliability in Text Editor
        # ------------------------------------------------------------------
        wm.activate_window(ed_win.id)
        pump_sleep(0.2)
        c20_pass = 0
        for i in range(20):
            token_str = f"SPIDEY_X11_ROUND_{i}"
            run_exec("press_shortcut", {"keys": ["ctrl", "a"]})
            pump_sleep(0.04)
            run_exec("write_clipboard", {"text": token_str, "paste": True})
            pump_sleep(0.12)
            run_exec("press_shortcut", {"keys": ["ctrl", "a"]})
            pump_sleep(0.06)
            chk = run_exec("copy_selected_text", {})
            if (chk.get("text") or "").strip() == token_str:
                c20_pass += 1
        results["13_keyboard_clipboard_20x"] = {"status": "pass" if c20_pass == 20 else "fail", "passed": c20_pass, "total": 20}
        print("13_keyboard_clipboard_20x:", results["13_keyboard_clipboard_20x"], flush=True)

        # Clean up disposable windows before Gemini Live turn tests
        for p in (ed_p, vsc_p, ch_p):
            try:
                p.terminate()
            except Exception:
                pass
        pump_sleep(0.3)

        # ------------------------------------------------------------------
        # 14-16. Live Gemini Live (`gemini-4-live`) on X11: tool check, STOP,
        #        explicit reactivation & reconnect
        # ------------------------------------------------------------------
        cfg = SkyConfig.load()
        if not cfg.resolved_api_key():
            results["14_16_gemini_live_x11"] = {"status": "blocked", "reason": "No Gemini API key"}
        else:
            cfg.local_only_mode = False
            cfg.use_client_vad_control = True
            spk = AudioPlayback()
            spk.start()
            mic = MagicMock()
            mic._processor = AudioIntelligenceProcessor(mic_sensitivity=cfg.mic_sensitivity, noise_suppression=True)
            turn_done = threading.Event()
            transcripts: List[tuple[str, str]] = []
            errors: List[str] = []

            def make_live():
                return GeminiLiveSessionManager(
                    cfg, executor, cap, mic, spk,
                    coordinator=coord,
                    conversation_manager=conv,
                    context_manager=cm,
                    task_manager=tm,
                    backend_name="x11",
                    on_transcript=lambda r, t: transcripts.append((r, t)),
                    on_turn_complete=turn_done.set,
                    on_error=lambda e: errors.append(str(e)),
                )

            live1 = make_live()
            live1.start()
            _wait_until(lambda: live1.is_connected, timeout_s=15.0, step_s=0.1)
            assert live1.is_connected, f"Gemini Live did not connect: {errors}"

            # Ask Gemini Live to check X11 capability cleanly and wait for actual spoken/text reply
            turn_done.clear(); transcripts.clear()
            live1.send_text("What display backend and screen size are you currently using? Answer in one short sentence.")
            assert _wait_until(
                lambda: turn_done.is_set() and any(r == "spidey" and t.strip() for r, t in transcripts),
                timeout_s=25.0,
                step_s=0.05,
            ), f"Live turn 1 timeout (transcripts={transcripts})"
            reply1 = " ".join(t for r, t in transcripts if r == "spidey")

            # Emergency stop + explicit reactivation + sleep/inactivity cycle
            live1.emergency_stop()
            stopped_state = coord.stopped
            executor.clear_interrupt()
            rearmed_state = not coord.stopped
            live1.stop()

            # Reconnect session (simulating inactivity sleep -> wake/reactivation) and verify reply + input
            live2 = make_live()
            live2.start()
            _wait_until(lambda: live2.is_connected, timeout_s=15.0, step_s=0.1)
            assert live2.is_connected, f"Gemini Live reconnect failed: {errors}"
            turn_done.clear(); transcripts.clear()
            live2.send_text("Confirm you are reconnected in five words or fewer.")
            assert _wait_until(
                lambda: turn_done.is_set() and any(r == "spidey" and t.strip() for r, t in transcripts),
                timeout_s=25.0,
                step_s=0.05,
            ), f"Live reconnect turn timeout (transcripts={transcripts})"
            reply2 = " ".join(t for r, t in transcripts if r == "spidey")
            live2.stop()
            spk.stop()

            results["14_16_gemini_live_x11"] = {
                "status": "pass" if (stopped_state and rearmed_state and reply1 and reply2 and not errors) else "fail",
                "reply1": reply1[:140],
                "reply2": reply2[:140],
                "stopped_ok": stopped_state,
                "rearmed_ok": rearmed_state,
                "errors": errors,
            }
            print("14_16_gemini_live_x11:", results["14_16_gemini_live_x11"], flush=True)

        print("SUMMARY_JSON:" + json.dumps(results), flush=True)
        return 0 if all(v.get("status") == "pass" for v in results.values()) else 2
    finally:
        for p in spawned_procs:
            try:
                p.terminate()
            except Exception:
                pass
        # Kill only isolated chrome_prof processes
        marker = chrome_prof.encode("utf-8")
        for pdir in Path("/proc").iterdir():
            if pdir.name.isdigit():
                try:
                    if "chrome" in (pdir / "comm").read_text(errors="ignore").lower():
                        if marker in (pdir / "environ").read_bytes():
                            os.kill(int(pdir.name), signal.SIGTERM)
                except Exception:
                    pass
        try:
            broker.restore(orig_clipboard)
        except Exception:
            pass
        try:
            wm.switch_workspace(orig_ws)
            if orig_focus:
                wm.activate_window(orig_focus)
        except Exception:
            pass
        cap.stop()
        input_ctrl.close()
        conn.close()
        mem.close()
        httpd.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
