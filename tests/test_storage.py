import sys
import tempfile
import types
import unittest
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.storage import ApplicationRecord, JsonStateStore, PostgresStateStore  # noqa: E402


class JsonStateStoreTests(unittest.TestCase):
    def test_application_preflight_moves_chains_and_cycles_without_overwriting(self) -> None:
        for pairs in ((("A", "B"), ("B", "C")), (("A", "B"), ("B", "A"))):
            with self.subTest(pairs=pairs), tempfile.TemporaryDirectory() as directory:
                state = JsonStateStore(Path(directory) / "state.json")
                for start, actual in pairs:
                    state.upsert_application(ApplicationRecord("rec:" + start, "公司", actual, None,
                                                               "2026-01-01", None, "", "已投递", notes=start))
                self.assertEqual(state.application_status("rec", "B"), "已投递")
                self.assertEqual({(r.application_id, r.requested_role, r.notes) for r in state.list_applications()},
                                 {("rec:" + actual, start, start) for start, actual in pairs})

    def test_ambiguous_application_conflict_preserves_every_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            for key in ("A", "B"):
                state.upsert_application(ApplicationRecord("rec:" + key, "公司", "C", None,
                                                           "2026-01-01", None, "", "已投递"))
            before = state.path.read_bytes()
            with self.assertRaisesRegex(ValueError, "核对台账"):
                state.application_status("rec", "A")
            self.assertEqual(state.path.read_bytes(), before)

    def test_submission_reserved_once_across_store_instances(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            record = ApplicationRecord("rec:A", "公司", "A", None, "2026-01-01", None, "", "已投递")
            def reserve(store):
                try:
                    store.begin_submission(record)
                    return True
                except ValueError:
                    return False
            with ThreadPoolExecutor(2) as pool:
                self.assertEqual(sum(pool.map(reserve, [JsonStateStore(path), JsonStateStore(path)])), 1)
            state = JsonStateStore(path)
            self.assertEqual(state.application_status("rec", "A"), "提交中")
            state.upsert_application(record)
            state.clear_pending_submission("rec", "A")
            self.assertFalse(reserve(state))

    def test_optimized_resume_versions_are_encrypted_and_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = JsonStateStore(path)
            original = {"role": "研发工程师", "name": "申请人", "docx_base64": "first-file"}
            updated = {**original, "docx_base64": "updated-file"}
            store.save_optimized_resume("rec1", original)
            store.save_optimized_resume("rec1", updated)

            restarted = JsonStateStore(path)
            self.assertEqual(restarted.latest_optimized_resume("rec1", original["role"]), updated)
            self.assertIsNone(restarted.latest_optimized_resume("rec2", original["role"]))
            self.assertIsNone(restarted.latest_optimized_resume("rec1", "测试工程师"))
            text = path.read_text()
            self.assertNotIn("申请人", text)
            self.assertNotIn("updated-file", text)
            versions = json.loads(text)["optimized_resumes"][store.user_id]["rec1"][original["role"]]
            self.assertEqual(len(versions), 2)
            restarted._user_id = str(uuid.uuid4())
            self.assertIsNone(restarted.latest_optimized_resume("rec1", original["role"]))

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

    def test_target_role_is_scoped_to_record_role_and_link(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "state.json")
            store.save_task({"task_id": "a" * 32, "record_id": "rec1", "role": "软件类",
                             "status": "failed", "target_role": "软件研发工程师",
                             "job": {"application_url": "https://jobs.example/apply"}})
            store.save_task({"task_id": "b" * 32, "record_id": "rec1", "role": "软件类",
                             "status": "failed", "job": {"application_url": "https://jobs.example/apply"}})
            self.assertEqual(store.latest_target_role_for_record(
                "rec1", "软件类", "https://jobs.example/apply"), "软件研发工程师")
            self.assertEqual(store.latest_target_role_for_record(
                "rec1", "硬件类", "https://jobs.example/apply"), "")
            self.assertEqual(store.latest_target_role_for_record(
                "rec1", "软件类", "https://jobs.example/new"), "")

    def test_application_flow_keeps_multiple_target_roles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            store = JsonStateStore(path)
            url = "https://jobs.example/apply"
            store.save_application_flow("rec1", url, "https://jobs.example/notice",
                                        "announcement", {"method": "网上报名"}, {"links": []})
            store.add_flow_target_role("rec1", url, "软件类", "软件研发工程师")
            store.add_flow_target_role("rec1", url, "软件类", "算法工程师")
            store.add_flow_target_role("rec1", url, "硬件类", "硬件测试工程师")
            store.save_application_flow("rec1", url, url, "application",
                                        {"method": "在线申请"}, {"links": []})
            saved = JsonStateStore(path).get_application_flow("rec1", url)
            self.assertEqual(saved["application_flow"]["method"], "在线申请")
            self.assertEqual(saved["target_roles"], {
                "软件类": ["软件研发工程师", "算法工程师"],
                "硬件类": ["硬件测试工程师"],
            })
            self.assertIsNone(store.get_application_flow("rec1", "https://jobs.example/other"))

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
    @patch.dict(sys.modules, {"psycopg.types.json": types.SimpleNamespace(Jsonb=lambda data: data)})
    def test_recovery_queues_task_and_releases_only_pending_role_in_one_transaction(self) -> None:
        store = PostgresStateStore.__new__(PostgresStateStore)
        store.database_url = "test"
        store._psycopg = MagicMock()
        connect = store._psycopg.connect
        cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        task = {"task_id": "t", "record_id": "rec", "status": "queued"}
        store.save_task(task, retry_role="工程师")
        connect.assert_called_once_with("test")
        update, insert = cursor.execute.call_args_list
        self.assertIn("= '提交中'", update.args[0])
        path = ["applications", "rec:工程师", "status"]
        self.assertEqual(update.args[1], (path, "待投递", path))
        self.assertIn("INSERT INTO async_tasks", insert.args[0])
        self.assertEqual(insert.args[1][3], task)

    def test_application_lock_uses_direct_session_and_closes_on_contention(self) -> None:
        store = PostgresStateStore.__new__(PostgresStateStore)
        store.direct_url = "direct"
        store._psycopg = MagicMock()
        connection = store._psycopg.connect.return_value
        connection.execute.return_value.fetchone.side_effect = [(False,), (True,)]
        self.assertIsNone(store.try_application_lock("rec"))
        store._psycopg.connect.assert_called_once_with("direct", autocommit=True)
        self.assertIn("pg_try_advisory_lock", connection.execute.call_args.args[0])
        connection.close.assert_called_once()
        connection.close.reset_mock()
        guard = store.try_application_lock("rec")
        connection.close.assert_not_called()
        guard.close()
        connection.close.assert_called_once()

    @patch.dict(sys.modules, {"psycopg.types.json": types.SimpleNamespace(Jsonb=lambda data: data)})
    def test_submission_locks_and_updates_the_same_database_row(self) -> None:
        store = PostgresStateStore.__new__(PostgresStateStore)
        store.database_url = "test"
        connect = MagicMock()
        cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        store._psycopg = types.SimpleNamespace(connect=connect)
        cursor.fetchone.return_value = ({"applications": {}},)
        record = ApplicationRecord("rec:A", "公司", "A", None, "2026-01-01", None, "", "已投递")
        store.begin_submission(record)
        connect.assert_called_once_with("test")
        self.assertIn("FOR UPDATE", cursor.execute.call_args_list[-2].args[0])
        query, params = cursor.execute.call_args.args
        self.assertIn("UPDATE openhaven_state", query)
        self.assertEqual(params[0]["applications"]["rec:A"]["status"], "提交中")
        cursor.reset_mock()
        with self.assertRaisesRegex(ValueError, "重复提交"):
            store.begin_submission(record)
        self.assertFalse(any(call.args[0].startswith("UPDATE") for call in cursor.execute.call_args_list))

    def test_optimized_resume_uses_encrypted_bytes_in_dedicated_table(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            resume = {"role": "算法岗", "name": "申请人", "sections": [], "docx_base64": "sample-file"}
            store = PostgresStateStore.__new__(PostgresStateStore)
            store.database_url = "test"
            store._profile_key_path = Path(directory) / "profile.key"
            store._cipher = None
            store._user_id = str(uuid.uuid4())
            connect = MagicMock()
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            store._psycopg = types.SimpleNamespace(connect=connect, Error=RuntimeError)

            store.save_optimized_resume("rec1", resume)
            query, params = cursor.execute.call_args.args
            self.assertIn("INSERT INTO optimized_resumes", query)
            self.assertEqual(params[:3], (uuid.UUID(store.user_id), "rec1", "算法岗"))
            self.assertNotIn(b"sample-file", params[3])

            cursor.fetchone.return_value = (params[3],)
            self.assertEqual(store.latest_optimized_resume("rec1", "算法岗"), resume)
            query, params = cursor.execute.call_args.args
            self.assertIn("FROM optimized_resumes WHERE user_id = %s AND record_id = %s AND role = %s", query)
            self.assertIn("ORDER BY id DESC LIMIT 1", query)
            self.assertEqual(params, (uuid.UUID(store.user_id), "rec1", "算法岗"))

    def test_flow_record_preserves_multiple_roles(self) -> None:
        rows = {}

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, query, params):
                key = params[:2]
                if query.startswith("SELECT data FROM application_flows"):
                    self.row = (json.loads(json.dumps(rows[key])),) if key in rows else None
                else:
                    value = json.loads(json.dumps(params[2].obj))
                    if "jsonb_build_object('target_roles'" in query and key in rows:
                        value["target_roles"] = rows[key].get("target_roles", {})
                    rows[key] = value

            def fetchone(self):
                return self.row

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def cursor(self):
                return Cursor()

        store = PostgresStateStore.__new__(PostgresStateStore)
        store._psycopg = types.SimpleNamespace(connect=lambda _: Connection())
        store.database_url = "test"
        url = "https://jobs.example/apply"
        store.save_application_flow("rec1", url, "https://jobs.example/notice",
                                    "announcement", {"method": "网上报名"}, {})
        store.add_flow_target_role("rec1", url, "软件类", "软件研发工程师")
        store.add_flow_target_role("rec1", url, "软件类", "算法工程师")
        store.save_application_flow("rec1", url, url, "application", {"method": "在线申请"}, {})
        saved = store.get_application_flow("rec1", url)
        self.assertEqual(saved["application_flow"]["method"], "在线申请")
        self.assertEqual(saved["target_roles"]["软件类"], ["软件研发工程师", "算法工程师"])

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
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS application_flows" in query for query, _ in statements))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS optimized_resumes" in query for query, _ in statements))
        self.assertTrue(any("REFERENCES openhaven_users(id)" in query for query, _ in statements))
        self.assertTrue(any("WHERE user_id = %s" in query and params for query, params in statements))
        self.assertTrue(any("DROP COLUMN IF EXISTS name" in query for query, _ in statements))
        self.assertNotIn("张三", encrypted)
        self.assertNotIn("李四", encrypted)


if __name__ == "__main__":
    unittest.main()

