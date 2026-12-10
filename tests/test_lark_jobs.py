import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.job_apply import SiteConfig, apply_job  # noqa: E402
from openhaven.lark_jobs import Job, LarkJobs  # noqa: E402
from openhaven.storage import ApplicationRecord, JsonStateStore  # noqa: E402


class LarkJobTests(unittest.TestCase):
    def test_get_jobs_reads_multiple_record_ids(self) -> None:
        calls = []

        def fake_run(command, *args):
            calls.append((command, args))
            if command == "+url-resolve":
                return {"ok": True, "data": {"base_token": "base123", "table_id": "tbl123"}}
            return {"ok": True, "data": {
                "fields": ["公司名称", "招聘岗位"],
                "data": [["公司甲", "工程师"], ["公司乙", "设计师"]],
                "record_id_list": ["rec_a", "rec_b"],
            }}

        with patch.object(LarkJobs, "_run", side_effect=fake_run):
            jobs = LarkJobs("https://example.feishu.cn/base/base123?table=tbl123").get_jobs(["rec_a", "rec_b"])

        self.assertEqual([job.company for job in jobs], ["公司甲", "公司乙"])
        args = calls[1][1]
        self.assertEqual([args[index + 1] for index, value in enumerate(args) if value == "--record-id"], ["rec_a", "rec_b"])

    def test_resolves_view_and_reads_projected_records(self) -> None:
        calls = []

        def fake_run(command, *args):
            calls.append((command, args))
            if command == "+url-resolve":
                return {"ok": True, "data": {
                    "base_token": "base123", "table_id": "tbl123", "view_id": "vew123"
                }}
            return {"ok": True, "data": {
                "fields": ["公司名称", "招聘岗位", "投递链接", "届次"],
                "data": [["示例公司", "工程师", "[申请](https://jobs.example/apply)", ["2027届"]]],
                "record_id_list": ["rec123"],
                "has_more": True,
            }}

        with patch.object(LarkJobs, "_run", side_effect=fake_run):
            source = LarkJobs("https://example.feishu.cn/base/base123?table=tbl123&view=vew123")
            jobs, has_more = source.list_jobs(limit=1, offset=7)

        self.assertEqual(jobs[0].application_url, "https://jobs.example/apply")
        self.assertEqual(jobs[0].cohorts, ("2027届",))
        self.assertTrue(has_more)
        self.assertIn("vew123", calls[1][1])
        self.assertIn("公司名称", calls[1][1])
        self.assertEqual(calls[1][1][calls[1][1].index("--offset") + 1], "7")

    def test_combines_view_company_role_and_major_filters(self) -> None:
        calls = []

        def fake_run(command, *args):
            calls.append((command, args))
            if command == "+url-resolve":
                return {"ok": True, "data": {
                    "base_token": "base123", "table_id": "tbl123", "view_id": "vew123"
                }}
            if command == "+view-get-filter":
                return {"ok": True, "data": {"filter": {
                    "logic": "and", "conditions": [["企业性质", "intersects", ["央国企", "事业单位"]]]
                }}}
            return {"ok": True, "data": {
                "fields": ["公司名称", "招聘岗位", "专业要求"],
                "data": [["示例公司", "算法工程师", "计算机"]],
                "record_id_list": ["rec123"], "has_more": False,
            }}

        with patch.object(LarkJobs, "_run", side_effect=fake_run):
            jobs, _ = LarkJobs("https://example.feishu.cn/base/base123?table=tbl123&view=vew123").list_jobs(
                keyword="示例", role_keyword="算法", major_keyword="计算机"
            )
        self.assertEqual(jobs[0].major_requirement, "计算机")
        self.assertEqual(calls[-1][0], "+record-list")
        args = calls[-1][1]
        filters = json.loads(args[args.index("--filter-json") + 1])
        self.assertEqual(filters["conditions"], [
            ["企业性质", "intersects", ["央国企", "事业单位"]],
            ["公司名称", "intersects", "示例"],
            ["招聘岗位", "intersects", "算法"],
            ["专业要求", "intersects", "计算机"],
        ])
        self.assertIn("vew123", args)

    def test_rejects_wrong_site(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://other.example/apply",
                  None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "input[type=file]", {"#name": "name"},
                          "button[type=submit]", ".success", job_specific_link=True)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "域名不在站点配置"):
                apply_job(job, "工程师", {"name": "张三"}, site,
                          JsonStateStore(Path(directory) / "state.json"),
                          Path(directory) / "browser")

    def test_skips_already_submitted_record(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "input[type=file]", {"#name": "name"},
                          "button[type=submit]", ".success", job_specific_link=True)
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            state.upsert_application(ApplicationRecord(
                "rec123:工程师", "示例公司", "工程师", None, "2026-12-08", None, "", "已投递"
            ))
            result = apply_job(job, "工程师", {"name": "张三"}, site,
                               state, Path(directory) / "browser")
            self.assertEqual(result["status"], "already_submitted")

    def test_site_config_requires_success_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "site.json"
            path.write_text(json.dumps({
                "hosts": ["jobs.example"], "fields": {"#role": "role"},
                "file_selector": "input[type=file]", "submit_selector": "button"
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "成功提示"):
                SiteConfig.from_file(path)

    def test_site_config_allows_no_upload_selector(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "site.json"
            path.write_text(json.dumps({
                "hosts": ["jobs.example"], "fields": {"#role": "role"},
                "submit_selector": "button", "success_selector": ".success",
            }), encoding="utf-8")
            self.assertEqual(SiteConfig.from_file(path).file_selector, "")

    def test_records_submission_only_after_success_marker(self) -> None:
        events = []

        class Element:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def fill(self, value):
                events.append(("fill", self.selector, value))

            def set_input_files(self, value):
                events.append(("upload", self.selector, value))

            def click(self):
                events.append(("click", self.selector))

            def is_visible(self):
                return False

            def wait_for(self, **kwargs):
                if kwargs.get("state") == "visible":
                    events.append(("success", self.selector))

        class Page:
            url = "https://jobs.example/apply"

            def goto(self, url, **kwargs):
                self.url = url

            def locator(self, selector):
                return Element(selector)

        class Browser:
            pages = [Page()]

            def close(self):
                pass

        class Playwright:
            chromium = types.SimpleNamespace(
                launch_persistent_context=lambda *args, **kwargs: Browser()
            )

        class Context:
            def __enter__(self):
                return Playwright()

            def __exit__(self, *args):
                pass

        fake_module = types.ModuleType("playwright.sync_api")
        fake_module.sync_playwright = Context
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "input[type=file]", {"#role": "role"},
                          "button[type=submit]", ".success")
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            with patch.dict(sys.modules, {
                "playwright": types.ModuleType("playwright"),
                "playwright.sync_api": fake_module,
            }):
                result = apply_job(job, "工程师", {}, site, state,
                                   Path(directory) / "browser",
                                   pause_for_upload=lambda message: events.append(("pause", message)))
            self.assertEqual(result["status"], "submitted")
            self.assertEqual(state.list_applications()[0].status, "已投递")
        self.assertEqual([event[0] for event in events],
                         ["fill", "pause", "click", "success"])


if __name__ == "__main__":
    unittest.main()
