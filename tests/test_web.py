import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.llm import ScriptedLLM  # noqa: E402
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

    def test_career_plan_stays_in_profile_when_basic_info_is_saved(self) -> None:
        result = self.service.save_career_plan("规划.txt", "希望从事软件研发与智能体开发，长期关注工程落地。".encode())
        self.assertEqual(result["filename"], "规划.txt")
        self.service.save_candidate_info({"name": "张三"})
        profile = self.service.get_candidate_info()
        self.assertEqual(profile["name"], "张三")
        self.assertIn("智能体开发", profile["career_plan_text"])
        self.service.remove_career_plan()
        self.assertEqual(self.service.get_candidate_info()["career_plan_text"], "")

    def test_base_resume_stays_in_profile_when_basic_info_is_saved(self) -> None:
        original = "计算机本科，参与智能体平台开发，负责需求梳理和接口设计。".encode()
        result = self.service.save_resume("简历.txt", original)
        self.assertEqual(result["filename"], "简历.txt")
        self.assertEqual(self.service.state.load_resume_file(), original)
        self.assertEqual(self.service.base_resume_file(), ("简历.txt", original))
        self.assertNotIn(original, self.service.state._resume_file_path().read_bytes())
        self.service.save_candidate_info({"name": "张三"})
        profile = self.service.get_candidate_info()
        self.assertEqual(profile["resume_filename"], "简历.txt")
        self.assertIn("接口设计", profile["resume_text"])
        self.service.remove_resume()
        self.assertEqual(self.service.get_candidate_info()["resume_text"], "")
        self.assertIsNone(self.service.state.load_resume_file())
        with self.assertRaisesRegex(ValueError, "尚未保存"):
            self.service.base_resume_file()

    def test_resume_basic_info_comes_from_saved_profile_for_each_role(self) -> None:
        photo = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jkz0AAAAASUVORK5CYII="
        fixed = {"name": "张三", "phone": "13800000000", "email": "a@example.com",
                 "political_status": "群众", "resume_status": "应届毕业生 · 随时到岗",
                 "resume_website": "https://example.com", "resume_photo": f"data:image/png;base64,{photo}"}
        self.service.save_candidate_info(fixed.copy())
        self.assertNotIn(photo, self.service.state.path.read_text())
        text = "计算机本科，参与智能体平台开发，负责需求梳理和接口设计。"
        self.service.save_resume("简历.txt", text.encode())
        answer = {"name": "模型改写的姓名", "role": "模型建议的岗位",
                  "sections": {"projects": [{"text": "负责接口设计", "source": text}]}}
        with patch.object(self.service, "_article_llm", return_value=ScriptedLLM([answer, answer])):
            for role in ("系统设计岗", "售前架构师"):
                result = self.service.optimize_resume({"role": role, "jd_text": "接口设计"})
                self.assertEqual(result["role"], role)
                self.assertEqual({key: result[key] for key in fixed}, fixed)
                document = Document(BytesIO(base64.b64decode(result["docx_base64"])))
                details, portrait = document.tables[0].rows[0].cells
                self.assertIn(f"求职方向：{role}", details.text)
                self.assertIn("求职状态：应届毕业生 · 随时到岗 | 政治面貌：群众 | https://example.com", details.text)
                self.assertTrue(portrait.paragraphs[0]._p.xpath(".//w:drawing"))
                self.assertEqual(document.inline_shapes[0].width.pt, 62)

    def test_latest_application_task_exposes_saved_flow(self) -> None:
        self.service.state.save_task({
            "task_id": "a" * 32, "record_id": "rec123", "status": "submitted",
            "application_flow": {"method": "网上报名", "steps": []},
            "flow_source_type": "announcement", "contact_token": "private",
        })
        result = self.service.latest_application_task("rec123")["task"]
        self.assertEqual(result["application_flow"]["method"], "网上报名")
        self.assertEqual(result["flow_source_type"], "announcement")
        self.assertNotIn("contact_token", result)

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
            "opened_role": "AI智能体设计与开发工程师", "current_step": "open_site",
            "message": "正在投递", "job": self.job.to_dict(),
        })
        self.assertEqual(self.service.get_task(task_id)["current_step"], "recovery_check")
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = self.job
            result = self.service.mark_submitted({"record_id": self.job.record_id, "role": "工程师"})
        self.assertEqual(self.service.get_task(task_id)["status"], "submitted")
        self.assertEqual(result["opened_role"], "AI智能体设计与开发工程师")
        self.assertEqual(self.service.state.list_applications()[0].role, "AI智能体设计与开发工程师")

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

    def test_unsuitable_filter_preserves_other_roles_and_submitted_status(self) -> None:
        mixed = Job("rec_mixed", "示例公司", "系统安全岗、设计师", None, None, "", "", (), ())
        pending = Job("rec_pending", "待投递公司", "设计师", None, None, "", "", (), ())
        for job, role in ((self.job, "工程师"), (mixed, "系统安全岗")):
            self.service.state.mark_application_unsuitable(job.record_id, job.company, role, None, "缺少必需证书")
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.side_effect = lambda *, offset=0, **_: (
                ([self.job, mixed], True) if offset == 0 else ([pending], False)
            )
            source.return_value.get_jobs.return_value = [self.job, mixed]
            unsuitable = self.service.list_jobs(status="unsuitable")["jobs"]
            self.assertEqual([row["application_status"] for row in unsuitable], ["unsuitable", "not_submitted"])
            self.assertEqual(unsuitable[1]["unsuitable_roles"], {"系统安全岗": "缺少必需证书"})
            self.assertEqual([row["record_id"] for row in self.service.list_jobs(status="not_submitted")["jobs"]],
                             [pending.record_id])
            self.assertEqual([row["record_id"] for row in self.service.list_jobs(status="all")["jobs"]],
                             [self.job.record_id, mixed.record_id])
            self.assertEqual(self.service.list_jobs(status="submitted")["jobs"], [])
            source.return_value.get_job.return_value = self.job
            self.service.mark_submitted({"record_id": self.job.record_id, "role": self.job.roles})
            self.service.state.mark_application_unsuitable(self.job.record_id, self.job.company, self.job.roles,
                                                           None, "有更晚的匹配结果")
            self.assertEqual([row["record_id"] for row in self.service.list_jobs(status="unsuitable")["jobs"]],
                             [mixed.record_id])
            self.assertEqual([row["record_id"] for row in self.service.list_jobs(status="submitted")["jobs"]],
                             [self.job.record_id])

    def test_apply_starts_without_resume(self) -> None:
        handled = threading.Event()

        def fake_runner(task, contact, site, state, browser_profile):
            self.assertEqual(contact["name"], "张三")
            self.assertEqual(task.role, "工程师")
            handled.set()
            return {"status": "submitted"}

        self.service.tasks.runner = fake_runner
        self.service.tasks.flow_parser = lambda task: {
            "source_url": task.job.application_url, "source_type": "application",
            "flow": {"method": "网上报名", "steps": [], "note": ""},
        }
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = self.job
            result = self.service.apply({
                "record_id": "rec123", "contact": {"name": "张三"},
            })
        self.assertTrue(result["task_id"])
        self.assertTrue(handled.wait(2))
        for _ in range(100):
            if self.service.get_task(result["task_id"])["status"] == "submitted":
                break
            time.sleep(0.01)
        self.assertEqual(self.service.get_task(result["task_id"])["status"], "submitted")

    def test_application_without_role_matches_remaining_roles_using_career_plan(self) -> None:
        job = Job("rec_multi", "示例公司", "已投岗位、设备运维岗、软件开发岗", "https://jobs.example/apply",
                  None, "", "", (), ())
        self.service.save_candidate_info({"career_plan_text": "从事软件和数字化产品开发"})
        llm = ScriptedLLM([{"choices": [1]}])
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service, "_article_llm", return_value=llm), \
                patch.object(self.service.tasks, "start", return_value={"task_id": "f" * 32}) as start:
            source.return_value.get_job.return_value = job
            self.service.mark_submitted({"record_id": job.record_id, "role": "已投岗位"})
            self.service.apply({"record_id": job.record_id})
        self.assertEqual(start.call_args.args[1], "软件开发岗")
        prompt = json.loads(llm.prompts[0].user)
        self.assertEqual([item["title"] for item in prompt["候选岗位"]], ["设备运维岗", "软件开发岗"])
        self.assertEqual(prompt["职业规划"], "从事软件和数字化产品开发")

    def test_unconfigured_flow_parser_stops_before_opening_site(self) -> None:
        opened = threading.Event()
        self.service._model_key = ""
        self.service.tasks.runner = lambda *args: opened.set()
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.get_job.return_value = self.job
            task_id = self.service.apply({"record_id": "rec123", "role": "工程师"})["task_id"]
        for _ in range(100):
            if self.service.get_task(task_id)["status"] == "failed":
                break
            time.sleep(0.01)
        result = self.service.get_task(task_id)
        self.assertEqual(result["status"], "failed")
        self.assertIn("配置解析模型", result["message"])
        self.assertFalse(opened.is_set())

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

    def test_announcement_does_not_replace_missing_application_link(self) -> None:
        outside = Job("rec_other", "其他公司", "工程师", "http://other.example/apply",
                      "https://other.example/notice", "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = outside
            source.return_value.list_jobs.return_value = ([outside], False)
            self.assertFalse(self.service.list_jobs()["jobs"][0]["can_apply"])
            with self.assertRaisesRegex(ValueError, "HTTPS 投递链接"):
                self.service.apply({"record_id": "rec_other", "role": "工程师"})
            start.assert_not_called()

    def test_application_uses_explicit_link_after_announcement_parse(self) -> None:
        job = Job("rec_other", "其他公司", "工程师", "https://other.example/apply",
                  "https://other.example/notice", "", "", (), ())
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = job
            start.return_value = {"task_id": "a" * 32}
            self.service.apply({"record_id": "rec_other", "role": "工程师"})
        self.assertEqual(start.call_args.args[0].application_url, job.application_url)
        self.assertEqual(start.call_args.args[0].announcement_url, job.announcement_url)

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

    def test_article_read_prefers_announcement_url(self) -> None:
        with patch("openhaven.web.LarkJobs") as source, \
                patch.object(self.service.article_tasks, "start", return_value={"task_id": "one"}) as start:
            source.return_value.get_job.return_value = SimpleNamespace(
                application_url="https://jobs.example/apply",
                announcement_url="https://mp.weixin.qq.com/s/notice",
            )
            self.service.read_article(record_id="rec123")
            self.assertEqual(start.call_args.args[0], "https://mp.weixin.qq.com/s/notice")
            source.return_value.get_job.return_value.announcement_url = "http://jobs.example/notice"
            self.service.read_article(record_id="rec123")
            self.assertEqual(start.call_args.args[0], "https://jobs.example/apply")
            with self.assertRaises(ValueError):
                self.service.read_article(url="https://jobs.example/apply")

    def test_auto_apply_parses_announcement_before_application_link(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  "https://mp.weixin.qq.com/s/notice", "", "", (), ())
        task = SimpleNamespace(job=job, task_id="a" * 32, check_cancelled=lambda: None)
        page = {"title": "招聘公告", "content": "网上报名，请填写申请表。",
                "links": [], "images": []}
        llm = ScriptedLLM([{
            "method": "网上报名", "method_evidence": "网上报名",
            "steps": [{"text": "填写申请表", "evidence": "请填写申请表"}], "note": "",
        }])
        with patch.object(self.service, "_article_llm", return_value=llm), \
                patch("openhaven.web.web_fetch_article", return_value=page) as notice, \
                patch("openhaven.web.web_fetch_application_page") as application:
            parsed = self.service._parse_job_flow(task)
        self.assertEqual(parsed["source_url"], job.announcement_url)
        self.assertEqual(parsed["source_type"], "announcement")
        self.assertEqual(parsed["flow"]["steps"][0]["text"], "填写申请表")
        notice.assert_called_once_with(job.announcement_url)
        application.assert_not_called()

    def test_auto_apply_falls_back_to_application_link(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  "https://mp.weixin.qq.com/s/notice", "", "", (), ())
        task = SimpleNamespace(job=job, task_id="a" * 32, check_cancelled=lambda: None,
                               update=lambda *args: None)
        page = {"title": "投递页面", "content": "在线申请，请填写申请表。",
                "links": [], "images": []}
        llm = ScriptedLLM([{
            "method": "在线申请", "method_evidence": "在线申请",
            "steps": [{"text": "填写申请表", "evidence": "请填写申请表"}], "note": "",
        }])
        with patch.object(self.service, "_article_llm", return_value=llm), \
                patch("openhaven.web.web_fetch_article", return_value=None), \
                patch("openhaven.web.read_article", side_effect=RuntimeError("验证未完成")), \
                patch("openhaven.web.web_fetch_application_page", return_value=page) as application:
            parsed = self.service._parse_job_flow(task)
        self.assertEqual(parsed["source_url"], job.application_url)
        self.assertEqual(parsed["source_type"], "application")
        application.assert_called_once_with(job.application_url)

    def test_auto_apply_waits_for_browser_verification_before_parsing(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  "https://mp.weixin.qq.com/s/notice", "", "", (), ())
        messages = []
        task = SimpleNamespace(
            job=job, task_id="a" * 32, check_cancelled=lambda: None,
            update=lambda status, message: messages.append(message),
            pause=lambda message: messages.append(message),
        )
        page = {"title": "招聘公告", "content": "网上报名，请填写申请表。",
                "links": [], "images": []}
        llm = ScriptedLLM([{
            "method": "网上报名", "method_evidence": "网上报名",
            "steps": [{"text": "填写申请表", "evidence": "请填写申请表"}], "note": "",
        }])

        def browser_read(reader, profile):
            self.assertEqual(reader.url, job.announcement_url)
            self.assertIn("-applications", str(profile))
            reader.pause("请完成微信验证，然后点“继续读取”")
            return page

        with patch.object(self.service, "_article_llm", return_value=llm), \
                patch("openhaven.web.web_fetch_article", return_value=None), \
                patch("openhaven.web.read_article", side_effect=browser_read) as browser, \
                patch("openhaven.web.web_fetch_application_page") as application:
            parsed = self.service._parse_job_flow(task)
        self.assertEqual(parsed["source_type"], "announcement")
        self.assertTrue(any("继续自动投递" in message for message in messages))
        browser.assert_called_once()
        application.assert_not_called()


if __name__ == "__main__":
    unittest.main()
