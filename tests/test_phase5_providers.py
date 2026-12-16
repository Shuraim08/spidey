"""Targeted tests for Phase 5 multi-provider AI, NVIDIA NIM SSE/tools, on-demand vision, and local voice pipeline."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
from pathlib import Path
from unittest.mock import MagicMock

from ubuntu_sky.ai_providers import (
    NVIDIA_NIM_CATALOG,
    OpenAICompatibleProvider,
    create_provider,
    gemini_tools_to_openai_tools,
    needs_visual_context,
)
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.local_voice_pipeline import LocalVoicePipelineManager
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import GenerationCoordinator, MutationQueue
from ubuntu_sky.task_manager import PersistentTaskManager


def test_config_multi_provider_never_writes_keys_to_json(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr("ubuntu_sky.config._keyring_set_named", lambda _u, _s: True)
    monkeypatch.setattr("ubuntu_sky.config._keyring_get_named", lambda _u: "")

    cfg = SkyConfig()
    cfg.ai_provider = "nvidia_nim"
    cfg.nvidia_api_key = "nvapi-secret-test-123"
    cfg.openai_api_key = "sk-secret-test-456"
    cfg.nvidia_model = "stepfun-ai/step-3.7-flash"
    assert cfg.save() is True

    raw = (tmp_path / "ubuntu-sky" / "config.json").read_text(encoding="utf-8")
    assert "nvapi-secret-test-123" not in raw
    assert "sk-secret-test-456" not in raw
    loaded = SkyConfig.load()
    assert loaded.ai_provider == "nvidia_nim"
    assert loaded.nvidia_model == "stepfun-ai/step-3.7-flash"


def test_provider_factory_and_nim_catalog():
    cfg = SkyConfig(ai_provider="gemini")
    assert create_provider(cfg) is None

    cfg.ai_provider = "nvidia_nim"
    cfg.nvidia_model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    p_nv = create_provider(cfg)
    assert isinstance(p_nv, OpenAICompatibleProvider)
    assert p_nv.model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert p_nv.capabilities().tool_calling is True
    assert p_nv.capabilities().vision is True

    cfg.ai_provider = "ollama"
    p_ol = create_provider(cfg)
    assert isinstance(p_ol, OpenAICompatibleProvider)
    assert p_ol.name == "ollama"
    assert any(m["id"] == "stepfun-ai/step-3.7-flash" for m in NVIDIA_NIM_CATALOG)


def test_on_demand_visual_gating_and_tool_conversion():
    assert needs_visual_context("Remember the code word SPIDEY-41", True) is False
    assert needs_visual_context("What is on my screen right now?", False) is False
    assert needs_visual_context("What is on my screen right now?", True) is True
    assert needs_visual_context("Click the submit button", True) is True

    tools = gemini_tools_to_openai_tools()
    names = {t["function"]["name"] for t in tools}
    assert {"open_application", "click_at", "open_browser_tab", "search_web"}.issubset(names)


def test_openai_compatible_sse_streaming_tools_and_vision():
    captured_payload = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            captured_payload.update(json.loads(self.rfile.read(ln).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                {"choices": [{"delta": {"content": "<think>internal reasoning</think>"}}]},
                {"choices": [{"delta": {"content": "Checking "}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "open_application", "arguments": '{"app": '},
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"Calculator"}'}}]}}],
                    "usage": {"prompt_tokens": 42, "completion_tokens": 11, "total_tokens": 53},
                },
            ]
            for c in chunks:
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *_args):
            return

    srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        prov = OpenAICompatibleProvider(
            provider_name="nvidia_nim",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="nvapi-test",
            model="qwen/qwen2.5-vl-72b-instruct",
            vision_supported=True,
            tools_supported=True,
        )
        deltas = []
        res = prov.stream_chat(
            [{"role": "user", "content": "Open Calculator"}],
            tools=gemini_tools_to_openai_tools()[:2],
            image_jpeg=b"\xff\xd8\xff\xe0testjpeg",
            on_delta=deltas.append,
        )
        assert res.error == ""
        assert res.text == "Checking"
        assert "internal reasoning" not in res.text
        assert deltas == ["Checking "]
        assert captured_payload["temperature"] == 0.2
        assert captured_payload["top_p"] == 0.95
        assert captured_payload["max_tokens"] == 2048
        assert captured_payload["parallel_tool_calls"] is False
        assert captured_payload["chat_template_kwargs"]["enable_thinking"] is False
        assert len(res.tool_calls) == 1
        assert res.tool_calls[0].name == "open_application"
        assert res.tool_calls[0].arguments == {"app": "Calculator"}
        assert res.usage.total_tokens == 53
        assert res.usage.screenshots_sent == 1
        assert isinstance(captured_payload["messages"][0]["content"], list)
    finally:
        srv.shutdown()
        srv.server_close()


def test_local_voice_pipeline_fast_path_and_context_preservation(tmp_path):
    mem = MemoryStore(tmp_path / "m.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)
    coord = GenerationCoordinator()
    mq = MutationQueue(coord)
    bridge = DesktopBridgeServer()
    native_desk = MagicMock()
    native_desk.snapshot.return_value = MagicMock(
        windows=[], workspaces=[], active_ws_number=0, focus=None, previous_window=None, previous_ws_number=None, epoch="e1"
    )
    router = IntentRouter(bridge, coord, native_desktop=native_desk, allow_desktop_control=True)
    executor = DesktopActionExecutor(
        MagicMock(), None, coordinator=coord, mutation_queue=mq, router=router, bridge=bridge, task_manager=tm
    )
    provider = MagicMock()
    cfg = SkyConfig(ai_provider="nvidia_nim", experimental_local_voice_pipeline=False)
    transcripts = []
    pipe = LocalVoicePipelineManager(
        cfg,
        provider,
        executor,
        None,
        MagicMock(),
        MagicMock(),
        coordinator=coord,
        context_manager=cm,
        task_manager=tm,
        on_transcript=lambda r, txt: transcripts.append((r, txt)),
    )
    # Local fast-path handles "what windows are open" with 0 LLM calls and updates ContextManager
    pipe._process_user_text("what windows are open")
    provider.stream_chat.assert_not_called()
    assert len(cm._working) == 2
    assert any(r == "spidey" for r, _ in transcripts)
    mem.close()
