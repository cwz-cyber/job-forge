import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven import lnjttz, lnjttz_resume
from openhaven.application_agent import ApplicationAgent
from openhaven.resume_fields import education_rows, resume_values
from openhaven.resume_form import complete_visible_resume, open_requested_resume


CONTACT = dict(email="sample@example.org", name="示例", highest_education="硕士",
               masters_school="示例大学", masters_major="计算机", highest_education_period="2024.09–2027.06",
               undergraduate_school="样例学院", undergraduate_major="软件工程",
               resume_text="教育背景\n2020.09-2024.06 样例学院 本科 软件工程\n专业技能：Python\n"
                           "实习经历\n维护监控系统\n邮箱：sample@example.org\n家庭详细地址：样例街道")


class ResumeValuesTests(unittest.TestCase):
    def test_no_assumed_graduation_or_degree(self):
        data = dict(CONTACT, masters_school="", masters_major="", highest_education_period="")
        self.assertNotIn("school_major", resume_values(data, "开发"))
        self.assertNotIn("graduation", resume_values(data, "开发"))
        self.assertNotIn("degree", education_rows(data)[0])
        self.assertNotIn("full_time", education_rows(data)[0])
        self.assertNotIn("家庭", resume_values({"resume_text": "专业技能：测试\n家庭详细地址：示例"}, "")["strengths"])

    def test_education_and_prose(self):
        rows = education_rows(CONTACT)
        self.assertEqual([r["start"] for r in rows], ["2024-09", "2020-09"])
        values = resume_values(CONTACT, "系统运维工程师")
        self.assertEqual(values["school_major"], "示例大学 计算机")
        self.assertEqual(values["graduation"], "2027-06")
        self.assertNotIn("start", values)
        self.assertNotIn("registered", values)
        self.assertEqual(values["home"], "样例街道")
        self.assertEqual(values["strengths"], "Python\n维护监控系统")
        self.assertIn("系统运维工程师", values["plan"])
        self.assertLessEqual(len(values["plan"]), 500)
        self.assertFalse(resume_values({}, "")["strengths"])


@unittest.skipUnless(os.getenv("OPENHAVEN_TEST_CHROME"), "需要本地 Chrome")
class ResumeBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(channel="chrome", headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(service_workers="block")
        self.addCleanup(self.page.close)
        site = lnjttz.LOGIN.removesuffix("login")
        self.page.route("**/*", lambda r: r.fulfill(body="<html></html>", content_type="text/html; charset=utf-8")
                        if r.request.url == site else r.abort())
        self.page.goto(site)
        self.task = Mock()
        self.task.pause.side_effect = lambda msg, **kwargs: self.fail(msg)

    def test_opens_prompt_and_rechecks_validation(self):
        p = self.page
        p.set_content("""<div id=prompt>请先完善个人简历<button onclick="promptBox()">去完善简历</button></div>
            <div id=edit hidden><h1>我的简历</h1><label>邮箱<input></label>
            <button onclick="if(++window.attempts===1){alert('请填写正确的邮箱')}else{notice.hidden=false}">保存</button>
            <aside class="messager-window" id=notice hidden><div class=messager-body>保存成功！</div>
            <button onclick="notice.hidden=true">确定</button></aside></div>
            <script>window.attempts=0;function promptBox(){document.getElementById('prompt').hidden=true;edit.hidden=false}</script>""")
        self.assertTrue(open_requested_resume(p, self.task))
        self.task.pause.side_effect = lambda msg, **kwargs: p.locator("input").fill("other@example.org")
        self.assertTrue(complete_visible_resume(p, self.task, CONTACT, "研发"))
        self.task.pause.assert_called_once()
        self.assertEqual(p.evaluate("attempts"), 2)
        self.assertTrue(p.locator("#notice").is_hidden())
        self.assertEqual(p.locator("input").input_value(), "other@example.org")

    def test_photo_is_limited_to_empty_photo_control(self):
        p = self.page
        p.set_content("""<div class="photo">上传一寸照片<img src="existing.jpg"><input type=file></div>""")
        photo = "data:image/jpeg;base64,fixture"
        with patch.object(lnjttz_resume, "parse_resume_photo", return_value=(b"fixture", 100, 140)) as parse:
            lnjttz_resume._photo(p.main_frame, photo)
            parse.assert_not_called()
            p.locator("img").evaluate("image => image.removeAttribute('src')")
            lnjttz_resume._photo(p.main_frame, photo)
            lnjttz_resume._photo(p.main_frame, photo)
            parse.assert_called_once()
            self.assertEqual(p.locator("input").evaluate("el => el.files[0].name"), "photo.jpg")

    def test_only_explicit_resume_editors(self):
        for html in ('<h1>报名</h1><button>保存</button>', '<h1>个人简历</h1><button>保存并提交</button>',
                     '<h1>个人简历</h1><input type=password><button>保存</button>'):
            self.page.set_content(html + '<label>邮箱<input></label>')
            self.assertFalse(complete_visible_resume(self.page, self.task, CONTACT, "研发"))
            self.assertFalse(self.page.locator("label input").input_value())
        self.page.set_content('<h1>个人简历</h1><form action="https://invalid.example/"><label>邮箱<input></label>'
                              '<button>保存</button></form>')
        self.assertFalse(complete_visible_resume(self.page, self.task, CONTACT, "研发"))

    def test_generic_saves_and_returns(self):
        self.page.set_content("""<h2>编辑简历</h2><label>邮箱<input></label><label>专业技能<textarea></textarea></label>
            <fieldset><legend>家庭成员</legend><label>姓名<input></label></fieldset>
            <button onclick="alert('保存成功')">保存简历</button>
            <button onclick="window.backToRole=true">返回岗位详情</button>""")
        self.assertTrue(complete_visible_resume(self.page, self.task, CONTACT, "研发"))
        self.assertEqual(self.page.locator("input").first.input_value(), CONTACT["email"])
        self.assertEqual(self.page.locator("textarea").input_value(), "Python")
        self.assertFalse(self.page.locator("fieldset input").input_value())
        self.assertTrue(self.page.evaluate("window.backToRole"))

    def test_disabled_save_and_origin_change(self):
        p = self.page
        p.set_content("""<h2>个人简历</h2><label>邮箱<input required oninput="save.disabled=!this.value"></label>
            <button id=save disabled onclick="window.saved=true;alert('保存成功')">保存</button>""")
        self.assertTrue(complete_visible_resume(p, self.task, CONTACT, "研发"))
        self.assertTrue(p.evaluate("window.saved"))
        p.set_content("""<h2>个人简历</h2><form><label>邮箱<input required></label>
            <button type=button onclick="window.clicked=true">保存</button></form>""")
        self.task.pause.side_effect = lambda msg, **kwargs: p.locator("form").evaluate("el => el.action='https://invalid.example/'")
        with self.assertRaisesRegex(ValueError, "保存地址"):
            complete_visible_resume(p, self.task, {}, "研发")
        self.assertFalse(p.evaluate("window.clicked"))

    def test_late_save_requires_new_success_in_same_editor(self):
        p = self.page
        p.set_content("""<h2>个人简历</h2><label>邮箱<input></label><aside hidden>保存成功</aside>
            <button onclick="window.clicks=(window.clicks||0)+1">保存</button>""")

        def delayed(message, *, step, resume_when):
            self.assertEqual(step, "resume_save")
            self.assertFalse(resume_when())
            p.locator("aside").evaluate("el => el.hidden=false")
            self.assertTrue(resume_when())

        self.task.pause.side_effect = delayed
        with patch.object(p, "wait_for_timeout"):
            complete_visible_resume(p, self.task, CONTACT, "研发")
        self.task.pause.assert_called_once()
        self.assertEqual(p.evaluate("clicks"), 1)

    def test_stale_success_never_reclicks(self):
        self.page.set_content("""<h2>个人简历</h2><label>邮箱<input></label><div>保存成功</div>
            <button onclick="window.saved=true">保存</button>""")
        self.task.pause.side_effect = None
        complete_visible_resume(self.page, self.task, CONTACT, "研发")
        self.task.pause.assert_called_once()
        self.assertNotIn("resume_when", self.task.pause.call_args.kwargs)
        self.assertFalse(self.page.evaluate("window.saved"))

    def test_tabs_fill_and_return_to_selected_job(self):
        p = self.page
        p.set_content("""<span class="tree-title" onclick="editor.hidden=false">个人简历</span>
          <span class="tree-title" onclick="editor.hidden=true">在线报名</span><iframe id="editor" hidden></iframe>""")
        frame = p.frames[1]
        frame.set_content("""
        <script>
          function tab(n){document.querySelectorAll('section').forEach((item,i)=>item.hidden=i!==n)}
          window.events=[];
        </script>
        <a><span class="tabs-title" onclick="tab(0)">基本情况</span></a>
        <span class="tabs-title" onclick="tab(1)">学习经历</span>
        <span class="tabs-title" onclick="tab(2)">家庭主要成员及社会关系</span>
        <span class="tabs-title" onclick="tab(3)">工作经历（请从最近工作经历开始填写）</span>
        <span class="tabs-title" onclick="tab(4)">专业技能</span>
        <section><table><tr><td>*姓名</td><td><input value="保留"></td><td>*邮箱</td><td><input id="email"></td></tr>
        <tr><td>*毕业院校及专业</td><td><input id="school"></td><td>*毕业时间</td><td><input type=month></td></tr>
        <tr><td>*主要业绩及应聘优势（限500字）</td><td><textarea></textarea></td></tr>
        <tr><td>*对应聘职位的工作设想（限500字）</td><td><textarea></textarea></td></tr>
        <tr><td>*是否接受公司内岗位调剂</td><td><input type=radio name=transfer>是<input type=radio name=transfer>否</td></tr>
        <tr><td>*回避原则</td><td><input type=radio name=rel>不存在<input type=radio name=rel>存在</td></tr>
        <tr><td>*诚信承诺</td><td><input type=checkbox>是</td></tr></table>
        <button onclick="events.push('basic');alert('保存成功')">保存</button><button>重置</button></section>
        <section hidden><div class="datagrid-view2"><div class="datagrid-body"><table>
        <tbody id="rows"><tr><td>样例学院 软件工程 本科</td></tr></tbody></table></div></div>
        <button onclick="edit.hidden=false">新增</button>
        <div id="edit" hidden><label>*毕业院校<input id="univ"></label><label>*专业<input id="major"></label>
        <label>*学习经历开始<input type=month></label><label>*取得学历<select><option>请选择</option><option>硕士研究生</option></select></label>
        <button onclick="events.push(univ.value);rows.insertRow().insertCell().innerText=univ.value+' '+major.value;edit.hidden=true;alert('保存成功')">保存</button></div></section>
        <section hidden><div class="datagrid-view2"><div class="datagrid-body"><table><tr><td>已有家庭成员</td></tr></table></div></div></section>
        <section hidden><div class="datagrid-view2">暂无工作经历</div></section>
        <section hidden><label>*专业技能<textarea id="skills"></textarea></label>
        <button onclick="events.push(skills.value);alert('保存成功')">保存</button></section>
        """)
        def supplement(msg, *, step, resume_when):
            self.assertEqual(step, "resume_fields")
            self.assertFalse(resume_when())
            for label in ("调剂", "回避原则", "诚信承诺"):
                self.assertIn(label, msg)
            self.assertNotIn("邮箱", msg)
            self.assertEqual(frame.locator("#email").input_value(), CONTACT["email"])
            self.assertEqual(frame.locator("input").first.input_value(), "保留")
            self.assertFalse(frame.locator("input:checked").count())
            self.assertFalse(frame.evaluate("events.length"))
            frame.locator("[name=transfer]").last.check()
            frame.locator("[name=rel]").first.check()
            self.assertFalse(resume_when())
            frame.locator("input[type=checkbox]").check()
            self.assertFalse(resume_when())
            self.assertTrue(resume_when())
        self.task.pause.side_effect = supplement
        self.task.job.record_id = "sample"
        self.task.job.company = "示例公司"
        self.task.application_flow = {}
        self.task._agent_decider.side_effect = [{"action": name} for name in
                                                ["match_roles", "edit_resume", *(["resume_tab"] * 5), "submit"]]
        self.task.role = "研发"
        state = Mock()
        state.list_applications.return_value = []
        pages = [{"rows": [{"title": "研发", "applied": False, "company": "示例公司", "session": "校招"}]}]

        def locate(*args, **kwargs):
            self.assertTrue(p.locator("iframe").is_hidden())
            self.assertEqual(frame.evaluate("events"), ["basic", "示例大学", "Python"])
            state.begin_submission.assert_not_called()
            return p.main_frame

        with patch.object(lnjttz, "_collect", return_value=pages), patch.object(lnjttz, "_select", return_value=(0, 0)), \
             patch.object(lnjttz, "_locate", side_effect=locate), patch.object(lnjttz, "reviewed_resume_pdf"), \
             patch.object(lnjttz, "_grid") as click, patch.object(lnjttz, "_outcome", return_value="success"):
            result = lnjttz.apply_table(p, self.task, state, None, CONTACT, agent=ApplicationAgent(self.task))
            self.assertEqual(self.task._agent_decider.call_count, 8)
            self.assertEqual(result["status"], "submitted")
            click.assert_called_once_with(p.main_frame, "apply", pages[0], 0)
            state.upsert_application.assert_called_once()
        self.task.pause.assert_called_once()
        self.assertEqual(frame.evaluate("events"), ["basic", "示例大学", "Python"])
        self.assertTrue(p.locator("iframe").is_hidden())
