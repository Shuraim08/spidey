# SPIDEY Phase 5 — Multi-Provider AI & NVIDIA NIM Prototype Report

**Date:** 2026-12-16  
**Branch:** `phase4-x11` (continuing from `d795a77`)  
**Status:** Modular multi-provider architecture, NVIDIA NIM prototype, secure keyring config, and experimental local STT → LLM → TTS pipeline implemented and verified (`64/64` pytest).

---

## 1. Architecture Implemented

- **Modular AI Provider Interface ([ubuntu_sky/ai_providers.py](file:///home/shuraim/Desktop/BABU/projects%20/Ubuntu-Sky/ubuntu_sky/ai_providers.py))**:
  - `BaseAIProvider`, `ProviderCapabilities`, `ProviderUsage`, `ProviderTurnResult`, and `OpenAICompatibleProvider` (stdlib HTTP/SSE streaming — zero extra paid/SDK dependencies).
  - Supports **Gemini Live** (default & automatic fallback), **NVIDIA NIM** (`https://integrate.api.nvidia.com/v1`), **OpenAI-compatible** APIs, and **Ollama** (`http://localhost:11434/v1`).
  - `gemini_tools_to_openai_tools()` translates SPIDEY's desktop tool declarations into OpenAI-compatible function schemas.
  - `needs_visual_context()` gates screenshot capture so images are sent **only** when screen sharing is active and visual inspection is required.
- **Experimental Local Voice Pipeline ([ubuntu_sky/local_voice_pipeline.py](file:///home/shuraim/Desktop/BABU/projects%20/Ubuntu-Sky/ubuntu_sky/local_voice_pipeline.py))**:
  - `LocalSpeechRecognizer`: offline `faster-whisper` (if installed) or offline `vosk` (installed in `.venv`).
  - `LocalTTSSpeaker`: non-blocking `spd-say` (installed) or `espeak-ng` with echo-aware `mark_external_playback()` and immediate `emergency_stop()` / barge-in cancellation.
  - `LocalVoicePipelineManager`: executes `IntentRouter.try_handle_locally()` first (**0 LLM tokens**), preserves shared `ContextManager` history across provider switches, attaches screenshots on demand, and runs multi-round tool calls.
- **Secure Configuration & UI ([ubuntu_sky/config.py](file:///home/shuraim/Desktop/BABU/projects%20/Ubuntu-Sky/ubuntu_sky/config.py), [ubuntu_sky/ui.py](file:///home/shuraim/Desktop/BABU/projects%20/Ubuntu-Sky/ubuntu_sky/ui.py), [ubuntu_sky/app.py](file:///home/shuraim/Desktop/BABU/projects%20/Ubuntu-Sky/ubuntu_sky/app.py))**:
  - Added `ai_provider`, `nvidia_api_key`, `openai_api_key`, `nvidia_model`, `openai_base_url`, `openai_model`, `ollama_base_url`, `ollama_model`, `send_screenshots_on_demand_only`, and `experimental_local_voice_pipeline`.
  - API keys are stored strictly in GNOME Keyring / environment variables and stripped from `config.json`.
  - `app.py` automatically falls back to `GeminiLiveSessionManager` if a selected non-Gemini provider lacks credentials.

---

## 2. NVIDIA NIM Model Catalog & Evaluation Matrix

| Model ID | Conversation | Vision | Tool Calling | Notes |
|---|---|---|---|---|
| `stepfun-ai/step-3.7-flash` *(default NIM)* | Yes | No | Yes | Fast text/tool routing; pair with local fast-path |
| `meta/llama-3.3-70b-instruct` | Yes | No | Yes | Strong general instruction + OpenAI tool calling |
| `nvidia/llama-3.1-nemotron-70b-instruct` | Yes | No | Yes | General conversational assistant |
| `meta/llama-3.2-90b-vision-instruct` | Yes | Yes | No | Visual screen inspection (`image_url`) |
| `qwen/qwen2.5-vl-72b-instruct` | Yes | Yes | Yes | UI/OCR grounding + tool calling |

---

## 3. Verification & Honest Benchmark Scope

- **Automated test suite (`QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q`)**: **64 passed in 53.48s** (includes 5 new Phase 5 tests in `tests/test_phase5_providers.py` verifying keyring non-plaintext storage, NIM/Ollama/OpenAI factory, on-demand vision gating, real loopback HTTP SSE streaming + tool-call parsing + `image_url` encoding, and `LocalVoicePipelineManager` 0-token local fast-path).
- **Syntax & diff hygiene**: `.venv/bin/python -m py_compile ubuntu_sky/*.py tests/*.py` and `git diff --check` passed.
- **Live provider status**:
  - **Gemini Live (`gemini-4-live`)**: Live-verified in `poc/14_phase4_1_acceptance.py` (multi-turn + reconnect, `errors=[]`) and preserved as default & fallback.
  - **NVIDIA NIM (`stepfun-ai/step-3.7-flash`) / OpenAI-compatible / Ollama**: Loopback SSE streaming, tool calling, and token-counting verified; **live NVIDIA NIM cloud benchmarking was not executed** because `NVIDIA_API_KEY` is not currently set in the environment or GNOME Keyring (and `ollama` is not installed locally). Once you add your `NVIDIA_API_KEY` in **Settings → Intelligence**, you can switch `Active AI Provider` to `nvidia_nim` immediately.
