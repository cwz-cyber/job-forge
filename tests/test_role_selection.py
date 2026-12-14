import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.career_plan import read_career_plan  # noqa: E402
from openhaven.llm import ScriptedLLM, ModelError  # noqa: E402
from openhaven.role_selection import choose_role, read_role_details, visible_role_candidates  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class RoleSelectionTests(unittest.TestCase):
    def test_career_plan_text_is_imported_and_encrypted(self) -> None:
        plan = read_career_plan("职业规划.txt", "希望从事软件研发与智能体开发。长期关注工程落地。".encode())
        with tempfile.TemporaryDirectory() as folder:
            state = JsonStateStore(Path(folder) / "state.json")
            state.save_candidate_info({"name": "张三", **plan})
            self.assertEqual(state.get_candidate_info()["career_plan_text"], plan["career_plan_text"])
            raw = state.path.read_text(encoding="utf-8")
            self.assertNotIn("智能体开发", raw)

    def test_docx_career_plan_is_imported(self) -> None:
        from docx import Document

        document = Document()
        document.add_paragraph("希望从事智能体设计与研发，重点发展软件工程能力。")
        data = BytesIO()
        document.save(data)
        plan = read_career_plan("规划.docx", data.getvalue())
        self.assertIn("智能体设计与研发", plan["career_plan_text"])

    def test_model_chooses_only_grounded_visible_candidate(self) -> None:
        candidates = [
            {"title": "硬件测试工程师", "context": "硬件测试工程师；负责电路测试"},
            {"title": "软件研发工程师", "context": "软件研发工程师；负责智能体平台开发"},
        ]
        profile = {"career_plan_text": "希望从事智能体平台开发", "masters_major": "计算机科学与技术"}
        model = ScriptedLLM([{
            "choice": 1, "reason": "方向相符", "job_evidence": "智能体平台开发",
            "profile_evidence": "智能体平台开发",
        }])
        result = choose_role(candidates, profile, model)
        self.assertEqual(result["title"], "软件研发工程师")
        self.assertIn("职业规划", model.prompts[0].user)
        with self.assertRaisesRegex(ValueError, "职业规划"):
            choose_role(candidates, {}, ScriptedLLM([]))
        with self.assertRaises(ModelError):
            choose_role(candidates, profile, ScriptedLLM([{
                "choice": 3, "reason": "方向相符", "job_evidence": "智能体平台开发",
                "profile_evidence": "智能体平台开发",
            }]))

    def test_collects_clickable_job_titles_from_page(self) -> None:
        class Control:
            def __init__(self, title, context):
                self.title, self.context = title, context

            def inner_text(self, **kwargs):
                return self.title

            def evaluate(self, script):
                return self.context

        class Controls:
            items = [Control("首页", "首页"), Control("职位类别", "职位类别"),
                     Control("软件研发工程师", "软件研发工程师 智能体平台开发"),
                     Control("硬件测试工程师", "硬件测试工程师 电路测试")]

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class Page:
            def locator(self, selector):
                return Controls()

        candidates = visible_role_candidates(Page(), "计算机软件类")
        self.assertEqual([item["title"] for item in candidates], ["软件研发工程师", "硬件测试工程师"])
        self.assertIn("智能体平台开发", candidates[0]["context"])

    def test_collects_boshuo_position_cards(self) -> None:
        class Title:
            def __init__(self, value):
                self.value = value

            def inner_text(self, **kwargs):
                return self.value

        class Card:
            def __init__(self, title):
                self.title = title

            def wait_for(self, **kwargs):
                pass

            def locator(self, selector):
                return Title(self.title)

            def inner_text(self):
                return self.title + "\n硕士\n郑州"

        class Cards:
            items = [Card("嵌入式开发岗（2027）"), Card("算法设计岗（2027）")]

            @property
            def first(self):
                return self.items[0]

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class Empty:
            def all_text_contents(self):
                return []

            def count(self):
                return 0

        class Page:
            url = "https://job.91boshuo.com/campusRecruitment?ct=sample"

            def locator(self, selector):
                return Cards() if selector == ".right-content-item" else Empty()

        roles = visible_role_candidates(Page(), "计算机软件类")
        self.assertEqual([item["title"] for item in roles], ["嵌入式开发岗（2027）", "算法设计岗（2027）"])
        self.assertEqual([item["page_number"] for item in roles], [1, 1])

    def test_reads_duties_and_major_requirements_before_ranking(self) -> None:
        page = MagicMock()
        page.url = "https://job.91boshuo.com/campusRecruitment?ct=sample"
        locators = {name: MagicMock() for name in (
            "body", ".box-align-title", ".box-align-content", ".right-content-item",
        )}
        page.locator.side_effect = locators.__getitem__
        locators["body"].inner_text.return_value = "软件开发岗（2027）"
        locators[".box-align-title"].all_text_contents.return_value = ["任职要求", "专业要求"]
        locators[".box-align-content"].all_text_contents.return_value = ["负责软件系统开发", "计算机软件类"]
        candidate = {"title": "软件开发岗（2027）", "context": "软件开发岗（2027） 硕士", "page_number": 1}

        def open_detail(*args):
            page.url = "https://job.91boshuo.com/jobDetail?id=1"

        def return_to_list(url, **kwargs):
            page.url = url

        page.goto.side_effect = return_to_list
        with patch("openhaven.role_selection.click_role_candidate", side_effect=open_detail):
            result = read_role_details(page, [candidate])
        self.assertIn("任职要求：负责软件系统开发", result[0]["context"])
        self.assertIn("专业要求：计算机软件类", result[0]["context"])
        self.assertEqual(page.url, "https://job.91boshuo.com/campusRecruitment?ct=sample")


if __name__ == "__main__":
    unittest.main()
