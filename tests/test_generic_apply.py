import sys
import tempfile
import sqlite3
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.generic_apply import _active_page, _opened_role, _recent_form_visit, _restore_tupu_draft, _try_saved_login, run_generic  # noqa: E402
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class GenericApplyTests(unittest.TestCase):
    def test_broad_category_selects_grounded_role_before_form(self) -> None:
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

        clicked = []
        checks = []
        candidate = {"title": "软件研发工程师", "context": "负责智能体平台开发",
                     "locator": types.SimpleNamespace(click=lambda: clicked.append(True))}
        fake = types.ModuleType("playwright.sync_api")
        fake.sync_playwright = Context
        job = Job("rec1", "示例公司", "计算机软件类", "https://jobs.example/apply", None, "", "", (), ())

        def check():
            checks.append(True)
            if len(checks) > 1:
                raise StopAfterClick

        task = types.SimpleNamespace(
            job=job, role="计算机软件类", opened_role="", check_cancelled=check,
            set_step=lambda *_: None, add_event=lambda *_: None,
            rank_roles=lambda candidates: {"index": 0, "title": "软件研发工程师",
                                           "reason": "方向相符", "job_evidence": "智能体平台开发",
                                           "profile_evidence": "智能体平台开发"},
        )
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            sys.modules, {"playwright": types.ModuleType("playwright"), "playwright.sync_api": fake}
        ), patch("openhaven.generic_apply._opened_role", return_value=""), patch(
            "openhaven.generic_apply.visible_role_candidates", return_value=[candidate]
        ):
            with self.assertRaises(StopAfterClick):
                run_generic(task, {}, JsonStateStore(Path(folder) / "state.json"), Path(folder) / "browser")
        self.assertEqual(clicked, [True])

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

    def test_pauses_for_upload_and_records_only_confirmed_submission(self) -> None:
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
                self.assertEqual(result["status"], "submitted" if confirm_success else "unverified")
                self.assertEqual(len(state.list_applications()), 1 if confirm_success else 0)
                if opened_role:
                    self.assertEqual(state.list_applications()[0].role, opened_role)
                    self.assertEqual(state.list_applications()[0].application_id, "rec123:工程师")
                self.assertEqual([item[0] for item in events],
                                 ["pause", "submit"] if requires_upload else ["submit"])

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
