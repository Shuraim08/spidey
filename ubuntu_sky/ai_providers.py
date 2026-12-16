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
        temperature: float = 0.4,
        max_tokens: int = 600,
    ) -> ProviderTurnResult:
        raise NotImplementedError


class OpenAICompatibleProvider(BaseAIProvider):
    """Streaming Chat Completions client (stdlib HTTP/SSE) for NVIDIA NIM, OpenAI-compatible, and Ollama."""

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
        temperature: float = 0.4,
        max_tokens: int = 600,
    ) -> ProviderTurnResult:
        t0 = time.monotonic()
        prepared = self._prepare_messages(messages, image_jpeg)
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": prepared,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools and self._tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        text_parts: List[str] = []
        tc_acc: Dict[int, Dict[str, str]] = {}
        usage = ProviderUsage(screenshots_sent=1 if (image_jpeg and self._vision) else 0)

        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                for raw_line in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    if isinstance(chunk.get("usage"), dict):
                        u = chunk["usage"]
                        usage.prompt_tokens = int(u.get("prompt_tokens", usage.prompt_tokens) or 0)
                        usage.completion_tokens = int(u.get("completion_tokens", usage.completion_tokens) or 0)
                        usage.total_tokens = int(u.get("total_tokens", usage.total_tokens) or 0)

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    content_piece = delta.get("content")
                    if content_piece:
                        text_parts.append(content_piece)
                        if on_delta is not None:
                            on_delta(content_piece)

                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            entry["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["arguments"] += str(fn["arguments"])
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            usage.latency_ms = (time.monotonic() - t0) * 1000.0
            return ProviderTurnResult(
                error=f"HTTP {exc.code}: {body}",
                usage=usage,
                provider=self.name,
                model=self.model,
            )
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
            text="".join(text_parts),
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
        model_id = (cfg.nvidia_model or "stepfun-ai/step-3.7-flash").strip()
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
