"""Local 'Spidey' wake-word detection (Vosk grammar) and GNOME Wayland global shortcut."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple

VOSK_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"
MODEL_BASE_DIR = Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")
) / "ubuntu-sky" / "models"


def get_vosk_model_dir() -> Path:
    return MODEL_BASE_DIR / VOSK_MODEL_NAME


def is_vosk_model_installed() -> bool:
    d = get_vosk_model_dir()
    return d.is_dir() and ((d / "am" / "final.mdl").exists() or (d / "conf" / "model.conf").exists())


def download_vosk_model(progress_cb: Optional[Callable[[str], None]] = None, *, local_only: bool = False) -> Path:
    """Downloads and extracts the lightweight ~40 MB Vosk English model unless local_only is enabled."""
    if local_only:
        raise RuntimeError("Downloads are disabled in local-only mode.")
    MODEL_BASE_DIR.mkdir(parents=True, exist_ok=True)
    target = get_vosk_model_dir()
    if is_vosk_model_installed():
        return target
    zip_path = MODEL_BASE_DIR / f"{VOSK_MODEL_NAME}.zip"
    if progress_cb:
        progress_cb("Downloading local Vosk wake-word model (~40 MB)...")
    urllib.request.urlretrieve(VOSK_MODEL_URL, zip_path)
    if progress_cb:
        progress_cb("Extracting wake-word model...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(MODEL_BASE_DIR)
    try:
        zip_path.unlink()
    except OSError:
        pass
    return target


class LocalWakeWordDetector:
    """Offline 'Spidey' wake-word listener using constrained Vosk grammar (0 Gemini quota)."""

    GRAMMAR = '["spidey", "hey spidey", "okay spidey", "[unk]"]'

    def __init__(
        self,
        *,
        sensitivity: float = 0.55,
        on_wake: Optional[Callable[[], None]] = None,
    ) -> None:
        self.sensitivity = max(0.1, min(1.0, float(sensitivity)))
        self.on_wake = on_wake
        self._recognizer = None
        self._enabled = False
        self._available = False
        self._recognizer_lock = threading.Lock()

    @property
    def is_available(self) -> bool:
        return self._available

    def load(self) -> bool:
        if not is_vosk_model_installed():
            self._available = False
            return False
        try:
            from vosk import KaldiRecognizer, Model, SetLogLevel

            SetLogLevel(-1)
            model = Model(str(get_vosk_model_dir()))
            rec = KaldiRecognizer(model, 16000, self.GRAMMAR)
            rec.SetWords(True)
            self._recognizer = rec
            self._available = True
            return True
        except Exception:
            self._available = False
            self._recognizer = None
            return False

    def set_enabled(self, enabled: bool) -> None:
        with self._recognizer_lock:
            self._enabled = bool(enabled)
            if not enabled and self._recognizer is not None:
                try:
                    self._recognizer.Reset()
                except Exception:
                    pass

    def set_sensitivity(self, sensitivity: float) -> None:
        with self._recognizer_lock:
            self.sensitivity = max(0.1, min(1.0, float(sensitivity)))

    def process_pcm(self, pcm_16k: bytes) -> bool:
        """Processes 16 kHz mono S16LE PCM while dormant; returns True if 'Spidey' detected."""
        if not pcm_16k:
            return False

        detected = False
        with self._recognizer_lock:
            if not self._enabled or not self._available or self._recognizer is None:
                return False
            try:
                if self._recognizer.AcceptWaveform(pcm_16k):
                    res = json.loads(self._recognizer.Result() or "{}")
                    text = (res.get("text") or "").lower()
                    if "spidey" in text:
                        words = res.get("result") or []
                        conf = max((float(w.get("conf", 0.8)) for w in words if "spidey" in w.get("word", "")), default=0.75)
                        min_conf = max(0.30, 0.88 - self.sensitivity * 0.55)
                        if conf >= min_conf:
                            detected = True
                else:
                    partial = json.loads(self._recognizer.PartialResult() or "{}").get("partial", "").lower()
                    if "spidey" in partial and self.sensitivity >= 0.45:
                        detected = True
                        self._recognizer.Reset()
            except Exception:
                return False

        if detected and self.on_wake is not None:
            self.on_wake()
        return detected


GNOME_CUSTOM_BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/spidey-activate/"
GNOME_STOP_BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/spidey-stop/"
GNOME_MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
GNOME_CUSTOM_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"


def check_shortcut_conflicts(accel: str) -> List[str]:
    """Checks common GNOME schemas for conflicting global shortcut bindings."""
    if not shutil.which("gsettings") or not accel:
        return []
    target = accel.strip().lower()
    conflicts: List[str] = []
    schemas = [
        "org.gnome.desktop.wm.keybindings",
        "org.gnome.shell.keybindings",
        "org.gnome.settings-daemon.plugins.media-keys",
    ]
    for schema in schemas:
        try:
            keys = subprocess.run(
                ["gsettings", "list-keys", schema],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if keys.returncode != 0:
                continue
            for key in keys.stdout.splitlines():
                key = key.strip()
                if not key or key == "custom-keybindings":
                    continue
                val = subprocess.run(
                    ["gsettings", "get", schema, key],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if val.returncode == 0 and target in val.stdout.lower():
                    conflicts.append(f"{schema}:{key}")
        except Exception:
            continue
    return conflicts


def register_gnome_shortcut(
    accel: str,
    command: str,
    *,
    binding_path: str = GNOME_CUSTOM_BASE,
    label: str = "SPIDEY Assistant",
) -> Tuple[bool, str]:
    """Registers a native GNOME custom keybinding invoking the single-instance SPIDEY trigger."""
    if not shutil.which("gsettings"):
        return False, "gsettings tool not available."
    conflicts = check_shortcut_conflicts(accel)
    if conflicts:
        return False, f"Shortcut {accel} conflicts with: {', '.join(conflicts)}"

    try:
        cur = subprocess.run(
            ["gsettings", "get", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        raw_list = cur.stdout.strip()
        paths: List[str] = []
        if raw_list.startswith("[") and raw_list.endswith("]"):
            inner = raw_list[1:-1].strip()
            if inner:
                paths = [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
        if binding_path not in paths:
            paths.append(binding_path)
            formatted = "[" + ", ".join(f"'{p}'" for p in paths) + "]"
            subprocess.run(
                ["gsettings", "set", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings", formatted],
                check=True,
                timeout=2,
            )

        schema_with_path = f"{GNOME_CUSTOM_SCHEMA}:{binding_path}"
        subprocess.run(["gsettings", "set", schema_with_path, "name", label], check=True, timeout=2)
        subprocess.run(["gsettings", "set", schema_with_path, "command", command], check=True, timeout=2)
        subprocess.run(["gsettings", "set", schema_with_path, "binding", accel], check=True, timeout=2)
        return True, f"Registered GNOME shortcut {accel}"
    except Exception as exc:
        return False, f"Could not register GNOME shortcut: {exc}"


def register_gnome_stop_shortcut(accel: str, stop_command: str) -> Tuple[bool, str]:
    """Registers a conflict-checked global GNOME Emergency STOP accelerator independent of window focus."""
    return register_gnome_shortcut(
        accel,
        stop_command,
        binding_path=GNOME_STOP_BASE,
        label="SPIDEY Emergency Stop",
    )
