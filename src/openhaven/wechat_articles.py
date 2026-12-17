from __future__ import annotations

import threading
import uuid
import json
import ipaddress
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .llm import LLMClient, ModelError, model_observation
from .prompt_config import IMAGE_TEXT_SECTION, TRUNCATED_SECTION
from .prompts import build_application_flow_prompt, build_image_ocr_prompt
from .storage import JsonStateStore


ACTIVE_STATUSES = {"queued", "running", "waiting_user"}
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_OCR_IMAGES = 20
OCR_BATCH_SIZE = 2
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_INLINE_IMAGE_CHARS = 2 * 1024 * 1024
WECHAT_IMAGE_HOSTS = {"mmbiz.qpic.cn", "mmecoa.qpic.cn"}
WECHAT_LOAD_RETRIES = 2
WECHAT_RETRY_SECONDS = 10


class ArticleCancelled(Exception):
    pass


def article_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("请输入微信公众号文章链接")
    parsed = urlparse(value.strip())
    if (parsed.scheme != "https" or parsed.hostname != "mp.weixin.qq.com"
            or parsed.port or parsed.username or parsed.password
            or not (parsed.path == "/s" or parsed.path.startswith("/s/"))):
        raise ValueError("仅支持 https://mp.weixin.qq.com/s/ 开头的文章链接")
    return urlunparse(parsed._replace(fragment=""))


def application_page_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("请输入岗位投递链接")
    parsed = urlparse(value.strip())
    host = parsed.hostname or ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or parsed.port not in {None, 443} or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal"))
            or (address is not None and not address.is_global)):
        raise ValueError("仅支持公开的 HTTPS 岗位投递链接")
    if host == "mp.weixin.qq.com":
        return article_url(value)
    return urlunparse(parsed._replace(fragment=""))


class _WechatRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        parsed = urlparse(new_url)
        if parsed.scheme != "https" or parsed.hostname != "mp.weixin.qq.com":
            raise ValueError("文章跳转到了非微信公众号网站")
        return super().redirect_request(request, fp, code, message, headers, new_url)


class _WechatImageRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        parsed = urlparse(new_url)
        if parsed.scheme != "https" or parsed.hostname not in WECHAT_IMAGE_HOSTS:
            raise ValueError("图片跳转到了非微信图片网站")
        return super().redirect_request(request, fp, code, message, headers, new_url)


class _ApplicationRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        application_page_url(new_url)
        return super().redirect_request(request, fp, code, message, headers, new_url)


def _displayable_image(url: str) -> bool:
    if urlparse(url).scheme == "https":
        return True
    return len(url) <= MAX_INLINE_IMAGE_CHARS and url.startswith((
        "data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,",
    ))


class _ArticleHTML(HTMLParser):
    def __init__(self, page_url: str):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.depth = 0
        self.article_depth = 0
        self.title_depth = 0
        self.skip_depth = 0
        self.text: list[str] = []
        self.title: list[str] = []
        self.links: list[dict[str, str]] = []
        self.images: list[str] = []
        self.anchor: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag not in {"area", "base", "br", "hr", "img", "input", "link", "meta", "source", "wbr"}:
            self.depth += 1
        if values.get("id") == "js_content":
            self.article_depth = self.depth
        if values.get("id") == "activity-name":
            self.title_depth = self.depth
        if tag in {"script", "style"}:
            self.skip_depth = self.depth
        if not self.article_depth or self.skip_depth:
            return
        if tag in {"br", "p", "div", "section", "h1", "h2", "h3", "li"}:
            self.text.append("\n")
        if tag == "a":
            self.anchor = {"url": urljoin(self.page_url, values.get("href") or ""), "text": ""}
        if tag == "img":
            source = values.get("data-src") or values.get("src")
            image = urljoin(self.page_url, source) if source else ""
            if image and _displayable_image(image):
                self.images.append(image)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in {"area", "base", "br", "hr", "img", "input", "link", "meta", "source", "wbr"}:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.title_depth:
            self.title.append(data)
        if self.article_depth:
            self.text.append(data)
            if self.anchor is not None:
                self.anchor["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.anchor is not None:
            if urlparse(self.anchor["url"]).scheme in {"http", "https"}:
                self.anchor["text"] = self.anchor["text"].strip()
                self.links.append(self.anchor)
            self.anchor = None
        if self.depth == self.article_depth:
            self.article_depth = 0
        if self.depth == self.title_depth:
            self.title_depth = 0
        if self.depth == self.skip_depth:
            self.skip_depth = 0
        self.depth = max(0, self.depth - 1)


class _ApplicationHTML(HTMLParser):
    def __init__(self, page_url: str):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.skip = 0
        self.in_title = False
        self.title: list[str] = []
        self.text: list[str] = []
        self.links: list[dict[str, str]] = []
        self.images: list[str] = []
        self.anchor: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip += 1
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        if tag in {"br", "p", "div", "section", "h1", "h2", "h3", "li", "tr"}:
            self.text.append("\n")
        if tag == "a":
            self.anchor = {"url": urljoin(self.page_url, values.get("href") or ""), "text": ""}
        if tag == "img":
            source = values.get("data-src") or values.get("src")
            image = urljoin(self.page_url, source) if source else ""
            if image and _displayable_image(image):
                self.images.append(image)

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.in_title:
            self.title.append(data)
        else:
            self.text.append(data)
        if self.anchor is not None:
            self.anchor["text"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg"} and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = False
        if tag == "a" and self.anchor is not None:
            if urlparse(self.anchor["url"]).scheme == "https":
                self.anchor["text"] = self.anchor["text"].strip()
                self.links.append(self.anchor)
            self.anchor = None


def web_fetch_article(url: str) -> dict[str, Any] | None:
    """Read the public article HTML first; return None when browser verification is needed."""
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_WechatRedirect()).open(request, timeout=12) as response:
            final_url = response.geturl()
            parsed = urlparse(final_url)
            if parsed.hostname != "mp.weixin.qq.com" or not (
                parsed.path == "/s" or parsed.path.startswith("/s/")
            ):
                return None
            if "text/html" not in response.headers.get("Content-Type", ""):
                return None
            body = response.read(MAX_HTML_BYTES + 1)
            if len(body) > MAX_HTML_BYTES:
                return None
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return None
    parser = _ArticleHTML(final_url)
    parser.feed(body.decode("utf-8", errors="replace"))
    content = "\n".join(line.strip() for line in "".join(parser.text).splitlines() if line.strip())
    if not content and not parser.images:
        return None
    return {
        "title": "".join(parser.title).strip(), "content": content[:100000],
        "links": parser.links[:100], "images": parser.images[:100],
        "read_method": "webfetch",
    }


def web_fetch_application_page(url: str) -> dict[str, Any] | None:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with build_opener(_ApplicationRedirect()).open(request, timeout=12) as response:
            final_url = application_page_url(response.geturl())
            if "text/html" not in response.headers.get("Content-Type", ""):
                return None
            body = response.read(MAX_HTML_BYTES + 1)
            if len(body) > MAX_HTML_BYTES:
                return None
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return None
    parser = _ApplicationHTML(final_url)
    parser.feed(body.decode("utf-8", errors="replace"))
    content = "\n".join(line.strip() for line in "".join(parser.text).splitlines() if line.strip())
    if len(content) < 80 and not parser.images and not parser.links:
        return None
    return {
        "title": "".join(parser.title).strip(), "content": content[:100000],
        "links": [{"text": "岗位投递链接", "url": url}, *parser.links[:99]],
        "images": parser.images[:100], "read_method": "webfetch",
    }


def browser_fetch_application_page(url: str) -> dict[str, Any] | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, channel="chrome")
            try:
                page = browser.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                application_page_url(page.url)
                body = page.locator("body")
                content = body.inner_text(timeout=10000).strip()
                links = body.locator("a[href]").evaluate_all(
                    "nodes => nodes.map(a => ({text: a.innerText.trim(), url: a.href}))"
                )
                images = body.locator("img").evaluate_all(
                    "nodes => nodes.map(img => img.currentSrc || img.src || img.getAttribute('data-src')).filter(Boolean)"
                )
                links = [link for link in links if urlparse(link["url"]).scheme == "https"][:99]
                images = [image for image in images if _displayable_image(image)][:100]
                if not content and not links and not images:
                    return None
                return {
                    "title": page.title().strip(), "content": content[:100000],
                    "links": [{"text": "岗位投递链接", "url": url}, *links],
                    "images": images, "read_method": "browser",
                }
            finally:
                browser.close()
    except Exception:
        return None


def recognize_image_text(
    images: list[str], llm: LLMClient, task_id: str | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    candidates = []
    for index, url in enumerate(images, 1):
        parsed = urlparse(url)
        image_format = parse_qs(parsed.query).get("wx_fmt", [""])[0].lower()
        if (parsed.scheme == "https" and parsed.hostname in WECHAT_IMAGE_HOSTS
                and image_format != "gif"):
            candidates.append((index, urlunparse(parsed._replace(fragment=""))))
    notes = []
    skipped = len(images) - min(len(candidates), MAX_OCR_IMAGES)
    if skipped:
        notes.append(f"{skipped} 张图片未识别（GIF、非微信图片或超出数量限制）。")
    candidates = candidates[:MAX_OCR_IMAGES]
    if sys.platform == "darwin" and shutil.which("swift"):
        try:
            local_texts, local_note = _recognize_images_macos(candidates, check_cancelled)
            return local_texts, " ".join(filter(None, [*notes, local_note]))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            notes.append(f"本地图片识别失败，改用模型识别：{exc}")
    recognized = []
    for offset in range(0, len(candidates), OCR_BATCH_SIZE):
        if check_cancelled:
            check_cancelled()
        batch = candidates[offset:offset + OCR_BATCH_SIZE]
        prompt = build_image_ocr_prompt(len(batch))
        try:
            answer = llm.complete_json(
                prompt, trace_metadata={"task_id": task_id, "task_type": "article_read"} if task_id else None,
                image_urls=[url for _, url in batch], trace_name="recognize-article-images",
            )
            texts = answer.get("texts") if isinstance(answer, dict) else None
            if not isinstance(texts, list) or len(texts) != len(batch) or not all(
                isinstance(text, str) for text in texts
            ):
                raise ModelError("图片文字识别结果格式不正确")
            recognized.extend({"index": index, "text": text.strip()[:6000]}
                              for (index, _), text in zip(batch, texts) if text.strip())
        except ModelError as exc:
            notes.append(f"图片 {batch[0][0]}–{batch[-1][0]} 识别失败：{exc}")
    return recognized, " ".join(notes)


def _recognize_images_macos(
    candidates: list[tuple[int, str]], check_cancelled: Callable[[], None] | None,
) -> tuple[list[dict[str, Any]], str]:
    if not candidates:
        return [], ""
    paths = []
    notes = []
    with tempfile.TemporaryDirectory(prefix="openhaven-ocr-") as directory:
        opener = build_opener(_WechatImageRedirect())
        for index, url in candidates:
            if check_cancelled:
                check_cancelled()
            try:
                request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://mp.weixin.qq.com/"})
                with opener.open(request, timeout=15) as response:
                    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
                        raise ValueError("响应不是图片")
                    data = response.read(MAX_IMAGE_BYTES + 1)
                    if len(data) > MAX_IMAGE_BYTES:
                        raise ValueError("图片超过 8 MB")
                suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[content_type]
                path = Path(directory) / f"{index}{suffix}"
                path.write_bytes(data)
                paths.append((index, path))
            except (OSError, ValueError) as exc:
                notes.append(f"图片 {index} 下载失败：{exc}")
        if not paths:
            return [], " ".join(notes)
        cache = Path(tempfile.gettempdir()) / "openhaven-swift-cache"
        clang_cache = Path(tempfile.gettempdir()) / "openhaven-clang-cache"
        command = [
            "swift", "-module-cache-path", str(cache), "-Xcc", f"-fmodules-cache-path={clang_cache}",
            str(Path(__file__).with_name("ocr.swift")), *(str(path) for _, path in paths),
        ]
        process = subprocess.run(command, capture_output=True, text=True, timeout=120, check=True)
        texts = json.loads(process.stdout)
        if not isinstance(texts, list) or len(texts) != len(paths):
            raise ValueError("本地图片识别结果格式不正确")
        recognized = []
        for (index, _), text in zip(paths, texts):
            if text is None:
                notes.append(f"图片 {index} 文字识别失败。")
            elif isinstance(text, str) and text.strip():
                recognized.append({"index": index, "text": text.strip()[:6000]})
            elif not isinstance(text, str):
                raise ValueError("本地图片识别结果格式不正确")
        return recognized, " ".join(notes)


def parse_application_flow(
    title: str, content: str, links: list[dict[str, str]], images: list[str], llm: LLMClient,
    task_id: str | None = None, image_text: str = "",
) -> dict[str, Any]:
    source = content + (IMAGE_TEXT_SECTION + image_text if image_text else "")
    truncated = len(source) > 50000
    source = source if not truncated else source[:25000] + TRUNCATED_SECTION + source[-25000:]
    prompt = build_application_flow_prompt(title, source, links, len(images), truncated)
    trace_metadata = {"task_id": task_id, "task_type": "article_read"} if task_id else None
    answer = llm.complete_json(prompt, trace_metadata=trace_metadata)
    if not isinstance(answer, dict):
        raise ModelError("模型返回的投递流程格式不正确")
    method, method_evidence, steps, note = (
        answer.get("method"), answer.get("method_evidence"), answer.get("steps"), answer.get("note")
    )
    if (not isinstance(method, str) or not method.strip() or len(method) > 40 or
            not isinstance(method_evidence, str) or not isinstance(steps, list) or
            len(steps) > 10 or not isinstance(note, str) or len(note) > 500):
        raise ModelError("模型返回的投递流程格式不正确")
    evidence_sources = [content, image_text]
    evidence_sources.extend(
        value for link in links for value in (link.get("text", ""), link.get("url", ""))
    )

    def supported(evidence: str) -> bool:
        normalized = "".join(evidence.split())
        return bool(normalized) and any(
            normalized in "".join(source.split()) for source in evidence_sources
        )

    if method.strip() != "待确认" and not supported(method_evidence):
        raise ModelError("模型给出的投递方式缺少原文依据")
    clean_steps = []
    for step in steps:
        if (not isinstance(step, dict) or not isinstance(step.get("text"), str) or
                not isinstance(step.get("evidence"), str) or
                not step["text"].strip() or len(step["text"]) > 300 or
                len(step["evidence"]) > 500 or not supported(step["evidence"])):
            raise ModelError("模型给出的投递步骤缺少原文依据")
        clean_steps.append({"text": step["text"].strip(), "evidence": step["evidence"].strip()})
    return {"method": method.strip(), "steps": clean_steps, "note": note.strip(), "parser": "llm"}


@dataclass
class ArticleReadTask:
    task_id: str
    url: str
    on_change: Callable[[dict[str, Any]], None] = field(repr=False)
    status: str = "queued"
    message: str = "正在准备读取页面"
    title: str = ""
    content: str = ""
    links: list[dict[str, str]] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    image_texts: list[dict[str, Any]] = field(default_factory=list)
    image_ocr_note: str = ""
    application_flow: dict[str, Any] = field(default_factory=dict)
    read_method: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _resume: threading.Event = field(default_factory=threading.Event, repr=False)
    _cancelled: bool = field(default=False, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "url": self.url, "status": self.status,
            "message": self.message, "title": self.title, "content": self.content,
            "links": self.links.copy(), "images": self.images.copy(),
            "image_texts": self.image_texts.copy(), "image_ocr_note": self.image_ocr_note,
            "application_flow": self.application_flow.copy(), "read_method": self.read_method,
        }

    def _save_locked(self) -> None:
        self.on_change(self._snapshot_locked())

    def update(self, status: str, message: str, result: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._cancelled:
                return
            self.status, self.message = status, message
            if result:
                self.title = result["title"]
                self.content = result["content"]
                self.links = result["links"]
                self.images = result["images"]
                self.image_texts = result.get("image_texts", []).copy()
                self.image_ocr_note = result.get("image_ocr_note", "")
                self.application_flow = result["application_flow"]
                self.read_method = result.get("read_method", "browser")
            self._save_locked()

    def check_cancelled(self) -> None:
        with self._lock:
            if self._cancelled:
                raise ArticleCancelled

    def pause(self, message: str, *, resume_when=None) -> None:
        with self._lock:
            if self._cancelled:
                raise ArticleCancelled
            self._resume.clear()
            self.status, self.message = "waiting_user", message
            self._save_locked()
        if resume_when is None:
            self._resume.wait()
        else:
            while not self._resume.wait(1):
                if resume_when():
                    break
        self.check_cancelled()
        self.update("running", "正在继续读取页面")

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self.status != "waiting_user":
                raise ValueError("当前没有等待用户验证的文章")
            self.status, self.message = "running", "正在继续读取页面"
            self._save_locked()
            self._resume.set()
            return self._snapshot_locked()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self.status not in ACTIVE_STATUSES:
                raise ValueError("文章读取任务已经结束")
            self._cancelled = True
            self.status, self.message = "cancelled", "已取消读取"
            self._save_locked()
            self._resume.set()
            return self._snapshot_locked()


def read_article(task: ArticleReadTask, browser_profile: str | Path) -> dict[str, Any]:
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    except ImportError as exc:
        raise RuntimeError("请先安装 Playwright：pip install -e '.[apply]'") from exc

    is_wechat = urlparse(task.url).hostname == "mp.weixin.qq.com"

    def needs_verification(page) -> bool:
        if "wappoc_appmsgcaptcha" in page.url:
            return True
        try:
            text = page.locator("body").inner_text(timeout=1000)
        except PlaywrightTimeoutError:
            return False
        return any(word in text for word in ("环境异常", "完成验证", "扫码登录", "请先登录"))

    def gated(page, content):
        return page.locator("input[type=password]:visible").count() or (
            len(content) < 300 and any(word in content for word in ("登录", "验证码", "扫码", "身份验证"))
            and not any(word in content for word in ("招聘岗位", "职位详情", "立即申请")))

    def readable():
        from playwright.sync_api import Error as PlaywrightError
        if not browser.pages:
            raise RuntimeError("读取窗口已关闭，请重新打开任务")
        current = browser.pages[-1]
        try:
            current.wait_for_timeout(1)
            parsed = urlparse(current.url)
            if is_wechat:
                article = current.locator("#js_content")
                return (parsed.hostname == "mp.weixin.qq.com" and (parsed.path == "/s" or parsed.path.startswith("/s/"))
                        and article.count() == 1 and article.is_visible()
                        and (article.inner_text(timeout=1000).strip() or article.locator("img").count()))
            if parsed[:2] != urlparse(task.url)[:2]:
                return False
            text = current.locator("body").inner_text(timeout=1000).strip()
            return bool(text and not gated(current, text))
        except PlaywrightError:
            return False

    def open_page(page) -> None:
        for attempt in range(WECHAT_LOAD_RETRIES + 1):
            task.check_cancelled()
            try:
                page.goto(task.url, wait_until="domcontentloaded", timeout=30000)
                return
            except PlaywrightTimeoutError:
                if not is_wechat:
                    raise
            article = page.locator("#js_content")
            if article.is_visible() or needs_verification(page):
                return
            if attempt == WECHAT_LOAD_RETRIES:
                task.pause("公众号页面多次加载超时。请在 Chrome 中刷新原招聘公告，若出现验证请先完成验证。检测到正文后会自动继续读取。", resume_when=readable)
                return
            task.update("running", f"公众号页面加载超时，{WECHAT_RETRY_SECONDS} 秒后重试（{attempt + 1}/{WECHAT_LOAD_RETRIES}）")
            for _ in range(WECHAT_RETRY_SECONDS):
                task.check_cancelled()
                page.wait_for_timeout(1000)
            if article.is_visible() or needs_verification(page):
                return

    profile = Path(browser_profile).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            str(profile), headless=False, channel="chrome"
        )
        try:
            page = browser.new_page()
            open_page(page)
            for _ in range(10):
                task.check_cancelled()
                page = browser.pages[-1]
                body = page.locator("body")
                if not is_wechat:
                    application_page_url(page.url)
                    body.wait_for(state="visible", timeout=10000)
                    page.wait_for_timeout(2000)
                    content = body.inner_text(timeout=10000).strip()
                    links = body.locator("a[href]").evaluate_all(
                        "nodes => nodes.map(a => ({text: a.innerText.trim(), url: a.href}))"
                    )
                    images = body.locator("img").evaluate_all(
                        "nodes => nodes.map(img => img.currentSrc || img.src || img.getAttribute('data-src')).filter(Boolean)"
                    )
                    links = [link for link in links if urlparse(link["url"]).scheme == "https"][:99]
                    if gated(page, content):
                        task.pause("请在 Chrome 的招聘页面完成登录或验证码，进入岗位详情。检测到页面内容后会自动继续读取。", resume_when=readable)
                        continue
                    if content or links or images:
                        return {
                            "title": page.title().strip(), "content": content[:100000],
                            "links": [{"text": "岗位投递链接", "url": task.url}, *links],
                            "images": [image for image in images if _displayable_image(image)][:100],
                        }
                    task.pause("投递页面为空。请在 Chrome 刷新原投递页面，检测到内容后会自动继续读取。", resume_when=readable)
                    continue
                article = page.locator("#js_content")
                try:
                    article.wait_for(state="visible", timeout=4000)
                except PlaywrightTimeoutError:
                    pass
                current = urlparse(page.url)
                if (current.hostname == "mp.weixin.qq.com" and
                        (current.path == "/s" or current.path.startswith("/s/")) and
                        article.count() == 1 and article.is_visible()):
                    content = article.inner_text(timeout=15000).strip()
                    title_node = page.locator("#activity-name")
                    title = (title_node.inner_text().strip() if title_node.count() == 1
                             else page.title().strip())
                    links = article.locator("a[href]").evaluate_all(
                        "nodes => nodes.map(a => ({text: a.innerText.trim(), url: a.href}))"
                    )
                    images = article.locator("img").evaluate_all(
                        "nodes => nodes.map(img => img.getAttribute('data-src') || img.src).filter(Boolean)"
                    )
                    images = [url for url in images if _displayable_image(url)][:100]
                    if content or images:
                        return {
                            "title": title, "content": content[:100000],
                            "links": [link for link in links if urlparse(link["url"]).scheme in {"http", "https"}][:100],
                            "images": images,
                        }
                if needs_verification(page):
                    task.pause("请在 Chrome 的微信公告窗口完成扫码或页面验证，停在公告正文页。检测到正文后会自动继续读取。", resume_when=readable)
                    page = browser.pages[-1]
                    if page.locator("#js_content").count() != 1:
                        open_page(page)
                    continue
                raise RuntimeError("未识别到公众号文章正文，请确认链接可在浏览器中打开")
            raise RuntimeError("验证后仍未读取到文章正文，请提供截图或 PDF")
        finally:
            browser.close()


def read_with_webfetch(task: ArticleReadTask, browser_profile: str | Path) -> dict[str, Any]:
    if urlparse(task.url).hostname == "mp.weixin.qq.com":
        result = web_fetch_article(task.url)
    else:
        result = web_fetch_application_page(task.url) or browser_fetch_application_page(task.url)
    task.check_cancelled()
    if result is None:
        task.update("running", "WebFetch 未取得正文，正在打开浏览器")
        result = read_article(task, browser_profile)
        result["read_method"] = "browser"
    return result


class ArticleReadTaskManager:
    def __init__(self, state: JsonStateStore, browser_profile: str | Path,
                 runner: Callable[[ArticleReadTask, str | Path], dict[str, Any]] = read_with_webfetch,
                 llm: LLMClient | None = None):
        self.state = state
        self.browser_profile = browser_profile
        self.runner = runner
        self.llm = llm
        self._tasks: dict[str, ArticleReadTask] = {}
        self._lock = threading.Lock()

    def set_llm(self, llm: LLMClient | None) -> None:
        with self._lock:
            self.llm = llm

    def start(self, url: str) -> dict[str, Any]:
        url = application_page_url(url)
        with self._lock:
            for task in self._tasks.values():
                if task.snapshot()["status"] in ACTIVE_STATUSES:
                    if task.url == url:
                        return task.snapshot()
                    raise ValueError("已有文章正在读取，请先完成或取消")
            task = ArticleReadTask(uuid.uuid4().hex, url, self.state.save_article_task)
            self._tasks[task.task_id] = task
            self.state.save_article_task(task.snapshot())
            llm = self.llm
        threading.Thread(target=self._work, args=(task, llm), daemon=True).start()
        return task.snapshot()

    def get(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
        if task:
            return task.snapshot()
        saved = self.state.load_article_task(task_id)
        if saved is None:
            raise ValueError("文章读取任务不存在")
        if saved["status"] in ACTIVE_STATUSES:
            saved.update(status="failed", message="服务已重启，请重新读取文章")
            self.state.save_article_task(saved)
        return saved

    def resume(self, task_id: str) -> dict[str, Any]:
        return self._task(task_id).resume()

    def cancel(self, task_id: str) -> dict[str, Any]:
        return self._task(task_id).cancel()

    def _task(self, task_id: str) -> ArticleReadTask:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            raise ValueError("文章读取任务不存在或服务已重启")
        return task

    def _work(self, task: ArticleReadTask, llm: LLMClient | None) -> None:
        with model_observation(
            as_type="span", name="parse-application-flow",
            input={"article_url": task.url},
            metadata={"task_id": task.task_id, "task_type": "article_read"},
        ) as trace:
            try:
                def read_page(state):
                    task.update("running", "正在读取投递链接页面")
                    with model_observation(
                        as_type="retriever",
                        name="read-wechat-article" if urlparse(task.url).hostname == "mp.weixin.qq.com" else "read-application-page",
                        input={"url": task.url},
                    ) as retrieval:
                        page = self.runner(task, self.browser_profile)
                        if retrieval is not None:
                            retrieval.update(output={
                                "title": page["title"], "content_length": len(page["content"]),
                                "link_count": len(page["links"]), "image_count": len(page["images"]),
                                "read_method": page.get("read_method", "browser"),
                            })
                    task.check_cancelled()
                    return {"page": page}

                def recognize_images(state):
                    page = state["page"]
                    task.update("running", "正在识别公告图片文字")
                    with model_observation(
                        as_type="tool", name="ocr-article-images",
                        input={"image_urls": page["images"]},
                        metadata={"task_id": task.task_id, "task_type": "article_read"},
                    ) as ocr_trace:
                        image_texts, image_ocr_note = recognize_image_text(
                            page["images"], llm, task.task_id, task.check_cancelled,
                        )
                        if ocr_trace is not None:
                            ocr_trace.update(output={"image_texts": image_texts, "note": image_ocr_note})
                    task.check_cancelled()
                    return {"page": {**page, "image_texts": image_texts, "image_ocr_note": image_ocr_note}}

                def parse_flow(state):
                    page = state["page"]
                    task.update("running", "页面已读取，正在使用大模型解析投递流程")
                    try:
                        image_text = "\n".join(
                            f"图片 {item['index']}：\n{item['text']}"
                            for item in page.get("image_texts", [])
                        )
                        flow = parse_application_flow(
                            page["title"], page["content"], page["links"], page["images"],
                            llm, task.task_id, image_text,
                        )
                        message = "页面读取及投递流程解析完成"
                    except ModelError as exc:
                        if trace is not None:
                            trace.update(level="ERROR", status_message=str(exc))
                        flow = {
                            "method": "未解析", "steps": [], "parser": "failed",
                            "note": f"大模型解析失败：{exc}",
                        }
                        message = "页面已读取，但大模型解析失败"
                    return {"page": {**page, "application_flow": flow}, "message": message}

                def unconfigured(state):
                    return {
                        "page": {**state["page"], "application_flow": {
                            "method": "未解析", "steps": [], "parser": "not_configured",
                            "note": "未配置大模型。请设置 HEYROUTE_API_KEY。",
                        }},
                        "message": "页面读取完成，待配置大模型解析",
                    }

                result = read_page({})
                if llm is None:
                    result = unconfigured(result)
                else:
                    if any(urlparse(url).hostname in WECHAT_IMAGE_HOSTS
                           for url in result["page"]["images"]):
                        result = recognize_images(result)
                    result = parse_flow(result)
                task.check_cancelled()
                task.update("completed", result["message"], result["page"])
                if trace is not None:
                    trace.update(output=result["page"]["application_flow"])
            except ArticleCancelled:
                if trace is not None:
                    trace.update(level="WARNING", status_message="已取消", output={"status": "cancelled"})
            except Exception as exc:
                if trace is not None:
                    trace.update(level="ERROR", status_message=str(exc), output={"status": "failed"})
                task.update("failed", str(exc))
