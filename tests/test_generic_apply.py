import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.generic_apply import _active_page, run_generic  # noqa: E402
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class GenericApplyTests(unittest.TestCase):
    def test_pauses_for_upload_and_records_only_confirmed_submission(self) -> None:
        events = []
        confirm_success = True
        requires_upload = True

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

            def new_page(self):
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
        for requires_upload, confirm_success in ((True, True), (True, False), (False, True)):
            events.clear()
            with tempfile.TemporaryDirectory() as directory:
                state = JsonStateStore(Path(directory) / "state.json")
                with patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"),
                                              "playwright.sync_api": fake}):
                    result = run_generic(task, {}, state, Path(directory) / "browser")
                self.assertEqual(result["status"], "submitted" if confirm_success else "unverified")
                self.assertEqual(len(state.list_applications()), 1 if confirm_success else 0)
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


if __name__ == "__main__":
    unittest.main()
