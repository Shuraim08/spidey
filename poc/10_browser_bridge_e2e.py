#!/usr/bin/env python3
"""Browser Native Messaging Host + Tab Bridge E2E verification (B01-B02).

Note: Branded Google Chrome 159 blocks `--load-extension` sideloading from CLI.
This script exercises the real `bin/spidey-browser-host` stdio executable using
exact Chrome 32-bit native-endian JSON framing over stdin/stdout against the real
authenticated `$XDG_RUNTIME_DIR/spidey/browser.sock` AND a real headless GNOME
Shell 46 compositor hosting an isolated Google Chrome window on Workspace 1 and
a Qt Wayland focus window on Workspace 3.
"""

from __future__ import annotations

import json
import os
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List


REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(REPO_ROOT / ".venv/bin/python")
HOST_BIN = str(REPO_ROOT / "bin/spidey-browser-host")


def _send_nm(proc: subprocess.Popen[bytes], obj: Dict[str, Any]) -> None:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    assert proc.stdin is not None
    proc.stdin.write(struct.pack("@I", len(raw)) + raw)
    proc.stdin.flush()


def _recv_nm(proc: subprocess.Popen[bytes], timeout_s: float = 3.0) -> Dict[str, Any]:
    import select
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    r, _, _ = select.select([fd], [], [], timeout_s)
    if not r:
        raise TimeoutError("Timed out reading from spidey-browser-host stdout")
    hdr = b""
    while len(hdr) < 4:
        chunk = os.read(fd, 4 - len(hdr))
        if not chunk:
            raise EOFError("host stdout closed")
        hdr += chunk
    (length,) = struct.unpack("@I", hdr)
    body = b""
    while len(body) < length:
        chunk = os.read(fd, length - len(body))
        if not chunk:
            raise EOFError("host stdout closed mid-frame")
        body += chunk
    return json.loads(body.decode("utf-8"))


def _percentile(vals: List[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _run_inner(td: str) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from ubuntu_sky.browser_host import install_native_messaging_host, uninstall_native_messaging_host
    from ubuntu_sky.desktop_bridge import DesktopBridgeServer
    from ubuntu_sky.desktop_state import DesktopStateCache
    from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
    from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator

    results: Dict[str, Any] = {}
    chrome_cfg = Path(td) / "cfg" / "google-chrome"
    chrome_cfg.mkdir(parents=True, exist_ok=True)
    (chrome_cfg / "First Run").write_text("", encoding="utf-8")

    # Verify isolated NMH manifest install/uninstall respects XDG_CONFIG_HOME
    fake_ext_id = "a" * 32
    installed = install_native_messaging_host(fake_ext_id)
    assert installed and str(installed[0]).startswith(td), f"NMH leaked outside temp dir: {installed}"
    manifest_data = json.loads(installed[0].read_text(encoding="utf-8"))
    assert manifest_data["allowed_origins"] == [f"chrome-extension://{fake_ext_id}/"]
    removed = uninstall_native_messaging_host()
    assert len(removed) == len(installed)

    cache = DesktopStateCache()
    coord = GenerationCoordinator()
    bridge = DesktopBridgeServer(state_cache=cache, enforce_shell_dbus_pid=True)
    bridge.start()
    router = IntentRouter(bridge, coord, allow_desktop_control=True, allow_browser_bridge=True)

    wl_name = f"spidey-wl-b-{os.getpid()}"
    subprocess.run(["gsettings", "set", "org.gnome.shell", "disable-user-extensions", "false"], check=False)
    subprocess.run(["gsettings", "set", "org.gnome.mutter", "dynamic-workspaces", "true"], check=False)
    shell = subprocess.Popen(
        ["gnome-shell", "--headless", "--virtual-monitor", "1920x1080", "--wayland-display", wl_name, "--no-x11"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    procs: List[subprocess.Popen[Any]] = []
    hosts: List[subprocess.Popen[bytes]] = []
    stop_host = threading.Event()

    def wait_until(pred, timeout_s: float = 15.0, step_s: float = 0.15):
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            val = pred()
            if val:
                return val
            time.sleep(step_s)
        return None

    def start_host(profile_id: str, epoch: str, initial_tabs: List[Dict[str, Any]], *, reply_status: str = "partial_focus_denied"):
        p = subprocess.Popen(
            [HOST_BIN],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ.copy(),
        )
        hosts.append(p)
        _send_nm(p, {"v": 1, "op": "hello", "profileId": profile_id, "profileAlias": "chrome", "epoch": epoch, "extensionId": fake_ext_id})
        ack = _recv_nm(p, timeout_s=3.0)
        assert ack.get("op") == "hello_ok", f"Bad hello_ok: {ack}"
        _send_nm(p, {"v": 1, "op": "tabs_snapshot", "profileId": profile_id, "profileAlias": "chrome", "epoch": epoch, "extensionId": fake_ext_id, "tabs": initial_tabs})
        state = {"activations": [], "tabs": list(initial_tabs), "closed": False}

        def svc() -> None:
            while not stop_host.is_set() and not state["closed"]:
                try:
                    msg = _recv_nm(p, timeout_s=0.5)
                except TimeoutError:
                    continue
                except Exception:
                    break
                if msg.get("op") == "activate_tab":
                    state["activations"].append((msg.get("windowId"), msg.get("tabId")))
                    _send_nm(p, {
                        "v": 1,
                        "op": "reply",
                        "requestId": msg.get("requestId", ""),
                        "result": {"status": reply_status, "windowId": msg.get("windowId"), "tabId": msg.get("tabId"), "createdWindows": 0, "createdTabs": 0},
                    })
                elif msg.get("op") == "snapshot":
                    _send_nm(p, {"v": 1, "op": "reply", "requestId": msg.get("requestId", ""), "result": {"status": "verified"}})

        th = threading.Thread(target=svc, daemon=True)
        th.start()
        return p, state

    def route_cmd(text: str):
        tid = coord.begin_user_turn()
        tok = coord.make_token(turn_id=tid, timeout_sec=5.0)
        scope = derive_action_scope(text, turn_id=tid)
        t0 = time.monotonic()
        out = router.try_handle_locally(text, scope, tok)
        return out, (time.monotonic() - t0) * 1000.0, scope

    try:
        ready = wait_until(
            lambda: subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/org/gnome/Shell", "--method", "org.gnome.Shell.Extensions.EnableExtension", "spidey@local"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode == 0,
            timeout_s=25.0,
            step_s=0.25,
        )
        assert ready, "GNOME Shell D-Bus did not become ready"
        os.environ["WAYLAND_DISPLAY"] = wl_name
        os.environ["GDK_BACKEND"] = "wayland"
        assert wait_until(lambda: bridge.desktop_connected, timeout_s=15.0), "Extension did not connect"

        env_wl = os.environ.copy()
        # Launch real Chrome (ws 1) + two lightweight Qt Wayland anchors (ws 2, ws 3)
        chrome_p = subprocess.Popen(
            ["google-chrome", "--no-first-run", "--no-default-browser-check", "--ozone-platform=wayland", "about:blank"],
            env=env_wl, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(chrome_p)

        qt_script = Path(td) / "qt_anchor.py"
        qt_script.write_text(
            "import sys\n"
            "from PySide6.QtWidgets import QApplication, QWidget\n"
            "app = QApplication(sys.argv)\n"
            "w = QWidget()\n"
            "w.setWindowTitle(sys.argv[1])\n"
            "w.resize(300, 200)\n"
            "w.show()\n"
            "sys.exit(app.exec())\n",
            encoding="utf-8",
        )
        env_qt = env_wl.copy()
        env_qt["QT_QPA_PLATFORM"] = "wayland"
        q2 = subprocess.Popen([VENV_PYTHON, str(qt_script), "AnchorWS2"], env=env_qt, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        q3 = subprocess.Popen([VENV_PYTHON, str(qt_script), "AnchorWS3"], env=env_qt, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.extend([q2, q3])

        assert wait_until(lambda: (s := bridge.refresh_snapshot()) and len(s.windows) >= 3, timeout_s=15.0)
        snap0 = bridge.refresh_snapshot()
        assert snap0 is not None
        chrome_w = next(w for w in snap0.windows if "chrome" in (w.app_id or "").lower())
        a2_w = next(w for w in snap0.windows if "anchorws2" in (w.title or "").lower())
        a3_w = next(w for w in snap0.windows if "anchorws3" in (w.title or "").lower())
        bridge.request_desktop("move_window", {"handle": a2_w.id, "number": 2, "follow": True}, timeout_sec=2.5)
        bridge.request_desktop("move_window", {"handle": a3_w.id, "number": 3, "follow": True}, timeout_sec=2.5)
        # Focus Chrome once so its initial Wayland surface & compositor Overview finish settling before iteration 0
        for _ in range(3):
            if bridge.request_desktop("activate_window", {"handle": chrome_w.id, "deadlineMs": 2000}, timeout_sec=2.5).get("status") in ("verified", "already_active"):
                break
            time.sleep(0.25)
        bridge.request_desktop("activate_window", {"handle": a3_w.id, "deadlineMs": 2000}, timeout_sec=2.5)

        # Start real bin/spidey-browser-host representing Chrome profile A with inactive ChatGPT tab on window 10
        tabs_b01 = [
            {"id": 41, "windowId": 10, "active": True, "windowFocused": False, "windowState": "normal", "hostname": "news.example", "title": "Home", "incognito": False, "lastActiveTs": 200.0},
            {"id": 42, "windowId": 10, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "chatgpt.com", "title": "ChatGPT - Architecture Review", "incognito": False, "lastActiveTs": 150.0},
            {"id": 43, "windowId": 10, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "chatgpt.com.evil.example", "title": "ChatGPT Lookalike", "incognito": False, "lastActiveTs": 250.0},
            {"id": 44, "windowId": 11, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "chatgpt.com", "title": "Private Chat", "incognito": True, "lastActiveTs": 300.0},
        ]
        host_a, st_a = start_host("prof-a", "epA", tabs_b01, reply_status="partial_focus_denied")
        assert wait_until(lambda: bridge.browser_connected, timeout_s=5.0), "Browser host A did not connect"

        # ==================================================================
        # B01: 20x "Spidey, switch back to ChatGPT" (ws 3 -> Chrome ws 1 + tab 42)
        # ==================================================================
        b01_lats: List[float] = []
        b01_pass = 0
        for _ in range(20):
            bridge.request_desktop("activate_window", {"handle": a3_w.id}, timeout_sec=2.0)
            before_acts = len(st_a["activations"])
            out, dt_ms, scope = route_cmd("Spidey, switch back to ChatGPT")
            s_after = bridge.refresh_snapshot()
            chrome_wins = [w for w in (s_after.windows if s_after else []) if "chrome" in (w.app_id or "").lower()]
            ok = (
                out is not None
                and scope.kind == ActionScopeKind.BROWSER_TAB_ONLY
                and out.result.get("status") == "verified"
                and out.result.get("createdWindows", -1) == 0
                and len(st_a["activations"]) == before_acts + 1
                and st_a["activations"][-1] == (10, 42)
                and s_after is not None
                and s_after.active_ws_number == 1
                and s_after.focus == chrome_w.id
                and len(chrome_wins) == 1
            )
            if ok:
                b01_pass += 1
                b01_lats.append(dt_ms)
            elif b01_pass == 0:
                print("B01_DEBUG:", out.result if out else None, "acts:", st_a["activations"][-3:], "focus:", s_after.focus if s_after else None, "want:", chrome_w.id, "ws:", s_after.active_ws_number if s_after else None, flush=True)

        results["B01"] = {
            "status": "pass" if b01_pass == 20 else "fail",
            "passed": b01_pass,
            "total": 20,
            "p50_ms": round(statistics.median(b01_lats), 1) if b01_lats else None,
            "p95_ms": round(_percentile(b01_lats, 95), 1) if b01_lats else None,
            "max_ms": round(max(b01_lats), 1) if b01_lats else None,
            "note": "Real bin/spidey-browser-host stdio framing + real GNOME Shell 46 + real Chrome window; MV3 worker mocked because Chrome 159 blocks --load-extension.",
        }
        print("B01:", results["B01"], flush=True)

        # ==================================================================
        # B02: Lookalike/incognito excluded, multi-profile ref isolation,
        #      tab replacement, disconnect honest fallback & reconnect
        # ==================================================================
        matches_chatgpt = bridge.browser.query_tabs(site="chatgpt.com")
        lookalike_incog_ok = len(matches_chatgpt) == 1 and matches_chatgpt[0].tab_id == 42

        # Multi-profile isolation: second host with SAME profileAlias="chrome" and same windowId/tabId
        tabs_b = [{"id": 42, "windowId": 10, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "github.com", "title": "GitHub", "incognito": False, "lastActiveTs": 200.0}]
        host_b, st_b = start_host("prof-b", "epB", tabs_b)
        assert wait_until(lambda: len(bridge.browser.query_tabs(site="github.com")) == 1, timeout_s=4.0)
        refs_distinct = (
            bridge.browser.query_tabs(site="chatgpt.com")[0].ref
            != bridge.browser.query_tabs(site="github.com")[0].ref
        )

        # Tab replacement (42 -> 99)
        _send_nm(host_a, {"v": 1, "op": "tabs_snapshot", "profileId": "prof-a", "profileAlias": "chrome", "epoch": "epA", "extensionId": fake_ext_id, "tabs": [
            {"id": 99, "windowId": 10, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "chatgpt.com", "title": "ChatGPT Replaced", "incognito": False, "lastActiveTs": 210.0},
        ]})
        assert wait_until(lambda: (t := bridge.browser.query_tabs(site="chatgpt.com")) and t[0].tab_id == 99, timeout_s=4.0)
        o_rep, _, _ = route_cmd("Spidey, switch back to ChatGPT")
        tab_replaced_ok = o_rep is not None and o_rep.result.get("status") == "verified" and st_a["activations"][-1] == (10, 99)

        # Disconnect both hosts -> honest hidden-tabs fallback (no false "tab absent")
        st_a["closed"] = True
        st_b["closed"] = True
        if host_a.stdin:
            host_a.stdin.close()
        if host_b.stdin:
            host_b.stdin.close()
        host_a.terminate()
        host_b.terminate()
        assert wait_until(lambda: not bridge.browser_connected, timeout_s=5.0), "Browser bridge stayed connected after EOF"
        o_disc, _, _ = route_cmd("Spidey, switch back to ChatGPT")
        disc_honest = (
            o_disc is not None
            and "hidden tabs" in o_disc.reply_text.lower()
            and "chrome tab bridge" in o_disc.reply_text.lower()
        )

        # Reconnect recovery
        host_a2, _ = start_host("prof-a2", "epA2", [
            {"id": 105, "windowId": 10, "active": False, "windowFocused": False, "windowState": "normal", "hostname": "chatgpt.com", "title": "ChatGPT Reconnected", "incognito": False, "lastActiveTs": 300.0},
        ])
        reconnect_ok = bool(wait_until(lambda: (t := bridge.browser.query_tabs(site="chatgpt.com")) and t[0].tab_id == 105, timeout_s=5.0))
        host_a2.terminate()

        b02_ok = lookalike_incog_ok and refs_distinct and tab_replaced_ok and disc_honest and reconnect_ok
        results["B02"] = {
            "status": "pass" if b02_ok else "fail",
            "nmh_manifest_isolated": True,
            "lookalike_and_incognito_excluded": lookalike_incog_ok,
            "multiprofile_refs_distinct": refs_distinct,
            "tab_replacement_ok": tab_replaced_ok,
            "disconnect_honest_fallback": disc_honest,
            "disconnect_reply": o_disc.reply_text if o_disc else "",
            "reconnect_ok": reconnect_ok,
        }
        print("B02:", results["B02"], flush=True)
        print("SUMMARY_JSON:" + json.dumps(results), flush=True)
        if not all(v.get("status") == "pass" for v in results.values()):
            sys.exit(2)
    finally:
        stop_host.set()
        for h in hosts:
            try:
                h.terminate()
            except Exception:
                pass
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        import signal
        marker = td.encode("utf-8")
        for pdir in Path("/proc").iterdir():
            if pdir.name.isdigit():
                try:
                    comm = (pdir / "comm").read_text(errors="ignore").lower()
                    if "chrome" in comm and marker in (pdir / "environ").read_bytes():
                        os.kill(int(pdir.name), signal.SIGTERM)
                except Exception:
                    pass
        try:
            shell.terminate()
            shell.wait(timeout=5)
        except Exception:
            shell.kill()
        bridge.stop()


def main() -> int:
    if "--inner" in sys.argv:
        _run_inner(sys.argv[sys.argv.index("--inner") + 1])
        return 0
    import shutil
    td = tempfile.mkdtemp(prefix="spidey_b01_")
    try:
        rt, cfg, cache, data = [os.path.join(td, x) for x in ("rt", "cfg", "cache", "data")]
        for p in (rt, cfg, cache, data):
            os.makedirs(p, mode=0o700, exist_ok=True)
        real_gs_ext = Path.home() / ".local/share/gnome-shell"
        if real_gs_ext.exists():
            os.symlink(str(real_gs_ext), os.path.join(data, "gnome-shell"))
        env = os.environ.copy()
        env["XDG_RUNTIME_DIR"], env["XDG_CONFIG_HOME"], env["XDG_CACHE_HOME"], env["XDG_DATA_HOME"] = rt, cfg, cache, data
        env["CHROME_CONFIG_HOME"], env["GVFS_DISABLE_FUSE"], env["GIO_USE_VFS"] = cfg, "1", "local"
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("DISPLAY", None)
        proc = subprocess.run(["dbus-run-session", "--", VENV_PYTHON, os.path.abspath(__file__), "--inner", td], env=env, timeout=120)
        return proc.returncode
    finally:
        subprocess.run(["fusermount3", "-u", os.path.join(td, "rt", "doc")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
