import base64
import json
import sys
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from docx import Document  # noqa: E402
from openhaven.llm import ModelError, ScriptedLLM  # noqa: E402
from openhaven.resume import format_saved_resume_sections, optimize_resume, optimized_resume_filename, read_resume  # noqa: E402
from openhaven.resume_check import REQUIRED_CHECKS, _compact, check_resume, check_resume_layout  # noqa: E402
from openhaven.resume_repair import repair_resume  # noqa: E402
from openhaven.resume_upload import accepted_resume_formats, reviewed_resume_file  # noqa: E402


def _project(name: str, duty: str = "负责接口设计和联调。") -> str:
    return f"{name}｜｜\n项目描述：用于管理内部服务。\n个人职责：{duty}\n项目业绩：交付联调文档。"


def _pdf_with_text_rows(rows: list[float]) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=595.28, height=841.89)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    content = DecodedStreamObject()
    content.set_data("\n".join(f"BT /F1 11 Tf 36 {row} Td (Resume detail) Tj ET" for row in rows).encode("ascii"))
    page[NameObject("/Contents")] = content
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class ResumeTests(unittest.TestCase):
    def test_resume_review_cannot_pass_when_model_omits_an_explicit_requirement(self) -> None:
        requirement = "须持护士执业证"
        jd = f"熟悉 Python。{requirement}，英语流利者优先。"
        resume = {"role": "护士", "sections": [{"title": "核心技能", "bullets": ["熟悉 Python"]}]}
        model = ScriptedLLM([{"requirements": [{"requirement": "熟悉 Python", "evidence": "熟悉 Python"}], "typos": []}])
        layout = ({"status": "pass", "message": "通过"},) * 3
        with patch("openhaven.resume_check.check_resume_layout", return_value=layout):
            report = check_resume(resume, jd, model, pdf=b"%PDF-fixture")
        self.assertEqual(report["status"], "warning")
        self.assertEqual(report["checks"]["match"]["gaps"], [requirement])
        self.assertEqual(json.loads(model.prompts[0].user)["复查要求"], [requirement])

    def test_application_matching_checks_requirements_independently_of_the_resume(self) -> None:
        jd = "熟悉 Python。护士执业证。"
        resume = {"role": "护士", "sections": [{"title": "核心技能", "bullets": ["熟悉 Python"]}]}
        model = ScriptedLLM([
            {"scope": "job", "requirements": ["熟悉 Python", "护士执业证"]},
            {"requirements": [{"requirement": "熟悉 Python", "evidence": "熟悉 Python"}], "typos": []},
        ])
        layout = ({"status": "pass", "message": "通过"},) * 3
        with patch("openhaven.resume_check.check_resume_layout", return_value=layout):
            report = check_resume(resume, jd, model, pdf=b"%PDF-fixture", task_id="apply-test")
        self.assertEqual(report["checks"]["match"]["gaps"], ["护士执业证"])
        self.assertEqual(json.loads(model.prompts[0].user), {"岗位描述": jd})

    def test_education_only_review_cannot_skip_or_lower_degree_requirement(self) -> None:
        layout = ({"status": "pass", "message": "通过"},) * 3
        for jd in ("专业要求：软件工程。学历要求：硕士及以上", "专业：软件工程，学历：硕士及以上",
                   "专业要求：软件工程，硕士及以上"):
            for degree, quote, expected in (("本科", None, "warning"), ("本科", "本科", "warning"),
                                            ("本科", "软件工程", "warning"), ("硕士", "硕士", "pass"),
                                            ("博士", "博士", "pass")):
                source = f"示例大学｜{degree} 软件工程｜2020-2024"
                resume = {"role": "工程师", "sections": [{"title": "教育背景", "bullets": [source]}]}
                matches = [{"requirement": "软件工程", "evidence": "软件工程"}]
                if quote:
                    matches.append({"requirement": "硕士及以上", "evidence": quote})
                model = ScriptedLLM([{"scope": "education", "requirements": ["软件工程"]},
                                     {"requirements": matches, "typos": []}])
                with self.subTest(jd=jd, quote=quote), patch("openhaven.resume_check.check_resume_layout", return_value=layout):
                    result = check_resume(resume, jd, model, pdf=None, task_id="test", source=source)
                    self.assertEqual(json.loads(model.prompts[1].user)["复查要求"], ["软件工程", "硕士及以上"])
                    self.assertEqual(result["checks"]["match"]["status"], expected)
                    if expected == "warning":
                        self.assertEqual(result["checks"]["match"]["gaps"], ["硕士及以上"])

    def test_major_check_needs_real_education_evidence_not_project_keywords(self) -> None:
        requirement = "计算机科学与技术、软件工程"
        layout = ({"status": "pass", "message": "通过"},) * 3
        for degree, source, expected in (("软件工程", "本科 软件工程", "pass"),
                                          ("机械", "本科 机械，项目：软件工程", "warning"),
                                          ("软件工程", "本科 机械", "warning"),
                                          ("软件工程", "本科 机械，项目：软件工程", "warning"),
                                          ("软件工程", "教育背景：本科 机械\n技能：软件工程", "warning"),
                                          ("软件工程", "教育背景\n本科 机械\n项目经验\n使用软件工程方法", "warning")):
            resume = {"role": "工程师", "sections": [
                {"title": "教育背景", "bullets": [degree]}, {"title": "项目经验", "bullets": ["软件工程"]}]}
            model = ScriptedLLM([{"requirements": [{"requirement": requirement, "evidence": "软件工程"}], "typos": []}])
            with self.subTest(source=source), patch("openhaven.resume_check.check_resume_layout", return_value=layout):
                report = check_resume(resume, requirement, model, pdf=b"%PDF-fixture", required=(requirement,),
                                      education_required=(requirement,), source=source)
                self.assertEqual(report["checks"]["match"]["status"], expected)

    def test_competition_name_does_not_prove_a_major(self) -> None:
        resume = {"role": "工程师", "sections": [
            {"title": "教育背景", "bullets": ["示例大学｜本科 软件工程｜2020-2024"]}]}
        layout = ({"status": "pass", "message": "通过"},) * 3
        for source, expected in (
            ("教育背景\n示例大学 本科 机械工程\n• 参加软件工程竞赛，获二等奖。", "warning"),
            ("示例大学 本科 机械工程，软件工程大赛二等奖", "warning"),
            ("教育背景\n本科阶段参加软件工程比赛", "warning"),
            ("示例大学｜本科 软件工程｜2020-2024\n• 编程大赛一等奖", "pass"),
            ("示例大学\n学历：本科\n所学专业：软件工程", "pass"),
            ("示例大学，本科，软件工程，2020-2024", "pass"),
            ("教育背景\n示例大学\n本科\n软件工程\n2020-2024", "pass"),
            ("示例大学｜本科 软件工程（研究方向：分布式系统）｜2020-2024", "pass"),
            ("示例大学｜本科 机械工程（研究方向：软件工程）｜2020-2024", "warning"),
            ("示例大学\n本科\n主修课程：软件工程", "warning"),
        ):
            model = ScriptedLLM([{"requirements": [{"requirement": "软件工程", "evidence": "软件工程"}], "typos": []}])
            with self.subTest(source=source), patch("openhaven.resume_check.check_resume_layout", return_value=layout):
                report = check_resume(resume, "专业要求：软件工程", model, pdf=None, required=("软件工程",),
                                      education_required=("软件工程",), source=source)
                self.assertEqual(report["checks"]["match"]["status"], expected)

    def test_mixed_job_checks_education_separately_from_project_duties(self) -> None:
        jd = "专业要求：软件工程，负责系统交付"
        project = "软件工程，负责系统交付"
        for major, expected in (("机械工程", "warning"), ("软件工程", "pass")):
            degree = f"示例大学｜本科 {major}｜2020-2024"
            resume = {"role": "工程师", "sections": [
                {"title": "教育背景", "bullets": [degree]}, {"title": "项目经验", "bullets": [project]}]}
            model = ScriptedLLM([
                {"scope": "job", "requirements": ["软件工程", "负责系统交付"], "education_requirements": ["软件工程"]},
                {"requirements": [{"requirement": item, "evidence": item} for item in ("软件工程", "负责系统交付")],
                 "typos": []},
            ])
            layout = ({"status": "pass", "message": "通过"},) * 3
            with self.subTest(major=major), patch("openhaven.resume_check.check_resume_layout", return_value=layout):
                report = check_resume(resume, jd, model, pdf=None, task_id="test", source=degree + "\n项目：" + project)
            self.assertEqual(report["checks"]["match"]["status"], expected)
            self.assertNotIn("负责系统交付", report["checks"]["match"]["gaps"])

    def test_optimized_resume_filename_sanitizes_both_components(self) -> None:
        self.assertEqual(optimized_resume_filename({"name": " 张/三 ", "role": "系统运维\\开发"}, ".pdf"),
                         "张_三-系统运维_开发.pdf")
        self.assertLessEqual(len(optimized_resume_filename({"name": "姓" * 100, "role": "岗" * 150}).encode("utf-8")), 255)

    def test_resume_upload_formats_follow_the_site_accept_list(self) -> None:
        self.assertEqual(list(accepted_resume_formats(".DOCX, application/pdf")), [".pdf", ".docx"])
        self.assertEqual(accepted_resume_formats("application/msword"), {".doc": "application/msword"})
        self.assertEqual(accepted_resume_formats("text/*", "仅支持上传 RTF"), {".rtf": "text/rtf"})
        self.assertEqual(accepted_resume_formats("", "支持上传 TXT 格式"), {".txt": "text/plain"})
        self.assertEqual(accepted_resume_formats("image/png"), {})

    def test_text_upload_preserves_reviewed_content_and_rejects_incomplete_review(self) -> None:
        project = _project("示例接口平台")
        model = ScriptedLLM([{"sections": {"projects": [{"text": project, "source": project}]}}])
        resume = optimize_resume({"name": "测试人", "email": "fixture@example.com", "resume_text": project},
                                 "系统设计岗", "熟悉接口联调", model)
        resume["pdf_base64"] = base64.b64encode(b"%PDF-fixture").decode("ascii")
        checks = {name: {"status": "pass"} for name in REQUIRED_CHECKS}
        resume["quality_check"] = {"status": "pass", "checks": checks}
        formats = accepted_resume_formats("text/plain")

        result = reviewed_resume_file(resume, formats, "系统设计岗")
        self.assertEqual(result["name"], "测试人-系统设计岗.txt")
        self.assertEqual(reviewed_resume_file(resume, accepted_resume_formats(".pdf"), "系统设计岗")["name"],
                         "测试人-系统设计岗.pdf")
        self.assertEqual(result["mimeType"], "text/plain")
        self.assertIn("负责接口设计和联调。", result["buffer"].decode("utf-8-sig"))
        self.assertIn("fixture@example.com", result["buffer"].decode("utf-8-sig"))
        checks.pop("spelling")
        with self.assertRaisesRegex(ValueError, "尚未通过全部检查"):
            reviewed_resume_file(resume, formats, "系统设计岗")

    def test_reads_base_resume(self) -> None:
        data = "计算机本科，参与智能体平台开发，负责需求梳理和接口设计。".encode()
        result = read_resume("基本简历.txt", data)
        self.assertEqual(result["resume_filename"], "基本简历.txt")
        self.assertIn("接口设计", result["resume_text"])

    def test_optimizes_into_common_template_and_docx(self) -> None:
        education = "计算机专业本科。"
        project = _project("智能体平台", "负责需求梳理与接口设计，2025年上线。")
        sections = {
            "additional": {"title": "核心技能", "items": [
                {"text": "具备需求梳理与接口设计经验。", "source": project},
            ]},
            "projects": [{"text": project, "source": project}],
            "education": [{"text": education, "source": education}],
        }
        model = ScriptedLLM([{"sections": sections}])
        result = optimize_resume({"resume_text": f"{education}\n{project}", "name": "张三", "phone": "123", "email": "a@example.com"},
                                 "系统设计岗", "负责系统设计和接口设计", model)
        self.assertEqual([section["title"] for section in result["sections"]], ["核心技能", "项目经验", "教育背景"])
        self.assertIn("基本简历", model.prompts[0].user)
        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        self.assertEqual(doc.styles["Normal"].font.size.pt, 11)
        self.assertAlmostEqual(doc.styles["Normal"].paragraph_format.line_spacing.pt, 14.3)
        output = "\n".join(item.text for item in doc.paragraphs)
        self.assertIn("系统设计岗", output)
        self.assertIn("Personal Resume", output)
        headings = [p.text.strip().split()[0] for p in doc.paragraphs if p.text.startswith(" ")]
        self.assertEqual(headings, ["核心技能", "项目经验", "教育背景"])
        self.assertAlmostEqual(doc.sections[0].page_width.pt, 595.3)
        self.assertAlmostEqual(doc.sections[0].page_height.pt, 841.9)
        section = doc.sections[0]
        self.assertEqual([margin.pt for margin in (section.top_margin, section.bottom_margin,
                                                   section.left_margin, section.right_margin)], [30] * 4)
        self.assertAlmostEqual(sum(cell.width.pt for cell in doc.tables[0].rows[0].cells), 535.3)
        with ZipFile(BytesIO(base64.b64decode(result["docx_base64"]))) as archive:
            xml = archive.read("word/document.xml")
        self.assertIn(b"10B981", xml)
        self.assertIn(b"F4F5F6", xml)

    def test_long_resume_preserves_complete_experiences_that_fit(self) -> None:
        skills = ["熟悉接口设计", "熟悉联调流程", "熟悉日志排查", "熟悉测试文档"]
        for lines, expected in ((6, [0, 1, 2]), (7, [0, 1, 4])):
            with self.subTest(lines=lines):
                projects = ["\n".join([_project(f"项目{i}")] + [f"第{line}项联调工作" for line in range(lines)])
                            for i in range(4)]
                projects.append(_project("项目4"))
                model = ScriptedLLM([{"sections": {
                    "projects": [{"text": project, "source": project} for project in projects],
                    "additional": {"title": "核心技能", "items": [{"text": item, "source": item} for item in skills]},
                }}])
                result = optimize_resume({"resume_text": "\n".join([*projects, *skills])}, "系统设计岗", "接口设计", model)
                self.assertEqual(result["sections"][0]["bullets"], skills[:3])
                self.assertEqual(result["sections"][1]["bullets"], [projects[index] for index in expected])
                doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
                self.assertEqual([table.cell(0, 0).text for table in doc.tables], [f"项目{index}" for index in expected])

    def test_optimization_and_repair_keep_at_most_three_projects(self) -> None:
        projects = [_project(f"示例项目{index}") for index in range(1, 5)]
        source = "\n\n".join(projects)
        model = ScriptedLLM([{"sections": {"projects": [{"text": item, "source": item} for item in projects]}},
                             {"edits": [{"section": "项目经验", "index": 3,
                                         "text": projects[3], "source": projects[3]}]}])
        result = optimize_resume({"resume_text": source}, "系统设计岗", "熟悉接口联调", model)
        self.assertEqual(result["sections"][0]["bullets"], projects[:3])
        self.assertIsNone(repair_resume(result, source, "熟悉接口联调", {"match": {}}, model))

    def test_project_expansion_can_use_separate_verbatim_excerpts(self) -> None:
        description = "监控平台用于跟踪发布后的服务状态，供值班人员记录和排查异常。"
        duty = "本人维护 Prometheus 告警规则，核对日志与服务指标，整理发布前后巡检步骤。"
        achievement = "交付 12 项巡检检查及值班交接手册，覆盖告警核验、故障记录和交接说明。"
        fragments = [description, duty, achievement]
        source = "\n\n参考附件见存档。\n\n".join(fragments) + "\n其他项目：汇总 30 条测试记录。"
        jd = "维护 Prometheus 告警规则，负责日常巡检与故障排查。"
        expanded = f"监控平台｜｜\n项目描述：{description}\n个人职责：{duty}\n项目业绩：{achievement}"
        item = {"text": expanded, "source": fragments}
        model = ScriptedLLM([
            {"sections": {"projects": [{**item, "text": expanded.replace("12 项", "30 项")}]}},
            {"sections": {"projects": [item]}},
            {"edits": [{**item, "section": "项目经验", "index": 0}]},
        ])
        result = optimize_resume({"resume_text": source}, "系统运维岗", jd, model)
        self.assertIn("基本简历未支持的数字", model.prompts[1].system)
        self.assertEqual(result["sections"][0]["bullets"], [expanded])

        summary = f"监控平台｜｜\n项目描述：{description}\n个人职责：核对日志与服务指标。\n项目业绩：交付值班交接手册。"
        resume = format_saved_resume_sections({**result, "sections": [{"title": "项目经验", "bullets": [summary]}]})
        repaired = repair_resume(resume, source, jd, {"match": {"gaps": ["维护 Prometheus 告警规则"]}}, model)
        self.assertIsNotNone(repaired)
        self.assertEqual(repaired["sections"][0]["bullets"], [expanded])

    def test_pdf_comparison_recognizes_the_simplified_see_radical(self) -> None:
        self.assertEqual(_compact("交付常⻅故障\n处置文档。"), _compact("交付常见故障处置文档。"))

    def test_resume_fullness_checks_actual_pdf_gaps_and_body_content(self) -> None:
        body = [f"Documented the service dependencies and deployment validation for release stage {i}." for i in range(9)]
        resume = {"role": "Engineer", "sections": [{"title": "个人优势", "bullets": body}]}
        regular_rows = list(range(780, 150, -20))

        _, _, full = check_resume_layout(resume, _pdf_with_text_rows(regular_rows))
        self.assertEqual(full["status"], "pass", full)
        _, _, bottom_gap = check_resume_layout(resume, _pdf_with_text_rows([row for row in regular_rows if row > 180]))
        self.assertTrue(20 < bottom_gap["bottom_blank_percent"] < 25, bottom_gap)
        self.assertEqual(bottom_gap["status"], "warning")
        self.assertTrue(any("超过 20%" in issue for issue in bottom_gap["issues"]))
        _, _, middle_gap = check_resume_layout(resume, _pdf_with_text_rows([row for row in regular_rows if not 380 <= row <= 560]))
        self.assertGreater(middle_gap["largest_gap_percent"], 12)
        self.assertEqual(middle_gap["status"], "warning")
        short = {**resume, "sections": [{"title": "个人优势", "bullets": [body[0]]}]}
        _, _, sparse = check_resume_layout(short, _pdf_with_text_rows(regular_rows))
        self.assertEqual(sparse["status"], "warning")
        self.assertIn("正文内容偏少", sparse["issues"][0])

    def test_each_project_detail_is_required_and_placeholders_are_rejected(self) -> None:
        project = _project("监控平台")
        cases = [(label, "\n".join(line for line in project.splitlines() if not line.startswith(label)))
                 for label in ("项目描述", "个人职责", "项目业绩")]
        cases.append(("项目业绩", project.replace("交付联调文档。", "暂无。")))
        for label, incomplete in cases:
            with self.subTest(label=label, text=incomplete):
                model = ScriptedLLM([{"sections": {"projects": [{"text": incomplete, "source": project}]}}] * 2)
                with self.assertRaisesRegex(ModelError, f"监控平台.*缺少{label}"):
                    optimize_resume({"resume_text": project}, "工程师", "熟悉接口联调", model)
                self.assertIn(f"缺少{label}", model.prompts[1].system)

    def test_repair_and_upload_cannot_remove_or_bypass_project_details(self) -> None:
        project = _project("监控平台")
        incomplete = project.rsplit("\n", 1)[0]
        model = ScriptedLLM([
            {"sections": {"projects": [{"text": project, "source": project}]}},
            {"edits": [{"section": "项目经验", "index": 0, "text": incomplete, "source": project}]},
        ])
        resume = optimize_resume({"resume_text": project}, "工程师", "熟悉接口联调", model)
        self.assertIsNone(repair_resume(resume, project, "熟悉接口联调", {"pagination": {}}, model))
        old = format_saved_resume_sections({**resume, "sections": [{"title": "项目经验", "bullets": [incomplete]}]})
        old["quality_check"] = {"status": "pass", "checks": {name: {"status": "pass"} for name in REQUIRED_CHECKS}}
        self.assertEqual(check_resume_layout(old, None)[1]["issues"], ["“监控平台”缺少项目业绩"])
        with self.assertRaisesRegex(ValueError, "缺少项目业绩"):
            reviewed_resume_file(old, accepted_resume_formats(".pdf"), "工程师")

    def test_education_highlights_use_their_own_sources_and_stay_with_each_school(self) -> None:
        graduate = "示例科技大学｜硕士 · 计算机应用技术｜2024–2027"
        undergraduate = "示例工程学院｜本科 · 软件工程｜2020–2024"
        research = "硕士阶段参与智能监控系统的研究和部署验证。"
        award = "示例科技大学就读期间获省级创新竞赛银奖及校级三等奖学金。"
        undergraduate_award = "示例工程学院就读期间获校园软件设计竞赛二等奖。"
        sections = {"education": [
            {"text": graduate, "source": graduate, "highlights": [
                {"text": research, "source": research}, {"text": award, "source": award},
            ]},
            {"text": undergraduate, "source": undergraduate, "highlights": [
                {"text": undergraduate_award, "source": undergraduate_award},
            ]},
        ]}
        source = "\n".join((graduate, undergraduate, "其他经历。" * 230, research, award, undergraduate_award))
        result = optimize_resume({"resume_text": source}, "研发工程师", "系统研发与部署",
                                 ScriptedLLM([{"sections": sections}]))
        entries = result["sections"][1]["entries"]
        self.assertEqual([entry["heading"][0] for entry in entries], ["示例科技大学", "示例工程学院"])
        self.assertEqual([[detail["text"] for detail in entry["details"]] for entry in entries],
                         [[research, award], [undergraduate_award]])
        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        self.assertIn(f"•\t{award}", [paragraph.text for paragraph in doc.paragraphs])
        self.assertIn(f"•\t{undergraduate_award}", [paragraph.text for paragraph in doc.paragraphs])

    def test_rejects_education_highlights_with_unsupported_award_level(self) -> None:
        education = "示例科技大学｜硕士 · 计算机｜2024–2027"
        silver = "就读期间获省级创新竞赛银奖。"
        sections = {"education": [{"text": education, "source": education, "highlights": [
            {"text": "就读期间获省级创新竞赛金奖。", "source": silver},
        ]}]}
        with self.assertRaisesRegex(ModelError, "教育亮点出现基本简历未支持的资历"):
            optimize_resume({"resume_text": f"{education}\n{silver}"}, "研发工程师", "系统研发",
                            ScriptedLLM([{"sections": sections}] * 2))

    def test_combines_three_experiences_and_exports_project_lines(self) -> None:
        project = "\n".join([
            "运营平台｜2025.03–2025.06｜后端开发",
            "项目描述：供运营人员审核订单。",
            "个人职责：使用 FastAPI 开发审核接口。",
            "项目业绩：交付审核接口和联调文档。",
        ])
        texts = [project, "甲公司实习，完成接口联调。", "乙公司实习，维护测试脚本。", "丙项目，开发报表。",
                 "丁项目，维护监控配置。", "戊项目，维护发布流程。"]
        kinds = ["project", "internship", "internship", "project", "project", "project"]
        sections = {"projects": [{"kind": kind, "text": text, "source": text}
                                 for kind, text in zip(kinds, texts)], "additional": None}
        result = optimize_resume({"resume_text": "\n".join(texts)}, "后端开发", "接口开发和联调",
                                 ScriptedLLM([{"sections": sections}]))
        section = result["sections"][0]
        self.assertEqual(section["title"], "实习与项目经历")
        self.assertEqual(section["bullets"], texts[:3])
        heading = ["运营平台", "后端开发", "2025.03–2025.06"]
        self.assertEqual(section["entries"][0]["heading"], heading)
        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        self.assertEqual([cell.text for cell in doc.tables[0].rows[0].cells], heading)
        self.assertIn("项目描述：供运营人员审核订单。", [paragraph.text for paragraph in doc.paragraphs])
        self.assertEqual([entry["kind"] for entry in section["entries"]], ["project", "internship", "internship"])
        self.assertIn("•\t项目业绩：交付审核接口和联调文档。", [paragraph.text for paragraph in doc.paragraphs])

    def test_projects_keep_their_heading_when_role_or_period_is_missing(self) -> None:
        projects = [
            "巡检平台\n项目描述：集中管理运维记录。\n个人职责：维护发布脚本。\n项目业绩：交付巡检手册。",
            "工单系统｜2025.07｜\n项目描述：归集用户反馈。\n个人职责：实现工单录入。\n项目业绩：交付工单录入功能。",
        ]
        model = ScriptedLLM([{"sections": {"projects": [{"text": text, "source": text} for text in projects]}}])
        result = optimize_resume({"resume_text": "\n".join(projects)}, "运维工程师", "发布维护", model)
        entries = result["sections"][0]["entries"]
        self.assertEqual([entry["heading"] for entry in entries],
                         [["巡检平台", "", ""], ["工单系统", "", "2025.07"]])
        self.assertEqual(entries[0]["details"], [
            {"label": "项目描述", "text": "集中管理运维记录。"},
            {"label": "个人职责", "text": "维护发布脚本。"},
            {"label": "项目业绩", "text": "交付巡检手册。"},
        ])
        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        self.assertEqual([table.cell(0, 0).text for table in doc.tables], ["巡检平台", "工单系统"])
        self.assertTrue(doc.tables[0].cell(0, 0).paragraphs[0].runs[0].bold)
        self.assertIn("项目描述：集中管理运维记录。", [paragraph.text for paragraph in doc.paragraphs])

    def test_keeps_only_selected_module_and_retries_oversize_skills(self) -> None:
        boundary_skill = "技" * 290
        other_skills = ["掌握接口设计", "掌握接口测试", "掌握脚本编写", "掌握运行监控", "掌握版本管理"]
        invalid_skill = boundary_skill + "能"

        def answer(first_skill):
            return {"sections": {
                "summary": [{"text": "掌握接口设计", "source": "掌握接口设计"}],
                "additional": {"title": "核心技能", "items": [
                    {"text": skill, "source": skill} for skill in [first_skill, *other_skills]
                ]},
            }}

        source = "\n".join([invalid_skill, *other_skills])
        model = ScriptedLLM([answer(invalid_skill), answer(boundary_skill), {
            "edits": [{"section": "核心技能", "index": 3, "text": other_skills[2], "source": other_skills[2]}],
        }])
        result = optimize_resume({"resume_text": source}, "后端开发", "接口开发", model)
        self.assertIn("核心技能每条不得超过 290 个字符", model.prompts[1].system)
        self.assertEqual(result["sections"][0], {"title": "核心技能", "bullets": [boundary_skill, *other_skills[:2]]})
        self.assertIsNone(repair_resume(result, source, "接口开发", {"match": {}}, model))

    def test_rejects_unsupported_claims(self) -> None:
        source = "负责接口设计和系统测试"
        sections = {"projects": [{"text": "负责100个系统的接口设计", "source": source}]}
        with self.assertRaises(ModelError):
            optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", ScriptedLLM([{"sections": sections}] * 2))
        sections["projects"] = [{"text": "负责接口设计", "source": "并不存在的原文"}]
        with self.assertRaises(ModelError):
            optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", ScriptedLLM([{"sections": sections}] * 2))

    def test_accepts_nested_project_items(self) -> None:
        source = _project("接口平台")
        item = {"text": source, "source": source}
        model = ScriptedLLM([{"sections": {"projects": {"items": [item]}}}])
        result = optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", model)
        self.assertEqual(result["sections"][0]["bullets"], [source])
        self.assertEqual(len(model.prompts), 1)

    def test_retries_malformed_project_section(self) -> None:
        source = _project("接口平台")
        item = {"text": source, "source": source}
        model = ScriptedLLM([
            {"sections": {"projects": "负责接口设计"}},
            {"sections": {"projects": [item]}},
        ])
        result = optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", model)
        self.assertEqual(result["sections"][0]["bullets"], [source])
        self.assertIn("项目经历格式错误", model.prompts[1].system)


if __name__ == "__main__":
    unittest.main()
