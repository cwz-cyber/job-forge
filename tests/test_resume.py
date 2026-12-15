import base64
import sys
import unittest
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from docx import Document  # noqa: E402
from openhaven.llm import ModelError, ScriptedLLM  # noqa: E402
from openhaven.resume import optimize_resume, read_resume  # noqa: E402


class ResumeTests(unittest.TestCase):
    def test_reads_base_resume(self) -> None:
        data = "计算机本科，参与智能体平台开发，负责需求梳理和接口设计。".encode()
        result = read_resume("基本简历.txt", data)
        self.assertEqual(result["resume_filename"], "基本简历.txt")
        self.assertIn("接口设计", result["resume_text"])

    def test_optimizes_into_common_template_and_docx(self) -> None:
        education = "计算机专业本科。"
        project = "参与智能体平台开发，负责需求梳理和接口设计，2025年上线。"
        sections = {
            "additional": {"title": "核心技能", "items": [
                {"text": "具备需求梳理与接口设计经验。", "source": project},
            ]},
            "projects": [{"text": "负责智能体平台需求梳理与接口设计，2025年上线。", "source": project}],
            "education": [{"text": education, "source": education}],
        }
        model = ScriptedLLM([{"sections": sections}])
        result = optimize_resume({"resume_text": f"{education}\n{project}", "name": "张三", "phone": "123", "email": "a@example.com"},
                                 "系统设计岗", "负责系统设计和接口设计", model)
        self.assertEqual([section["title"] for section in result["sections"]], ["核心技能", "项目经验", "教育背景"])
        self.assertIn("基本简历", model.prompts[0].user)
        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        self.assertEqual(doc.styles["Normal"].font.size.pt, 14)
        self.assertAlmostEqual(doc.styles["Normal"].paragraph_format.line_spacing.pt, 19.6)
        output = "\n".join(item.text for item in doc.paragraphs)
        self.assertIn("系统设计岗", output)
        self.assertIn("Personal Resume", output)
        headings = [p.text.strip().split()[0] for p in doc.paragraphs if p.text.startswith(" ")]
        self.assertEqual(headings, ["核心技能", "项目经验", "教育背景"])
        self.assertAlmostEqual(doc.sections[0].page_width.pt, 595.3)
        self.assertAlmostEqual(doc.sections[0].page_height.pt, 841.9)
        with ZipFile(BytesIO(base64.b64decode(result["docx_base64"]))) as archive:
            xml = archive.read("word/document.xml")
        self.assertIn(b"10B981", xml)
        self.assertIn(b"F4F5F6", xml)

    def test_long_resume_uses_same_shortened_content_and_line_breaks(self) -> None:
        projects = [f"项目{i}：负责" + "需求调研、系统设计、接口联调及测试验证。" * 4 for i in range(15)]
        profile = {"resume_text": "\n".join(projects)}
        model = ScriptedLLM([{"sections": {"projects": [
            {"text": project, "source": project} for project in projects
        ]}}])
        result = optimize_resume(profile, "系统设计岗", "接口设计", model)
        bullets = result["sections"][0]["bullets"]
        self.assertLess(len(bullets), len(projects))
        self.assertEqual([bullet.replace("\n", "") for bullet in bullets], projects[:len(bullets)])
        self.assertLessEqual(sum(len(bullet.splitlines()) for bullet in bullets), 12)
        self.assertIn("\n", bullets[0])

        doc = Document(BytesIO(base64.b64decode(result["docx_base64"])))
        exported = [p.text.removeprefix("•\t") for p in doc.paragraphs if p.text.startswith("•\t")]
        self.assertEqual(exported, bullets)

    def test_combines_three_experiences_and_exports_project_lines(self) -> None:
        project = "\n".join([
            "运营平台｜2025.03–2025.06｜后端开发",
            "项目描述：供运营人员审核订单。",
            "个人职责：使用 FastAPI 开发审核接口。",
            "项目业绩：交付审核接口和联调文档。",
        ])
        texts = [project, "甲公司实习，完成接口联调。", "乙公司实习，维护测试脚本。", "丙项目，开发报表。"]
        kinds = ["project", "internship", "internship", "project"]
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
        self.assertIn("•\t项目业绩：交付审核接口和联调文档。", [paragraph.text for paragraph in doc.paragraphs])

    def test_keeps_only_selected_module_and_retries_oversize_skills(self) -> None:
        boundary_skill = "技" * 290
        other_skills = ["掌握接口设计", "掌握接口测试", "掌握脚本编写"]
        invalid_skill = boundary_skill + "能"

        def answer(first_skill):
            return {"sections": {
                "summary": [{"text": "掌握接口设计", "source": "掌握接口设计"}],
                "additional": {"title": "核心技能", "items": [
                    {"text": skill, "source": skill} for skill in [first_skill, *other_skills]
                ]},
            }}

        model = ScriptedLLM([answer(invalid_skill), answer(boundary_skill)])
        result = optimize_resume({"resume_text": "\n".join([invalid_skill, *other_skills])},
                                 "后端开发", "接口开发", model)
        self.assertIn("核心技能每条不得超过 290 个字符", model.prompts[1].system)
        self.assertEqual(result["sections"][0], {"title": "核心技能", "bullets": [boundary_skill, *other_skills[:2]]})

    def test_rejects_unsupported_claims(self) -> None:
        source = "负责接口设计和系统测试"
        sections = {"projects": [{"text": "负责100个系统的接口设计", "source": source}]}
        with self.assertRaises(ModelError):
            optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", ScriptedLLM([{"sections": sections}] * 2))
        sections["projects"] = [{"text": "负责接口设计", "source": "并不存在的原文"}]
        with self.assertRaises(ModelError):
            optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", ScriptedLLM([{"sections": sections}] * 2))

    def test_accepts_nested_project_items(self) -> None:
        source = "负责接口设计和系统测试"
        item = {"text": "负责接口设计", "source": source}
        model = ScriptedLLM([{"sections": {"projects": {"items": [item]}}}])
        result = optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", model)
        self.assertIn({"title": "项目经验", "bullets": ["负责接口设计"]}, result["sections"])
        self.assertEqual(len(model.prompts), 1)

    def test_retries_malformed_project_section(self) -> None:
        source = "负责接口设计和系统测试"
        item = {"text": "负责接口设计", "source": source}
        model = ScriptedLLM([
            {"sections": {"projects": "负责接口设计"}},
            {"sections": {"projects": [item]}},
        ])
        result = optimize_resume({"resume_text": source}, "系统设计岗", "接口设计", model)
        self.assertIn({"title": "项目经验", "bullets": ["负责接口设计"]}, result["sections"])
        self.assertIn("项目经历格式错误", model.prompts[1].system)


if __name__ == "__main__":
    unittest.main()
