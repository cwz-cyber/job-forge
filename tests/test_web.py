import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402
from openhaven.web import JobWebService  # noqa: E402


class JobWebServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        site_dir = root / "sites"
        site_dir.mkdir()
        (site_dir / "example.json").write_text(json.dumps({
            "hosts": ["jobs.example"],
            "file_selector": "input[type=file]",
            "fields": {"#name": "name", "#role": "role"},
            "submit_selector": "button[type=submit]",
            "success_selector": ".success",
        }), encoding="utf-8")
        with patch("openhaven.web.open_state_store", side_effect=JsonStateStore):
            self.service = JobWebService(
                site_config_dir=site_dir,
                state_path=root / "state.json",
                browser_profile=root / "browser",
            )
        self.job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                       None, "", "", (), ())

    def test_job_list_marks_configured_site(self) -> None:
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.return_value = ([self.job], False)
            result = self.service.list_jobs()
        self.assertTrue(result["jobs"][0]["can_apply"])
        self.assertEqual(result["jobs"][0]["required_fields"], ["name"])
        self.assertEqual(result["jobs"][0]["applied_roles"], [])
        self.assertEqual(result["jobs"][0]["application_status"], "not_submitted")

    def test_manual_mark_submitted_persists_for_selected_role(self) -> None:
        manual_job = Job("rec_manual", "手动投递公司", "工程师、设计师", None,
                         None, "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = manual_job
            source.return_value.list_jobs.return_value = ([manual_job], False)
            with self.assertRaisesRegex(ValueError, "指定岗位"):
                self.service.mark_submitted({"record_id": "rec_manual", "role": "经理"})
            saved = self.service.mark_submitted({"record_id": "rec_manual", "role": "工程师"})
            self.assertEqual(saved["status"], "已投递")
            self.assertEqual(self.service.mark_submitted({"record_id": "rec_manual", "role": "工程师"}), saved)
            rows = self.service.list_jobs()["jobs"]
        self.assertEqual(rows[0]["applied_roles"], ["工程师"])
        self.assertEqual(rows[0]["application_status"], "partial")
        self.assertFalse(rows[0]["can_apply"])
        records = self.service.state.list_applications()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].application_id, "rec_manual:工程师")
        self.assertEqual(records[0].notes, "用户手动标记")

    def test_manual_mark_finishes_recovered_task(self) -> None:
        task_id = "d" * 32
        self.service.state.save_task({
            "task_id": task_id, "record_id": self.job.record_id,
            "company": self.job.company, "role": "工程师", "status": "running",
            "current_step": "open_site", "message": "正在投递", "job": self.job.to_dict(),
        })
        self.assertEqual(self.service.get_task(task_id)["current_step"], "recovery_check")
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = self.job
            self.service.mark_submitted({"record_id": self.job.record_id, "role": "工程师"})
        self.assertEqual(self.service.get_task(task_id)["status"], "submitted")

    def test_status_filter_scans_later_lark_pages(self) -> None:
        full = Job("rec_full", "已投递公司", "工程师", None, None, "", "", (), ())
        partial = Job("rec_partial", "部分已投递公司", "工程师、设计师", None, None, "", "", (), ())
        pending = Job("rec_pending", "未投递公司", "设计师", None, None, "", "", (), ())
        pending2 = Job("rec_pending2", "另一家未投递公司", "设计师", None, None, "", "", (), ())
        by_id = {job.record_id: job for job in (full, partial, pending, pending2)}

        def list_page(*, offset=0, **kwargs):
            return ([full], True) if offset == 0 else ([partial, pending, pending2], False)

        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.side_effect = by_id.__getitem__
            source.return_value.list_jobs.side_effect = list_page
            source.return_value.get_jobs.return_value = [full, partial]
            self.service.mark_submitted({"record_id": full.record_id, "role": "工程师"})
            self.service.mark_submitted({"record_id": partial.record_id, "role": "工程师"})
            first_page = self.service.list_jobs(limit=1, status="not_submitted")
            remaining = self.service.list_jobs(limit=2, status="not_submitted")
            submitted = self.service.list_jobs(limit=2, status="submitted")

        self.assertEqual([item["record_id"] for item in remaining["jobs"]], ["rec_pending", "rec_pending2"])
        self.assertEqual([item["record_id"] for item in first_page["jobs"]], ["rec_pending"])
        self.assertTrue(first_page["has_more"])
        self.assertEqual([item["application_status"] for item in remaining["jobs"]], ["not_submitted", "not_submitted"])
        self.assertFalse(remaining["has_more"])
        self.assertEqual([item["record_id"] for item in submitted["jobs"]], ["rec_full", "rec_partial"])
        source.return_value.get_jobs.assert_called_once_with(["rec_full", "rec_partial"])
        self.assertIn(1, [call.kwargs["offset"] for call in source.return_value.list_jobs.call_args_list])

    def test_apply_starts_without_resume(self) -> None:
        handled = threading.Event()

        def fake_runner(task, contact, site, state, browser_profile):
            self.assertEqual(contact["name"], "张三")
            handled.set()
            return {"status": "submitted"}

        self.service.tasks.runner = fake_runner
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = self.job
            result = self.service.apply({
                "record_id": "rec123", "role": "工程师", "contact": {"name": "张三"},
            })
        self.assertTrue(result["task_id"])
        self.assertTrue(handled.wait(2))
        for _ in range(100):
            if self.service.get_task(result["task_id"])["status"] == "submitted":
                break
            time.sleep(0.01)
        self.assertEqual(self.service.get_task(result["task_id"])["status"], "submitted")

    def test_saved_candidate_info_is_passed_to_application(self) -> None:
        self.service.save_candidate_info({
            "name": "张三", "email": "a@example.com", "phone": "13800000000",
            "id_number": "110101199001011234", "masters_school": "示例大学",
        })
        self.assertEqual(self.service.get_candidate_info()["name"], "张三")
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = self.job
            start.return_value = {"task_id": "a" * 32}
            self.service.apply({
                "record_id": "rec123", "role": "工程师",
            })
        self.assertEqual(start.call_args.args[2]["id_number"], "110101199001011234")
        self.assertEqual(start.call_args.args[2]["masters_school"], "示例大学")

    def test_one_time_direction_is_passed_without_saving_it(self) -> None:
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = self.job
            start.return_value = {"task_id": "a" * 32}
            self.service.apply({
                "record_id": "rec123", "role": "工程师",
                "contact": {"intended_direction": "人工智能类"},
            })
        self.assertEqual(start.call_args.args[2]["intended_direction"], "人工智能类")
        self.assertNotIn("intended_direction", self.service.get_candidate_info())

    def test_hospital_is_supported_without_site_json(self) -> None:
        hospital = Job("rec_hospital", "云南省第一人民医院", "博士专业技术岗位",
                       "https://ynrszp.mvwchina.com/login", None, "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.return_value = ([hospital], False)
            result = self.service.list_jobs()
        self.assertTrue(result["jobs"][0]["can_apply"])

    def test_unconfigured_https_site_uses_guided_application(self) -> None:
        outside = Job("rec_other", "其他公司", "工程师", "https://other.example/apply",
                      None, "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.return_value = ([outside], False)
            result = self.service.list_jobs()["jobs"][0]
        self.assertTrue(result["can_apply"])
        self.assertEqual(result["application_mode"], "guided")
        self.assertEqual(result["required_fields"], ["name", "email", "phone"])

    def test_uses_https_announcement_when_application_link_is_unavailable(self) -> None:
        outside = Job("rec_other", "其他公司", "工程师", "http://other.example/apply",
                      "https://other.example/notice", "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = outside
            start.return_value = {"task_id": "a" * 32}
            self.service.apply({
                "record_id": "rec_other", "role": "工程师",
            })
        self.assertEqual(start.call_args.args[0].application_url, "https://other.example/notice")

    def test_model_settings_change_without_returning_api_key(self) -> None:
        current = self.service.get_model_settings()
        self.assertNotIn("api_key", current)
        updated = self.service.configure_model({
            "endpoint": "https://heyroute.net/v1/chat/completions",
            "model": "custom-model", "api_key": "test-secret",
        })
        self.assertEqual(updated["model"], "custom-model")
        self.assertTrue(updated["has_api_key"])
        self.assertNotIn("test-secret", str(updated))
        self.assertEqual(self.service.article_tasks.llm.model, "custom-model")
        self.assertEqual(self.service.article_tasks.llm.timeout_seconds, 180.0)
        settings_path = Path(self.directory.name) / "model-settings.json"
        self.assertEqual(os.stat(settings_path).st_mode & 0o777, 0o600)
        with patch("openhaven.web.open_state_store", side_effect=JsonStateStore):
            restarted = JobWebService(
                site_config_dir=Path(self.directory.name) / "sites",
                state_path=Path(self.directory.name) / "state.json",
                browser_profile=Path(self.directory.name) / "browser",
            )
        self.assertEqual(restarted.get_model_settings(), updated)
        self.assertEqual(restarted.article_tasks.llm.api_key, "test-secret")
        with self.assertRaisesRegex(ValueError, "填写该接口对应的密钥"):
            self.service.configure_model({
                "endpoint": "https://other.example/v1/chat/completions",
                "model": "other", "api_key": "",
            })
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            self.service.configure_model({"endpoint": "http://localhost:8000", "model": "local"})

    def test_article_read_prefers_job_application_url(self) -> None:
        with patch("openhaven.web.LarkJobs") as source, \
                patch.object(self.service.article_tasks, "start", return_value={"task_id": "one"}) as start:
            source.return_value.get_job.return_value = SimpleNamespace(
                application_url="https://jobs.example/apply",
                announcement_url="https://mp.weixin.qq.com/s/notice",
            )
            self.service.read_article(record_id="rec123")
            self.assertEqual(start.call_args.args[0], "https://jobs.example/apply")
            source.return_value.get_job.return_value.application_url = "http://jobs.example/apply"
            self.service.read_article(record_id="rec123")
            self.assertEqual(start.call_args.args[0], "https://mp.weixin.qq.com/s/notice")
            with self.assertRaises(ValueError):
                self.service.read_article(url="https://jobs.example/apply")


if __name__ == "__main__":
    unittest.main()
