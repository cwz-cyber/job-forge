import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote

from docx import Document
from pypdf import PdfWriter


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven import lnjttz  # noqa: E402
from openhaven.application_tasks import ApplicationTask  # noqa: E402
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.llm import OpenAICompatibleClient, ScriptedLLM  # noqa: E402
from openhaven.resume import RESUME_LAYOUT_VERSION  # noqa: E402
from openhaven.resume_check import REQUIRED_CHECKS, check_resume  # noqa: E402
from openhaven.resume_pdf import _resume_html  # noqa: E402
from openhaven.storage import ApplicationRecord, JsonStateStore  # noqa: E402
from openhaven.web import JobWebService, make_handler  # noqa: E402


def _project(duty: str = "负责接口设计。", *, name: str = "监控平台") -> str:
    return f"{name}｜｜\n项目描述：用于系统巡检。\n个人职责：{duty}\n项目业绩：交付联调文档。"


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
        render = patch("openhaven.web.render_resume_pdf", return_value=b"%PDF-fixture")
        self.resume_render = render.start()
        self.addCleanup(render.stop)
        checker = patch("openhaven.web.check_resume", return_value={"status": "pass", "checks": {
            name: {"status": "pass", "message": "通过"} for name in REQUIRED_CHECKS
        }})
        checker.start()
        self.addCleanup(checker.stop)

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
        text = _project("负责需求梳理和接口设计。")
        self.service.save_resume("简历.txt", text.encode())
        answer = {"name": "模型改写的姓名", "role": "模型建议的岗位",
                  "sections": {"projects": [{"text": text, "source": text}]}}
        with patch.object(self.service, "_article_llm", return_value=ScriptedLLM([answer, answer])):
            for role in ("系统设计岗", "售前架构师"):
                result = self.service.optimize_resume({"role": role, "jd_text": "接口设计"})
                self.assertEqual(result["role"], role)
                self.assertEqual(result["filename"], f"张三-{role}.docx")
                self.assertEqual({key: result[key] for key in fixed}, fixed)
                document = Document(BytesIO(base64.b64decode(result["docx_base64"])))
                details, portrait = document.tables[0].rows[0].cells
                self.assertIn(f"求职方向：{role}", details.text)
                metadata = "求职状态：应届毕业生 · 随时到岗    政治面貌：群众    https://example.com"
                self.assertEqual(details.paragraphs[-1].text, metadata)
                self.assertNotIn(metadata, [paragraph.text for paragraph in document.paragraphs])
                self.assertTrue(portrait.paragraphs[0]._p.xpath(".//w:drawing"))
                self.assertEqual(document.inline_shapes[0].width.pt, 62)

    def test_resume_optimization_traces_manual_and_automatic_calls_without_resume_content(self) -> None:
        source = _project("负责需求梳理和接口设计。")
        self.service.state.save_candidate_info({"resume_text": source})
        answer = {"sections": {"projects": [{"text": source, "source": source}]}}
        response = json.dumps({
            "choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        }).encode()
        extraction = json.loads(response)
        extraction["choices"][0]["message"]["content"] = json.dumps({"scope": "job", "requirements": ["接口设计"]})
        generation = Mock()
        observe = Mock(side_effect=lambda **_: nullcontext(generation))
        langfuse = SimpleNamespace(get_client=lambda: SimpleNamespace(start_as_current_observation=observe))
        client = OpenAICompatibleClient("https://model.example", "model-secret", "test-model")
        task = ApplicationTask("resume-task", self.job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        with patch.object(self.service, "_article_llm", return_value=client), \
                patch.dict(os.environ, {"LANGFUSE_PUBLIC_KEY": "public", "LANGFUSE_SECRET_KEY": "secret"}), \
                patch.dict(sys.modules, {"langfuse": langfuse}), \
                patch("openhaven.llm.urllib.request.urlopen", side_effect=[BytesIO(response), BytesIO(json.dumps(extraction).encode()), BytesIO(response)]) as send:
            self.service.optimize_resume({"role": "工程师", "jd_text": "接口设计"})
            task.optimize_resume("工程师", "接口设计")

        self.assertEqual(observe.call_count, 3)
        selection = observe.call_args_list[1].kwargs
        self.assertEqual(selection["name"], "extract-resume-requirements")
        self.assertIsNone(selection["input"])
        self.assertEqual(selection["metadata"]["task_id"], "resume-task")
        for call, task_id in zip(observe.call_args_list[::2], (None, "resume-task")):
            observation = call.kwargs
            self.assertEqual(observation["name"], "optimize-resume")
            self.assertEqual(observation["as_type"], "generation")
            self.assertEqual(observation["metadata"]["task_type"], "resume_optimization")
            self.assertEqual(observation["metadata"].get("task_id"), task_id)
            self.assertIsNone(observation["input"])
        generation.update.assert_any_call(metadata={"scope": "job"})
        usage = []
        for call in generation.update.call_args_list:
            self.assertNotIn("output", call.kwargs)
            if "usage_details" in call.kwargs:
                usage.append(call.kwargs["usage_details"]["total_tokens"])
        self.assertEqual(usage, [16, 16, 16])
        request = json.loads(send.call_args.args[0].data)
        prompt, _ = json.JSONDecoder().raw_decode(request["messages"][1]["content"])
        self.assertEqual(prompt["基本简历"], source)

    def test_generated_resume_is_reopened_from_the_posted_job_and_role(self) -> None:
        source = _project("负责接口设计和系统联调。")
        self.service.state.save_candidate_info({"resume_text": source, "email": "fixture@example.com"})
        role = "工程师"
        record_id = self.job.record_id
        first = _project("负责接口设计。")
        revised = _project("负责系统联调。")
        model = ScriptedLLM([
            {"sections": {"projects": [{"text": first, "source": source}]}},
            {"scope": "job", "requirements": ["系统联调"]},
            {"edits": [{"section": "项目经验", "index": 0, "text": revised, "source": source}]},
            {"scope": "job", "requirements": ["系统联调"]},
        ])
        checks = {name: {"status": "pass", "message": "通过"} for name in REQUIRED_CHECKS}
        passed = {"status": "pass", "checks": checks}
        missing = {"status": "warning", "message": "有缺口", "gaps": ["系统联调"]}
        task = ApplicationTask("resume-task", self.job, role, _resume_optimizer=self.service.tasks.resume_optimizer)
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.check_resume", side_effect=[
                 passed, {"status": "warning", "checks": {**checks, "match": missing}}, passed, passed,
             ]) as review:
            manual = self.service.optimize_resume({"record_id": record_id, "role": role, "jd_text": "接口设计"})
            self.assertEqual(self.service.latest_optimized_resume(record_id, role), {"resume": manual})
            automated = task.optimize_resume(role, "系统联调")
            reused = task.prepare_application_resume(role, playwright=None)
        self.assertEqual(review.call_args_list[1].args[0]["sections"][0]["bullets"], [first])
        self.assertEqual(review.call_args_list[1].args[1], "系统联调")
        self.assertEqual(review.call_args_list[2].kwargs["required"], ("系统联调",))
        self.assertEqual(automated["sections"][0]["bullets"], [revised])
        self.assertEqual(reused["sections"], automated["sections"])
        self.assertEqual(reused["pdf_base64"], automated["pdf_base64"])
        self.assertEqual(reused["quality_check"]["repair_attempts"], 0)
        self.assertEqual(len(model.prompts), 4)

        self.service.state = JsonStateStore(self.service.state.path)
        handler_type = make_handler(self.service)
        handler = handler_type.__new__(handler_type)
        handler._send = Mock()
        handler.path = f"/api/resumes/optimized?record_id={record_id}&role=%E5%B7%A5%E7%A8%8B%E5%B8%88"
        handler.do_GET()
        handler._send.assert_called_once_with(HTTPStatus.OK, {"resume": reused})
        self.assertEqual(self.service.latest_optimized_resume("unknown", role), {"resume": None})

    def test_application_regenerates_after_base_resume_changes_and_reuses_only_current_source(self) -> None:
        old, new = _project(name="旧项目"), _project(name="新项目")
        role = self.job.roles
        task = ApplicationTask("resume-task", self.job, role, _resume_optimizer=self.service.tasks.resume_optimizer)
        selection = {"scope": "job", "requirements": ["负责接口设计"]}
        responses = []
        for text in (old, new, new):
            responses.extend([selection, {"sections": {"projects": [{"text": text, "source": text}]}}])
        model = ScriptedLLM([*responses, selection])
        with patch.object(self.service, "_article_llm", return_value=model):
            self.service.state.save_candidate_info({"name": "甲", "resume_text": old})
            first = task.optimize_resume(role, "负责接口设计")
            self.service.state.save_candidate_info({"name": "乙", "resume_text": new})
            latest = task.prepare_application_resume(role, playwright=None)
            self.assertNotEqual(first["source_sha256"], latest["source_sha256"])
            self.assertEqual(latest["name"], "乙")
            self.assertEqual(latest["sections"][0]["bullets"], [new])
            self.assertEqual(latest["jd_text"], "负责接口设计")
            legacy = latest.copy()
            del legacy["source_sha256"]
            self.service.state.save_optimized_resume(self.job.record_id, legacy)
            task.prepare_application_resume(role, playwright=None)
            self.assertEqual(len(model.prompts), 6)
            task.prepare_application_resume(role, playwright=None)
            self.assertEqual(len(model.prompts), 7)
            self.service.remove_resume()
            with self.assertRaisesRegex(ValueError, "上传基本简历"):
                task.prepare_application_resume(role, playwright=None)

    def test_application_stops_if_source_changes_during_review(self) -> None:
        text = _project()
        self.service.state.save_candidate_info({"resume_text": text})
        model = ScriptedLLM([{"scope": "job", "requirements": ["负责接口设计"]},
                             {"sections": {"projects": [{"text": text, "source": text}]}}])
        task = ApplicationTask("resume-task", self.job, self.job.roles, _resume_optimizer=self.service.tasks.resume_optimizer)

        def render(*args, **kwargs):
            self.service.remove_resume()
            return b"%PDF-test"

        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.render_resume_pdf", side_effect=render):
            with self.assertRaisesRegex(ValueError, "基本简历已变更"):
                task.optimize_resume(self.job.roles, "负责接口设计")
        self.assertIsNone(self.service.state.latest_optimized_resume(self.job.record_id, self.job.roles))

    def test_single_role_major_is_a_valid_requirement_without_inventing_duties(self) -> None:
        job = Job("rec_major", "示例公司", "工程师", "https://jobs.example/apply", None, "", "", (), (), "计算机")
        task = ApplicationTask("resume-task", job, job.roles, _resume_optimizer=self.service.tasks.resume_optimizer)
        degree = "示例大学｜本科 计算机科学与技术｜2020-2024"
        source = _project() + "\n" + degree
        self.service.state.save_candidate_info({"resume_text": source, "email": "fixture@example.com"})
        model = ScriptedLLM([
            {"scope": "education", "requirements": ["计算机"]},
            {"sections": {"projects": [{"text": _project(), "source": _project()}],
                          "education": [{"text": degree, "source": degree}]}},
            {"requirements": [{"requirement": "计算机", "evidence": "计算机科学与技术"}], "typos": []},
        ])
        layout = ({"status": "pass", "message": "通过"},) * 3
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.check_resume", wraps=check_resume) as review, \
             patch("openhaven.resume_check.check_resume_layout", return_value=layout):
            result = task.prepare_application_resume(job.roles, playwright=None)
        self.assertEqual(result["quality_check"]["status"], "pass")
        self.assertEqual(result["jd_text"], "专业要求：计算机")
        self.assertEqual(json.loads(model.prompts[1].user)["核验要求"], ["计算机"])
        self.assertEqual(review.call_args.kwargs["education_required"], ("计算机",))

    def test_current_major_overrides_old_description_and_saved_resume(self) -> None:
        job = Job("rec", "公司", "技术岗", "https://jobs.example/apply", None, "", "", (), (), "电子工程")
        task = ApplicationTask("resume-task", job, job.roles, _resume_optimizer=self.service.tasks.resume_optimizer)
        task.target_role_descriptions[job.roles] = "专业要求：旧专业"
        self.service.state.save_candidate_info({"resume_text": _project()})
        self.service.state.save_optimized_resume(job.record_id, {"role": job.roles, "jd_text": "专业要求：机械工程"})
        model = ScriptedLLM([
            {"scope": "education", "requirements": ["电子工程"]},
            {"sections": {"projects": [{"text": _project(), "source": _project()}]}},
        ])
        with patch.object(self.service, "_article_llm", return_value=model):
            result = task.prepare_application_resume(job.roles, playwright=None)
        self.assertEqual(result["jd_text"], "专业要求：电子工程")
        self.assertEqual(json.loads(model.prompts[1].user)["核验要求"], ["电子工程"])

    def test_shared_major_does_not_authorize_unrelated_role(self) -> None:
        job = Job("rec_major", "示例公司", "工程师、护士", "https://jobs.example/apply", None, "", "", (), (), "计算机")
        task = ApplicationTask("resume-task", job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        self.service.state.save_candidate_info({"resume_text": _project()})
        model = ScriptedLLM([{"scope": "insufficient", "requirements": []}])
        with patch.object(self.service, "_article_llm", return_value=model), self.assertRaisesRegex(ValueError, "岗位要求"):
            task.optimize_resume("工程师", "招聘若干，福利优厚")
        self.assertEqual(len(model.prompts), 1)

    def test_major_only_page_uses_same_role_announcement_before_cached_description(self) -> None:
        source = _project("维护 Linux 服务器并排查网络故障")
        self.service.state.save_candidate_info({"resume_text": source})
        job = Job("rec_major", "示例公司", "工程师、护士", "https://jobs.example/apply", None, "", "", (), ())
        task = ApplicationTask("resume-task", job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        task.flow_context["announcement_text"] = "工程师：维护 Linux 服务器并排查网络故障\n护士：护士执业证"
        task.target_role_descriptions["工程师"] = "过时描述"
        model = ScriptedLLM([
            {"scope": "education", "requirements": ["计算机、软件工程"]},
            {"scope": "job", "requirements": ["维护 Linux 服务器并排查网络故障"]},
            {"sections": {"projects": [{"text": source, "source": source}]}},
        ])
        with patch.object(self.service, "_article_llm", return_value=model):
            result = task.optimize_resume("工程师", "专业：计算机、软件工程")
        self.assertNotIn("护士", model.prompts[1].user)
        self.assertNotIn("过时描述", result["jd_text"])
        self.assertEqual(json.loads(model.prompts[2].user)["核验要求"], ["计算机、软件工程", "维护 Linux 服务器并排查网络故障"])

    def test_announcement_can_add_degree_to_major_without_adding_duties(self) -> None:
        task = ApplicationTask("resume-task", self.job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        task.flow_context["announcement_text"] = "工程师：本科及以上"
        self.service.state.save_candidate_info({"resume_text": _project()})
        model = ScriptedLLM([
            {"scope": "education", "requirements": ["计算机"]},
            {"scope": "education", "requirements": ["本科及以上"]},
            {"sections": {"projects": [{"text": _project(), "source": _project()}]}},
        ])
        with patch.object(self.service, "_article_llm", return_value=model):
            result = task.optimize_resume("工程师", "专业要求：计算机")
        self.assertEqual(result["jd_text"], "专业要求：计算机\n本科及以上")
        self.assertEqual(json.loads(model.prompts[2].user)["核验要求"], ["计算机", "本科及以上"])

    def test_announcement_keeps_omitted_degree_but_excludes_preferences(self) -> None:
        task = ApplicationTask("resume-task", self.job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        task.flow_context["announcement_text"] = "工程师：专业要求：软件工程、计算机。学历要求：硕士及以上。博士优先。"
        self.service.state.save_candidate_info({"resume_text": _project()})
        model = ScriptedLLM([
            {"scope": "education", "requirements": ["软件工程、计算机"]},
            {"sections": {"projects": [{"text": _project(), "source": _project()}]}},
        ])
        with patch.object(self.service, "_article_llm", return_value=model):
            result = task.optimize_resume("工程师", "")
        self.assertEqual(result["jd_text"], "软件工程、计算机\n硕士及以上")
        self.assertEqual(json.loads(model.prompts[1].user)["核验要求"], ["软件工程、计算机", "硕士及以上"])

    def test_major_with_real_duties_or_skills_reaches_resume_review(self) -> None:
        source = _project("负责服务器巡检，熟悉 Linux。")
        self.service.state.save_candidate_info({"resume_text": source})
        job = Job("rec_major", "示例公司", "工程师", "https://jobs.example/apply", None, "", "", (), (), "计算机")
        task = ApplicationTask("resume-task", job, job.roles, _resume_optimizer=self.service.tasks.resume_optimizer)
        for description in ("专业要求：计算机，需熟悉 Linux 并负责服务器巡检",
                            "专业：计算机、软件工程，负责服务器巡检", "专业要求：计算机\n岗位职责：服务器巡检",
                            "专业要求：计算机，熟悉 Linux", "专业要求：计算机，维护 Linux 服务器并排查网络故障"):
            model = ScriptedLLM([{"scope": "job", "requirements": [description]},
                                 {"sections": {"projects": [{"text": source, "source": source}]}}])
            with self.subTest(description=description), patch.object(self.service, "_article_llm", return_value=model):
                result = task.prepare_application_resume(job.roles, description, playwright=None)
                self.assertEqual(result["jd_text"], description)

    def test_resume_retries_a_truncated_completion_and_stores_the_repaired_document(self) -> None:
        source = _project("负责接口设计和测试。")
        self.service.state.save_candidate_info({"resume_text": source})
        client = OpenAICompatibleClient("https://model.example", "secret", "test-model", json_mode=False)
        reply = {"sections": {"projects": [{"text": source, "source": source}]}}
        responses = [
            {"choices": [{"message": {"content": '{"sections":'}, "finish_reason": "length"}]},
            {"choices": [{"message": {"content": json.dumps(reply)}}]},
        ]
        with patch.object(self.service, "_article_llm", return_value=client), \
                patch("openhaven.llm.urllib.request.urlopen",
                      side_effect=[BytesIO(json.dumps(response).encode()) for response in responses]) as send:
            payload = {"record_id": self.job.record_id, "role": "工程师", "jd_text": "接口设计"}
            result = self.service.optimize_resume(payload)
        self.assertEqual(send.call_count, 2)
        retry = json.loads(send.call_args.args[0].data)
        self.assertIn("JSON 被截断", retry["messages"][0]["content"])
        self.assertEqual(self.service.latest_optimized_resume(self.job.record_id, "工程师"), {"resume": result})
        versions = self.service.state._read()["optimized_resumes"][self.service.state.user_id]
        self.assertEqual(len(versions[self.job.record_id]["工程师"]), 1)

    def test_legacy_resume_skips_incomplete_project_without_overwriting_history(self) -> None:
        role = "工程师"
        complete = _project()
        incomplete = "工单平台\n项目描述：巡检服务。\n个人职责：维护脚本。"
        resume = {"role": role, "docx_base64": "saved-file", "quality_check": {"status": "pass"},
                  "sections": [{"title": "项目经验", "bullets": [incomplete, complete]}]}
        self.service.state.save_optimized_resume(self.job.record_id, resume)
        preview = self.service.latest_optimized_resume(self.job.record_id, role)["resume"]
        self.assertEqual(preview["sections"][0]["bullets"], [complete])
        self.assertEqual(preview["sections"][0]["entries"][0]["heading"], ["监控平台", "", ""])
        self.assertEqual(preview["quality_check"]["checks"]["format"]["issues"], ["“工单平台”缺少项目业绩"])
        doc = Document(BytesIO(base64.b64decode(preview["docx_base64"])))
        self.assertEqual([table.cell(0, 0).text for table in doc.tables], ["监控平台"])
        self.assertEqual(self.service.state.latest_optimized_resume(self.job.record_id, role), resume)

    def test_legacy_resume_with_four_projects_exports_three_without_changing_history(self) -> None:
        role = "工程师"
        projects = [_project(name=f"项目{index}") for index in range(1, 5)]
        archived = {"role": role, "filename": "工程师-优化简历.docx", "docx_base64": "old-file",
                    "pdf_base64": base64.b64encode(b"%PDF-old").decode("ascii"), "quality_check": {"status": "pass"},
                    "sections": [{"title": "项目经验", "bullets": projects}]}
        self.service.state.save_optimized_resume(self.job.record_id, archived)
        preview = self.service.latest_optimized_resume(self.job.record_id, role)["resume"]
        self.assertEqual(preview["sections"][0]["bullets"], projects[:3])
        self.assertNotIn("quality_check", preview)
        doc = Document(BytesIO(base64.b64decode(preview["docx_base64"])))
        self.assertEqual([table.cell(0, 0).text for table in doc.tables], ["项目1", "项目2", "项目3"])
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role)[1], b"%PDF-fixture")
        self.assertEqual(self.resume_render.call_args.args[0]["sections"][0]["bullets"], projects[:3])
        self.assertEqual(self.service.state.latest_optimized_resume(self.job.record_id, role), archived)

    def test_legacy_resume_exports_no_more_than_three_core_skills(self) -> None:
        role = "工程师"
        skills = ["接口设计", "故障定位", "发布巡检", "配置管理", "文档交接"]
        resume = {"role": role, "docx_base64": "old-file", "pdf_base64": base64.b64encode(b"%PDF-old").decode("ascii"),
                  "sections": [{"title": "核心技能", "bullets": skills}]}
        self.service.state.save_optimized_resume(self.job.record_id, resume)
        preview = self.service.latest_optimized_resume(self.job.record_id, role)["resume"]
        self.assertEqual(preview["sections"][0]["bullets"], skills[:3])
        doc = Document(BytesIO(base64.b64decode(preview["docx_base64"])))
        self.assertEqual([p.text for p in doc.paragraphs if p.text.startswith("•\t")], [f"•\t{skill}" for skill in skills[:3]])
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role)[1], b"%PDF-fixture")
        self.assertEqual(self.resume_render.call_args.args[0]["sections"][0]["bullets"], skills[:3])
        self.assertEqual(self.service.state.latest_optimized_resume(self.job.record_id, role), resume)

    def test_saved_resume_download_rebuilds_previous_page_layout(self) -> None:
        role = "工程师"
        archived = {"role": role, "layout_version": 3, "docx_base64": "old-file",
                    "pdf_base64": base64.b64encode(b"%PDF-old").decode("ascii"),
                    "sections": [{"title": "核心技能", "bullets": ["负责接口设计"]}]}
        self.service.state.save_optimized_resume(self.job.record_id, archived)
        latest = self.service.latest_optimized_resume(self.job.record_id, role)["resume"]
        doc = Document(BytesIO(base64.b64decode(latest["docx_base64"])))
        self.assertEqual(doc.sections[0].top_margin.pt, 30)
        self.assertEqual(doc.styles["Normal"].paragraph_format.line_spacing.pt, 14.3)
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role)[1], b"%PDF-fixture")
        self.assertEqual(self.service.state.latest_optimized_resume(self.job.record_id, role), archived)

    def test_downloads_a_pdf_attachment_for_the_selected_saved_resume(self) -> None:
        role = "工程师"
        self.service.state.save_optimized_resume(self.job.record_id, {
            "name": "张三", "role": role, "filename": "工程师-优化简历.docx",
            "sections": [{"title": "项目经验", "bullets": [_project()]}],
        })
        self.assertEqual(self.service.latest_optimized_resume(self.job.record_id, role)["resume"]["filename"],
                         "张三-工程师.docx")
        handler_type = make_handler(self.service)
        handler = handler_type.__new__(handler_type)
        handler.path = f"/api/resumes/optimized.pdf?record_id={self.job.record_id}&role=%E5%B7%A5%E7%A8%8B%E5%B8%88"
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = BytesIO()
        with patch("openhaven.web.render_resume_pdf", return_value=b"%PDF-test") as render:
            handler.do_GET()
        handler.send_response.assert_called_once_with(HTTPStatus.OK)
        handler.send_header.assert_any_call("Content-Type", "application/pdf")
        handler.send_header.assert_any_call(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote('张三-工程师.pdf')}",
        )
        self.assertEqual(handler.wfile.getvalue(), b"%PDF-test")
        self.assertEqual(render.call_args.args[0]["sections"][0]["entries"][0]["heading"], ["监控平台", "", ""])

    def test_optimization_saves_the_quality_report_and_downloads_the_reviewed_pdf(self) -> None:
        source = _project("负责接口设计编缉和联调。")
        role = "工程师"
        self.service.state.save_candidate_info({"resume_text": source})
        document = PdfWriter()
        for _ in range(2):
            document.add_blank_page(width=595.28, height=841.89)
        buffer = BytesIO()
        document.write(buffer)
        pdf = buffer.getvalue()
        self.resume_render.return_value = pdf
        model = ScriptedLLM([
            {"sections": {"projects": [{"text": source, "source": source}]}},
            {"requirements": [
                {"requirement": "负责接口设计", "evidence": "负责接口设计"},
                {"requirement": "熟悉容器部署", "evidence": ""},
                {"requirement": "精通不存在的要求", "evidence": "编缉"},
            ], "typos": [{"original": "编缉", "suggestion": "编辑"},
                         {"original": "简历中没有这段", "suggestion": "不应采纳"}]},
        ])
        with patch.object(self.service, "_article_llm", return_value=model), \
                patch("openhaven.web.check_resume", wraps=check_resume):
            resume = self.service.optimize_resume({
                "record_id": self.job.record_id, "role": role, "jd_text": "负责接口设计，熟悉容器部署",
            })
        checks = resume["quality_check"]["checks"]
        self.assertEqual(checks["pagination"]["pages"], 2)
        self.assertEqual(checks["pagination"]["status"], "warning")
        self.assertIn("PDF 缺少可提取的文字", checks["format"]["issues"])
        self.assertEqual(checks["match"]["gaps"], ["熟悉容器部署"])
        self.assertEqual(checks["match"]["matched"], [{"requirement": "负责接口设计", "evidence": "负责接口设计"}])
        self.assertEqual(checks["spelling"]["issues"], [{"original": "编缉", "suggestion": "编辑"}])
        self.assertEqual(self.service.latest_optimized_resume(self.job.record_id, role)["resume"]["quality_check"],
                         resume["quality_check"])
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role), (f"简历-{role}.pdf", pdf))
        self.resume_render.assert_called_once()

    def test_resume_exports_highlight_only_keywords_verified_in_matching_evidence(self) -> None:
        role = "开发工程师"
        source = _project("使用 Go 编写接口，并整理 Golang 项目说明。")
        self.service.state.save_candidate_info({"resume_text": source, "email": "fixture@example.com"})
        model = ScriptedLLM([
            {"sections": {"projects": [{"text": source, "source": source}]}},
            {"requirements": [{"requirement": "熟悉 Go 开发", "evidence": "使用 Go 编写接口", "keywords": ["Go", "Docker"]}],
             "typos": []},
        ])
        self.resume_render.side_effect = [b"%PDF-plain", b"%PDF-highlighted"]
        layout = ({"status": "pass", "message": "通过"},) * 3
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.check_resume", wraps=check_resume), \
             patch("openhaven.resume_check.check_resume_layout", return_value=layout), \
             patch("openhaven.web.check_resume_layout", return_value=layout) as recheck:
            resume = self.service.optimize_resume({"record_id": self.job.record_id, "role": role, "jd_text": "熟悉 Go 开发"})
        recheck.assert_called_once_with(self.resume_render.call_args.args[0], b"%PDF-highlighted")
        self.assertEqual(resume["matched_keywords"], ["Go"])
        self.assertEqual(self.service.latest_optimized_resume(self.job.record_id, role)["resume"]["matched_keywords"], ["Go"])
        html = _resume_html(resume)
        self.assertIn("使用 <strong>Go</strong> 编写接口", html)
        self.assertIn("Golang 项目说明", html)
        doc = Document(BytesIO(base64.b64decode(resume["docx_base64"])))
        paragraph = next(p for p in doc.paragraphs if "使用 Go 编写接口" in p.text)
        self.assertEqual([run.text for run in paragraph.runs if run.bold], ["Go"])
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role)[1], b"%PDF-highlighted")

    def test_saved_resume_can_highlight_existing_match_evidence(self) -> None:
        role = "工程师"
        archived = {"role": role, "layout_version": RESUME_LAYOUT_VERSION, "docx_base64": "old",
                    "pdf_base64": base64.b64encode(b"%PDF-old").decode("ascii"),
                    "sections": [{"title": "核心技能", "bullets": ["使用 Docker 部署服务。"]}],
                    "quality_check": {"checks": {"match": {"matched": [
                        {"requirement": "熟悉 Docker 部署", "evidence": "Docker 部署"},
                    ]}}}}
        self.service.state.save_optimized_resume(self.job.record_id, archived)
        resume = self.service.latest_optimized_resume(self.job.record_id, role)["resume"]
        self.assertEqual(resume["matched_keywords"], ["Docker"])
        doc = Document(BytesIO(base64.b64decode(resume["docx_base64"])))
        self.assertIn("Docker", [run.text for paragraph in doc.paragraphs for run in paragraph.runs if run.bold])
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, role)[1], b"%PDF-fixture")
        self.assertEqual(self.service.state.latest_optimized_resume(self.job.record_id, role), archived)

    def test_repairs_only_failed_content_and_keeps_checking_the_same_requirements(self) -> None:
        original = _project("负责接口设计和文档编缉，使用 Docker 部署。")
        education = "示例学校｜本科｜2020–2024"
        self.service.state.save_candidate_info({"resume_text": original + "\n" + education,
                                                "email": "fixture@example.com"})
        usable_pdf = b"%PDF-checked-final"
        self.resume_render.side_effect = [b"%PDF-first", b"%PDF-second", usable_pdf]
        checker = {name: {"status": "pass", "message": "通过"} for name in REQUIRED_CHECKS}
        match = {"status": "warning", "message": "有缺口", "gaps": ["熟悉 Docker 部署"]}
        typo = {"status": "warning", "message": "有错字", "issues": [{"original": "编缉", "suggestion": "编辑"}]}
        reports = [
            {"status": "warning", "checks": {**checker, "match": match}},
            {"status": "warning", "checks": {**checker, "spelling": typo}},
            {"status": "pass", "checks": checker},
        ]
        edited = original
        model = ScriptedLLM([
            {"sections": {"projects": [{"text": _project("负责接口设计和文档编缉。"), "source": original}],
                          "education": [{"text": education, "source": education}]}},
            {"edits": [{"section": "项目经验", "index": 0, "text": edited, "source": original}]},
            {"edits": [{"section": "项目经验", "index": 0, "text": edited.replace("编缉", "编辑"), "source": original},
                       {"section": "教育背景", "index": 0, "text": "另一所学校｜本科｜2020–2024", "source": education}]},
        ])
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.check_resume", side_effect=reports) as review:
            result = self.service.optimize_resume({"record_id": self.job.record_id, "role": "工程师",
                                                   "jd_text": "熟悉 Docker 部署"})
        self.assertEqual(result["quality_check"]["status"], "pass")
        self.assertEqual(result["quality_check"]["repair_attempts"], 2)
        self.assertEqual([item.kwargs["required"] for item in review.call_args_list],
                         [(), ("熟悉 Docker 部署",), ("熟悉 Docker 部署",)])
        self.assertEqual(result["sections"][0]["bullets"], [edited.replace("编缉", "编辑")])
        self.assertEqual(result["sections"][1]["bullets"], [education])
        self.assertEqual(set(json.loads(model.prompts[-1].user)["未通过检查"]), {"spelling"})
        self.assertEqual(self.service.optimized_resume_pdf(self.job.record_id, "工程师")[1], usable_pdf)

    def test_resume_repairs_past_three_rounds_and_retries_repeated_content(self) -> None:
        duties = ["负责接口设计。", "维护 Docker 配置。", "编写部署文档。", "梳理回滚步骤。", "完成上线验证。"]
        drafts = [_project("".join(duties[:length])) for length in range(1, len(duties) + 1)]
        source = drafts[-1]
        self.service.state.save_candidate_info({"resume_text": source, "email": "fixture@example.com"})

        def edit(text):
            return {"edits": [{"section": "项目经验", "index": 0, "text": text, "source": source}]}

        model = ScriptedLLM([{"sections": {"projects": [{"text": drafts[0], "source": source}]}},
                             edit(drafts[0]), *(edit(draft) for draft in drafts[1:])])
        checks = {name: {"status": "pass", "message": "通过"} for name in REQUIRED_CHECKS}
        gap = {"status": "warning", "message": "有缺口", "gaps": ["完成上线验证"]}
        reports = [{"status": "warning", "checks": {**checks, "match": gap}}] * 4
        reports.append({"status": "pass", "checks": checks})
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch("openhaven.web.check_resume", side_effect=reports):
            result = self.service.optimize_resume({"record_id": self.job.record_id, "role": "工程师",
                                                   "jd_text": "完成上线验证"})
        self.assertEqual(result["quality_check"]["status"], "pass")
        self.assertEqual(result["quality_check"]["repair_attempts"], 5)
        self.assertIn("重复", json.loads(model.prompts[2].user)["上次返修反馈"])
        self.assertEqual(result["sections"][0]["bullets"], [source])

    def test_application_rebuilds_after_stalled_repairs_and_continues_after_a_duplicate_rebuild(self) -> None:
        drafts = [_project("设计接口。" + detail) for detail in (
            "", "编写文档。", "梳理回滚步骤。", "完成上线验证。", "部署 Docker 服务。",
        )]
        source = "\n".join(drafts)
        self.service.state.save_candidate_info({"resume_text": source, "email": "fixture@example.com"})

        def sections(text):
            return {"sections": {"projects": [{"text": text, "source": text}]}}

        def edit(text):
            return {"edits": [{"section": "项目经验", "index": 0, "text": text, "source": text}]}

        matched = {"requirement": "设计接口", "evidence": "设计接口"}
        gap = {"requirement": "部署 Docker 服务", "evidence": ""}
        needs_repair = {"requirements": [matched, gap], "typos": []}
        passed = {"requirements": [matched, {**gap, "evidence": "部署 Docker 服务"}], "typos": []}
        selection = {"scope": "job", "requirements": ["设计接口", "部署 Docker 服务"]}
        responses = [selection, sections(drafts[0]), needs_repair, *([{"edits": []}] * 3), sections(drafts[0])]
        for draft in drafts[1:-1]:
            responses.extend((edit(draft), needs_repair))
        responses.extend((sections(drafts[-1]), passed))
        model = ScriptedLLM(responses)
        scripted_reply = model.complete_json

        def complete_json(*args, **kwargs):
            self.assertTrue(model.responses, "自动返修超出了预期的模型调用次数")
            return scripted_reply(*args, **kwargs)

        task = ApplicationTask("resume-task", self.job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        layout = ({"status": "pass", "message": "通过"},) * 3
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch.object(model, "complete_json", side_effect=complete_json), \
             patch("openhaven.web.check_resume", wraps=check_resume) as review, \
             patch("openhaven.resume_check.check_resume_layout", return_value=layout), \
             patch("openhaven.web.check_resume_layout", return_value=layout), \
             patch("openhaven.web.time") as retry_wait:
            result = task.optimize_resume("工程师", "设计接口，部署 Docker 服务")

        self.assertEqual(result["quality_check"]["status"], "pass")
        self.assertEqual(result["quality_check"]["repair_attempts"], 8)
        self.assertEqual(result["sections"][0]["bullets"], [drafts[-1]])
        self.assertFalse(model.responses)
        requests = [json.loads(prompt.user) for prompt in model.prompts]
        rebuilds = [body["返修资料"] for body in requests if "返修资料" in body]
        self.assertEqual(len(rebuilds), 2)
        self.assertEqual(rebuilds[1]["未通过检查"]["match"]["gaps"], ["部署 Docker 服务"])
        self.assertEqual(rebuilds[1]["已核对的岗位证据"], [matched])
        self.assertEqual(review.call_args.kwargs["required"], ("设计接口", "部署 Docker 服务"))
        self.assertGreater(retry_wait.sleep.call_count, 0)

    def test_application_reports_missing_resume_before_calling_model(self) -> None:
        task = ApplicationTask("resume-task", self.job, "工程师", _resume_optimizer=self.service.tasks.resume_optimizer)
        with patch.object(self.service, "_article_llm") as model:
            with self.assertRaisesRegex(ValueError, "没有可用的岗位简历"):
                task.optimize_resume("工程师", "熟悉接口设计")
        model.assert_not_called()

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

    def test_manual_mark_distinguishes_two_listed_roles_but_keeps_unlisted_alias(self) -> None:
        for record_id, actual in (("current", "后端工程师"), ("legacy", "后端工程师"), ("alias", "平台工程师")):
            with self.subTest(record_id=record_id), patch("openhaven.web.LarkJobs") as source:
                job = Job(record_id, "示例公司", "工程师、后端工程师", None, None, "", "", (), ())
                source.return_value.get_job.return_value = job
                source.return_value.list_jobs.return_value = ([job], False)
                key = "工程师" if record_id == "legacy" else actual
                self.service.state.upsert_application(ApplicationRecord(
                    f"{record_id}:{key}", job.company, actual, None, "2026-12-16", None, "", "已投递",
                    requested_role="" if record_id == "legacy" else "工程师"))
                expected = "工程师" if record_id == "alias" else actual
                self.assertEqual(self.service.list_jobs()["jobs"][0]["applied_roles"], [expected])
                for _ in range(2):
                    self.service.mark_submitted({"record_id": record_id, "role": "工程师"})
                row = self.service.list_jobs()["jobs"][0]
                ids = {item.application_id for item in self.service.state.list_applications()
                       if item.application_id.startswith(record_id + ":")}
                if record_id == "alias":
                    self.assertEqual(ids, {"alias:平台工程师"})
                    self.assertEqual(self.service._application_role(job, {}), "后端工程师")
                else:
                    self.assertEqual(ids, {f"{record_id}:后端工程师", f"{record_id}:工程师"})
                    self.assertEqual(row["applied_roles"], ["工程师", "后端工程师"])
                    self.assertEqual(row["application_status"], "submitted")
                    with self.assertRaisesRegex(ValueError, "均已投递"):
                        self.service._application_role(job, {})

    def test_replayed_recovery_request_cannot_start_another_attempt(self) -> None:
        attempts = []
        state = self.service.state
        task_id = "c" * 32
        state.save_task({"task_id": task_id, "record_id": self.job.record_id, "job": self.job.to_dict(),
                         "role": self.job.roles, "status": "running", "current_step": "submit"})

        def runner(task, *_):
            attempts.append(task.task_id)
            state.begin_submission(ApplicationRecord.submission(task.job, task.role, task.role))
            return {"status": "unverified"}

        def post(action, token):
            handler_type = make_handler(self.service)
            handler = handler_type.__new__(handler_type)
            handler._send = Mock()
            handler.headers = {"X-Recovery-Id": token} if token else {}
            handler.path = f"/api/applications/{task_id}/{action}"
            handler.do_POST()
            return handler._send.call_args.args[0]

        self.service.tasks.runner = runner
        self.service.tasks.flow_parser = None
        old = self.service.get_task(task_id)["recovery_id"]
        self.assertTrue(old)
        self.assertEqual(self.service.list_active_tasks()["tasks"][0]["recovery_id"], old)
        self.assertEqual(post("resume", ""), HTTPStatus.BAD_REQUEST)
        self.assertEqual(post("resume", old), HTTPStatus.OK)
        for _ in range(300):
            current = self.service.get_task(task_id)
            if current["current_step"] == "recovery_check":
                break
            time.sleep(0.01)
        new = current["recovery_id"]
        self.assertTrue(new)
        self.assertNotEqual(new, old)
        for action in ("resume", "cancel"):
            for stale in ("", old):
                self.assertEqual(post(action, stale), HTTPStatus.BAD_REQUEST)
        self.assertEqual(attempts, [task_id])
        self.assertEqual(state.application_status(self.job.record_id, self.job.roles), "提交中")
        self.assertEqual(post("cancel", new), HTTPStatus.OK)
        self.assertEqual(self.service.get_task(task_id)["status"], "cancelled")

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
            payload = {"record_id": self.job.record_id, "role": "工程师", "task_id": task_id}
            for invalid in ("", "previous"):
                with self.assertRaisesRegex(ValueError, "状态已变化"):
                    self.service.mark_submitted({**payload, "recovery_id": invalid})
                self.assertEqual(self.service.state.list_applications(), [])
            payload["recovery_id"] = self.service.get_task(task_id)["recovery_id"]
            result = self.service.mark_submitted(payload)
            with self.assertRaisesRegex(ValueError, "状态已变化"):
                self.service.mark_submitted(payload)
        self.assertEqual(self.service.get_task(task_id)["status"], "submitted")
        self.assertEqual(result["opened_role"], "AI智能体设计与开发工程师")
        record, = self.service.state.list_applications()
        self.assertEqual(record.role, "AI智能体设计与开发工程师")
        self.assertEqual(record.application_id, f"{self.job.record_id}:{record.role}")
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.return_value = ([self.job], False)
            self.assertEqual(self.service.list_jobs()["jobs"][0]["application_status"], "submitted")
        with self.assertRaisesRegex(ValueError, "均已投递"):
            self.service._application_role(self.job, {})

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
        llm = ScriptedLLM([{"choice": 1, "blocked_indices": [], "reason": "开发方向匹配"}])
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

    def test_http_entry_keeps_original_port_and_uses_browser_after_announcement(self) -> None:
        url = "http://jobs.example:8090/jtzp_web/login"
        job = Job("rec_other", "其他公司", "工程师", url, "https://mp.weixin.qq.com/s/example", "", "", (), ())
        page = {"title": "招聘公告", "content": "登录网站报名", "images": [], "links": []}
        model = ScriptedLLM([{"method": "网上报名", "method_evidence": "登录网站报名", "steps": [], "note": ""}])
        started = threading.Event()
        calls = []

        def run(task, contact, site, state, profile):
            calls.append((task.job.application_url, task.flow_source_type, site))
            started.set()
            return {"status": "failed", "detail": "测试结束"}

        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "runner", run), \
                patch.object(self.service, "_article_llm", return_value=model), \
                patch("openhaven.web.web_fetch_article", return_value=page):
            source.return_value.get_job.return_value = job
            source.return_value.list_jobs.return_value = ([job], False)
            row = self.service.list_jobs()["jobs"][0]
            self.assertTrue(row["can_apply"])
            self.assertEqual(row["application_mode"], "guided")
            result = self.service.apply({"record_id": job.record_id, "role": "工程师"})
            self.assertTrue(started.wait(3))
            self.assertEqual(calls, [(url, "announcement", None)])
            for _ in range(100):
                if self.service.tasks.get(result["task_id"])["status"] == "failed":
                    break
                time.sleep(0.01)

    def test_account_mode_requires_an_explicit_choice_and_the_matching_site(self) -> None:
        job = Job("rec_other", "公司", "工程师", "http://zp.lnjttz.cn:8090/jtzp_web/login",
                  None, "", "", (), ())
        payload = {"record_id": job.record_id, "role": "工程师"}
        with patch("openhaven.web.LarkJobs") as source, patch.object(self.service.tasks, "start") as start:
            source.return_value.get_job.return_value = job
            source.return_value.list_jobs.return_value = ([job, self.job], False)
            self.assertEqual([row["account_assistance"] for row in self.service.list_jobs()["jobs"]], [True, False])
            self.service.apply(payload)
            self.assertEqual(start.call_args.kwargs["account_mode"], "manual")
            with self.assertRaisesRegex(ValueError, "身份证号"):
                self.service.apply({**payload, "account_mode": "login"})
            self.service.save_candidate_info({"id_number": "example", "name": "示例", "phone": "test"})
            self.service.apply({**payload, "account_mode": "register"})
            self.assertEqual(start.call_args.kwargs["account_mode"], "register")
            source.return_value.get_job.return_value = self.job
            with self.assertRaisesRegex(ValueError, "不支持"):
                self.service.apply({**payload, "account_mode": "register"})

    def test_non_lnjttz_ranking_uses_notice_and_reselects_with_missing_details(self) -> None:
        task = ApplicationTask("demo", self.job, "工程师", flow_context={"announcement_text": "研究员仅限博士"})
        self.service.state.save_candidate_info({"highest_education": "硕士", "highest_education_period": "2024-2027"})
        rows = [{"title": title, "context": title} for title in ("研究员", "工程师")]
        model = ScriptedLLM([{"choice": -1, "blocked_indices": [0]}, {"choice": 1, "blocked_indices": [0]}])
        with patch.object(self.service, "_article_llm", return_value=model):
            match = self.service._rank_roles(task, rows)
        self.assertEqual(match["title"], "工程师")
        self.assertEqual(len(model.prompts), 2)
        prompt = json.loads(model.prompts[0].user)
        self.assertEqual(prompt["招聘公告"], "研究员仅限博士")
        self.assertEqual(prompt["教育背景"]["highest_education_period"], "2024-2027")

    def test_website_ranking_skips_submitted_roles_and_preserves_original_indices(self) -> None:
        task = ApplicationTask("demo", self.job, "工程师")
        self.service.state.upsert_application(ApplicationRecord.submission(self.job, "已投岗位", "工程师"))
        rows = [{"title": title, "context": title} for title in ("已投岗位", "会计", "工程师")]
        model = ScriptedLLM([{"choice": 1, "blocked_indices": [0], "reason": "专业匹配"}])
        with patch.object(self.service, "_article_llm", return_value=model):
            match = self.service._rank_roles(task, rows)
        self.assertEqual((match["index"], match["title"]), (2, "工程师"))
        self.assertEqual([item["title"] for item in json.loads(model.prompts[0].user)["候选岗位"]], ["会计", "工程师"])

    def test_lnjttz_uses_complete_list_and_notice_before_selecting_one_role(self) -> None:
        job = Job("rec_lnjttz", "辽宁交投", "会计、工程师", "http://zp.lnjttz.cn:8090/jtzp_web/login",
                  None, "", "", (), ())
        task = ApplicationTask("demo", job, "会计", flow_context={"announcement_text": "工程师要求计算机类"})
        rows = [{"title": "工程师", "context": f"公司{i} 专场{i}"} for i in range(12)]
        model = ScriptedLLM([{"choice": 11, "reason": "专业和意向匹配"}])
        with patch.object(self.service, "_article_llm", return_value=model):
            self.service._application_role(job, {})
            match = self.service._rank_roles(task, rows)
        self.assertEqual(len(model.prompts), 1)
        request = json.loads(model.prompts[0].user)
        self.assertEqual(request["投递目标"], job.roles)
        self.assertEqual(request["招聘公告"], task.flow_context["announcement_text"])
        self.assertEqual(len(request["候选岗位"]), 12)
        self.assertEqual(match["index"], 11)
        self.service.state.upsert_application(ApplicationRecord.submission(job, "工程师", "会计"))
        with patch("openhaven.web.LarkJobs") as source:
            source.return_value.list_jobs.return_value = ([job], False)
            row = self.service.list_jobs()["jobs"][0]
        self.assertEqual(row["application_status"], "submitted")
        self.assertEqual(row["applied_roles"], ["工程师"])

    def test_lnjttz_reselects_after_missing_details_and_uses_site_resume(self) -> None:
        job = Job("rec_table", "辽宁交投", "会计、AI算法工程师", lnjttz.LOGIN, None, "", "", (), ())
        self.service.state.save_candidate_info({"resume_text": "项目经历", "highest_education_period": "2024-2027"})
        task = ApplicationTask("demo", job, "会计", _role_ranker=self.service._rank_roles,
                               _resume_optimizer=self.service.optimize_resume)
        rows = [{"title": title, "company": "信科公司", "session": "校园招聘", "detail": "",
                 "description": "", "available": True, "applied": False} for title in ("会计", "AI算法工程师")]
        pages = [{"rows": rows}]
        model = ScriptedLLM([
            {"choice": -2, "missing_job_details": True, "reason": "岗位职责未展示"},
            {"choice": 1, "blocked_indices": [], "reason": "与项目经历相关，任职条件未知"},
        ])
        frame = Mock()
        with patch.object(self.service, "_article_llm", return_value=model), \
             patch.object(lnjttz, "_collect", return_value=pages), \
             patch.object(lnjttz, "_locate", return_value=frame), \
             patch.object(lnjttz, "_grid") as click, patch.object(lnjttz, "_outcome", return_value="success"):
            result = lnjttz.apply_table(Mock(), task, self.service.state, None)
        self.assertEqual(len(model.prompts), 2)
        self.assertIn("相对最匹配", model.prompts[0].system)
        self.assertNotIn("missing_job_details", model.prompts[0].schema_hint["properties"])
        self.assertIn("2024-2027", model.prompts[0].user)
        self.assertIn("重新比较", model.prompts[1].system)
        self.assertEqual(task.opened_role, "AI算法工程师")
        click.assert_called_once_with(frame, "apply", pages[0], 1)
        self.assertEqual(result["status"], "submitted")
        self.resume_render.assert_not_called()

    def test_http_only_entry_skips_server_fetch(self) -> None:
        job = Job("rec_http", "公司", "工程师", "http://jobs.example:8090/login", None, "", "", (), ())
        with patch.object(self.service, "_article_llm", return_value=ScriptedLLM([])), \
                patch("openhaven.web.web_fetch_application_page") as fetch:
            result = self.service._parse_job_flow(ApplicationTask("test", job, job.roles))
        self.assertEqual(result["source_url"], job.application_url)
        fetch.assert_not_called()

    def test_announcement_does_not_replace_missing_application_link(self) -> None:
        outside = Job("rec_other", "其他公司", "工程师", None,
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

    def test_agent_opens_dynamic_application_without_static_steps(self):
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
        task = ApplicationTask("test", job, job.roles, _agent_decider=self.service.tasks.agent_decider)
        llm = Mock()
        llm.complete_json.return_value = {"action": "wait"}
        with patch.object(self.service, "_article_llm", return_value=llm), \
             patch("openhaven.web.web_fetch_application_page", return_value=None), \
             patch("openhaven.web.browser_fetch_application_page", return_value=None), \
             patch("openhaven.web.read_article") as read:
            parsed = self.service._parse_job_flow(task)
            self.assertEqual(parsed["flow"]["method"], "待确认")
            read.assert_not_called()
            self.assertEqual(task._agent_decider(task, "prompt"), {"action": "wait"})
            self.assertEqual(llm.complete_json.call_args.kwargs["trace_name"], "application-agent")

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
            pause=lambda message, **kwargs: messages.append((message, kwargs)),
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
            reader.update("running", "公众号页面加载超时，10 秒后重试（1/2）")
            reader.pause("请完成微信验证，检测到正文后自动继续读取。", resume_when=lambda: True)
            return page

        with patch.object(self.service, "_article_llm", return_value=llm), \
                patch("openhaven.web.web_fetch_article", return_value=None), \
                patch("openhaven.web.read_article", side_effect=browser_read) as browser, \
                patch("openhaven.web.web_fetch_application_page") as application:
            parsed = self.service._parse_job_flow(task)
        self.assertEqual(parsed["source_type"], "announcement")
        self.assertIn("公众号页面加载超时，10 秒后重试（1/2）", messages)
        _, options = next(item for item in messages if isinstance(item, tuple))
        self.assertEqual(options["step"], "article")
        self.assertTrue(options["resume_when"]())
        browser.assert_called_once()
        application.assert_not_called()


if __name__ == "__main__":
    unittest.main()
