import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.llm import OpenAICompatibleClient  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
