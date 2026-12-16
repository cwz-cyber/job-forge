import json
import os
import ssl
import sys
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.llm import ModelError, ModelResponseError, OpenAICompatibleClient  # noqa: E402
from openhaven.prompts import PromptPackage  # noqa: E402


class LangfuseTracingTests(unittest.TestCase):
    def test_records_prompt_and_raw_response_for_task_view(self) -> None:
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"choices": [{"message": {"content": "{\\"steps\\": []}"}}]}'

        events = []
        client = OpenAICompatibleClient("https://model.example", "secret", "test-model",
                                        on_event=lambda *args: events.append(args))
        with patch("openhaven.llm.urllib.request.urlopen", return_value=Response()):
            self.assertEqual(client.complete_json(PromptPackage("system", "user", {})), {"steps": []})
        self.assertEqual([event[0] for event in events], ["model_request", "model_response"])
        self.assertIn("系统提示词：\nsystem", events[0][2])
        self.assertEqual(events[1][2], '{"steps": []}')
        self.assertNotIn("secret", str(events))

    def test_records_exact_model_messages_and_raw_reply(self) -> None:
        captured = {}

        class Observation:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def update(self, **fields):
                captured["update"] = fields

        def start_observation(**fields):
            captured["input"] = fields
            return Observation()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": '{"steps": []}'}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
                }).encode()

        prompt = PromptPackage("system text", "user text", {"type": "object"})
        client = OpenAICompatibleClient("https://model.example/v1/chat/completions", "model-secret", "test-model")
        langfuse = SimpleNamespace(get_client=lambda: SimpleNamespace(start_as_current_observation=start_observation))
        with patch.dict(os.environ, {"LANGFUSE_PUBLIC_KEY": "public", "LANGFUSE_SECRET_KEY": "secret"}), \
                patch.dict(sys.modules, {"langfuse": langfuse}), \
                patch("openhaven.llm.urllib.request.urlopen", return_value=Response()) as send:
            self.assertEqual(client.complete_json(prompt, {"task_id": "task-1"}), {"steps": []})

        request = json.loads(send.call_args.args[0].data)
        self.assertEqual(captured["input"]["input"], request["messages"])
        self.assertEqual(captured["input"]["metadata"]["task_id"], "task-1")
        self.assertEqual(captured["input"]["as_type"], "generation")
        self.assertEqual(captured["update"]["output"], {"content": '{"steps": []}'})
        self.assertEqual(captured["update"]["usage_details"]["prompt_tokens"], 12)
        self.assertNotIn("model-secret", json.dumps(captured))

    def test_untraced_model_call_does_not_export_candidate_prompt(self) -> None:
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"choices": [{"message": {"content": "{}"}}]}'

        client = OpenAICompatibleClient("https://model.example", "secret", "test-model")
        langfuse = SimpleNamespace(get_client=lambda: self.fail("unexpected trace"))
        with patch.dict(os.environ, {"LANGFUSE_PUBLIC_KEY": "public", "LANGFUSE_SECRET_KEY": "secret"}), \
                patch.dict(sys.modules, {"langfuse": langfuse}), \
                patch("openhaven.llm.urllib.request.urlopen", return_value=Response()):
            self.assertEqual(client.complete_json(PromptPackage("private", "candidate", {})), {})


class ChatCompletionResponseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = OpenAICompatibleClient("https://model.example", "secret", "test-model")
        self.prompt = PromptPackage("system", "user", {})

    def complete(self, message, finish_reason="stop"):
        body = json.dumps({"choices": [{"message": message, "finish_reason": finish_reason}]}).encode()
        with patch("openhaven.llm.urllib.request.urlopen", return_value=BytesIO(body)):
            return self.client.complete_json(self.prompt)

    def test_accepts_one_object_from_formatted_text_parts(self) -> None:
        message = {"content": [
            {"type": "reasoning", "text": "ignore this"},
            {"type": "text", "text": "\ufeff<think>{draft}</think>\n结果如下\n```json\n"},
            {"type": "output_text", "text": '{"sections": {}}\n```\n生成完毕。'},
        ]}
        self.assertEqual(self.complete(message), {"sections": {}})

    def test_rejects_empty_invalid_and_truncated_responses_with_distinct_errors(self) -> None:
        for content, finish_reason, error in (
            (None, "stop", "没有返回可用的文本"),
            ('{"a": 1}\n{"a": 2}', "stop", "有效的 JSON 对象"),
            ('[{"a": 1}]', "stop", "有效的 JSON 对象"),
            ('{"a": 1}', "length", "长度上限"),
        ):
            with self.subTest(content=content, reason=finish_reason), self.assertRaisesRegex(ModelResponseError, error):
                self.complete({"content": content}, finish_reason)

    def test_refusal_is_not_a_retryable_format_error(self) -> None:
        with self.assertRaisesRegex(ModelError, "模型拒绝") as raised:
            self.complete({"content": None, "refusal": "upstream refusal"})
        self.assertNotIsInstance(raised.exception, ModelResponseError)

    def test_reconnects_once_for_tls_record_failure_during_handshake(self) -> None:
        requests = []

        def interrupted_handshake(_socket):
            error = ssl.SSLError(1, "record layer failure")
            error.reason = "RECORD_LAYER_FAILURE"
            raise error

        def connect(request, **kwargs):
            requests.append(request)
            if len(requests) == 1:
                try:
                    ssl.SSLSocket.do_handshake(None)
                except ssl.SSLError as exc:
                    raise URLError(exc) from exc
            return BytesIO(b'{"choices": [{"message": {"content": "{}"}}]}')

        with patch.object(ssl.SSLSocket, "do_handshake", interrupted_handshake), \
                patch("openhaven.llm.urllib.request.urlopen", side_effect=connect), \
                patch("openhaven.llm.time.sleep") as pause:
            self.assertEqual(self.client.complete_json(self.prompt), {})

        self.assertEqual(len(requests), 2)
        self.assertIsNot(requests[0], requests[1])
        self.assertEqual(requests[0].full_url, requests[1].full_url)
        self.assertEqual(requests[0].data, requests[1].data)
        pause.assert_called_once()

    def test_does_not_replay_after_response_started_or_certificate_error(self) -> None:
        class InterruptedResponse(BytesIO):
            def read(self):
                error = ssl.SSLError(1, "record layer failure")
                error.reason = "RECORD_LAYER_FAILURE"
                raise error

        with patch("openhaven.llm.urllib.request.urlopen", return_value=InterruptedResponse()) as send, \
                self.assertRaisesRegex(ModelError, "RECORD_LAYER_FAILURE"):
            self.client.complete_json(self.prompt)
        send.assert_called_once()

        error = ssl.SSLCertVerificationError(1, "certificate verify failed")
        with patch("openhaven.llm.urllib.request.urlopen", side_effect=URLError(error)) as send, \
                self.assertRaisesRegex(ModelError, "证书校验失败"):
            self.client.complete_json(self.prompt)
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
