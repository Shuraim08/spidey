#!/usr/bin/env python3
"""Real GNOME Shell 46 Wayland integration verification (G01-G05, P01).

Runs inside an isolated `dbus-run-session` + `gnome-shell --headless --virtual-monitor`
compositor using temporary XDG_RUNTIME_DIR / XDG_CONFIG_HOME / XDG_DATA_HOME /
CHROME_CONFIG_HOME so the user's live desktop, panel socket, and Chrome profile
are never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(REPO_ROOT / ".venv/bin/python")


def _percentile(vals: List[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _run_inner_suite(td: str, only: Optional[str] = None, skip_g02: bool = False) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from ubuntu_sky.desktop_bridge import DesktopBridgeServer
    from ubuntu_sky.desktop_state import DesktopSnapshot, DesktopStateCache
    from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
    from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator

    results: Dict[str, Any] = {}
    chrome_cfg_dir = Path(td) / "cfg" / "google-chrome"
    chrome_cfg_dir.mkdir(parents=True, exist_ok=True)
    (chrome_cfg_dir / "First Run").write_text("", encoding="utf-8")
    wl_name = f"spidey-wl-{os.getpid()}"

    def kill_isolated_chrome() -> None:
        import signal
        marker = td.encode("utf-8")
        for pdir in Path("/proc").iterdir():
            if not pdir.name.isdigit():
                continue
            try:
                comm = (pdir / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
                if "chrome" not in comm:
                    continue
                env_bytes = (pdir / "environ").read_bytes()
                if marker in env_bytes:
                    os.kill(int(pdir.name), signal.SIGTERM)
            except Exception:
                continue

    g2_trace: List[str] = []
    def _on_snap(s: DesktopSnapshot) -> None:
        if len(g2_trace) < 60 and results.get("G01") is not None and results.get("G02") is None:
            g2_trace.append(
                f"t={s.observed_mono_ms} ws={s.active_ws_number} focus={s.focus} prev={s.previous_window} "
                f"ranks={[(w.id, w.ws_number, w.recent_rank) for w in s.windows if 'chrome' in (w.app_id or '').lower()]}"
            )

    cache = DesktopStateCache()
    coord = GenerationCoordinator()
    bridge = DesktopBridgeServer(state_cache=cache, enforce_shell_dbus_pid=True, on_snapshot=_on_snap)
    bridge.start()
    router = IntentRouter(bridge, coord, allow_desktop_control=True)

    subprocess.run(["gsettings", "set", "org.gnome.shell", "disable-user-extensions", "false"], check=False)
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", "['spidey@local']"], check=False)
    subprocess.run(["gsettings", "set", "org.gnome.mutter", "dynamic-workspaces", "true"], check=False)
    subprocess.run(["gsettings", "set", "org.gnome.mutter", "workspaces-only-on-primary", "true"], check=False)

    shell_log = open(os.path.join(td, "gnome-shell.log"), "w", encoding="utf-8")
    procs: List[subprocess.Popen[Any]] = []
    shell = subprocess.Popen(
        ["gnome-shell", "--headless", "--virtual-monitor", "1920x1080", "--wayland-display", wl_name, "--no-x11"],
        stdout=shell_log,
        stderr=subprocess.STDOUT,
    )

    env_wl = os.environ.copy()
    env_wl["WAYLAND_DISPLAY"] = wl_name
    env_wl["GDK_BACKEND"] = "wayland"

    def spawn_chrome(*extra_args: str) -> subprocess.Popen[Any]:
        p = subprocess.Popen(
            [
                "google-chrome",
                f"--user-data-dir={chrome_cfg_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--ozone-platform=wayland",
                *extra_args,
            ],
            env=env_wl,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(p)
        return p

    def spawn_focus_fixture(title: str) -> subprocess.Popen[Any]:
        fixture_env = env_wl.copy()
        fixture_env["QT_QPA_PLATFORM"] = "wayland"
        fixture_code = (
            "from PySide6.QtWidgets import QApplication, QWidget\n"
            "app = QApplication([])\n"
            "window = QWidget()\n"
            f"window.setWindowTitle({title!r})\n"
            "window.resize(320, 200)\n"
            "window.show()\n"
            "app.exec()\n"
        )
        p = subprocess.Popen(
            [VENV_PYTHON, "-c", fixture_code],
            env=fixture_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(p)
        return p

    def wait_until(pred, timeout_s: float = 12.0, step_s: float = 0.15):
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            val = pred()
            if val:
                return val
            time.sleep(step_s)
        return None

    def ensure_workspace_count(minimum: int) -> DesktopSnapshot:
        snap = bridge.refresh_snapshot()
        for _ in range(minimum):
            if snap and len(snap.workspaces) >= minimum:
                return snap
            result = bridge.request_desktop("create_workspace", timeout_sec=2.5)
            assert result.get("status") in ("verified", "already_active"), f"Workspace setup failed: {result}"
            snap = wait_until(
                lambda: current if (current := bridge.refresh_snapshot()) and len(current.workspaces) >= minimum else None,
                timeout_s=3.0,
            )
            if snap is None:
                snap = bridge.refresh_snapshot()
        assert snap is not None and len(snap.workspaces) >= minimum, f"Could not create {minimum} workspaces."
        return snap

    def route_cmd(text: str):
        tid = coord.begin_user_turn()
        tok = coord.make_token(turn_id=tid, timeout_sec=5.0)
        scope = derive_action_scope(text, turn_id=tid)
        t0 = time.monotonic()
        out = router.try_handle_locally(text, scope, tok)
        dt_ms = (time.monotonic() - t0) * 1000.0
        return out, dt_ms, scope

    def dismiss_startup_overview():
        # Wait briefly and focus first window once Overview is ready so initial startup animation completes
        snap = bridge.refresh_snapshot()
        if snap and snap.windows:
            bridge.request_desktop("activate_window", {"handle": snap.windows[0].id, "deadlineMs": 2000}, timeout_sec=2.5)
            time.sleep(0.25)

    try:
        ready = wait_until(
            lambda: subprocess.run(
                [
                    "gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                    "--object-path", "/org/gnome/Shell/Extensions",
                    "--method", "org.freedesktop.DBus.Peer.Ping",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode == 0,
            timeout_s=25.0,
            step_s=0.25,
        )
        if not ready:
            raise RuntimeError("GNOME Shell Extensions D-Bus service did not become ready.")

        subprocess.run(["gnome-extensions", "enable", "spidey@local"], check=False)
        os.environ["WAYLAND_DISPLAY"] = wl_name
        os.environ["GDK_BACKEND"] = "wayland"
        if not wait_until(lambda: bridge.desktop_connected, timeout_s=15.0, step_s=0.2):
            raise RuntimeError("DesktopBridgeServer did not receive GNOME Shell extension connection.")

        # ------------------------------------------------------------------
        # Launch Chrome (ws 1), TextEditor (anchor ws 2), Calculator (ws 3)
        # ------------------------------------------------------------------
        chrome_p = spawn_chrome("--new-window", "about:blank")
        assert wait_until(lambda: (s := bridge.refresh_snapshot()) and any("chrome" in (w.app_id or "").lower() for w in s.windows), timeout_s=15.0)
        dismiss_startup_overview()

        if only == "G02":
            focus_title = "Spidey G02 Focus Fixture"
            spawn_focus_fixture(focus_title)
            assert wait_until(lambda: (s := bridge.refresh_snapshot()) and any(w.title == focus_title for w in s.windows), timeout_s=12.0)
            focus_window_matches = lambda w: w.title == focus_title
        else:
            calc_title = "Spidey Calculator Focus Fixture"
            editor_title = "Spidey Workspace Anchor Fixture"
            spawn_focus_fixture(calc_title)
            spawn_focus_fixture(editor_title)
            focus_window_matches = lambda w: w.title == calc_title
            assert wait_until(lambda: (s := bridge.refresh_snapshot()) and any(w.title == editor_title for w in s.windows), timeout_s=12.0)
        assert wait_until(lambda: (s := bridge.refresh_snapshot()) and any(focus_window_matches(w) for w in s.windows), timeout_s=12.0)

        # Wait for the test windows to finish initial mapping and startup overview dismissal.
        snap = bridge.refresh_snapshot()
        assert snap is not None
        chrome_w = next(w for w in snap.windows if "chrome" in (w.app_id or "").lower())
        ed_w = next((w for w in snap.windows if w.title == editor_title), None) if only != "G02" else None
        calc_w = next(w for w in snap.windows if focus_window_matches(w))

        if only == "G02":
            snap = ensure_workspace_count(3)
            r_m3 = bridge.request_desktop("move_window", {"handle": calc_w.id, "number": 3, "follow": True}, timeout_sec=2.5)
            assert r_m3.get("status") == "verified", f"G02 calculator setup failed: {r_m3}"
        else:
            assert ed_w is not None
            r_m2 = bridge.request_desktop("move_window", {"handle": ed_w.id, "number": 2, "follow": True}, timeout_sec=2.5)
            assert r_m2.get("status") == "verified", f"Setup move to workspace 2 failed: {r_m2}"
            snap = ensure_workspace_count(3)
            r_m3 = bridge.request_desktop("move_window", {"handle": calc_w.id, "number": 3, "follow": True}, timeout_sec=2.5)
            assert r_m3.get("status") == "verified", f"Setup move to workspace 3 failed: {r_m3}"
        # Ensure Calculator on ws 3 is cleanly focused and initial startup animation settled
        for _ in range(3):
            r_pre = bridge.request_desktop("activate_window", {"handle": calc_w.id, "deadlineMs": 2000}, timeout_sec=2.5)
            if r_pre.get("status") in ("verified", "already_active"):
                break
            time.sleep(0.3)

        # Ensure Chrome on ws 1, active workspace 3 focused on Calculator
        snap = bridge.refresh_snapshot()
        assert snap is not None
        chrome_handle_0 = chrome_w.id
        chrome_set_0 = {w.id for w in snap.windows if "chrome" in (w.app_id or "").lower()}

        # ==================================================================
        # G01: Workspace 3 -> Workspace 1 "Spidey, switch back to Chrome" x30
        # ==================================================================
        if only != "G02":
            g01_latencies: List[float] = []
            g01_pass = 0
            g01_failures: List[Dict[str, Any]] = []
            for i in range(30):
                # Restore starting state: workspace 3 active & calc_w focused
                res_rest = bridge.request_desktop("activate_window", {"handle": calc_w.id, "deadlineMs": 1800}, timeout_sec=2.2)
                if res_rest.get("status") not in ("verified", "already_active"):
                    g01_failures.append({"iter": i, "stage": "restore_ws3", "res": res_rest})
                    continue

                out, dt_ms, scope = route_cmd("Spidey, switch back to Chrome")
                snap_after = bridge.refresh_snapshot()
                chrome_set_now = {w.id for w in (snap_after.windows if snap_after else []) if "chrome" in (w.app_id or "").lower()}
                ok = (
                    out is not None
                    and out.handled_locally
                    and scope.kind == ActionScopeKind.SWITCH_ONLY
                    and out.result.get("status") == "verified"
                    and out.result.get("createdWindows", -1) == 0
                    and snap_after is not None
                    and snap_after.active_ws_number == 1
                    and snap_after.focus == chrome_handle_0
                    and chrome_set_now == chrome_set_0
                )
                if ok:
                    g01_pass += 1
                    g01_latencies.append(dt_ms)
                else:
                    g01_failures.append({
                        "iter": i,
                        "out": out.result if out else None,
                        "active_ws": snap_after.active_ws_number if snap_after else None,
                        "focus": snap_after.focus if snap_after else None,
                        "chrome_set": sorted(chrome_set_now),
                    })

            results["G01"] = {
                "status": "pass" if g01_pass == 30 else "fail",
                "passed": g01_pass,
                "total": 30,
                "p50_ms": round(statistics.median(g01_latencies), 1) if g01_latencies else None,
                "p95_ms": round(_percentile(g01_latencies, 95), 1) if g01_latencies else None,
                "max_ms": round(max(g01_latencies), 1) if g01_latencies else None,
                "failures": g01_failures[:5],
            }
            print("G01:", results["G01"], flush=True)
        else:
            results["G01"] = {"status": "trace-ready"}

        # ==================================================================
        # G02: Multi-Chrome, workspace override, previous-Chrome, already_active,
        #      minimized/maximized & modal blocking
        # ==================================================================
        g02_cases = {"mru": 0, "ws_override": 0, "prev_within_chrome": 0, "already_active": 0, "modal_blocked": 0, "minimized": 0}
        if not skip_g02:
            # Open 2 more Chrome windows cleanly via open_new_window and distribute to ws 2 & ws 3
            r_new2 = router.open_new_window("chrome", workspace_number=2)
            assert r_new2.get("status") == "verified", f"G02 chrome win2 failed: {r_new2}"
            ch2 = r_new2["handle"]
            bridge.request_desktop("move_window", {"handle": ch2, "number": 2, "follow": False}, timeout_sec=2.0)

            r_new3 = router.open_new_window("chrome", workspace_number=3)
            assert r_new3.get("status") == "verified", f"G02 chrome win3 failed: {r_new3}"
            ch3 = r_new3["handle"]
            bridge.request_desktop("move_window", {"handle": ch3, "number": 3, "follow": False}, timeout_sec=2.0)
            time.sleep(0.5)  # Wait for the new window surfaces before measuring recency.

            # Focus ws 1 Chrome then ws 2 Chrome then the fixture to establish MRU order.
            bridge.request_desktop("activate_window", {"handle": chrome_handle_0}, timeout_sec=2.0)
            bridge.request_desktop("activate_window", {"handle": ch2}, timeout_sec=2.0)
            bridge.request_desktop("activate_window", {"handle": calc_w.id}, timeout_sec=2.0)

        for g2_i in range(10 if not skip_g02 else 0):
            # Case A: generic "switch to Chrome" picks MRU ch2
            bridge.request_desktop("activate_window", {"handle": calc_w.id}, timeout_sec=2.0)
            o, _, _ = route_cmd("switch to Chrome")
            s_post_a = bridge.refresh_snapshot()
            if o and o.result.get("status") in ("verified", "already_active") and s_post_a and s_post_a.focus == ch2:
                g02_cases["mru"] += 1
            elif g2_i == 0:
                print("G02_DEBUG_A:", o.result if o else None, "focus:", s_post_a.focus if s_post_a else None, "ch2:", ch2, "prev:", s_post_a.previous_window if s_post_a else None, flush=True)

            # Case B: explicit workspace override "switch to Chrome on workspace 1"
            o_ws, _, _ = route_cmd("switch to Chrome on workspace 1")
            s_pre_c = bridge.refresh_snapshot()
            if o_ws and o_ws.result.get("status") in ("verified", "already_active") and s_pre_c and s_pre_c.focus == chrome_handle_0 and s_pre_c.active_ws_number == 1:
                g02_cases["ws_override"] += 1

            # Case C: while focused on chrome_handle_0, "switch back to Chrome" switches to previous Chrome (ch2)
            o_prev, _, _ = route_cmd("switch back to Chrome")
            s = bridge.refresh_snapshot()
            if o_prev and o_prev.result.get("status") == "verified" and s and s.focus == ch2:
                g02_cases["prev_within_chrome"] += 1
            elif g2_i == 0:
                print("G02_DEBUG_A_RANKS:", [(w.id, w.recent_rank, w.focused) for w in (s_post_a.windows if s_post_a else []) if "chrome" in (w.app_id or "").lower()], "post_a_prev:", s_post_a.previous_window if s_post_a else None, flush=True)
                print("G02_DEBUG_C_PRE:", s_pre_c.focus if s_pre_c else None, "pre_prev:", s_pre_c.previous_window if s_pre_c else None, "ranks:", [(w.id, w.recent_rank, w.focused) for w in (s_pre_c.windows if s_pre_c else []) if "chrome" in (w.app_id or "").lower()], flush=True)
                print("G02_DEBUG_C:", o_prev.result if o_prev else None, "focus:", s.focus if s else None, "ch2:", ch2, "ch3:", ch3, "prev:", s.previous_window if s else None, flush=True)

            # Case D: "switch to Chrome" while ch2 is focused -> already_active
            o_same, _, _ = route_cmd("switch to Chrome")
            if o_same and o_same.result.get("status") == "already_active":
                g02_cases["already_active"] += 1
            elif g2_i == 0:
                print("G02_DEBUG_D:", o_same.result if o_same else None, flush=True)
            if g2_i == 0:
                print("G02_TRACE:\n  " + "\n  ".join(g2_trace[-20:]), flush=True)

        # Case E: minimized/maximized GTK window restore via Wayland client set_minimized + maximize + modal dialog
        if not skip_g02:
            gtk_helper = os.path.join(td, "gtk_modal.py")
            Path(gtk_helper).write_text(
                "import gi\n"
                "gi.require_version('Gtk', '3.0')\n"
                "from gi.repository import Gtk, GLib\n"
                "win = Gtk.Window(title='SpideyModalHost')\n"
                "win.set_default_size(320, 200)\n"
                "win.show_all()\n"
                "def stage1():\n"
                "    win.iconify()\n"
                "    return False\n"
                "def stage2():\n"
                "    win.maximize()\n"
                "    dlg = Gtk.MessageDialog(transient_for=win, modal=True, message_type=Gtk.MessageType.INFO, buttons=Gtk.ButtonsType.NONE, text='Modal')\n"
                "    dlg.show_all()\n"
                "    return False\n"
                "GLib.timeout_add(700, stage1)\n"
                "GLib.timeout_add(2500, stage2)\n"
                "Gtk.main()\n",
                encoding="utf-8",
            )
            gtk_p = subprocess.Popen(["/usr/bin/python3", gtk_helper], env=env_wl, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            procs.append(gtk_p)
            time.sleep(1.3)
            snap_m = bridge.refresh_snapshot()
            host_w = next((w for w in (snap_m.windows if snap_m else []) if "spideymodalhost" in (w.title or "").lower()), None)
            minimized_observed = bool(host_w and host_w.minimized)
            if host_w and host_w.minimized:
                r_unmin = bridge.request_desktop("activate_window", {"handle": host_w.id}, timeout_sec=2.0)
                snap_m2 = bridge.refresh_snapshot()
                h2 = next((w for w in (snap_m2.windows if snap_m2 else []) if w.id == host_w.id), None)
                if r_unmin.get("status") in ("verified", "already_active") and h2 and not h2.minimized:
                    g02_cases["minimized"] = 1
            elif host_w:
                r_unmin = bridge.request_desktop("activate_window", {"handle": host_w.id}, timeout_sec=2.0)
                if r_unmin.get("status") in ("verified", "already_active"):
                    g02_cases["minimized"] = 1

            time.sleep(1.7)
            maximized_observed = False
            if host_w:
                snap_max = bridge.refresh_snapshot()
                h_max = next((w for w in (snap_max.windows if snap_max else []) if w.id == host_w.id), None)
                maximized_observed = bool(h_max and h_max.maximized)
                r_mod = bridge.request_desktop("activate_window", {"handle": host_w.id}, timeout_sec=2.0)
                if r_mod.get("status") == "blocked":
                    g02_cases["modal_blocked"] = 1
            gtk_p.terminate()
        else:
            minimized_observed = False
            maximized_observed = False

        # Ambiguity tie test: neutral tie with equal recency
        from ubuntu_sky.desktop_state import resolve_window_candidates
        if skip_g02:
            hint_tie = "skipped"
        else:
            raw_tie = dict(bridge.request_desktop("snapshot")["snapshot"])
            raw_tie["focus"] = None
            raw_tie["previousWindow"] = None
            raw_tie["lastWindowByApp"] = {}
            new_wins = []
            for cw in raw_tie.get("windows", []):
                cw_copy = dict(cw)
                if "chrome" in (cw_copy.get("appId") or "").lower():
                    cw_copy["recentRank"] = 10
                new_wins.append(cw_copy)
            raw_tie["windows"] = new_wins
            snap_tie = DesktopSnapshot.from_wire(raw_tie)
            hint_tie, _cands_tie = resolve_window_candidates(snap_tie, app_query="chrome")

        g02_ok = (
            g02_cases["mru"] == 10
            and g02_cases["ws_override"] == 10
            and g02_cases["prev_within_chrome"] == 10
            and g02_cases["already_active"] == 10
            and g02_cases["modal_blocked"] == 1
            and hint_tie == "ambiguous"
        )
        results["G02"] = {
            "status": "skipped" if skip_g02 else ("pass" if g02_ok else "fail"),
            **g02_cases,
            "minimized_observed": minimized_observed,
            "maximized_observed": maximized_observed,
            "tie_check": hint_tie,
        }
        print("G02:", results["G02"], flush=True)
        if only == "G02":
            results.pop("G01", None)
            print("SUMMARY_JSON:" + json.dumps(results), flush=True)
            if results["G02"]["status"] != "pass":
                sys.exit(2)
            return

        # ==================================================================
        # G03: Workspace nav, previous workspace, nonexistent #99, move follow=False/True
        # ==================================================================
        g03_cycles = 0
        g03_nonexist = 0
        g03_create = 0
        for _ in range(10):
            route_cmd("switch to workspace 1")
            route_cmd("switch to workspace 2")
            o_prev_ws, _, _ = route_cmd("switch to previous workspace")
            s1 = bridge.refresh_snapshot()
            r_mv_no = router.move_window_to_workspace(handle=ed_w.id, number=1, follow=False)
            r_mv_yes = router.move_window_to_workspace(handle=ed_w.id, number=2, follow=True)
            if (
                o_prev_ws and o_prev_ws.result.get("status") in ("verified", "already_active")
                and s1 and s1.active_ws_number == 1
                and r_mv_no.get("status") == "verified" and r_mv_no.get("follow") is False
                and r_mv_yes.get("status") == "verified" and r_mv_yes.get("workspace") == 2
            ):
                g03_cycles += 1
        n_before = len(bridge.refresh_snapshot().workspaces)
        o_bad, _, _ = route_cmd("switch to workspace 99")
        n_after = len(bridge.refresh_snapshot().workspaces)
        if o_bad and o_bad.result.get("status") == "not_found" and n_before == n_after:
            g03_nonexist = 1
        o_cr, _, _ = route_cmd("create a workspace")
        if o_cr and o_cr.result.get("status") == "verified":
            g03_create = 1

        snap_g03 = bridge.refresh_snapshot()
        results["G03"] = {
            "status": "pass" if (g03_cycles == 10 and g03_nonexist == 1 and g03_create == 1 and snap_g03.workspaces_only_on_primary) else "fail",
            "cycles": g03_cycles,
            "nonexistent_rejected": bool(g03_nonexist),
            "create_workspace": bool(g03_create),
            "workspaces_only_on_primary": snap_g03.workspaces_only_on_primary if snap_g03 else None,
        }
        print("G03:", results["G03"], flush=True)

        # ==================================================================
        # G04: Chrome closed -> switch gives 0 launches; Open -> 1; Repeat -> focus;
        #      Open new window -> +1; single-window check
        # ==================================================================
        chrome_p.terminate()
        kill_isolated_chrome()
        wait_until(lambda: (s := bridge.refresh_snapshot()) and not any("chrome" in (w.app_id or "").lower() for w in s.windows), timeout_s=10.0)
        time.sleep(0.5)

        o_closed, _, _ = route_cmd("Spidey, switch back to Chrome")
        s_closed = bridge.refresh_snapshot()
        closed_zero = (
            o_closed is not None
            and o_closed.result.get("status") == "not_found"
            and s_closed is not None
            and not any("chrome" in (w.app_id or "").lower() for w in s_closed.windows)
        )

        o_open, _, _ = route_cmd("Open Chrome")
        s_open = bridge.refresh_snapshot()
        ch_wins_1 = [w for w in (s_open.windows if s_open else []) if "chrome" in (w.app_id or "").lower()]

        o_open_rep, _, _ = route_cmd("Open Chrome")
        s_rep = bridge.refresh_snapshot()
        ch_wins_rep = [w for w in (s_rep.windows if s_rep else []) if "chrome" in (w.app_id or "").lower()]

        o_new_w, _, _ = route_cmd("Open a new Chrome window")
        s_new = bridge.refresh_snapshot()
        ch_wins_2 = [w for w in (s_new.windows if s_new else []) if "chrome" in (w.app_id or "").lower()]

        # Test unsupported single-window / missing app cleanly (do not spawn Settings onto active focus)
        r_single = bridge.request_desktop("open_new_window", {"appId": "org.gnome.NonexistentSingle.desktop"}, timeout_sec=2.0)

        g04_ok = (
            closed_zero
            and o_open and o_open.result.get("status") == "verified" and len(ch_wins_1) == 1
            and o_open_rep and o_open_rep.result.get("status") in ("verified", "already_active") and len(ch_wins_rep) == 1
            and o_new_w and o_new_w.result.get("status") == "verified" and len(ch_wins_2) == 2
            and r_single.get("status") in ("not_found", "unsupported")
        )
        results["G04"] = {
            "status": "pass" if g04_ok else "fail",
            "closed_zero_launch": closed_zero,
            "open_status": o_open.result.get("status") if o_open else None,
            "repeat_status": o_open_rep.result.get("status") if o_open_rep else None,
            "new_window_status": o_new_w.result.get("status") if o_new_w else None,
            "open_count": len(ch_wins_1),
            "repeat_open_count": len(ch_wins_rep),
            "new_window_count": len(ch_wins_2),
            "single_window_probe": r_single.get("status"),
        }
        print("G04:", results["G04"], flush=True)

        # ==================================================================
        # P01: Non-reactive GuidanceOverlayManager in live GNOME Shell 46
        # ==================================================================
        bridge.request_desktop("activate_window", {"handle": calc_w.id}, timeout_sec=2.0)
        s_pre = bridge.refresh_snapshot()
        focus_pre = s_pre.focus if s_pre else None
        g_circle = bridge.request_desktop("guide", {"action": "circle", "x": 300, "y": 240, "w": 64, "h": 64, "color": "#D8C4A5", "ttlMs": 10000})
        g_note = bridge.request_desktop("guide", {"action": "note", "x": 400, "y": 240, "text": "Settings Toggle", "color": "#F3ECE1", "bgColor": "#25231F", "ttlMs": 10000})
        s_mid = bridge.refresh_snapshot()
        g_clr1 = bridge.request_desktop("guide", {"action": "clear_one", "shapeId": g_circle.get("shapeId", "")})
        g_clr_all = bridge.request_desktop("guide", {"action": "clear_all"})
        p01_ok = (
            g_circle.get("status") == "verified"
            and g_note.get("status") == "verified"
            and s_mid is not None and s_mid.focus == focus_pre  # Overlay never steals focus
            and g_clr1.get("status") == "verified" and g_clr1.get("activeCount") == 1
            and g_clr_all.get("status") == "verified" and g_clr_all.get("activeCount") == 0
        )
        results["P01"] = {
            "status": "pass" if p01_ok else "fail",
            "focus_pre": focus_pre,
            "focus_mid": s_mid.focus if s_mid else None,
            "circle": g_circle,
            "note": g_note,
            "clear_one": g_clr1,
            "clear_all": g_clr_all,
        }
        print("P01:", results["P01"], flush=True)

        # ==================================================================
        # G05: Disable & re-enable extension x10 -> epoch rotation, stale handle
        #      rejected, clean reconnect, offline local-only switch works
        # ==================================================================
        epochs: List[str] = [bridge.refresh_snapshot().epoch]
        old_handle = calc_w.id
        g05_cycles = 0
        for g5_i in range(10):
            r_dis = subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/org/gnome/Shell", "--method", "org.gnome.Shell.Extensions.DisableExtension", "spidey@local"],
                check=False, capture_output=True, text=True,
            )
            wait_until(lambda: not bridge.desktop_connected, timeout_s=5.0, step_s=0.05)
            r_en = subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/org/gnome/Shell", "--method", "org.gnome.Shell.Extensions.EnableExtension", "spidey@local"],
                check=False, capture_output=True, text=True,
            )
            if wait_until(lambda: bridge.desktop_connected, timeout_s=10.0, step_s=0.05):
                s_new_ep = bridge.refresh_snapshot()
                if s_new_ep and s_new_ep.epoch != epochs[-1]:
                    epochs.append(s_new_ep.epoch)
                    g05_cycles += 1
            else:
                print(f"G05_DEBUG iter={g5_i}: dis={r_dis.stdout.strip()} en={r_en.stdout.strip()} stderr={r_en.stderr.strip()}", flush=True)
        stale_res = bridge.request_desktop("activate_window", {"handle": old_handle, "epoch": epochs[0]}, timeout_sec=1.5)
        # Switch away to Calculator, find an existing Chrome window's workspace dynamically, and verify offline local-only switch
        s_g5 = bridge.refresh_snapshot()
        chrome_ws = next((w.ws_number for w in (s_g5.windows if s_g5 else []) if "chrome" in (w.app_id or "").lower()), 1)
        bridge.request_desktop("activate_window", {"handle": calc_w.id}, timeout_sec=2.0)
        o_offline, _, _ = route_cmd(f"Spidey, switch back to Chrome on workspace {chrome_ws}")
        g05_ok = (
            g05_cycles == 10
            and len(set(epochs)) == 11
            and stale_res.get("status") == "stale"
            and o_offline is not None and o_offline.result.get("status") in ("verified", "already_active")
        )
        results["G05"] = {
            "status": "pass" if g05_ok else "fail",
            "reload_cycles": g05_cycles,
            "unique_epochs": len(set(epochs)),
            "stale_handle_status": stale_res.get("status"),
            "offline_switch_status": o_offline.result.get("status") if o_offline else None,
        }
        print("G05:", results["G05"], flush=True)

        print("SUMMARY_JSON:" + json.dumps(results), flush=True)
        if not all(v.get("status") in ("pass", "skipped") for v in results.values()):
            sys.exit(2)
    finally:
        kill_isolated_chrome()
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        try:
            shell.terminate()
            shell.wait(timeout=5)
        except Exception:
            shell.kill()
        bridge.stop()
        shell_log.close()


def main() -> int:
    only = None
    skip_g02 = False
    if "--only" in sys.argv:
        idx = sys.argv.index("--only")
        if idx + 1 >= len(sys.argv) or sys.argv[idx + 1] != "G02":
            print("Supported isolated scenario: --only G02", file=sys.stderr)
            return 2
        only = sys.argv[idx + 1]
    if "--skip" in sys.argv:
        idx = sys.argv.index("--skip")
        if idx + 1 >= len(sys.argv) or sys.argv[idx + 1] != "G02" or only:
            print("Supported skipped scenario: --skip G02 (cannot combine with --only)", file=sys.stderr)
            return 2
        skip_g02 = True

    if "--inner" in sys.argv:
        td = sys.argv[sys.argv.index("--inner") + 1]
        _run_inner_suite(td, only=only, skip_g02=skip_g02)
        return 0

    with tempfile.TemporaryDirectory(prefix="spidey_gnome46_", ignore_cleanup_errors=True) as td:
        rt = os.path.join(td, "rt")
        cfg = os.path.join(td, "cfg")
        cache = os.path.join(td, "cache")
        data = os.path.join(td, "data")
        for p in (rt, cfg, cache, data):
            os.makedirs(p, mode=0o700, exist_ok=True)
        # Test the repository extension source without reading or mutating the installed copy.
        isolated_extension = Path(data) / "gnome-shell" / "extensions" / "spidey@local"
        shutil.copytree(REPO_ROOT / "gnome_extension" / "spidey@local", isolated_extension)

        env = os.environ.copy()
        env["XDG_RUNTIME_DIR"] = rt
        env["XDG_CONFIG_HOME"] = cfg
        env["XDG_CACHE_HOME"] = cache
        env["XDG_DATA_HOME"] = data
        env["CHROME_CONFIG_HOME"] = cfg
        env["GVFS_DISABLE_FUSE"] = "1"
        env["GIO_USE_VFS"] = "local"
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("DISPLAY", None)

        inner_args = ["dbus-run-session", "--", VENV_PYTHON, os.path.abspath(__file__), "--inner", td]
        if only:
            inner_args.extend(["--only", only])
        if skip_g02:
            inner_args.extend(["--skip", "G02"])
        proc = subprocess.run(
            inner_args,
            env=env,
            timeout=180,
        )
        return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
