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


def get_config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ubuntu-sky"


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


def get_memory_db_path() -> Path:
    return get_config_dir() / "spidey_memory.db"


def get_log_path() -> Path:
    return get_config_dir() / "spidey.log"


CONFIG_DIR = get_config_dir()
CONFIG_PATH = get_config_path()
MEMORY_DB_PATH = get_memory_db_path()
LOG_PATH = get_log_path()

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
NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
SUPPORTED_AI_PROVIDERS = ("gemini", "nvidia_nim", "openai_compatible", "ollama")


def _keyring_get_named(username: str) -> str:
    try:
        import keyring

        val = keyring.get_password(KEYRING_SERVICE, username)
        return val.strip() if val else ""
    except Exception:
        return ""


def _keyring_set_named(username: str, secret: str) -> bool:
    try:
        import keyring

        if secret:
            keyring.set_password(KEYRING_SERVICE, username, secret)
        else:
            try:
                keyring.delete_password(KEYRING_SERVICE, username)
            except Exception:
                pass
        return True
    except Exception:
        return False


def _keyring_get() -> str:
    return _keyring_get_named(KEYRING_USERNAME)


def _keyring_set(secret: str) -> bool:
    return _keyring_set_named(KEYRING_USERNAME, secret)


@dataclass
class SkyConfig:
    # Core API & Intelligence
    ai_provider: str = "gemini"  # gemini | nvidia_nim | openai_compatible | ollama
    gemini_api_key: str = ""
    nvidia_api_key: str = ""
    openai_api_key: str = ""
    model: str = DEFAULT_LIVE_MODEL
    nvidia_model: str = DEFAULT_NVIDIA_MODEL
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "llama3.2:latest"
    send_screenshots_on_demand_only: bool = True
    experimental_local_voice_pipeline: bool = False
    voice_name: str = DEFAULT_VOICE_NAME
    thinking_level: str = "minimal"  # minimal | low | medium | high
    proactive_video: bool = False
    adaptive_screen_fps: bool = True
    screen_fps: float = 1.0
    max_frame_width: int = 1280
    jpeg_quality: int = 75
    # Attach a fresh screenshot to each desktop tool result (closed-loop verification).
    attach_tool_frames: bool = True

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
    allow_browser_bridge: bool = True
    allow_legacy_terminal_tool: bool = False
    max_tool_calls_per_turn: int = 40
    action_speed: str = "balanced"  # deliberate | balanced | fast
    portal_restore_token: str = ""
    x11_control_consent: bool = True
    mic_enabled_on_start: bool = True
    screen_stream_on_start: bool = True  # Authorized startup default; persisted if manually disabled
    local_only_mode: bool = False
    daily_quota_minutes: float = 0.0
    double_esc_stop_enabled: bool = False
    desktop_pairing_secret_hash: str = ""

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
        cfg_path = get_config_path()
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if hasattr(cfg, k):
                        setattr(cfg, k, v)
            except Exception:
                pass

        # Migrate plaintext keys in config.json to GNOME Keyring when available
        if cfg.gemini_api_key:
            _keyring_set(cfg.gemini_api_key)
        if cfg.nvidia_api_key:
            _keyring_set_named("nvidia_api_key", cfg.nvidia_api_key)
        if cfg.openai_api_key:
            _keyring_set_named("openai_api_key", cfg.openai_api_key)

        env_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        if env_key and not cfg.gemini_api_key:
            cfg.gemini_api_key = env_key
        env_nv = os.environ.get("NVIDIA_API_KEY") or ""
        if env_nv and not cfg.nvidia_api_key:
            cfg.nvidia_api_key = env_nv
        env_oa = os.environ.get("OPENAI_API_KEY") or ""
        if env_oa and not cfg.openai_api_key:
            cfg.openai_api_key = env_oa
        env_model = os.environ.get("UBUNTU_SKY_MODEL") or os.environ.get("SPIDEY_MODEL")
        if env_model:
            cfg.model = env_model
        return cfg

    def save(self) -> bool:
        """Persists non-secret config to XDG config JSON and stores API keys strictly in GNOME Keyring."""
        cfg_dir = get_config_dir()
        cfg_path = get_config_path()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cfg_dir, 0o700)
        except OSError:
            pass
        data = asdict(self)
        # Never serialize API keys to plaintext JSON on disk even if keyring fails
        data["gemini_api_key"] = ""
        data["nvidia_api_key"] = ""
        data["openai_api_key"] = ""
        keyring_ok = True
        if self.gemini_api_key:
            keyring_ok = _keyring_set(self.gemini_api_key) and keyring_ok
        if self.nvidia_api_key:
            keyring_ok = _keyring_set_named("nvidia_api_key", self.nvidia_api_key) and keyring_ok
        if self.openai_api_key:
            keyring_ok = _keyring_set_named("openai_api_key", self.openai_api_key) and keyring_ok
        cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
        return keyring_ok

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

    def resolved_provider_api_key(self, provider: Optional[str] = None) -> str:
        prov = (provider or self.ai_provider or "gemini").strip().lower()
        if prov == "gemini":
            return self.resolved_api_key()
        if prov == "nvidia_nim":
            if self.nvidia_api_key.strip():
                return self.nvidia_api_key.strip()
            return _keyring_get_named("nvidia_api_key") or os.environ.get("NVIDIA_API_KEY", "").strip()
        if prov == "openai_compatible":
            if self.openai_api_key.strip():
                return self.openai_api_key.strip()
            return _keyring_get_named("openai_api_key") or os.environ.get("OPENAI_API_KEY", "").strip()
        if prov == "ollama":
            return "ollama"
        return ""
