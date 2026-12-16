"""Gemini Live voice catalog, discovery, and settings voice-preview audition."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from typing import Callable, List, Optional

from google import genai
from google.genai import types

from ubuntu_sky.audio_io import AudioPlayback
from ubuntu_sky.config import DEFAULT_LIVE_MODEL, SUPPORTED_LIVE_MODELS
from ubuntu_sky.sound_fx import _synth_chime


@dataclass(frozen=True)
class VoiceOption:
    name: str
    tone: str
    recommended: bool = False


# Curated Gemini Live preset voices; Puck & Fenrir/Orus match young warm conversational male energy best
PRESET_VOICE_OPTIONS: List[VoiceOption] = [
    VoiceOption("Puck", "Young adult male · warm, witty, upbeat conversational", recommended=True),
    VoiceOption("Fenrir", "Young adult male · energetic, expressive, crisp"),
    VoiceOption("Orus", "Young-mid male · calm, articulate, grounded"),
    VoiceOption("Charon", "Deeper male · steady, composed"),
    VoiceOption("Zephyr", "Bright, airy, approachable"),
    VoiceOption("Kore", "Warm, balanced, clear"),
    VoiceOption("Aoede", "Expressive, melodic"),
    VoiceOption("Leda", "Gentle, composed"),
]


def discover_live_models_and_voices(api_key: str, *, local_only: bool = False) -> tuple[List[str], List[str]]:
    """Queries Gemini API v1beta for live-capable models and prebuilt voices unless local_only is set."""
    models = list(SUPPORTED_LIVE_MODELS)
    voices = [v.name for v in PRESET_VOICE_OPTIONS]
    if local_only or not api_key:
        return models, voices

    try:
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        try:
            for m in client.models.list():
                mname = getattr(m, "name", "") or ""
                short = mname.replace("models/", "")
                if "live" in short.lower() and short not in models:
                    models.append(short)
        except Exception:
            pass

        try:
            if hasattr(client, "voices"):
                for v in client.voices.list(type_=["prebuilt"]):
                    vname = getattr(v, "name", "") or getattr(v, "display_name", "")
                    if vname and vname not in voices:
                        voices.append(vname)
        except Exception:
            pass
    except Exception:
        pass
    return models, voices


def preview_voice_async(
    *,
    api_key: str,
    model: str,
    voice_name: str,
    speaker_device: str = "",
    local_only: bool = False,
    on_done: Optional[Callable[[bool, str], None]] = None,
) -> None:
    """Auditions the selected Gemini Live voice (or plays soft offline tone in local-only/no-key mode)."""

    def _worker() -> None:
        spk = AudioPlayback(device=speaker_device or None)
        try:
            spk.start()
            if local_only or not api_key:
                pcm, dur = _synth_chime([(0.0, 0.16, 440.0), (0.12, 0.24, 554.37)], volume=0.5)
                spk.mark_external_playback(dur)
                spk.write(pcm)
                if on_done:
                    msg = (
                        f"Played offline chime (local-only mode active; voice {voice_name})."
                        if local_only
                        else f"Played offline chime (add GEMINI_API_KEY to hear {voice_name})."
                    )
                    on_done(True, msg)
                return

            async def _fetch_sample() -> bool:
                client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
                cfg = types.LiveConnectConfig(
                    response_modalities=[types.Modality.AUDIO],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                        )
                    ),
                )
                async with client.aio.live.connect(model=model or DEFAULT_LIVE_MODEL, config=cfg) as session:
                    await session.send_realtime_input(
                        text="Say a brief, natural one-sentence greeting as SPIDEY."
                    )
                    async for resp in session.receive():
                        sc = getattr(resp, "server_content", None)
                        if sc and sc.model_turn and sc.model_turn.parts:
                            for part in sc.model_turn.parts:
                                inline = getattr(part, "inline_data", None)
                                if inline and getattr(inline, "data", None):
                                    spk.write(inline.data)
                        if sc and sc.turn_complete:
                            break
                return True

            asyncio.run(_fetch_sample())
            if on_done:
                on_done(True, f"Previewed voice '{voice_name}'.")
        except Exception as exc:
            if on_done:
                on_done(False, f"Voice preview failed: {exc}")
        finally:
            import time
            time.sleep(0.5)
            spk.stop()

    threading.Thread(target=_worker, daemon=True, name="voice-preview").start()
