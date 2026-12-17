import sys
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.career_plan import read_career_plan  # noqa: E402
from openhaven.llm import ScriptedLLM, ModelError  # noqa: E402
from openhaven.role_selection import NoSuitableRole, match_role, click_role_candidate, choose_role, read_role_details, shortlist_role_titles, visible_role_candidates  # noqa: E402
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

    def test_model_chooses_visible_candidate(self) -> None:
        candidates = [
            {"title": "硬件测试工程师", "context": "硬件测试工程师；负责电路测试"},
            {"title": "软件研发工程师", "context": "软件研发工程师；负责智能体平台开发"},
        ]
        profile = {"career_plan_text": "希望从事智能体平台开发", "masters_major": "计算机科学与技术"}
        model = ScriptedLLM([{
            "choice": 1, "reason": "方向相符", "job_evidence": "智能体平台开发",
            "profile_evidence": "智能体平台开发",
        }])
        result = choose_role(candidates, profile, model, requested_role="计算机科学与技术")
        self.assertEqual(result["title"], "软件研发工程师")
        self.assertIn("职业规划", model.prompts[0].user)
        self.assertIn('"投递目标": "计算机科学与技术"', model.prompts[0].user)
        result = choose_role(candidates, profile, ScriptedLLM([{
            "choice": 1, "reason": "方向相符", "job_evidence": "拼接的岗位依据",
            "profile_evidence": "拼接的个人资料依据",
        }]))
        self.assertEqual(result["title"], "软件研发工程师")
        result = choose_role(candidates, {}, ScriptedLLM([{"choice": 1}]))
        self.assertEqual(result["title"], "软件研发工程师")
        with self.assertRaisesRegex(NoSuitableRole, "缺少必需证书"):
            choose_role(candidates, profile, ScriptedLLM([{
                "choice": -1, "blocked_indices": [0, 1], "reason": "  缺少必需证书  ",
            }]))
        model = ScriptedLLM([
            {"choice": -2, "missing_job_details": True, "reason": "岗位未展示任职要求"},
            {"choice": 1, "blocked_indices": [], "reason": "职业方向相符"},
        ])
        result = choose_role(candidates, profile, model)
        self.assertEqual(result["index"], 1)
        self.assertEqual(len(model.prompts), 2)
        self.assertIn("相对最匹配", model.prompts[0].system)
        self.assertNotIn("missing_job_details", model.prompts[0].schema_hint["properties"])
        self.assertNotIn("只有一次", model.prompts[0].system)
        with self.assertRaisesRegex(ValueError, "没有可识别的具体岗位"):
            choose_role([], profile, ScriptedLLM([]))
        with self.assertRaises(ModelError):
            choose_role(candidates, profile, ScriptedLLM([{
                "choice": 3, "reason": "方向相符", "job_evidence": "智能体平台开发",
                "profile_evidence": "智能体平台开发",
            }]))

    def test_relative_selection_rejects_only_all_blocked_and_never_guesses(self):
        rows = [{"title": "会计", "context": "限博士"}, {"title": "工程师", "context": "校招"}]
        partial = {"choice": -1, "blocked_indices": [0], "reason": "会计限博士"}
        with self.assertRaisesRegex(NoSuitableRole, "均限博士"):
            choose_role(rows, {"highest_education": "本科"}, ScriptedLLM([
                {"choice": -1, "blocked_indices": [0, 1], "reason": "均限博士"}
            ]), recruitment_notice="所有岗位均限博士")
        model = ScriptedLLM([partial, {"choice": 1, "blocked_indices": [0]}])
        self.assertEqual(choose_role(rows, {}, model, recruitment_notice="")["index"], 1)
        for answers in ([partial, {"choice": 0}], [partial, partial], [{"choice": 1, "blocked_indices": [1]}],
                        [{"choice": 0, "blocked_indices": [False]}], [{"choice": 2}]):
            with self.subTest(answers=answers), self.assertRaises(ModelError):
                choose_role(rows, {}, ScriptedLLM(answers), recruitment_notice="")

    def test_rank_sees_all_options_even_with_exact_and_saved_titles(self):
        rows = [{"title": title, "context": title} for title in ("会计", "工程师", "数字化专员")]
        rank = MagicMock(return_value={"index": 2, "reason": "专业和方向匹配"})
        self.assertEqual(match_role(rows, "会计", ["工程师"], rank), (rows[2], "专业和方向匹配"))
        rank.assert_called_once_with(rows)
        self.assertIsNone(match_role(rows + [rows[2]], "会计", rank=rank))
        self.assertEqual(match_role(rows, "会计")[0], rows[0])

    def test_collects_clickable_job_titles_from_page(self) -> None:
        class Control:
            def __init__(self, title, context):
                self.title, self.context = title, context

            def inner_text(self, **kwargs):
                return self.title

            def evaluate(self, script):
                return self.context

            def get_attribute(self, attribute, **kwargs):
                return "/roles/software" if self.title == "软件研发工程师" else None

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
        self.assertEqual(candidates[0]["href"], "/roles/software")

    def test_shortlist_uses_titles_and_rejects_invalid_candidates(self) -> None:
        titles = ["会计", "软件研发工程师", "系统测试工程师"]
        profile = {"career_plan_text": "从事软件研发和测试", "masters_major": "计算机科学与技术"}
        model = ScriptedLLM([{"choices": [1, 2]}])
        self.assertEqual(shortlist_role_titles(titles, profile, model, requested_role="计算机软件类"), [1, 2])
        self.assertIn("技术储备岗", model.prompts[0].system)
        prompt = json.loads(model.prompts[0].user)
        self.assertEqual(prompt["候选岗位"], [{"index": i, "title": title} for i, title in enumerate(titles)])
        self.assertEqual(prompt["职业规划"], profile["career_plan_text"])
        for invalid in ([1, 1], [4], [True]):
            with self.subTest(invalid=invalid), self.assertRaises(ModelError):
                shortlist_role_titles(titles, profile, ScriptedLLM([{"choices": invalid}]))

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

    def test_hotjob_reads_paginated_cards_without_removing_company_filter(self) -> None:
        list_url = "https://hnic.hotjob.cn/suite/pb/school.html?orgCode=0%2F123"
        page = MagicMock()
        page.url = list_url
        cards, pagination, count = MagicMock(), MagicMock(), MagicMock()
        page.locator.side_effect = lambda selector: (pagination if selector == ".ant-pagination-item"
                                                    else count if selector.startswith(".positionNumber") else cards)
        pagination.all_text_contents.return_value = ["1", "2"]

        def get_cards():
            number = parse_qs(urlparse(page.url).query).get("currentPage", ["1"])[0]
            title = {"1": "生产技术岗-计算机", "2": "系统安全岗"}[number]
            card = MagicMock()
            card.get_attribute.return_value = f"position{number}"
            card.locator.return_value.inner_text.return_value = title
            card.inner_text.return_value = f"{title}\n鲁山豫能抽水蓄能有限公司"
            return [card]

        cards.all.side_effect = get_cards
        page.goto.side_effect = lambda url, **kwargs: setattr(page, "url", url)
        roles = visible_role_candidates(page, "计算机科学与技术", "豫能控股")
        self.assertEqual([item["title"] for item in roles], ["生产技术岗-计算机", "系统安全岗"])
        self.assertEqual(roles[1]["hotjob_id"], "position2")
        self.assertEqual(parse_qs(urlparse(roles[1]["list_url"]).query), {"orgCode": ["0/123"], "currentPage": ["2"]})
        self.assertEqual(page.url, list_url)

    def test_boshuo_click_confirms_selected_detail(self) -> None:
        page = MagicMock()
        page.url = "https://job.91boshuo.com/campusRecruitment?ct=sample"
        locators = {name: MagicMock() for name in (
            ".el-pager .number.is-active", ".right-content-item", ".box-align-content", "body",
        )}
        page.locator.side_effect = lambda selector: locators.setdefault(selector, MagicMock())
        locators[".el-pager .number.is-active"].count.return_value = 1
        locators[".el-pager .number.is-active"].inner_text.return_value = "1"
        cards = locators[".right-content-item"].filter.return_value
        cards.count.return_value = 1
        cards.click.side_effect = lambda: setattr(page, "url", "https://job.91boshuo.com/jobDetail?id=1")
        page.wait_for_url.side_effect = lambda check, **kwargs: self.assertTrue(check(page.url))
        locators["body"].inner_text.return_value = "系统设计岗（2027）\n岗位职责"
        locators[".box-align-title"] = MagicMock()
        locators[".box-align-title"].all_text_contents.return_value = ["任职要求", "专业要求"]
        locators[".box-align-content"].all_text_contents.return_value = ["总体设计、接口设计、试验测试", "电子信息类、计算机软件类", "相关项目经验优先"]
        candidate = {"title": "系统设计岗（2027）", "page_number": 1}
        self.assertTrue(click_role_candidate(page, candidate))
        self.assertIn("任职要求：总体设计、接口设计、试验测试", candidate["description"])
        self.assertIn("专业要求：电子信息类、计算机软件类", candidate["description"])
        self.assertIn("相关项目经验优先", candidate["description"])
        locators["body"].inner_text.return_value = "其他岗位"
        with self.assertRaisesRegex(ValueError, "岗位详情标题"):
            click_role_candidate(page, candidate)

    def test_reads_duties_and_major_requirements_before_ranking(self) -> None:
        page = MagicMock()
        page.url = "https://job.91boshuo.com/campusRecruitment?ct=sample"
        locators = {name: MagicMock() for name in (
            "body", ".box-align-title", ".box-align-content", ".right-content-item",
        )}
        page.locator.side_effect = locators.__getitem__
        locators["body"].inner_text.return_value = "软件开发岗（2027）"
        locators[".box-align-title"].all_text_contents.return_value = ["任职要求", "专业要求"]
        duties = "负责软件系统开发" + "、接口设计、控制设计、试验测试" * 220
        locators[".box-align-content"].all_text_contents.return_value = [duties, "计算机软件类"]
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
        self.assertEqual(result[0]["description"], f"任职要求：{duties}\n专业要求：计算机软件类")
        self.assertEqual(page.url, "https://job.91boshuo.com/campusRecruitment?ct=sample")


if __name__ == "__main__":
    unittest.main()
