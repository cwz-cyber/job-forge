import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.storage import JsonStateStore  # noqa: E402
from openhaven.llm import ModelError, ScriptedLLM  # noqa: E402
from openhaven.wechat_articles import (  # noqa: E402
    ArticleCancelled, ArticleReadTaskManager, application_page_url, article_url, parse_application_flow,
    read_article, recognize_image_text, web_fetch_application_page, web_fetch_article,
)


class WechatArticleTests(unittest.TestCase):
    def _timeout_reader(self):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        article = MagicMock()
        article.count.return_value = 1
        article.is_visible.return_value = False
        article.inner_text.return_value = "招聘公告正文"
        article.locator.return_value.evaluate_all.return_value = []
        page = MagicMock()
        page.url = "https://mp.weixin.qq.com/s/example"
        page.goto.side_effect = PlaywrightTimeoutError("页面加载超时")
        nodes = {"#js_content": article, "body": MagicMock(), "#activity-name": MagicMock()}
        nodes["body"].inner_text.return_value = ""
        nodes["#activity-name"].count.return_value = 0
        page.locator.side_effect = nodes.__getitem__
        page.title.return_value = "招聘公告"
        browser = MagicMock()
        browser.pages = [page]
        browser.new_page.return_value = page
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = browser
        context = MagicMock()
        context.__enter__.return_value = playwright
        task = MagicMock(url=page.url)
        def show_article(message, **kwargs):
            article.is_visible.return_value = True

        task.pause.side_effect = show_article
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("playwright.sync_api.sync_playwright", return_value=context))
        return task, page, article, Path(directory) / "browser"

    def test_wechat_navigation_retries_after_timeout(self) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        task, page, article, profile = self._timeout_reader()
        page.goto.side_effect = [PlaywrightTimeoutError("超时"), None]
        article.is_visible.side_effect = [False, False, True]
        result = read_article(task, profile)
        self.assertEqual(result["content"], "招聘公告正文")
        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(page.wait_for_timeout.call_count, 10)
        self.assertIn("1/2", task.update.call_args.args[1])
        task.pause.assert_not_called()

    def test_wechat_late_content_skips_reload(self) -> None:
        task, page, article, profile = self._timeout_reader()
        article.is_visible.side_effect = [False, True, True]
        self.assertEqual(read_article(task, profile)["content"], "招聘公告正文")
        page.goto.assert_called_once()
        task.pause.assert_not_called()

    def test_wechat_navigation_pauses_after_retries(self) -> None:
        task, page, _, profile = self._timeout_reader()
        self.assertEqual(read_article(task, profile)["content"], "招聘公告正文")
        self.assertEqual(page.goto.call_count, 3)
        self.assertEqual(task.update.call_count, 2)
        task.pause.assert_called_once()
        self.assertIn("多次加载超时", task.pause.call_args.args[0])

    def test_wechat_timeout_on_verification_does_not_reload(self) -> None:
        task, page, _, profile = self._timeout_reader()
        page.locator("body").inner_text.return_value = "环境异常，请完成验证"
        read_article(task, profile)
        task.pause.assert_called_once()
        self.assertIn("扫码或页面验证", task.pause.call_args.args[0])
        page.goto.assert_called_once()
        page.wait_for_timeout.assert_not_called()

    def test_wechat_can_cancel_during_retry_delay(self) -> None:
        task, page, _, profile = self._timeout_reader()

        def cancel(ms):
            task.check_cancelled.side_effect = ArticleCancelled

        page.wait_for_timeout.side_effect = cancel
        with self.assertRaises(ArticleCancelled):
            read_article(task, profile)
        page.goto.assert_called_once()
        task.pause.assert_not_called()

    def test_application_page_timeout_does_not_retry(self) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        task, page, _, profile = self._timeout_reader()
        task.url = "https://jobs.example/apply"
        with self.assertRaises(PlaywrightTimeoutError):
            read_article(task, profile)
        page.goto.assert_called_once()
        task.pause.assert_not_called()

    def test_visible_application_reader_waits_for_login(self) -> None:
        body = MagicMock()
        body.inner_text.side_effect = ["请扫码登录", "请扫码登录", "招聘岗位：工程师。请填写报名表。", "招聘岗位：工程师。请填写报名表。"]
        links = MagicMock()
        links.evaluate_all.return_value = []
        images = MagicMock()
        images.evaluate_all.return_value = []
        body.locator.side_effect = lambda selector: links if selector == "a[href]" else images
        password = MagicMock()
        password.count.return_value = 0
        page = MagicMock()
        page.url = "https://jobs.example/apply"
        page.title.return_value = "岗位报名"
        page.locator.side_effect = lambda selector: body if selector == "body" else password
        browser = MagicMock()
        browser.pages = [page]
        browser.new_page.return_value = page
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = browser
        context = MagicMock()
        context.__enter__.return_value = playwright
        messages = []
        task = type("Task", (), {
            "url": page.url,
            "check_cancelled": lambda self: None,
            "pause": lambda self, message, resume_when: messages.append((message, resume_when(), resume_when())),
        })()
        with tempfile.TemporaryDirectory() as directory, \
                patch("playwright.sync_api.sync_playwright", return_value=context):
            result = read_article(task, Path(directory) / "browser")
        self.assertEqual(len(messages), 1)
        self.assertIn("登录或验证", messages[0][0])
        self.assertEqual(messages[0][1:], (False, True))
        self.assertIn("填写报名表", result["content"])

    def test_webfetch_extracts_article_and_detects_verification_redirect(self) -> None:
        url = "https://mp.weixin.qq.com/s/example"
        html = (
            '<h2 id="activity-name">招聘公告</h2><div id="js_content">'
            '<p>三、报名程序</p><p>网上报名。具体方式详见附件1。</p>'
            '<a href="https://jobs.example/apply">投递入口</a>'
            '<img data-src="https://img.example/qr.jpg" /></div>'
        ).encode()

        class Response:
            headers = {"Content-Type": "text/html; charset=utf-8"}

            def __init__(self, final_url):
                self.final_url = final_url

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def geturl(self):
                return self.final_url

            def read(self, limit):
                return html

        class Opener:
            final_url = url

            def open(self, request, timeout):
                return Response(self.final_url)

        opener = Opener()
        with patch("openhaven.wechat_articles.build_opener", return_value=opener):
            result = web_fetch_article(url)
            self.assertEqual(result["title"], "招聘公告")
            self.assertIn("具体方式详见附件1", result["content"])
            self.assertEqual(result["links"][0]["url"], "https://jobs.example/apply")
            self.assertEqual(result["images"], ["https://img.example/qr.jpg"])
            opener.final_url = "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha"
            self.assertIsNone(web_fetch_article(url))

    def test_flow_marks_attachment_as_unresolved(self) -> None:
        content = "9.有下列情形不得应聘。\n三、报名程序\n（一）网上报名。\n各单位报名时间及报名方式详见附件1。\n四、考试形式\n笔试和面试。"
        response = {
            "method": "网上报名", "method_evidence": "网上报名",
            "steps": [{"text": "查看附件1确认各单位报名方式", "evidence": "各单位报名时间及报名方式详见附件1。"}],
            "note": "附件1未读取，具体入口待确认。",
        }
        llm = ScriptedLLM([response])
        flow = parse_application_flow("招聘公告", content, [], ["https://img.example/qr.jpg"], llm)
        self.assertEqual(flow["method"], "网上报名")
        self.assertIn("附件", flow["note"])
        self.assertEqual(flow["parser"], "llm")
        self.assertIn("不得应聘", llm.prompts[0].user)
        with self.assertRaisesRegex(ModelError, "缺少原文依据"):
            parse_application_flow("招聘公告", content, [], [], ScriptedLLM([{
                **response, "steps": [{"text": "立即投递", "evidence": "不存在的投递按钮"}],
            }]))

    def test_ocr_line_break_does_not_invalidate_exact_evidence(self) -> None:
        evidence = "可在线投递简历（招聘官网常年有效）"
        flow = parse_application_flow(
            "招聘公告", "", [], ["https://mmbiz.qpic.cn/a/640"],
            ScriptedLLM([{
                "method": "网上报名", "method_evidence": evidence,
                "steps": [{"text": "在线投递简历", "evidence": evidence}], "note": "",
            }]), image_text="图片 1：\n可在线投递简历\n（招聘官网常年有效）",
        )
        self.assertEqual(flow["steps"][0]["evidence"], evidence)

    def test_only_wechat_article_links_are_accepted(self) -> None:
        self.assertEqual(
            article_url("https://mp.weixin.qq.com/s/example#section"),
            "https://mp.weixin.qq.com/s/example",
        )
        for url in ("https://example.com/s/x", "http://mp.weixin.qq.com/s/x",
                    "https://mp.weixin.qq.com.evil.test/s/x", "https://mp.weixin.qq.com/admin"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                article_url(url)

    def test_application_page_reads_job_link_and_rejects_private_urls(self) -> None:
        url = "https://jobs.example/apply"
        html = ("<title>招聘投递</title><main><h1>工程师岗位</h1>"
                "<p>请填写报名表并上传简历，确认后提交申请。请先核对个人基本信息和所选岗位，"
                "按页面要求填写教育经历、工作经历和联系方式，再上传符合要求的简历文件。"
                "提交前请检查所有必填项，提交后留意页面反馈和通知。</p>"
                "<a href='/register'>立即报名</a></main>").encode()

        class Response:
            headers = {"Content-Type": "text/html; charset=utf-8"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def geturl(self):
                return url

            def read(self, limit):
                return html

        with patch("openhaven.wechat_articles.build_opener") as opener:
            opener.return_value.open.return_value = Response()
            result = web_fetch_application_page(url)
        self.assertEqual(result["title"], "招聘投递")
        self.assertIn("上传简历", result["content"])
        self.assertEqual(result["links"][0], {"text": "岗位投递链接", "url": url})
        self.assertEqual(result["links"][1]["url"], "https://jobs.example/register")
        for unsafe in ("http://jobs.example/apply", "https://127.0.0.1/apply", "https://localhost/apply"):
            with self.subTest(url=unsafe), self.assertRaises(ValueError):
                application_page_url(unsafe)

    def test_application_qr_page_is_kept_even_when_text_is_short(self) -> None:
        url = "https://jobs.example/qr"

        class Response:
            headers = {"Content-Type": "text/html"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def geturl(self):
                return url

            def read(self, limit):
                return ("<title>二维码</title><p>请用微信扫描二维码打开页面</p>"
                        "<img src='https://jobs.example/qr.png'>").encode()

        with patch("openhaven.wechat_articles.build_opener") as opener:
            opener.return_value.open.return_value = Response()
            result = web_fetch_application_page(url)
        self.assertEqual(result["content"], "请用微信扫描二维码打开页面")
        self.assertEqual(result["images"], ["https://jobs.example/qr.png"])

    def test_application_qr_page_with_script_generated_image_uses_browser(self) -> None:
        url = "https://jobs.example/qr"

        class Response:
            headers = {"Content-Type": "text/html"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def geturl(self):
                return url

            def read(self, limit):
                return b'<title>QR</title><p>Scan with WeChat</p><img id="qrCodeImg" src="">'

        with patch("openhaven.wechat_articles.build_opener") as opener:
            opener.return_value.open.return_value = Response()
            self.assertIsNone(web_fetch_application_page(url))

    def test_paused_verification_continues_and_saves_article(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")

            def runner(task, profile):
                task.pause("请完成页面验证")
                return {"title": "招聘公告", "content": "岗位：工程师", "links": [], "images": []}

            manager = ArticleReadTaskManager(state, Path(directory) / "browser", runner)
            started = manager.start("https://mp.weixin.qq.com/s/example")
            task_id = started["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "waiting_user")
            manager.resume(task_id)
            for _ in range(100):
                if manager.get(task_id)["status"] == "completed":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["content"], "岗位：工程师")
            self.assertEqual(manager.get(task_id)["application_flow"]["parser"], "not_configured")
            self.assertEqual(state.load_article_task(task_id)["title"], "招聘公告")

    def test_model_parses_flow_after_article_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            llm = ScriptedLLM([{
                "method": "网上报名", "method_evidence": "网上报名",
                "steps": [{"text": "按公告要求网上报名", "evidence": "网上报名"}],
                "note": "",
            }])

            def runner(task, profile):
                return {"title": "招聘公告", "content": "网上报名", "links": [], "images": []}

            manager = ArticleReadTaskManager(state, Path(directory) / "browser", runner, llm)
            task_id = manager.start("https://mp.weixin.qq.com/s/example")["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "completed":
                    break
                time.sleep(0.01)
            result = manager.get(task_id)
            self.assertEqual(result["application_flow"]["parser"], "llm")
            self.assertEqual(result["application_flow"]["steps"][0]["text"], "按公告要求网上报名")
            self.assertEqual(len(llm.prompts), 1)

    def test_reader_keeps_page_when_model_evidence_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            llm = ScriptedLLM([{
                "method": "网上报名", "method_evidence": "不存在的原文",
                "steps": [], "note": "",
            }])
            manager = ArticleReadTaskManager(
                state, Path(directory) / "browser",
                lambda task, profile: {
                    "title": "招聘公告", "content": "请按公告报名", "links": [], "images": [],
                },
                llm,
            )
            task_id = manager.start("https://mp.weixin.qq.com/s/example")["task_id"]
            for _ in range(100):
                result = manager.get(task_id)
                if result["status"] == "completed":
                    break
                time.sleep(0.01)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["content"], "请按公告报名")
            self.assertEqual(result["application_flow"]["parser"], "failed")

    def test_image_only_article_uses_recognized_text_as_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            llm = ScriptedLLM([
                {"method": "网上报名", "method_evidence": "网上报名",
                 "steps": [{"text": "登录报名网站填写信息", "evidence": "登录报名网站填写信息。"}],
                 "note": ""},
            ])

            def runner(task, profile):
                return {"title": "招聘公告", "content": "", "links": [], "images": [
                    "https://mmecoa.qpic.cn/a/640?wx_fmt=gif",
                    "https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg#imgIndex=1",
                ]}

            manager = ArticleReadTaskManager(state, Path(directory) / "browser", runner, llm)
            with patch("openhaven.wechat_articles.sys.platform", "darwin"), \
                    patch("openhaven.wechat_articles.shutil.which", return_value="swift"), \
                    patch("openhaven.wechat_articles._recognize_images_macos", return_value=(
                        [{"index": 2, "text": "网上报名。登录报名网站填写信息。"}], "",
                    )) as ocr:
                task_id = manager.start("https://mp.weixin.qq.com/s/example")["task_id"]
                for _ in range(100):
                    result = manager.get(task_id)
                    if result["status"] == "completed":
                        break
                    time.sleep(0.01)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["image_texts"], [{"index": 2, "text": "网上报名。登录报名网站填写信息。"}])
            self.assertIn("1 张图片未识别", result["image_ocr_note"])
            self.assertEqual(result["application_flow"]["method"], "网上报名")
            self.assertEqual(len(result["application_flow"]["steps"]), 1)
            self.assertEqual(ocr.call_args.args[0], [(2, "https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg")])
            self.assertEqual(llm.image_inputs, [[]])
            self.assertIn("图片识别文字", llm.prompts[0].user)

    def test_image_ocr_uses_model_when_local_ocr_is_unavailable(self) -> None:
        llm = ScriptedLLM([{"texts": ["网上报名"]}])
        with patch("openhaven.wechat_articles.shutil.which", return_value=None):
            texts, note = recognize_image_text([
                "https://mmecoa.qpic.cn/a/640?wx_fmt=gif",
                "https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg#one",
            ], llm)
        self.assertEqual(texts, [{"index": 2, "text": "网上报名"}])
        self.assertEqual(llm.image_inputs[0], ["https://mmbiz.qpic.cn/a/640?wx_fmt=jpeg"])
        self.assertIn("1 张图片未识别", note)


if __name__ == "__main__":
    unittest.main()
