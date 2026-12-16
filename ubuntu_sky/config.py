"""Configuration and persistent preferences for Ubuntu-Sky."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

APP_NAME = "Ubuntu-Sky"
APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ubuntu-sky"
CONFIG_PATH = CONFIG_DIR / "config.json"

# Load project .env if present (never overwrite already-exported env vars)
load_dotenv(APP_DIR / ".env", override=False)

# Prioritized Gemini Live models (free-tier compatible first)
DEFAULT_LIVE_MODEL = "gemini-4-live"
SUPPORTED_LIVE_MODELS = [
    "gemini-4-live",
    "gemini-3.1-flash-live-preview",
    "gemini-2.5-flash-native-audio-preview-12-2025",
]

DEFAULT_VOICE_NAME = "Puck"


@dataclass
class SkyConfig:
    gemini_api_key: str = ""
    model: str = DEFAULT_LIVE_MODEL
    voice_name: str = DEFAULT_VOICE_NAME
    thinking_level: str = "minimal"  # minimal | low | medium | high
    proactive_video: bool = False
    screen_fps: float = 1.0
    max_frame_width: int = 1280
    jpeg_quality: int = 75
    allow_desktop_control: bool = True
    require_confirm_consequential: bool = True
    portal_restore_token: str = ""
    mic_enabled_on_start: bool = True
    screen_stream_on_start: bool = True
    window_x: Optional[int] = None
    window_y: Optional[int] = None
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
        env_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        if env_key and not cfg.gemini_api_key:
            cfg.gemini_api_key = env_key
        env_model = os.environ.get("UBUNTU_SKY_MODEL")
        if env_model:
            cfg.model = env_model
        return cfg

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    def resolved_api_key(self) -> str:
        return (
            self.gemini_api_key.strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
