"""Chrome Native Messaging Host for SPIDEY & per-user NMH manifest installer/diagnostic CLI."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ubuntu_sky.desktop_bridge import MAX_FRAME_BYTES, read_framed_json, write_framed_json
from ubuntu_sky.security import resolve_x_runtime_dir, verify_peer_credentials

HOST_NAME = "com.spidey.browser_host"
HOST_BIN_PATH = Path(__file__).resolve().parent.parent / "bin" / "spidey-browser-host"


def detect_chrome_nmh_dirs() -> List[Path]:
    """Detects per-user Google Chrome / Chromium NativeMessagingHosts directories."""
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    candidates = [
        cfg / "google-chrome" / "NativeMessagingHosts",
        cfg / "chromium" / "NativeMessagingHosts",
    ]
    return [d for d in candidates if d.parent.exists()]


def build_nmh_manifest(extension_id: str, host_executable: Path = HOST_BIN_PATH) -> Dict[str, Any]:
    clean_id = extension_id.strip()
    if len(clean_id) != 32 or not clean_id.isalpha():
        raise ValueError(f"Expected 32-letter Chrome extension ID, got {extension_id!r}")
    return {
        "name": HOST_NAME,
        "description": "SPIDEY private local Chrome tab bridge host",
        "path": str(host_executable.resolve()),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{clean_id}/"],
    }


def install_native_messaging_host(extension_id: str) -> List[Path]:
    manifest = build_nmh_manifest(extension_id)
    dirs = detect_chrome_nmh_dirs()
    if not dirs:
        cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        dirs = [cfg / "google-chrome" / "NativeMessagingHosts"]
    written: List[Path] = []
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{HOST_NAME}.json"
        p.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.chmod(p, 0o600)
        written.append(p)
    return written


def uninstall_native_messaging_host() -> List[Path]:
    removed: List[Path] = []
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    for d in (
        cfg / "google-chrome" / "NativeMessagingHosts",
        cfg / "chromium" / "NativeMessagingHosts",
    ):
        p = d / f"{HOST_NAME}.json"
        if p.exists():
            p.unlink()
            removed.append(p)
    return removed


def read_chrome_stdin_message() -> Optional[Dict[str, Any]]:
    raw_len = sys.stdin.buffer.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    (length,) = struct.unpack("@I", raw_len)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid Chrome native message length: {length}")
    payload = sys.stdin.buffer.read(length)
    if len(payload) < length:
        return None
    return json.loads(payload.decode("utf-8"))


def write_chrome_stdout_message(obj: Dict[str, Any]) -> None:
    encoded = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_FRAME_BYTES:
        raise ValueError("Outgoing Chrome native message exceeds 64 KiB cap.")
    sys.stdout.buffer.write(struct.pack("@I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def run_stdio_bridge_loop() -> int:
    """Forwards native stdio JSON frames <-> authenticated $XDG_RUNTIME_DIR/spidey/browser.sock."""
    sock_path = resolve_x_runtime_dir() / "spidey" / "browser.sock"
    stop = threading.Event()
    sock_lock = threading.Lock()
    conn_holder: Dict[str, Optional[socket.socket]] = {"sock": None}

    def ensure_socket() -> Optional[socket.socket]:
        with sock_lock:
            if conn_holder["sock"] is not None:
                return conn_holder["sock"]
            if not sock_path.exists() or sock_path.is_symlink():
                return None
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(str(sock_path))
                verify_peer_credentials(s)
                conn_holder["sock"] = s
                try:
                    write_chrome_stdout_message({"v": 1, "op": "snapshot", "requestId": "host_init_snap"})
                except Exception:
                    pass
                return s
            except Exception:
                s.close()
                return None

    def socket_reader() -> None:
        while not stop.is_set():
            s = ensure_socket()
            if s is None:
                time.sleep(0.5)
                continue
            try:
                msg = read_framed_json(s)
                if msg is None:
                    raise EOFError("SPIDEY browser.sock closed")
                write_chrome_stdout_message(msg)
            except Exception:
                with sock_lock:
                    if conn_holder["sock"] is s:
                        conn_holder["sock"] = None
                    try:
                        s.close()
                    except Exception:
                        pass
                time.sleep(0.4)

    rt = threading.Thread(target=socket_reader, daemon=True)
    rt.start()

    try:
        while True:
            msg = read_chrome_stdin_message()
            if msg is None:
                break
            s = ensure_socket()
            if s is not None:
                try:
                    write_framed_json(s, msg)
                except Exception:
                    with sock_lock:
                        if conn_holder["sock"] is s:
                            conn_holder["sock"] = None
                        try:
                            s.close()
                        except Exception:
                            pass
    except Exception as exc:
        print(f"[spidey-browser-host] {exc}", file=sys.stderr)
    finally:
        stop.set()
        with sock_lock:
            if conn_holder["sock"] is not None:
                conn_holder["sock"].close()
    return 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--install":
        if len(sys.argv) < 3:
            print("Usage: python3 -m ubuntu_sky.browser_host --install <32-char-extension-id>", file=sys.stderr)
            return 2
        paths = install_native_messaging_host(sys.argv[2])
        for p in paths:
            print(f"Installed NMH manifest: {p}")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--uninstall":
        paths = uninstall_native_messaging_host()
        print(f"Removed {len(paths)} NMH manifest(s).")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--status":
        for d in detect_chrome_nmh_dirs():
            p = d / f"{HOST_NAME}.json"
            print(f"{p}: {'INSTALLED' if p.exists() else 'not installed'}")
        return 0
    return run_stdio_bridge_loop()


if __name__ == "__main__":
    raise SystemExit(main())
