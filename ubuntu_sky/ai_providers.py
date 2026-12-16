"""Modular multi-provider AI interface supporting Gemini, NVIDIA NIM, OpenAI-compatible APIs, and Ollama."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from ubuntu_sky.config import NVIDIA_NIM_BASE_URL, SkyConfig
from ubuntu_sky.desktop_tools import build_tool_declarations

# Curated NVIDIA NIM model catalog for conversation, vision, and tool calling evaluation
NVIDIA_NIM_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "label": "Nemotron 3.5 Super VL 120B (Multimodal + Tools + Selective Thinking)",
        "vision": True,
        "tools": True,
        "notes": "Primary experimental NIM provider: vision, sequential tool calling, and controllable thinking.",
    },
    {
        "id": "stepfun-ai/step-3.7-flash",
        "label": "Step-3.7-Flash (Fast conversation & tool evaluation)",
        "vision": False,
        "tools": True,
        "notes": "Low-latency StepFun reasoning/chat model on NIM.",
    },
    {
        "id": "meta/llama-3.3-70b-instruct",
        "label": "Llama 3.3 70B Instruct (General + tools)",
        "vision": False,
        "tools": True,
        "notes": "Strong general instruction & OpenAI-format tool calling.",
    },
    {
        "id": "nvidia/llama-3.1-nemotron-70b-instruct",
        "label": "Llama 3.1 Nemotron 70B Instruct",
        "vision": False,
        "tools": True,
        "notes": "NVIDIA-tuned helpful assistant model.",
    },
    {
        "id": "meta/llama-3.2-90b-vision-instruct",
        "label": "Llama 3.2 90B Vision Instruct (Multimodal)",
        "vision": True,
        "tools": False,
        "notes": "Visual screen understanding via image_url.",
    },
    {
        "id": "qwen/qwen2.5-vl-72b-instruct",
        "label": "Qwen 2.5 VL 72B Instruct (Multimodal)",
        "vision": True,
        "tools": True,
        "notes": "Strong UI/screenshot OCR & visual grounding.",
    },
]

_VISUAL_INTENT_RE = re.compile(
    r"\b(?:screen|see|look|visible|showing|read this|on my screen|what is this|where is|button|icon|link|page|error on screen|screenshot|click)\b",
    re.IGNORECASE,
)


def needs_visual_context(user_text: str, screen_enabled: bool) -> bool:
    """Returns True only when screen sharing is active AND the turn requires visual inspection."""
    if not screen_enabled:
        return False
    return bool(_VISUAL_INTENT_RE.search(user_text or ""))


def gemini_tools_to_openai_tools(declarations: Optional[Sequence[Any]] = None) -> List[Dict[str, Any]]:
    """Converts SPIDEY's Gemini FunctionDeclaration schemas into OpenAI-compatible tool dicts."""
    if declarations is None:
        tools_list = build_tool_declarations(non_blocking=False)
        decls = []
        for t in tools_list:
            decls.extend(getattr(t, "function_declarations", None) or [])
    else:
        decls = list(declarations)

    out: List[Dict[str, Any]] = []
    for fn in decls:
        name = getattr(fn, "name", None)
        if not name:
            continue
        desc = getattr(fn, "description", "") or ""
        params = _schema_to_dict(getattr(fn, "parameters", None))
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": params or {"type": "object", "properties": {}},
                },
            }
        )
    return out


def _schema_to_dict(schema: Any) -> Dict[str, Any]:
    if schema is None:
        return {"type": "object", "properties": {}}
    t = getattr(schema, "type", None)
    t_str = str(t.value if hasattr(t, "value") else (t or "OBJECT")).lower()
    if t_str.startswith("type."):
        t_str = t_str.split(".", 1)[1]
    res: Dict[str, Any] = {"type": t_str}
    desc = getattr(schema, "description", None)
    if desc:
        res["description"] = desc
    enum = getattr(schema, "enum", None)
    if enum:
        res["enum"] = list(enum)
    props = getattr(schema, "properties", None)
    if props:
        res["properties"] = {k: _schema_to_dict(v) for k, v in props.items()}
    req = getattr(schema, "required", None)
    if req:
        res["required"] = list(req)
    items = getattr(schema, "items", None)
    if items is not None:
        res["items"] = _schema_to_dict(items)
    return res


@dataclass(frozen=True)
class ProviderCapabilities:
    streaming: bool = True
    tool_calling: bool = True
    vision: bool = False
    realtime_audio: bool = False


@dataclass
class ProviderUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    screenshots_sent: int = 0


@dataclass
class ProviderToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class ProviderTurnResult:
    text: str = ""
    tool_calls: List[ProviderToolCall] = field(default_factory=list)
    usage: ProviderUsage = field(default_factory=ProviderUsage)
    provider: str = ""
    model: str = ""
    error: str = ""


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def strip_internal_reasoning(text: str) -> str:
    """Removes any leaked <think>...</think> internal reasoning tags before speaking or displaying."""
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    # Also strip unclosed trailing <think> if stream was truncated
    idx = cleaned.lower().find("<think>")
    if idx != -1:
        cleaned = cleaned[:idx]
    return cleaned.strip()


class BaseAIProvider:
    name: str = "base"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities()

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        image_jpeg: Optional[bytes] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        cancel_event: Any = None,
        temperature: float = 0.2,
        top_p: float = 0.95,
        max_tokens: int = 2048,
        parallel_tool_calls: bool = False,
        enable_thinking: bool = False,
    ) -> ProviderTurnResult:
        raise NotImplementedError


class OpenAICompatibleProvider(BaseAIProvider):
    """Streaming Chat Completions client using the OpenAI-compatible Python SDK (NVIDIA NIM, OpenAI, Ollama)."""

    def __init__(
        self,
        *,
        provider_name: str,
        base_url: str,
        api_key: str,
        model: str,
        vision_supported: bool = False,
        tools_supported: bool = True,
        timeout_sec: float = 45.0,
    ) -> None:
        self.name = provider_name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._vision = vision_supported
        self._tools = tools_supported
        self.timeout_sec = timeout_sec

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            tool_calling=self._tools,
            vision=self._vision,
            realtime_audio=False,
        )

    def _prepare_messages(self, messages: List[Dict[str, Any]], image_jpeg: Optional[bytes]) -> List[Dict[str, Any]]:
        if not image_jpeg or not self._vision:
            return [dict(m) for m in messages]
        out = [dict(m) for m in messages]
        b64 = base64.b64encode(image_jpeg).decode("ascii")
        for idx in range(len(out) - 1, -1, -1):
            if out[idx].get("role") == "user":
                content = out[idx].get("content", "")
                if isinstance(content, str):
                    out[idx]["content"] = [
                        {"type": "text", "text": content},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ]
                break
        return out

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        image_jpeg: Optional[bytes] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        cancel_event: Any = None,
        temperature: float = 0.2,
        top_p: float = 0.95,
        max_tokens: int = 2048,
        parallel_tool_calls: bool = False,
        enable_thinking: bool = False,
    ) -> ProviderTurnResult:
        from openai import OpenAI

        t0 = time.monotonic()
        prepared = self._prepare_messages(messages, image_jpeg)
        client = OpenAI(
            base_url=self.base_url,
            api_key=self.api_key or "ollama",
            timeout=self.timeout_sec,
        )

        kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": prepared,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools and self._tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
            kwargs["parallel_tool_calls"] = bool(parallel_tool_calls)
        if self.name == "nvidia_nim":
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": bool(enable_thinking)}}

        text_parts: List[str] = []
        tc_acc: Dict[int, Dict[str, str]] = {}
        usage = ProviderUsage(screenshots_sent=1 if (image_jpeg and self._vision) else 0)
        in_think_tag = False

        try:
            try:
                stream = client.chat.completions.create(**kwargs)
            except Exception as exc:
                # Retry cleanly without NIM-specific extra_body / parallel_tool_calls if endpoint rejects them
                if "extra_body" in kwargs or "parallel_tool_calls" in kwargs:
                    kwargs.pop("extra_body", None)
                    kwargs.pop("parallel_tool_calls", None)
                    stream = client.chat.completions.create(**kwargs)
                else:
                    raise exc

            for chunk in stream:
                if cancel_event is not None and cancel_event.is_set():
                    break
                u = getattr(chunk, "usage", None)
                if u is not None:
                    usage.prompt_tokens = int(getattr(u, "prompt_tokens", usage.prompt_tokens) or 0)
                    usage.completion_tokens = int(getattr(u, "completion_tokens", usage.completion_tokens) or 0)
                    usage.total_tokens = int(getattr(u, "total_tokens", usage.total_tokens) or 0)

                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue

                # Ignore delta.reasoning_content; filter any <think>...</think> blocks from spoken/visible content
                content_piece = getattr(delta, "content", None)
                if content_piece:
                    text_parts.append(content_piece)
                    low = content_piece.lower()
                    if "<think>" in low:
                        in_think_tag = True
                    if not in_think_tag and on_delta is not None:
                        on_delta(content_piece)
                    if "</think>" in low:
                        in_think_tag = False

                for tc in getattr(delta, "tool_calls", None) or []:
                    idx = int(getattr(tc, "index", 0) or 0)
                    entry = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc, "id", None):
                        entry["id"] = str(tc.id)
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            entry["name"] += str(fn.name)
                        if getattr(fn, "arguments", None):
                            entry["arguments"] += str(fn.arguments)
        except Exception as exc:
            usage.latency_ms = (time.monotonic() - t0) * 1000.0
            return ProviderTurnResult(
                error=str(exc),
                usage=usage,
                provider=self.name,
                model=self.model,
            )

        usage.latency_ms = (time.monotonic() - t0) * 1000.0
        tool_calls: List[ProviderToolCall] = []
        for idx in sorted(tc_acc):
            entry = tc_acc[idx]
            raw_args = entry["arguments"].strip() or "{}"
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
            except json.JSONDecodeError:
                parsed_args = {}
            if entry["name"]:
                tool_calls.append(
                    ProviderToolCall(
                        id=entry["id"] or f"call_{idx}",
                        name=entry["name"],
                        arguments=parsed_args,
                    )
                )

        return ProviderTurnResult(
            text=strip_internal_reasoning("".join(text_parts)),
            tool_calls=tool_calls,
            usage=usage,
            provider=self.name,
            model=self.model,
        )


def create_provider(cfg: SkyConfig) -> Optional[BaseAIProvider]:
    """Instantiates the configured non-Live text/tool/vision provider, or None for Gemini Live."""
    prov = (cfg.ai_provider or "gemini").strip().lower()
    if prov == "gemini":
        return None
    if prov == "nvidia_nim":
        model_id = (cfg.nvidia_model or "nvidia/nemotron-3.5-super-vl-120b-a12b").strip()
        meta = next((m for m in NVIDIA_NIM_CATALOG if m["id"] == model_id), None)
        return OpenAICompatibleProvider(
            provider_name="nvidia_nim",
            base_url=NVIDIA_NIM_BASE_URL,
            api_key=cfg.resolved_provider_api_key("nvidia_nim"),
            model=model_id,
            vision_supported=bool(meta["vision"]) if meta else ("vl" in model_id.lower() or "vision" in model_id.lower()),
            tools_supported=bool(meta["tools"]) if meta else True,
        )
    if prov == "openai_compatible":
        model_id = (cfg.openai_model or "gpt-4o-mini").strip()
        return OpenAICompatibleProvider(
            provider_name="openai_compatible",
            base_url=cfg.openai_base_url or "https://api.openai.com/v1",
            api_key=cfg.resolved_provider_api_key("openai_compatible"),
            model=model_id,
            vision_supported=True,
            tools_supported=True,
        )
    if prov == "ollama":
        model_id = (cfg.ollama_model or "llama3.2:latest").strip()
        return OpenAICompatibleProvider(
            provider_name="ollama",
            base_url=cfg.ollama_base_url or "http://localhost:11434/v1",
            api_key="",
            model=model_id,
            vision_supported="vl" in model_id.lower() or "vision" in model_id.lower() or "llava" in model_id.lower(),
            tools_supported=True,
        )
    return None
