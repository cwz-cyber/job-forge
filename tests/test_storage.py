import sys
import tempfile
import types
import unittest
import json
import os
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.storage import ApplicationRecord, JsonStateStore, PostgresStateStore  # noqa: E402


class JsonStateStoreTests(unittest.TestCase):
    def test_latest_task_for_record_keeps_parsed_flow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            store.save_task({"task_id": "a" * 32, "record_id": "rec1", "status": "submitted",
                             "application_flow": {"method": "网上报名"}})
            store.save_task({"task_id": "b" * 32, "record_id": "rec2", "status": "submitted"})
            store.save_task({"task_id": "c" * 32, "record_id": "rec1", "status": "failed",
                             "application_flow": {"method": "邮箱投递"}})
            self.assertEqual(store.latest_task_for_record("rec1")["application_flow"]["method"], "邮箱投递")
            self.assertIsNone(store.latest_task_for_record("missing"))

    def test_candidate_info_is_saved_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            self.assertEqual(store.get_candidate_info()["name"], "")
            saved = store.save_candidate_info({
                "name": " 张三 ", "email": "a@example.com", "phone": "13800000000",
                "id_number": "110101199001011234", "masters_school": "示例大学",
            })
            self.assertEqual(saved["name"], "张三")
            self.assertEqual(saved["masters_school"], "示例大学")
            self.assertEqual(JsonStateStore(store.path).get_candidate_info(), saved)
            raw = store.path.read_text(encoding="utf-8")
            self.assertNotIn("110101199001011234", raw)
            self.assertNotIn("张三", raw)
            self.assertEqual(os.stat(Path(directory) / "profile.key").st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ValueError, "不支持"):
                store.save_candidate_info({"intended_training_direction": "法学类"})
            self.assertEqual(store.get_candidate_info(), saved)

    def test_old_local_candidate_info_is_encrypted_on_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"candidate_info": {"name": "张三", "phone": "13800000000"}}), encoding="utf-8")
            store = JsonStateStore(path)
            self.assertEqual(store.get_candidate_info()["name"], "张三")
            self.assertNotIn("张三", path.read_text(encoding="utf-8"))

    def test_missing_profile_key_does_not_replace_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            store.save_candidate_info({"id_number": "110101199001011234"})
            key_path = Path(directory) / "profile.key"
            key_path.unlink()
            with self.assertRaisesRegex(ValueError, "密钥不存在"):
                JsonStateStore(store.path).get_candidate_info()
            self.assertFalse(key_path.exists())

    def test_candidate_info_isolated_by_user_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            alice = JsonStateStore(path)
            bob = JsonStateStore(path)
            alice._user_id = str(uuid.uuid4())
            bob._user_id = str(uuid.uuid4())
            alice.save_candidate_info({"name": "甲"})
            self.assertEqual(bob.get_candidate_info()["name"], "")
            bob.save_candidate_info({"name": "乙"})
            self.assertEqual(alice.get_candidate_info()["name"], "甲")
            self.assertEqual(bob.get_candidate_info()["name"], "乙")
            self.assertEqual(len(json.loads(path.read_text())["candidate_info_by_user"]), 2)

    def test_context_is_empty_until_explicitly_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            self.assertEqual(store.get_confirmed_context("app-1"), {})
            store.confirm_context("app-1", {"research_time": "2025-2026"})
            self.assertEqual(
                store.get_confirmed_context("app-1"),
                {"research_time": "2025-2026"},
            )

    def test_summarizes_stale_applications(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            store.upsert_application(
                ApplicationRecord(
                    application_id="app-1",
                    company="示例公司",
                    role="后端开发",
                    jd_link=None,
                    applied_at="2026-10-01",
                    match_score=80,
                    role_type="技术岗",
                    status="已投递",
                )
            )
            summary = store.summarize_applications(today=date(2026, 10, 28))
            self.assertEqual(summary["total"], 1)
            self.assertEqual(summary["status_counts"], {"已投递": 1})
            self.assertEqual(summary["stale_applications"][0]["days_without_update"], 27)


class PostgresStateStoreTests(unittest.TestCase):
    def test_candidate_info_uses_dedicated_table_and_migrates_old_state(self) -> None:
        statements = []
        encrypted = None

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, query, params=None):
                nonlocal encrypted
                statements.append((query, params))
                self.query = query
                if "SET encrypted_data = %s" in query:
                    encrypted = params[0]
                if "INSERT INTO candidate_info (user_id, encrypted_data) VALUES" in query:
                    encrypted = params[1]

            def fetchall(self):
                return [(item,) for item in ("id", "name", "email", "phone", "encrypted_data")]

            def fetchone(self):
                if "to_regclass" in self.query:
                    return (None, None)
                if "SELECT encrypted_data" in self.query:
                    return (encrypted,)
                if "SELECT name, email, phone" in self.query:
                    return ("张三", "a@example.com", "13800000000")
                return None

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def cursor(self):
                return Cursor()

        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = lambda url: Connection()
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"psycopg": fake_psycopg}):
            store = PostgresStateStore("pooled", "direct", Path(directory) / "profile.key")
            self.assertEqual(store.get_candidate_info()["name"], "张三")
            saved = store.save_candidate_info({"name": "李四", "email": "b@example.com", "phone": "13900000000"})
        self.assertEqual(saved["name"], "李四")
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS candidate_info" in query for query, _ in statements))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS openhaven_users" in query for query, _ in statements))
        self.assertTrue(any("REFERENCES openhaven_users(id)" in query for query, _ in statements))
        self.assertTrue(any("WHERE user_id = %s" in query and params for query, params in statements))
        self.assertTrue(any("DROP COLUMN IF EXISTS name" in query for query, _ in statements))
        self.assertNotIn("张三", encrypted)
        self.assertNotIn("李四", encrypted)


if __name__ == "__main__":
    unittest.main()

