import os
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven import lnjttz  # noqa: E402
from openhaven.lnjttz import LOGIN, handle_account  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url=LOGIN)
        self.page.is_closed.return_value = False
        self.page.locator.return_value.count.return_value = 0
        self.task = Mock()
        self.contact = {"id_number": "sample", "name": "示例", "phone": "test", "resume_text": "private"}

    def start(self, mode):
        handle_account(self.page, self.task, self.contact, mode)
        return self.task.pause.call_args.kwargs["resume_when"]

    def test_manual_login_waits_for_the_right_site(self):
        advance = self.start("manual")
        self.assertEqual(self.task.pause.call_args.kwargs["step"], "login")
        message = self.task.pause.call_args.args[0]
        for text in ("Chrome", "登录辽宁交投招聘系统", "图片验证码", "点击“登录”", "自动继续", "我已登录，继续自动投递"):
            self.assertIn(text, message)
        self.assertNotIn("自动点击", message)
        for url in (LOGIN, LOGIN.replace("8090", "8091"), "http://other.example/jtzp_web/"):
            self.page.url = url
            self.assertFalse(advance())
        self.page.evaluate.assert_not_called()
        self.page.url = LOGIN.removesuffix("login")
        self.assertTrue(advance())

    def test_failed_login_never_retries_or_starts_registration(self):
        advance = self.start("login")
        self.assertIn("系统会自动点击“登录”", self.task.pause.call_args.args[0])
        self.page.evaluate.return_value = True
        self.assertFalse(advance())
        self.assertFalse(advance())
        self.page.url = LOGIN.replace("login", "registe")
        self.assertFalse(advance())
        self.page.evaluate.assert_called_once()
        self.assertEqual(self.page.evaluate.call_args.args[1]["fields"], {"username": "sample"})
        self.page.locator.return_value.click.assert_not_called()

    def test_registration_waits_for_terms_and_switches_back_to_login(self):
        self.page.locator.return_value.count.return_value = 1
        advance = self.start("register")
        self.page.locator.return_value.click.assert_called_once()
        for path in ("registe1", "registe2"):
            self.page.url = LOGIN.replace("login", path)
            self.assertFalse(advance())
        self.page.evaluate.assert_not_called()
        self.page.url = LOGIN.replace("login", "registe")
        self.page.evaluate.side_effect = [False, True, True]
        self.assertFalse(advance())
        self.assertFalse(advance())
        self.assertFalse(advance())
        self.assertEqual(self.page.evaluate.call_count, 2)
        self.assertEqual(self.page.evaluate.call_args.args[1]["fields"],
                         {"idcard": "sample", "nickname": "示例", "mobile": "test"})
        self.page.url = LOGIN + "?username=sample"
        self.assertFalse(advance())
        self.assertEqual(self.page.evaluate.call_args.args[1]["fields"], {"username": "sample"})


class TableTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock(role="工程师")
        self.task.job.record_id = "rec1"
        self.task.job.company = "辽宁交投"
        self.task.job.announcement_url = None
        self.task.rank_roles.return_value = {"index": 6, "reason": "综合比较后更适合"}
        self.page = Mock(url=LOGIN.removesuffix("login"))
        self.page.is_closed.return_value = False
        self.page.frames = []
        self.pages = []
        for number in range(1, 4):
            rows = [{"title": title, "company": f"公司{number}", "session": f"第{number}专场",
                     "available": True, "applied": False, "description": "岗位要求：计算机类", "detail": ""}
                    for title in ["工程师", "业务拓展专员", "会计"]]
            self.pages.append({"number": number, "rows": rows, "total": 9, "pages": 3,
                               "back": number > 1, "next": number < 3})

    def test_all_pages_ranked_once_and_no_exact_name_shortcut(self):
        with patch.object(lnjttz, "_open_list", return_value=(Mock(), self.pages[1])), \
             patch.object(lnjttz, "_turn", side_effect=self.pages) as turn:
            pages = lnjttz._collect(self.page, self.task)
        self.assertEqual([call.args[2] for call in turn.call_args_list], ["back", "next", "next"])
        self.assertEqual(lnjttz._select(self.page, pages, self.task), (2, 0))
        self.task.rank_roles.assert_called_once()
        candidates = self.task.rank_roles.call_args.args[0]
        self.assertEqual(len(candidates), 9)
        self.assertIn("公司3", candidates[6]["context"])
        self.assertIn("第3专场", candidates[6]["context"])
        self.assertIn("计算机类", candidates[6]["context"])

    def test_incomplete_or_repeating_page_blocks_selection(self):
        with patch.object(lnjttz, "_open_list", return_value=(Mock(), self.pages[0])):
            for rest in ([self.pages[2]], [self.pages[0]], [dict(self.pages[1], next=False)]):
                with patch.object(lnjttz, "_turn", side_effect=rest), self.assertRaises(ValueError):
                    lnjttz._collect(self.page, self.task)
        self.task.rank_roles.assert_not_called()

    def test_partial_read_restarts_before_ranking_and_only_clicks_once(self):
        state = Mock()
        state.list_applications.return_value = []
        with patch.object(lnjttz, "_open_list", return_value=(Mock(), self.pages[0])) as opened, \
             patch.object(lnjttz, "_turn", side_effect=[dict(self.pages[1], next=False), *self.pages[1:]]), \
             patch.object(lnjttz, "_locate", side_effect=[lnjttz._ListReadError("未读到列表"), Mock()]), \
             patch.object(lnjttz, "reviewed_resume_pdf"), patch.object(lnjttz, "_grid") as click, \
             patch.object(lnjttz, "_outcome", return_value="unknown"):
            result = lnjttz.apply_table(self.page, self.task, state, None)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(self.page.wait_for_timeout.call_count, 2 * lnjttz.LIST_RETRY_SECONDS)
        self.task.rank_roles.assert_called_once()
        self.assertEqual(len(self.task.rank_roles.call_args.args[0]), 9)
        self.task.pause.assert_not_called()
        click.assert_called_once()
        self.assertEqual(result["status"], "unverified")

    def test_retries_then_waits_for_user_to_open_list(self):
        read = Mock(side_effect=[lnjttz._ListReadError("未读到列表")] * 3 + [self.pages])
        self.assertEqual(lnjttz._read_with_retry(self.page, self.task, read), self.pages)
        self.assertEqual(read.call_count, 4)
        self.task.pause.assert_called_once()
        self.assertIn("已重试 2 次", self.task.pause.call_args.args[0])
        self.assertEqual(self.page.wait_for_timeout.call_count, 20)

    def test_campus_choice_clicks_once_and_skips_when_ready(self):
        frame = Mock()
        frame.evaluate.return_value = "clear"
        campus = Mock()
        with patch.object(lnjttz, "_frames", return_value=[frame]), \
             patch.object(lnjttz, "_campus", return_value=[campus]), \
             patch.object(lnjttz, "_open_menu") as menu, \
             patch.object(lnjttz, "_grid", return_value=None) as grid:
            campus.node.click.side_effect = lambda **kw: setattr(grid, "return_value", self.pages[0])
            self.assertEqual(lnjttz._open_list(self.page, self.task), (frame, self.pages[0]))
            self.assertEqual(lnjttz._open_list(self.page, self.task), (frame, self.pages[0]))
            self.task.pause.assert_not_called()
            campus.node.click.assert_called_once()
            menu.assert_not_called()

    def test_ambiguous_campus_never_guesses(self):
        first, second = Mock(), Mock()
        with patch.object(lnjttz, "_frames", return_value=[Mock()]), \
             patch.object(lnjttz, "_campus", return_value=[first, second]), \
             patch.object(lnjttz, "_grid", return_value=None), self.assertRaisesRegex(ValueError, "多个校园招聘"):
            lnjttz._open_list(self.page, self.task)
        first.node.click.assert_not_called()
        second.node.click.assert_not_called()

    def test_cancel_during_wait_and_changed_target_stop_immediately(self):
        from openhaven.application_tasks import TaskCancelled

        read = Mock(side_effect=ValueError("岗位已变化"))
        with self.assertRaisesRegex(ValueError, "已变化"):
            lnjttz._read_with_retry(self.page, self.task, read)
        self.page.wait_for_timeout.assert_not_called()
        read.side_effect = lnjttz._ListReadError("未读到列表")
        self.page.wait_for_timeout.side_effect = lambda _: setattr(self.task.check_cancelled, "side_effect", TaskCancelled)
        with self.assertRaises(TaskCancelled):
            lnjttz._read_with_retry(self.page, self.task, read)
        self.page.wait_for_timeout.assert_called_once_with(1000)
        self.task.pause.assert_not_called()

    def test_ambiguous_or_changed_position_blocks_click(self):
        self.pages[2]["rows"][0] = self.pages[0]["rows"][0].copy()
        with self.assertRaisesRegex(ValueError, "无法唯一"):
            lnjttz._select(self.page, self.pages, self.task)
        changed = dict(self.pages[0], rows=list(reversed(self.pages[0]["rows"])))
        with patch.object(lnjttz, "_open_list", return_value=(Mock(), changed)), \
             self.assertRaisesRegex(ValueError, "已变化"):
            lnjttz._locate(self.page, self.pages, 0, self.task)

    def test_resume_prompt_rechecks_same_row_and_unknown_result_does_not_retry(self):
        for outcomes in (["resume", "success"], ["unknown"]):
            with self.subTest(outcomes=outcomes), tempfile.TemporaryDirectory() as tmp:
                state = JsonStateStore(Path(tmp) / "state.json")
                frame = Mock()
                with patch.object(lnjttz, "_collect", return_value=self.pages), \
                     patch.object(lnjttz, "_locate", return_value=frame) as locate, \
                     patch.object(lnjttz, "_grid") as grid, \
                     patch.object(lnjttz, "_outcome", side_effect=outcomes), \
                     patch("openhaven.lnjttz.reviewed_resume_pdf"):
                    result = lnjttz.apply_table(self.page, self.task, state, None)
                    self.assertEqual(locate.call_count, len(outcomes))
                    self.assertEqual(grid.call_count, len(outcomes))
                    for click in grid.call_args_list:
                        self.assertEqual(click.args, (frame, "apply", self.pages[2], 0))
                    if outcomes[-1] == "success":
                        self.assertEqual(result["status"], "submitted")
                        self.assertEqual(state.application_status("rec1", "工程师"), "已投递")
                        self.assertEqual(lnjttz.apply_table(self.page, self.task, state, None)["status"], "already_submitted")
                    else:
                        self.assertEqual(result["status"], "unverified")
                        self.assertEqual(state.application_status("rec1", "工程师"), "提交中")
                        with self.assertRaisesRegex(ValueError, "结果待核实"):
                            lnjttz.apply_table(self.page, self.task, state, None)
                    self.assertEqual(grid.call_count, len(outcomes))


@unittest.skipUnless(os.getenv("OPENHAVEN_TEST_CHROME"), "需要本地 Chrome")
class GridBrowserTests(unittest.TestCase):
    def test_menu_iframe_query_and_split_grid(self):
        from playwright.sync_api import sync_playwright

        site = LOGIN.removesuffix("login")
        html = """
        <div class="tree-node"><button class="tree-collapsed"
          onclick="this.className='';document.querySelector('.tree-title').hidden=false">考试报名管理</button></div>
        <span class="tree-title" hidden onclick="document.querySelector('iframe').hidden=false"> 在线 报名 </span>
        <iframe hidden></iframe>
        """
        listing = """
        <h3>当前开放投递的岗位列表</h3>
        <button onclick="document.querySelector('tbody#jobs').hidden=false">查询</button>
        <div class="datagrid">
          <div class="datagrid-view1"><table><tr><td>21</td></tr></table></div>
          <div class="datagrid-view2">
            <div class="datagrid-header"><table><tr>
              <td field="name">岗位 名称↑</td><td field="company">招聘公司</td>
              <td field="session">招聘专场</td><td field="op">操作</td>
            </tr></table></div>
            <div class="datagrid-body"><table><tbody id="jobs" hidden><tr>
              <td field="company">信科公司</td><td field="name">AI算法（大模型）工程师</td>
              <td field="session">校招专场</td><td field="op"><font onclick="window.sent=true">【 我要 投递 ＞ 】</font></td>
            </tr></tbody></table></div>
          </div>
        </div>
        """
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(service_workers="block")
            page.route("**/*", lambda r: r.fulfill(body=html, content_type="text/html; charset=utf-8")
                       if r.request.url == site else r.abort())
            page.goto(site)
            frame = page.frames[1]
            frame.set_content(listing)
            task = Mock()
            with patch.object(lnjttz, "LIST_RETRY_SECONDS", 0), patch.object(page, "wait_for_timeout"):
                pages = lnjttz._read_with_retry(page, task, partial(lnjttz._collect, page, task))
            task.pause.assert_not_called()
            self.assertTrue(any("自动重试" in call.args[1] for call in task.set_step.call_args_list))
            row = pages[0]["rows"][0]
            self.assertEqual(lnjttz._identity(row), ("AI算法（大模型）工程师", "信科公司", "校招专场"))
            self.assertTrue(row["available"])
            self.assertFalse(frame.evaluate("window.sent"))
            frame.set_content('<button onclick="document.querySelector(\'tbody#jobs\').hidden=false">'
                              '校园 招聘</button>' + listing)
            agent = Mock()
            agent.choose.return_value = "open_campus"
            self.assertEqual(lnjttz._collect(page, task, agent=agent), pages)
            agent.choose.assert_called_once()
            self.assertIn("open_campus", agent.choose.call_args.args[1])
            self.assertEqual(lnjttz._locate(page, pages, 0, task), frame)
            task.pause.assert_not_called()
            self.assertFalse(frame.evaluate("window.sent"))
            frame.set_content('<div id="channel">校园招聘</div>' + listing +
                              '<script>channel.addEventListener("click",()=>jobs.hidden=false)</script>')
            self.assertEqual(lnjttz._collect(page, task), pages)
            task.pause.assert_not_called()
            self.assertFalse(frame.evaluate("window.sent"))
            frame.locator(".datagrid-header").evaluate("el => el.hidden = true")
            self.assertEqual(lnjttz._grid(frame), pages[0])
            frame.set_content("""<h3>当前开放投递的岗位列表</h3>
                <table><tr><td>21</td><td>工程师</td><td>信科公司</td><td>校招专场</td>
                <td><a href="#">【我要投递 &gt;】</a></td></tr></table>""")
            self.assertEqual(lnjttz._grid(frame)["rows"][0]["title"], "工程师")
            with self.assertRaisesRegex(ValueError, "已变化"):
                lnjttz._grid(frame, "apply", pages[0], 0)
            frame.locator("td").nth(1).evaluate("el => el.innerText = '示例有限公司'")
            with self.assertRaisesRegex(lnjttz._ListReadError, "列顺序"):
                lnjttz._grid(frame)
            browser.close()
