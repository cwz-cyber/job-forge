import base64
import hashlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.job_apply import SiteConfig, _select_configured_role, apply_job  # noqa: E402
from openhaven.lark_jobs import Job, LarkJobs, application_entry, same_http_origin  # noqa: E402
from openhaven.resume_check import REQUIRED_CHECKS  # noqa: E402
from openhaven.resume_upload import attach_reviewed_resume  # noqa: E402
from openhaven.role_selection import NoSuitableRole  # noqa: E402
from openhaven.storage import ApplicationRecord, JsonStateStore  # noqa: E402


class LarkJobTests(unittest.TestCase):
    def test_http_application_is_scoped_to_the_listed_host_and_port(self) -> None:
        url = "http://jobs.example:8090/jtzp_web/login"
        self.assertEqual(application_entry(url), url)
        self.assertTrue(same_http_origin("http://jobs.example:8090/apply", url))
        for other in ("http://jobs.example/apply", "http://jobs.example:8080/apply",
                      "http://other.example:8090/apply", "https://jobs.example:8090/apply"):
            self.assertFalse(same_http_origin(url, other))
        for invalid in ("file:///tmp/job", "http://localhost:8090", "http://127.0.0.1:8090",
                        "http://192.168.1.1", "http://jobs.example:bad", "http://user@jobs.example"):
            self.assertIsNone(application_entry(invalid))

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

    def test_pending_result_is_reconciled_without_another_upload_or_click(self) -> None:
        job = Job("rec", "公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "#file", {}, "#submit", "#ok", job_specific_link=True)
        with tempfile.TemporaryDirectory() as directory, patch("playwright.sync_api.sync_playwright") as start:
            state = JsonStateStore(Path(directory) / "state.json")
            state.begin_submission(ApplicationRecord.submission(job, job.roles, job.roles))
            page = Mock(url=job.application_url)
            start.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value.pages = [page]
            prepare = Mock()
            for visible, expected in ((False, "unverified"), (True, "submitted"), (True, "already_submitted")):
                page.locator.return_value.is_visible.return_value = visible
                result = apply_job(job, job.roles, {}, site, state, directory, prepare_resume=prepare)
                self.assertEqual(result["status"], expected)
            prepare.assert_not_called()
            page.locator.return_value.click.assert_not_called()

    def test_records_submission_only_after_success_marker(self) -> None:
        events = []

        class Element:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def fill(self, value):
                events.append(("fill", self.selector, value))

            def input_value(self):
                return "工程师"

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

    def test_configured_options_rank_all_instead_of_clicking_exact_title(self):
        selector = Mock()
        selector.count.return_value = 1
        selector.evaluate.return_value = "DIV"
        options = [Mock(), Mock()]
        for item, title in zip(options, ["工程师", "数据分析师"]):
            item.inner_text.return_value = title
        selector.locator.return_value.count.return_value = len(options)
        selector.locator.return_value.nth.side_effect = options.__getitem__
        selector.get_by_text.return_value.count.return_value = 1
        rank = Mock(return_value={"index": 1})
        self.assertEqual(_select_configured_role(selector, "工程师", [], rank, None), "数据分析师")
        self.assertEqual(len(rank.call_args.args[0]), 2)
        selector.get_by_text.return_value.click.assert_not_called()
        options[1].click.assert_called_once()

    def test_fixed_role_hard_conflict_stops_before_fill(self):
        job = Job("r1", "示例", "工程师", "https://jobs.example/apply", None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "#resume", {"#role": "role"}, "#submit", ".success",
                          job_description_selector="#jd")
        with tempfile.TemporaryDirectory() as folder, patch("playwright.sync_api.sync_playwright") as start:
            page = Mock(url=job.application_url)
            page.locator.return_value.all_inner_texts.return_value = ["仅限博士"]
            start.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value.pages = [page]
            rank = Mock(side_effect=NoSuitableRole("仅限博士"))
            with self.assertRaises(NoSuitableRole):
                apply_job(job, job.roles, {}, site, JsonStateStore(Path(folder) / "state.json"), folder, rank_roles=rank)
            rank.assert_called_once_with([{"title": "工程师", "context": "仅限博士"}])
            page.locator.return_value.fill.assert_not_called()
            page.locator.return_value.click.assert_not_called()

    def test_configured_role_is_verified_before_upload_and_submit(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "#resume", {}, "#submit", ".success", role_selector="#role")
        for stage in ("prepare", "convert", "upload", "unchanged"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory, \
                 patch("playwright.sync_api.sync_playwright") as start, \
                 patch("openhaven.job_apply._select_configured_role", return_value="后端工程师"), \
                 patch("openhaven.resume_upload.reviewed_resume_file") as convert:
                state = JsonStateStore(Path(directory) / "state.json")
                page = Mock(url=job.application_url)
                page.is_closed.return_value = False
                start.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value.pages = [page]
                fields = {key: Mock() for key in ("#role", "#resume", "#submit", ".success")}
                page.locator.side_effect = fields.__getitem__
                for field in fields.values():
                    field.count.return_value = 1
                fields[".success"].is_visible.return_value = False
                fields["#role"].evaluate.return_value = "role-1"
                upload = fields["#resume"]
                upload.get_attribute.return_value = ".pdf"
                upload.evaluate.return_value = hashlib.sha256(b"pdf").hexdigest()

                def change(when):
                    if stage == when:
                        fields["#role"].evaluate.return_value = "role-2"
                    return {"name": "简历.pdf", "buffer": b"pdf"}

                convert.side_effect = lambda *args: change("convert")
                upload.set_input_files.side_effect = lambda *args, **kwargs: change("upload")

                def apply():
                    return apply_job(job, "工程师", {}, site, state, Path(directory) / "browser",
                                     prepare_resume=lambda *args, **kwargs: change("prepare"))

                if stage == "unchanged":
                    self.assertEqual(apply()["status"], "submitted")
                    self.assertEqual(state.list_applications()[0].application_id, "rec123:后端工程师")
                    fields["#submit"].click.assert_called_once()
                else:
                    with self.assertRaisesRegex(ValueError, "岗位已变化"):
                        apply()
                    self.assertEqual(upload.set_input_files.called, stage == "upload")
                    fields["#submit"].click.assert_not_called()
                    self.assertEqual(state.list_applications(), [])

    def test_async_upload_requires_stable_attachment_identity(self) -> None:
        page = Mock(url="https://jobs.example/apply")
        page.is_closed.return_value = False
        field, items = Mock(), Mock()
        field.count.return_value = 1
        field.get_attribute.return_value = ".pdf"
        items.count.return_value = 0
        field.set_input_files.side_effect = lambda *args, **kwargs: setattr(items.count, "return_value", 1)
        marker = items.filter.return_value
        with patch("openhaven.resume_upload.reviewed_resume_file", return_value={"name": "简历.pdf", "buffer": b"pdf"}):
            marker.evaluate.return_value = []
            with self.assertRaisesRegex(ValueError, "附件标识"):
                attach_reviewed_resume(page, field, {}, "工程师", uploaded_items=items)
            items.count.return_value = 0
            marker.evaluate.return_value = items.evaluate.return_value = ["data-file-id=new"]
            verify = attach_reviewed_resume(page, field, {}, "工程师", uploaded_items=items)
            verify()
            items.evaluate.return_value = ["data-file-id=old"]
            with self.assertRaisesRegex(ValueError, "无法确认招聘网站使用"):
                verify()

    def test_configured_site_uploads_reviewed_resume_and_rechecks_the_file_before_submit(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
        site = SiteConfig(("jobs.example",), "#resume", {"#role": "role"}, "#submit", ".success",
                          job_description_selector="#jd")
        pdf = b"%PDF-verified"
        resume = {"name": "张三", "role": "工程师", "sections": [], "pdf_base64": base64.b64encode(pdf).decode(),
                  "quality_check": {"status": "pass", "checks": {key: {"status": "pass"} for key in REQUIRED_CHECKS}}}
        digest = hashlib.sha256(pdf).hexdigest()
        for submitted_file in (digest, "changed"):
            with self.subTest(submitted_file=submitted_file), tempfile.TemporaryDirectory() as directory:
                state = JsonStateStore(Path(directory) / "state.json")
                page = Mock(url=job.application_url)
                page.is_closed.return_value = False
                fields = {selector: Mock() for selector in ("#resume", "#role", "#submit", ".success", "#jd")}
                page.locator.side_effect = fields.__getitem__
                for field in fields.values():
                    field.count.return_value = 1
                fields["#jd"].all_inner_texts.return_value = ["熟悉 Go 开发"]
                fields["#role"].input_value.return_value = "工程师"
                fields["#resume"].get_attribute.return_value = ".pdf"
                fields["#resume"].evaluate.side_effect = [digest, submitted_file]
                fields[".success"].is_visible.return_value = False
                prepare = Mock(return_value=resume)

                def apply():
                    return apply_job(job, "工程师", {}, site, state, Path(directory) / "browser", prepare_resume=prepare)

                with patch("playwright.sync_api.sync_playwright") as start:
                    playwright = start.return_value.__enter__.return_value
                    playwright.chromium.launch_persistent_context.return_value.pages = [page]
                    if submitted_file == digest:
                        self.assertEqual(apply()["status"], "submitted")
                        fields["#submit"].click.assert_called_once()
                        self.assertEqual(len(state.list_applications()), 1)
                    else:
                        with self.assertRaisesRegex(ValueError, "无法确认招聘网站使用"):
                            apply()
                        fields["#submit"].click.assert_not_called()
                        self.assertEqual(state.list_applications(), [])
                prepare.assert_called_once_with("工程师", "熟悉 Go 开发", playwright=playwright)
                self.assertEqual(fields["#resume"].set_input_files.call_args.args[0]["buffer"], pdf)


if __name__ == "__main__":
    unittest.main()
