import sys
import tempfile
import sqlite3
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.generic_apply import (  # noqa: E402
    HOTJOB_DELIVERY_MISMATCH, _HotjobDeliveryCheck, _active_page, _opened_role, _prepare_hotjob_resume, _recent_form_visit, _restore_tupu_draft,
    _match_list_role, _submit_http_form, _try_saved_login, run_generic,
)
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.llm import ModelError  # noqa: E402
from openhaven.role_selection import NoSuitableRole  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class GenericApplyTests(unittest.TestCase):
    def test_http_form_stops_when_submit_target_or_verified_attachment_changes(self) -> None:
        page = Mock(url="http://jobs.example:8090/form")
        task = Mock()
        task.job.application_url = "http://jobs.example:8090/login"
        state = Mock()
        form = page.locator.return_value
        form.count.return_value = 1
        field = form.locator.return_value
        field.count.return_value = 1
        submit = form.get_by_role.return_value
        submit.count.return_value = 1
        submit.evaluate.return_value = False
        with self.assertRaisesRegex(ValueError, "提交地址"):
            _submit_http_form(page, task, "工程师", {}, state, Mock(), None)
        task.prepare_application_resume.assert_not_called()
        submit.evaluate.return_value = True
        with patch("openhaven.generic_apply._form_role_selector") as selector, \
                patch("openhaven.generic_apply._success", return_value=False), \
                patch("openhaven.generic_apply.fill_known_fields"), \
                patch("openhaven.generic_apply._missing_required", return_value=[]), \
                patch("openhaven.generic_apply.attach_reviewed_resume") as attach:
            selector.return_value.evaluate.return_value = "工程师"
            attach.return_value.side_effect = ValueError("简历已被替换")
            with self.assertRaisesRegex(ValueError, "简历已被替换"):
                _submit_http_form(page, task, "工程师", {}, state, Mock(), None)
        state.begin_submission.assert_not_called()
        submit.click.assert_not_called()

    def test_hotjob_direct_editor_imports_reviewed_file_before_saving(self) -> None:
        detail_url = "https://fixture.hotjob.cn/tenant/pb/posDetail.html?postId=target"
        detail = Mock(url=detail_url)
        detail.is_closed.return_value = False
        editor = Mock(url="https://fixture.hotjob.cn/tenant/pb/resumeOperation.html?pid=target&resumeId=new")
        editor.is_closed.return_value = False
        editor.get_by_text.return_value.first.is_visible.return_value = False
        editor.locator.return_value.count.return_value = 1
        editor.locator.return_value.locator.return_value.count.return_value = 1
        browser = types.SimpleNamespace(pages=[detail])
        action = Mock()
        task = Mock()
        resume = task.optimize_resume.return_value
        steps = []
        action.click.side_effect = lambda **_: (steps.append("open"), browser.pages.append(editor))
        save = Mock()
        save.click.side_effect = lambda **_: steps.append("save")
        payload = {"name": "测试人-开发工程师.pdf", "buffer": b"%PDF-fixture"}
        with patch("openhaven.generic_apply._hotjob_role_description", return_value="当前岗位职责") as description, \
             patch("openhaven.generic_apply.reviewed_resume_pdf", side_effect=lambda *args: steps.append("check")), \
             patch("openhaven.generic_apply._hotjob_resume_payload", return_value=payload) as upload_payload, \
             patch("openhaven.generic_apply._import_hotjob_editor_resume", side_effect=lambda *args: steps.append("import")) as upload, \
             patch("openhaven.generic_apply._button", return_value=save), \
             patch("openhaven.generic_apply.fill_known_fields"), \
             patch("openhaven.generic_apply._missing_required", return_value=[]):
            playwright = object()
            result = _prepare_hotjob_resume(task, browser, detail, detail_url, action, {}, "开发工程师", playwright=playwright)
        self.assertEqual(result, ("new", "full"))
        self.assertEqual(steps, ["check", "open", "import", "save"])
        description.assert_called_once_with(task, detail, "开发工程师")
        task.optimize_resume.assert_called_once_with("开发工程师", "当前岗位职责", playwright=playwright)
        self.assertIs(upload_payload.call_args.args[0], resume)
        self.assertIs(upload.call_args.args[-1], payload)

    def test_hotjob_does_not_open_editor_if_resume_fails_preflight(self) -> None:
        detail = Mock()
        action = Mock()
        task = Mock()
        task.optimize_resume.return_value = {"quality_check": {"status": "warning"}}
        with patch("openhaven.generic_apply._hotjob_role_description", return_value="当前岗位职责"):
            with self.assertRaisesRegex(ValueError, "简历尚未通过全部检查"):
                _prepare_hotjob_resume(task, object(), detail, "https://fixture.hotjob.cn/t/pb/posDetail.html?postId=target", action, {}, "开发工程师",
                                       playwright=object())
        action.click.assert_not_called()

    def test_hotjob_direct_editor_rejects_version_changes(self) -> None:
        detail_url = "https://fixture.hotjob.cn/t/pb/posDetail.html?postId=target"
        edit_url = "https://fixture.hotjob.cn/t/pb/resumeOperation.html?pid=target&resumeId="
        for stage in ("import", "response", "fill", "save", "duplicate"):
            with self.subTest(stage=stage):
                detail, editor = Mock(url=detail_url), Mock(url=edit_url + "new")
                detail.is_closed.return_value = editor.is_closed.return_value = False
                editor.get_by_text.return_value.first.is_visible.return_value = False
                editor.locator.return_value.count.return_value = 1
                editor.locator.return_value.locator.return_value.count.return_value = 1
                browser = types.SimpleNamespace(pages=[detail])
                action, save = Mock(), Mock()
                action.click.side_effect = lambda **_: browser.pages.append(editor)

                def change(when):
                    if stage == when:
                        editor.url = edit_url + "old"
                    if stage == "duplicate":
                        editor.url = edit_url + "new&resumeId=old"
                    return "old" if stage == "response" else ""

                save.click.side_effect = lambda **_: change("save")
                with patch("openhaven.generic_apply._hotjob_role_description", return_value="岗位职责"), \
                     patch("openhaven.generic_apply.reviewed_resume_pdf"), \
                     patch("openhaven.generic_apply._hotjob_resume_payload"), \
                     patch("openhaven.generic_apply._import_hotjob_editor_resume", side_effect=lambda *_: change("import")), \
                     patch("openhaven.generic_apply._button", return_value=save), \
                     patch("openhaven.generic_apply.fill_known_fields", side_effect=lambda *_: change("fill")), \
                     patch("openhaven.generic_apply._missing_required", return_value=[]):
                    with self.assertRaisesRegex(ValueError, HOTJOB_DELIVERY_MISMATCH):
                        _prepare_hotjob_resume(Mock(), browser, detail, detail_url, action, {}, "工程师", playwright=object())
                self.assertEqual(save.click.called, stage == "save")

    def test_hotjob_records_actual_role_and_skips_repeat(self) -> None:
        url = "https://fixture.hotjob.cn/t/pb/posDetail.html?postId=target"
        task = Mock(job=Job("rec1", "示例公司", "软件类", url, None, "", "", (), ()), role="软件类", opened_role="")
        page = Mock(url=url)
        page.is_closed.return_value = False
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.filter.return_value.count.return_value = 0
        with tempfile.TemporaryDirectory() as directory, \
             patch("playwright.sync_api.sync_playwright") as start, \
             patch("openhaven.generic_apply._active_page", return_value=page), \
             patch("openhaven.generic_apply._form_role_selector", return_value=None), \
             patch("openhaven.generic_apply._opened_role", return_value="后端工程师"), \
             patch("openhaven.generic_apply._hotjob_success_visible", return_value=True) as success:
            browser = start.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value
            browser.pages = []
            browser.new_page.return_value = page
            state = JsonStateStore(Path(directory) / "state.json")
            self.assertEqual(run_generic(task, {}, state, directory)["status"], "submitted")
            record, = state.list_applications()
            self.assertEqual((record.application_id, record.role, record.requested_role),
                             ("rec1:后端工程师", "后端工程师", "软件类"))
            self.assertEqual(run_generic(task, {}, state, directory)["status"], "already_submitted")
            success.assert_called_once()

    def test_hotjob_ledger_failure_aborts_before_request(self) -> None:
        check = _HotjobDeliveryCheck("https://fixture.hotjob.cn/posDetail.html?postId=target", "new", "full")
        check.before_send = Mock(side_effect=ValueError("台账冲突"))
        route = Mock()
        route.request.method = "POST"
        route.request.post_data_json = {"resumeId": "new", "postId": "target"}
        check.check_request(route)
        route.abort.assert_called_once_with()
        route.fallback.assert_not_called()
        self.assertTrue(check.rejected)
        self.assertFalse(check.sent)

    def test_hotjob_classic_editor_must_match_resume_id_from_upload(self) -> None:
        detail_url = "https://fixture.hotjob.cn/t/pb/posDetail.html?postId=target"
        for editor_id in ("saved", "old"):
            with self.subTest(editor_id=editor_id):
                detail = Mock(url=detail_url)
                detail.is_closed.return_value = False
                detail.locator.return_value.count.side_effect = [1, 0]
                detail.locator.return_value.locator.return_value.count.return_value = 1
                editor = Mock(url=f"https://fixture.hotjob.cn/t/pb/resumeOperation.html?resumeId={editor_id}")
                editor.is_closed.return_value = False
                editor.get_by_text.return_value.first.is_visible.return_value = False
                browser = types.SimpleNamespace(pages=[detail])

                def import_from_modal(*args):
                    browser.pages.append(editor)
                    return "saved"

                save = Mock()
                with patch("openhaven.generic_apply._hotjob_role_description", return_value="岗位要求"), \
                     patch("openhaven.generic_apply.reviewed_resume_pdf"), \
                     patch("openhaven.generic_apply._hotjob_resume_payload"), \
                     patch("openhaven.generic_apply._import_hotjob_modal_resume", side_effect=import_from_modal), \
                     patch("openhaven.generic_apply._button", return_value=save), \
                     patch("openhaven.generic_apply.fill_known_fields"), \
                     patch("openhaven.generic_apply._missing_required", return_value=[]):
                    args = (Mock(), browser, detail, detail_url, Mock(), {}, "工程师")
                    if editor_id == "saved":
                        result = _prepare_hotjob_resume(*args, playwright=object())
                        self.assertEqual(result, ("saved", "full"))
                        save.click.assert_called_once()
                    else:
                        with self.assertRaisesRegex(ValueError, HOTJOB_DELIVERY_MISMATCH):
                            _prepare_hotjob_resume(*args, playwright=object())
                        save.click.assert_not_called()

    def test_hotjob_delivery_checks_saved_resume_and_job_before_forwarding_request(self) -> None:
        detail = "https://fixture.hotjob.cn/tenant/pb/posDetail.html?postId=target"
        for resume_id, post_id in (("old", "target"), ("new", "different")):
            check = _HotjobDeliveryCheck(detail, "new", "full")
            route = Mock()
            route.request.method = "POST"
            route.request.post_data_json = {"resumeId": resume_id, "postId": post_id}
            check.check_request(route)
            route.abort.assert_called_once_with()
            route.fallback.assert_not_called()
            self.assertTrue(check.rejected)
            self.assertFalse(check.sent)

        check = _HotjobDeliveryCheck(detail, "new", "full")
        route = Mock()
        route.request.method = "POST"
        route.request.post_data_json = {"resumeId": "new", "postId": "target"}
        check.check_request(route)
        route.fallback.assert_called_once_with()
        self.assertTrue(check.sent)
        check.check_request(route)
        route.abort.assert_called_once_with()

    def test_vague_titles_get_detail_checks_even_if_shortlist_is_empty(self) -> None:
        titles = (["运营管理岗", "后端工程师", "后端工程师", "综合管理岗", "生产作业岗", "生产作业岗"]
                  + ["技术储备岗"] * 32 + ["骨干储备岗"] * 5)
        candidates = [{"title": title, "hotjob_id": str(i)} for i, title in enumerate(titles)]

        def details(page, batch, **kwargs):
            return [{**item, "context": item["hotjob_id"], "description": "岗位职责",
                     "detail_url": "https://jobs.example/" + item["hotjob_id"]} for item in batch]

        for choices in ([], [6, 7, 8, 9, 10]):
            with self.subTest(choices=choices), patch("openhaven.generic_apply.read_role_details",
                                                       side_effect=details) as read:
                task = Mock(role="计算机科学与技术")
                task.shortlist_roles.return_value = choices
                task.rank_roles.return_value = {"index": 6, "reason": "数字化交付"}
                selected, _ = _match_list_role(None, candidates, task, [], Mock())
                self.assertEqual(selected["hotjob_id"], "12")
                inspected = [item for call in read.call_args_list for item in call.args[1]]
                self.assertEqual(inspected[:10], candidates[6:16])
                self.assertCountEqual(inspected, candidates)
                task.rank_roles.assert_called_once()
                self.assertEqual(len(task.rank_roles.call_args.args[0]), len(candidates))

    def test_exact_vague_title_still_requires_detail_match(self) -> None:
        task = Mock(role="技术储备岗")
        task.rank_roles.side_effect = NoSuitableRole("专业要求不符")
        candidate = {"title": task.role, "context": "要求电气工程专业"}
        with patch("openhaven.generic_apply.read_role_details", return_value=[
            {**candidate, "description": candidate["context"], "detail_url": "https://jobs.example/1"}
        ]), self.assertRaisesRegex(NoSuitableRole, "专业要求不符"):
            _match_list_role(None, [candidate], task, [], Mock())
        task.rank_roles.assert_called_once()

    def test_missing_details_still_rank_but_unsafe_links_are_excluded(self) -> None:
        task = Mock(role="计算机科学与技术")
        task.rank_roles.return_value = {"index": 0, "reason": "相对匹配"}
        candidates = [{"title": "财务专员", "context": "外站"}, {"title": "系统工程师", "context": "信息部"}]
        with patch("openhaven.generic_apply.read_role_details", return_value=[
            {**candidates[0], "unsafe_detail": True}, {**candidates[1], "detail_error": "详情未加载"},
        ]):
            item, _ = _match_list_role(None, candidates, task, [], Mock())
        task.rank_roles.assert_called_once_with([candidates[1]])
        self.assertEqual(item["title"], "系统工程师")

    def test_specific_and_broad_roles_are_matched_before_opening_form(self) -> None:
        class StopAfterClick(Exception):
            pass

        class Empty:
            def count(self):
                return 0

        class Page:
            url = "https://jobs.example/apply"

            def is_closed(self):
                return False

            def locator(self, selector):
                return Empty()

            def get_by_label(self, name):
                return Empty()

            def goto(self, url, **kwargs):
                self.url = url

        class Browser:
            def __init__(self):
                self.pages = [Page()]

            def new_page(self):
                return self.pages[0]

            def close(self):
                pass

        class Context:
            def __enter__(self):
                return types.SimpleNamespace(chromium=types.SimpleNamespace(
                    launch_persistent_context=lambda *args, **kwargs: Browser()))

            def __exit__(self, *args):
                pass

        fake = types.ModuleType("playwright.sync_api")
        fake.sync_playwright = Context
        job = Job("rec1", "示例公司", "计算机软件类", "https://jobs.example/apply", None, "", "", (), ())
        cases = (
            ("计算机软件类", [], None, True, False),
            ("计算机科学与技术", [], None, True, False),
            ("计算机科学与技术", [], ModelError, True, False),
            ("计算机科学与技术", [], ValueError, True, False),
            ("计算机科学与技术", [], NoSuitableRole, True, False),
            ("计算机科学与技术", [], None, False, False),
            ("计算机科学与技术", ["软件研发工程师"], None, True, False),
            ("计算机软件类", ["软件研发工程师", "算法工程师"], None, True, True),
            ("软件研发工程师", [], None, True, False),
        )
        for requested, saved_candidates, rank_fails, full_details, verified in cases:
            with self.subTest(requested=requested, cached=saved_candidates, rank_fails=rank_fails, full_details=full_details):
                clicked, ranked, saved_roles, entry_clicked, paused, shortlisted, inspected = [], [], [], [], [], [], []
                candidate = {"title": "软件研发工程师", "context": "负责智能体平台开发",
                             "locator": types.SimpleNamespace(click=lambda: clicked.append(True))}
                other = {"title": "财务专员", "context": "财务管理"}
                alternative = {"title": "系统测试工程师", "context": "软件测试"}

                def check():
                    if clicked and not verified:
                        raise StopAfterClick

                def open_entry():
                    entry_clicked.append(True)
                    raise StopAfterClick

                def pause(message, **kwargs):
                    paused.append(message)
                    raise StopAfterClick

                def rank(candidates):
                    ranked.extend(candidates)
                    if rank_fails:
                        raise rank_fails("系统安全岗要求中级软考证书，现有资料只列出计算机二级")
                    return {"index": 0, "title": "软件研发工程师", "reason": "方向相符"}

                def shortlist(titles):
                    shortlisted.extend(titles)
                    return [2, 0]

                def read_details(page, candidates, **kwargs):
                    inspected.extend(item["title"] for item in candidates)
                    return [{**item, "description": item["context"], "detail_url": page.url,
                             "context": "岗位职责：" + item["context"]}
                            if full_details or item is candidate else {**item, "detail_error": "详情未加载"}
                            for item in candidates]

                task = types.SimpleNamespace(
                    job=job, role=requested, opened_role="", pause=pause,
                    target_roles=saved_candidates,
                    check_cancelled=check, set_step=lambda *_: None, add_event=lambda *_: None,
                    rank_roles=rank, shortlist_roles=shortlist,
                    set_target_role=lambda title, description="": saved_roles.append((title, description)),
                )
                with tempfile.TemporaryDirectory() as folder, patch.dict(
                    sys.modules, {"playwright": types.ModuleType("playwright"), "playwright.sync_api": fake}
                ), patch("openhaven.generic_apply._opened_role", return_value=""), patch(
                    "openhaven.generic_apply.visible_role_candidates", return_value=[candidate, other, alternative]
                ), patch("openhaven.generic_apply.read_role_details", side_effect=read_details
                ), patch("openhaven.generic_apply._role_visible", return_value=False), patch(
                    "openhaven.generic_apply._entry", side_effect=lambda *args, **kwargs:
                    types.SimpleNamespace(click=open_entry) if verified else None
                ), patch("openhaven.generic_apply.click_role_candidate",
                         side_effect=lambda *_: clicked.append(True) or verified):
                    unsuitable = rank_fails is NoSuitableRole
                    with self.assertRaises(NoSuitableRole if unsuitable else StopAfterClick) as outcome:
                        run_generic(task, {}, JsonStateStore(Path(folder) / "state.json"), Path(folder) / "browser")
                    if unsuitable:
                        self.assertIn("中级软考证书", str(outcome.exception))
                self.assertEqual(clicked, [] if rank_fails else [True])
                self.assertEqual(shortlisted, [])
                self.assertEqual(inspected, [candidate["title"], other["title"], alternative["title"]])
                self.assertEqual([item["title"] for item in ranked], inspected)
                self.assertEqual(ranked[0]["context"], "岗位职责：负责智能体平台开发")
                if not full_details:
                    self.assertEqual(ranked[1]["context"], other["context"])
                self.assertEqual(saved_roles, [] if rank_fails else [("软件研发工程师", "负责智能体平台开发")])
                self.assertEqual(entry_clicked, [True] if verified else [])
                self.assertEqual(len(paused), int(bool(rank_fails) and not unsuitable))

    def test_confirms_tupu_saved_draft_prompt(self) -> None:
        class Page:
            url = "https://careersite.tupu360.com/iscas/resume/applicationView"
            script = ""

            def evaluate(self, script):
                self.script = script
                return True

        page = Page()
        self.assertTrue(_restore_tupu_draft(page))
        self.assertIn("是否需要恢复草稿数据", page.script)
        self.assertIn("buttons[0].click()", page.script)

    def test_submits_browser_filled_login(self) -> None:
        class Field:
            def __init__(self, value=""):
                self.value = value
                self.clicked = False

            def count(self):
                return 1

            def is_visible(self):
                return True

            def is_enabled(self):
                return True

            def input_value(self):
                return self.value

            def click(self):
                self.clicked = True

            def press(self, key):
                pass

        class Page:
            def __init__(self, email, password):
                self.url = "https://careersite.tupu360.com/iscas/login/showLoginForm"
                self.email = Field(email)
                self.password = Field(password)
                self.submit = Field()

            def get_by_placeholder(self, value, **kwargs):
                return self.email if "邮箱" in value else self.password

            def get_by_role(self, role, **kwargs):
                return self.submit

            def locator(self, selector):
                class Empty:
                    def count(self):
                        return 0
                return Empty()

            def wait_for_url(self, predicate, **kwargs):
                self.url = "https://careersite.tupu360.com/iscas/resume/applicationView"
                assert predicate(self.url)

        page = Page("person@example.com", "saved-password")
        self.assertTrue(_try_saved_login(page))
        self.assertTrue(page.submit.clicked)
        blank_page = Page("", "")
        self.assertFalse(_try_saved_login(blank_page))
        self.assertFalse(blank_page.submit.clicked)
        suggested_page = Page("", "")
        def choose_saved_login(key):
            if key == "Enter":
                suggested_page.email.value = "person@example.com"
                suggested_page.password.value = "saved-password"
        suggested_page.email.press = choose_saved_login
        self.assertTrue(_try_saved_login(suggested_page))
        self.assertTrue(suggested_page.submit.clicked)

    def test_generic_form_cannot_submit_without_a_verified_pdf(self) -> None:
        events = []
        confirm_success = True
        requires_upload = True
        opened_role = ""

        class Locator:
            def __init__(self, kind, page):
                self.kind, self.page = kind, page

            def count(self):
                if self.kind == "upload" and not requires_upload:
                    return 0
                return 1 if self.kind in {"role", "upload", "button", "success"} else 0

            def nth(self, index):
                return self

            @property
            def first(self):
                return self

            def is_visible(self):
                return True

            def is_enabled(self):
                return True

            def inner_text(self):
                return "投递成功" if self.page.submitted else "工程师"

            def set_input_files(self, value):
                events.append(("upload", value))

            def click(self):
                events.append(("submit",))
                self.page.submitted = confirm_success

            def wait_for(self, **kwargs):
                if not confirm_success:
                    raise TimeoutError

        class Page:
            url = "https://jobs.example/apply"
            submitted = False

            def is_closed(self):
                return False

            def evaluate(self, script):
                if "roles.add(input.value.trim())" in script:
                    return opened_role
                return []

            def goto(self, url, **kwargs):
                self.url = url

            def locator(self, selector):
                return Locator({"body": "body", "input[type=file]": "upload"}.get(selector, "none"), self)

            def get_by_text(self, text, **kwargs):
                return Locator("role" if kwargs.get("exact") else "success", self)

            def get_by_role(self, kind, **kwargs):
                if kwargs.get("name") and "报名入口" in kwargs["name"].pattern:
                    return Locator("none", self)
                return Locator("button" if kind == "button" else "none", self)

            def get_by_label(self, pattern):
                return Locator("none", self)

            def get_by_placeholder(self, pattern):
                return Locator("none", self)

        class Browser:
            def __init__(self):
                self.pages = []
                if opened_role:
                    page = Page()
                    page.url = "https://jobs.example/resume/applicationView?positionId=one"
                    self.pages.append(page)

            def new_page(self):
                if opened_role:
                    raise AssertionError("应复用已打开的网申表单")
                page = Page()
                self.pages.append(page)
                self.pages.append(types.SimpleNamespace(url="about:blank", is_closed=lambda: False))
                return page

            def close(self):
                pass

        class Context:
            def __enter__(self):
                return types.SimpleNamespace(chromium=types.SimpleNamespace(
                    launch_persistent_context=lambda *args, **kwargs: Browser()))

            def __exit__(self, *args):
                pass

        fake = types.ModuleType("playwright.sync_api")
        fake.sync_playwright = Context
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  None, "", "", (), ())
        task = types.SimpleNamespace(job=job, role="工程师", check_cancelled=lambda: None,
                                     pause=lambda message: events.append(("pause", message)))
        for requires_upload, confirm_success, opened_role in (
            (True, True, ""), (True, False, ""), (False, True, ""),
            (False, True, "AI智能体设计与开发工程师"),
        ):
            events.clear()
            with tempfile.TemporaryDirectory() as directory:
                state = JsonStateStore(Path(directory) / "state.json")
                with patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"),
                                              "playwright.sync_api": fake}):
                    result = run_generic(task, {}, state, Path(directory) / "browser")
                self.assertEqual(result["status"], "failed")
                self.assertIn("已通过检查的简历", result["detail"])
                self.assertFalse(state.list_applications())
                self.assertEqual(events, [])

    def test_blank_tab_is_ignored_but_http_page_is_not(self) -> None:
        app = types.SimpleNamespace(url="https://jobs.example/apply", is_closed=lambda: False)
        blank = types.SimpleNamespace(url="about:blank", is_closed=lambda: False)
        http = types.SimpleNamespace(url="http://jobs.example/apply", is_closed=lambda: False)
        browser = types.SimpleNamespace(pages=[app, blank])
        self.assertIs(_active_page(browser, app), app)
        browser.pages.append(http)
        self.assertIs(_active_page(browser, app), http)

    def test_loaded_application_form_wins_over_later_login_tab(self) -> None:
        form = types.SimpleNamespace(
            url="https://careersite.tupu360.com/iscas/resume/applicationView?positionId=one",
            is_closed=lambda: False,
            locator=lambda selector: types.SimpleNamespace(count=lambda: 1),
        )
        login = types.SimpleNamespace(
            url="https://careersite.tupu360.com/iscas/login/showLoginForm",
            is_closed=lambda: False,
        )
        self.assertIs(_active_page(types.SimpleNamespace(pages=[form, login]), login), form)

    def test_recent_form_visit_uses_same_host_and_recent_visit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            history = profile / "Default" / "History"
            history.parent.mkdir()
            with closing(sqlite3.connect(history)) as connection:
                connection.execute("CREATE TABLE urls (url TEXT, last_visit_time INTEGER)")
                now = int((time.time() + 11644473600) * 1_000_000)
                connection.executemany("INSERT INTO urls VALUES (?, ?)", [
                    ("https://other.example/resume/applicationView?positionId=wrong", now),
                    ("https://jobs.example/resume/applicationView?positionId=right", now - 1),
                    ("https://jobs.example/resume/applicationView?positionId=old", now - 2 * 86400 * 1_000_000),
                ])
                connection.commit()
            self.assertEqual(_recent_form_visit(profile, "jobs.example"),
                             ("https://jobs.example/resume/applicationView?positionId=right", now - 1))

    def test_opened_role_uses_unique_visible_form_title(self) -> None:
        class Page:
            url = "https://jobs.example/resume/applicationView?positionId=one"

            def evaluate(self, script):
                return ""

            def locator(self, selector):
                return self

            def inner_text(self):
                return "校招职位\nAI智能体设计与开发工程师\n应聘信息\n基本信息"

        self.assertEqual(_opened_role(Page()), "AI智能体设计与开发工程师")


if __name__ == "__main__":
    unittest.main()
