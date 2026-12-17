from __future__ import annotations

import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import dataclass
from traceback import walk_tb
from typing import Any, Callable, Protocol

from .prompt_config import IMAGE_LABEL, JSON_SCHEMA_PREFIX
from .prompts import PromptPackage


class ModelError(RuntimeError):
    pass


class ModelResponseError(ModelError):
    """The model request completed without a usable structured response."""


def _interrupted_tls_handshake(error: ssl.SSLError) -> bool:
    if getattr(error, "reason", None) not in {"RECORD_LAYER_FAILURE", "UNEXPECTED_EOF_WHILE_READING"}:
        return False
    handshake_code = getattr(ssl.SSLSocket.do_handshake, "__code__", None)
    return any(frame.f_code is handshake_code for frame, _ in walk_tb(error.__traceback__))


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
                input=payload["messages"] if prompt.capture_trace_content else None,
                model_parameters={key: value for key, value in payload.items() if key in {"temperature"}},
                metadata={**trace_metadata, "request_options": {
                    key: value for key, value in payload.items()
                    if key not in {"messages", "model", "temperature"}
                }},
            ) if trace_metadata else nullcontext(None)
        )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.on_event:
            visible_messages = [
                f"系统提示词：\n{prompt.system}",
                f"用户提示词：\n{prompt.user}{JSON_SCHEMA_PREFIX}{json.dumps(prompt.schema_hint, ensure_ascii=False)}",
            ]
            if image_urls:
                visible_messages.append(f"附带 {len(image_urls)} 张图片（图片内容不以文本显示）")
            self.on_event("model_request", f"发送提示词 · {trace_name}", "\n\n".join(visible_messages))
        with observation as generation:
            for attempt in range(2):
                request = urllib.request.Request(
                    self.endpoint,
                    data=body,
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                        raw = json.loads(response.read().decode("utf-8"))
                    break
                except OSError as exc:
                    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                    if isinstance(reason, ssl.SSLCertVerificationError):
                        detail = "模型接口证书校验失败，请检查接口域名、证书链或代理配置"
                    elif isinstance(reason, ssl.SSLError):
                        if not attempt and _interrupted_tls_handshake(reason):
                            if self.on_event:
                                self.on_event("agent", "模型连接重试", "TLS 握手中断，正在重新连接")
                            time.sleep(0.25)
                            continue
                        tls_reason = getattr(reason, "reason", None) or "SSL"
                        detail = f"模型接口 TLS 连接失败（{tls_reason}），请检查网络或代理后重试"
                    elif isinstance(reason, TimeoutError):
                        detail = "等待模型接口响应超时，请稍后重试"
                    else:
                        detail = f"模型请求失败：{exc}"
                    if self.on_event:
                        self.on_event("model_error", "模型请求失败", detail)
                    raise ModelError(detail) from exc
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise ModelResponseError("模型接口返回的响应不是有效 JSON") from exc

            try:
                choice = raw["choices"][0]
                message = choice["message"]
                if not isinstance(message, dict):
                    raise TypeError
            except (KeyError, IndexError, TypeError) as exc:
                raise ModelResponseError("模型接口响应缺少 Chat Completions 的消息对象") from exc

            content = message.get("content")
            if self.on_event:
                self.on_event("model_response", f"模型回复 · {trace_name}",
                              content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
            if generation is not None:
                update = {"model": raw.get("model") or self.model}
                if prompt.capture_trace_content:
                    update["output"] = message
                usage = raw.get("usage")
                if isinstance(usage, dict):
                    usage_details = {key: usage[key] for key in (
                        "prompt_tokens", "completion_tokens", "total_tokens",
                        "prompt_tokens_details", "completion_tokens_details",
                    ) if key in usage}
                    if usage_details:
                        update["usage_details"] = usage_details
                generation.update(**update)

            finish_reason = choice.get("finish_reason")
            if message.get("refusal") or finish_reason == "content_filter":
                raise ModelError("模型拒绝生成内容，或输出被服务端过滤")
            if finish_reason == "length":
                raise ModelResponseError("模型输出达到长度上限，JSON 被截断。请压缩次要细节后完整返回")
            if isinstance(content, list):
                content = "".join(part["text"] for part in content if isinstance(part, dict)
                                  and part.get("type") in ("text", "output_text")
                                  and isinstance(part.get("text"), str))
            if isinstance(content, dict):
                result = content
            else:
                if not isinstance(content, str) or not content.strip():
                    raise ModelResponseError("模型没有返回可用的文本内容")
                try:
                    result = _parse_json_text(content)
                except json.JSONDecodeError as exc:
                    raise ModelResponseError("模型正文没有返回完整、有效的 JSON 对象") from exc
            if generation is not None and trace_name == "extract-resume-requirements":
                scope = result.get("scope")
                if scope in ("job", "education", "insufficient"):
                    generation.update(metadata={"scope": scope})
            return result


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
    text = value.lstrip("\ufeff \t\r\n").rstrip()
    text = re.sub(r"\A<think>.*?</think>\s*", "", text, count=1, flags=re.I | re.S)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Recover one complete object surrounded by formatting or prose.
        start = text.find("{")
        if start < 0 or re.search(r"[{}\[\]]", text[:start]):
            raise
        parsed, end = json.JSONDecoder().raw_decode(text, start)
        if re.search(r"[{}\[\]]", text[end:]):
            raise
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("expected object", text, 0)
    return parsed

