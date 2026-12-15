from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .prompt_config import IMAGE_LABEL, JSON_SCHEMA_PREFIX
from .prompts import PromptPackage


class ModelError(RuntimeError):
    pass


def model_observation(**fields: Any):
    if os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
        try:
            from langfuse import get_client

            return get_client().start_as_current_observation(**fields)
        except Exception as exc:
            logging.getLogger(__name__).warning("Langfuse 跟踪初始化失败：%s", exc)
    return nullcontext(None)


class LLMClient(Protocol):
    def complete_json(
        self, prompt: PromptPackage, trace_metadata: dict[str, str] | None = None,
        image_urls: list[str] | None = None, trace_name: str = "extract-application-steps",
    ) -> dict[str, Any]: ...


@dataclass(slots=True)
class OpenAICompatibleClient:
    """Minimal dependency-free adapter for Chat Completions compatible endpoints."""

    endpoint: str
    api_key: str
    model: str
    timeout_seconds: float = 60.0
    json_mode: bool = True
    temperature: float | None = 0.2
    on_event: Callable[[str, str, str], None] | None = None

    def complete_json(
        self, prompt: PromptPackage, trace_metadata: dict[str, str] | None = None,
        image_urls: list[str] | None = None, trace_name: str = "extract-application-steps",
    ) -> dict[str, Any]:
        user_content = prompt.user + JSON_SCHEMA_PREFIX + json.dumps(prompt.schema_hint, ensure_ascii=False)
        if image_urls:
            user_content = [{"type": "text", "text": user_content}]
            for index, url in enumerate(image_urls, 1):
                user_content.extend((
                    {"type": "text", "text": IMAGE_LABEL.format(index=index)},
                    {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
                ))
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": user_content},
            ],
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        observation = (
            model_observation(
                as_type="generation", name=trace_name, model=self.model,
                input=payload["messages"],
                model_parameters={key: value for key, value in payload.items() if key in {"temperature"}},
                metadata={**trace_metadata, "request_options": {
                    key: value for key, value in payload.items()
                    if key not in {"messages", "model", "temperature"}
                }},
            ) if trace_metadata else nullcontext(None)
        )
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        if self.on_event:
            visible_messages = [
                f"系统提示词：\n{prompt.system}",
                f"用户提示词：\n{prompt.user}{JSON_SCHEMA_PREFIX}{json.dumps(prompt.schema_hint, ensure_ascii=False)}",
            ]
            if image_urls:
                visible_messages.append(f"附带 {len(image_urls)} 张图片（图片内容不以文本显示）")
            self.on_event("model_request", f"发送提示词 · {trace_name}", "\n\n".join(visible_messages))
        with observation as generation:
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                    raw = json.loads(response.read().decode("utf-8"))
            except (OSError, TimeoutError, json.JSONDecodeError) as exc:
                if self.on_event:
                    self.on_event("model_error", "模型请求失败", str(exc))
                raise ModelError(f"模型请求失败：{exc}") from exc

            try:
                message = raw["choices"][0]["message"]
                content = message["content"]
                if self.on_event:
                    self.on_event("model_response", f"模型回复 · {trace_name}",
                                  content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
                if generation is not None:
                    update = {"output": message, "model": raw.get("model") or self.model}
                    usage = raw.get("usage")
                    if isinstance(usage, dict):
                        usage_details = {key: usage[key] for key in (
                            "prompt_tokens", "completion_tokens", "total_tokens",
                            "prompt_tokens_details", "completion_tokens_details",
                        ) if key in usage}
                        if usage_details:
                            update["usage_details"] = usage_details
                    generation.update(**update)
                if isinstance(content, dict):
                    return content
                return _parse_json_text(str(content))
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                raise ModelError("模型返回格式不符合 Chat Completions JSON 约定") from exc


class ScriptedLLM:
    """Offline test double that returns preconfigured responses in order."""

    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.prompts: list[PromptPackage] = []
        self.image_inputs: list[list[str]] = []

    def complete_json(
        self, prompt: PromptPackage, trace_metadata: dict[str, str] | None = None,
        image_urls: list[str] | None = None, trace_name: str = "extract-application-steps",
    ) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.image_inputs.append(image_urls or [])
        if not self.responses:
            raise ModelError("ScriptedLLM 没有剩余响应")
        return self.responses.pop(0)


def _parse_json_text(value: str) -> dict[str, Any]:
    text = value.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("expected object", text, 0)
    return parsed

