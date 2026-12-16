"""Configuration, keyring credential storage, and persistent preferences for SPIDEY."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

APP_NAME = "SPIDEY"
INTERNAL_APP_ID = "ubuntu-sky"
APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ubuntu-sky"
CONFIG_PATH = CONFIG_DIR / "config.json"
MEMORY_DB_PATH = CONFIG_DIR / "spidey_memory.db"
LOG_PATH = CONFIG_DIR / "spidey.log"

load_dotenv(APP_DIR / ".env", override=False)

# Prioritized Gemini Live models (free-tier compatible first)
DEFAULT_LIVE_MODEL = "gemini-4-live"
SUPPORTED_LIVE_MODELS = [
    "gemini-4-live",
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-preview-12-2025",
]

# Default voice selected for young, warm, expressive conversational delivery
DEFAULT_VOICE_NAME = "Puck"

KEYRING_SERVICE = "spidey-ubuntu-assistant"
KEYRING_USERNAME = "gemini_api_key"


def _keyring_get() -> str:
    try:
        import keyring

        val = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
        return val.strip() if val else ""
    except Exception:
        return ""


def _keyring_set(secret: str) -> bool:
    try:
        import keyring

        if secret:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, secret)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
            except Exception:
                pass
        return True
    except Exception:
        return False


@dataclass
class SkyConfig:
    # Core API & Intelligence
    gemini_api_key: str = ""
    model: str = DEFAULT_LIVE_MODEL
    voice_name: str = DEFAULT_VOICE_NAME
    thinking_level: str = "minimal"  # minimal | low | medium | high
    proactive_video: bool = False
    adaptive_screen_fps: bool = True
    screen_fps: float = 1.0
    max_frame_width: int = 1280
    jpeg_quality: int = 75

    # Audio Intelligence (AEC, Noise Suppression, VAD, Barge-In)
    mic_sensitivity: float = 0.55
    noise_suppression: bool = True
    echo_cancellation: bool = True
    interruption_sensitivity: float = 0.45
    end_of_speech_delay_ms: int = 900
    adaptive_eot_enabled: bool = True
    pre_roll_ms: int = 300
    use_client_vad_control: bool = True
    mic_device: str = ""
    speaker_device: str = ""

    # Sound Design
    sfx_enabled: bool = True
    sfx_volume: float = 0.55

    # Desktop Control & Portals
    allow_desktop_control: bool = True
    require_confirm_consequential: bool = True
    portal_restore_token: str = ""
    mic_enabled_on_start: bool = True
    screen_stream_on_start: bool = True

    # Interface, Theme & Modes
    assistant_name: str = APP_NAME
    theme_mode: str = "auto"  # auto | light | dark
    interface_mode: str = "pill"  # pill | pip | orb
    pip_size: int = 200
    pip_auto_switch: bool = True
    animation_intensity: float = 1.0
    reduced_motion: bool = False
    window_x: Optional[int] = None
    window_y: Optional[int] = None
    pip_x: Optional[int] = None
    pip_y: Optional[int] = None
    orb_x: Optional[int] = None
    orb_y: Optional[int] = None

    # Activation & Wake Word
    wake_word_enabled: bool = True
    wake_word_sensitivity: float = 0.55
    global_shortcut: str = "<Control><Alt>space"
    emergency_stop_shortcut: str = "Escape"
    inactivity_timeout_sec: int = 90
    auto_start_enabled: bool = False

    # Memory & Retention
    temporary_mode: bool = False
    retention_days: int = 15
    last_cleanup_ts: float = 0.0

    extra: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "SkyConfig":
        cfg = cls()
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if hasattr(cfg, k):
                        setattr(cfg, k, v)
            except Exception:
                pass

        # Migrate plaintext key in config.json to GNOME Keyring when available
        if cfg.gemini_api_key and _keyring_set(cfg.gemini_api_key):
            pass

        env_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        if env_key and not cfg.gemini_api_key:
            cfg.gemini_api_key = env_key
        env_model = os.environ.get("UBUNTU_SKY_MODEL") or os.environ.get("SPIDEY_MODEL")
        if env_model:
            cfg.model = env_model
        return cfg

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        # Keep API key in system keyring if available instead of plaintext JSON
        if self.gemini_api_key:
            if _keyring_set(self.gemini_api_key):
                data["gemini_api_key"] = ""
        CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    def resolved_api_key(self) -> str:
        if self.gemini_api_key.strip():
            return self.gemini_api_key.strip()
        kr_key = _keyring_get()
        if kr_key:
            return kr_key
        return (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
