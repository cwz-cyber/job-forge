from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .application_agent import agent_for
from .application_wait import settled_fields, wait_for_user
from .form_autofill import fill_known_fields
from .resume_fields import resume_values
from .resume_form import complete_visible_resume, open_requested_resume
from .lark_jobs import same_http_origin
from . import lnjttz
from .llm import ModelError
from .prompt_config import ROLE_SHORTLIST_LIMIT
from .resume_check import UNVERIFIED_RESUME
from .resume_upload import accepted_resume_formats, attach_reviewed_resume, reviewed_resume_file, reviewed_resume_pdf
from .role_selection import (
    NoSuitableRole, click_role_candidate, is_hotjob_page, match_role, read_role_details,
    role_options, visible_role_candidates,
)
from .storage import ApplicationRecord, JsonStateStore


ENTRY = re.compile(r"报名入口|立即报名|立即申请|立即投递|投递简历|申请职位|应聘岗位")
NAVIGATION_ENTRY = re.compile(r"^(?:报名入口|网上报名|前往报名|进入报名|进入网申|网申入口)$")
ROLE_LIST = re.compile(r"^(?:查看职位|查看岗位|岗位列表|职位列表|招聘岗位|招聘职位|校招岗位|在招职位|岗位查询|职位搜索|校园招聘)$")
ROLE_FIELD = re.compile(r"^(?:请选择)?(?:应聘|申请|投递|报考|招聘)?(?:岗位|职位)(?:名称)?[：:*\s]*$")
BROAD_ROLE = re.compile(r"(?:(?:技术|骨干|人才|管理)?储备(?:干部|人才)?|技术|管培生|管理培训生)(?:岗(?:位)?)?")
APPLICATION_FIELDS = "input:visible:not([type=hidden]):not([type=file]):not([type=search]), textarea:visible, select:visible"
SUCCESS = re.compile(r"(?:^|\n)\s*(?:投递成功|申请成功|提交成功|提交完成|报名成功|已投递|已报名|问卷已提交|答卷已提交|感谢参与|感谢填写)\s*(?:\n|$)")
LOGIN_PATH = re.compile(r"/(?:login|signin|sign-in|register|signup)(?:/|$)", re.I)
HOTJOB_WECHAT = ".login-reg-modal:visible .wx-scan-login:visible"
HOTJOB_LOGOUT = ".logout-btn:visible"
HOTJOB_TITLE = ".pos-detail-hd__titBar .tit:visible"
HOTJOB_ENTRY = ".pos-detail-hd .handle-btn button.deliver:visible"
HOTJOB_DELIVERY = ".deliveryModal:visible"
HOTJOB_NOTICE = ".deliveryNoticeModal:visible"
HOTJOB_APPLIED = f'{HOTJOB_ENTRY}[title="查看已投"]'
HOTJOB_SUCCESS_MODAL = ".successModal:visible .success-left-wrap .tit:visible"
HOTJOB_SUCCESS = re.compile(r"^(?:投递成功|申请成功|简历投递成功)[！!。]?$")
HOTJOB_NEXT = re.compile(r"^(?:确认并下一步|下一步)$")
HOTJOB_SUBMIT = re.compile(r"^(?:确认提交|确认投递|完成投递|提交申请|立即投递|投递简历|投递|提交)$")
HOTJOB_CREATE_FULL_RESUME = re.compile(r"^创建完整简历$")
HOTJOB_CREATE_RESUME = re.compile(r"^创建(?:完整|快捷)?简历$")
HOTJOB_SAVE_RESUME = re.compile(r"^(?:保存|保存简历|保存并完成|完成)$")
HOTJOB_RESUME_SAVED = re.compile(r"简历已保存|保存成功|简历创建成功")
HOTJOB_RESUME_UPLOAD = ".upload-file-wrap:visible"
HOTJOB_EDITOR_UPLOAD = ".uploadResumeCon .uploadDragResume:visible"
HOTJOB_REPLACE_RESUME = re.compile(r"上传新简历将替换现有简历内容|上傳新簡歷將替換現有簡歷內容")
HOTJOB_DELIVERY_MISMATCH = "Hotjob 选择的岗位或简历版本与已核验记录不一致，已停止自动投递"
FIELDS = {
    "name": re.compile(r"姓名|真实姓名|full.?name|^name$", re.I),
    "email": re.compile(r"邮箱|电子邮件|e.?mail", re.I),
    "phone": re.compile(r"手机|联系电话|手机号|phone|mobile", re.I),
}


def _visible_one(locator: Any) -> bool:
    return locator.count() == 1 and locator.is_visible()


def _active_page(browser: Any, current: Any) -> Any:
    for candidate in reversed(browser.pages):
        if candidate.is_closed():
            continue
        parsed = urlparse(candidate.url)
        if (parsed.hostname == "careersite.tupu360.com"
                and "/resume/applicationView" in parsed.path
                and candidate.locator("input:visible").count()):
            return candidate
    for candidate in reversed(browser.pages):
        if candidate.is_closed():
            continue
        if candidate.url.startswith(("about:blank", "chrome://newtab")):
            continue
        return candidate
    return current


def _recent_form_visit(profile: Path, host: str | None) -> tuple[str, int] | None:
    history = profile / "Default" / "History"
    if not history.exists() or not host:
        return None
    since = int((time.time() + 11644473600 - 86400) * 1_000_000)
    try:
        with closing(sqlite3.connect(history.resolve().as_uri() + "?immutable=1", uri=True)) as connection:
            urls = connection.execute(
                "SELECT url, last_visit_time FROM urls WHERE last_visit_time > ? ORDER BY last_visit_time DESC LIMIT 100",
                (since,),
            ).fetchall()
    except sqlite3.Error:
        return None
    for url, visited_at in urls:
        parsed = urlparse(url)
        if (parsed.scheme == "https" and parsed.hostname == host
                and "/resume/applicationView" in parsed.path):
            return url, visited_at
    return None


def _try_saved_login(page: Any) -> bool:
    parsed = urlparse(page.url)
    if parsed.hostname != "careersite.tupu360.com" or not LOGIN_PATH.search(parsed.path):
        return False
    email = page.get_by_placeholder("请输入您的注册邮箱", exact=True)
    password = page.get_by_placeholder("请输入您的密码", exact=True)
    submit = page.get_by_role("button", name="登录", exact=True)
    if (email.count() != 1 or password.count() != 1 or submit.count() != 1
            or not email.is_visible() or not password.is_visible()):
        return False
    captcha = page.locator('input[placeholder*="验证码"]:visible, input[name*="captcha"]:visible')
    if captcha.count():
        return False
    try:
        if not email.input_value().strip() or not password.input_value().strip():
            email.click()
            email.press("ArrowDown")
            email.press("Enter")
        if not LOGIN_PATH.search(urlparse(page.url).path):
            return True
        if not email.input_value().strip() or not password.input_value().strip():
            password.click()
            password.press("ArrowDown")
            password.press("Enter")
        if not LOGIN_PATH.search(urlparse(page.url).path):
            return True
        if not email.input_value().strip() or not password.input_value().strip() or not submit.is_enabled():
            return False
        submit.click()
        page.wait_for_url(lambda url: not LOGIN_PATH.search(urlparse(str(url)).path), timeout=10000)
    except Exception:
        return False
    return True


def _restore_tupu_draft(page: Any) -> bool:
    parsed = urlparse(page.url)
    if parsed.hostname != "careersite.tupu360.com" or "/resume/applicationView" not in parsed.path:
        return False
    return bool(page.evaluate("""() => {
      const clean = node => (node?.textContent || '').replace(/\\s+/g, '').trim();
      const visible = node => !!node.getClientRects().length;
      const titles = [...document.querySelectorAll('*')].filter(node =>
        visible(node) && clean(node) === '是否需要恢复草稿数据'
        && ![...node.children].some(child => clean(child) === '是否需要恢复草稿数据'));
      if (titles.length !== 1) return false;
      for (let root = titles[0], depth = 0; root && depth < 10; root = root.parentElement, depth++) {
        const buttons = [...root.querySelectorAll('button, [role="button"]')]
          .filter(node => visible(node) && clean(node) === '确认' && !node.disabled);
        if (buttons.length === 1) {
          buttons[0].click();
          return true;
        }
      }
      return false;
    }"""))


def _success(page: Any) -> bool:
    return bool(SUCCESS.search(page.locator("body").inner_text()))


def _role_visible(page: Any, role: str) -> bool:
    matches = page.get_by_text(role, exact=True)
    return sum(matches.nth(index).is_visible() for index in range(min(matches.count(), 10))) == 1


def _opened_role(page: Any) -> str:
    if is_hotjob_page(page.url, "posDetail"):
        title = page.locator(HOTJOB_TITLE)
        if _visible_one(title):
            return title.inner_text().strip()
    value = page.evaluate("""() => {
      const text = node => (node?.textContent || '').replace(/\\s+/g, '').replace(/^\\*/, '');
      const roles = new Set();
      for (const input of document.querySelectorAll('input')) {
        if (!input.value?.trim() || !input.getClientRects().length) continue;
        let parent = input.parentElement;
        for (let depth = 0; parent && depth < 6; depth++, parent = parent.parentElement) {
          if (parent.querySelectorAll('input').length !== 1) continue;
          if ([...parent.querySelectorAll('label, [class*="label"], [class*="Label"], span, div')]
              .some(node => (node.matches('label, [class*="label"], [class*="Label"]')
                              || node.children.length === 0) && text(node) === '应聘职位')) {
            roles.add(input.value.trim());
            break;
          }
        }
      }
      if (!roles.size) {
        const inputs = [...document.querySelectorAll('input')]
          .filter(input => input.value?.trim() && input.getClientRects().length);
        for (const label of document.querySelectorAll('label, span, div')) {
          if (!label.getClientRects().length || text(label) !== '应聘职位') continue;
          const input = inputs.find(item => label.compareDocumentPosition(item) & Node.DOCUMENT_POSITION_FOLLOWING);
          const gap = input && input.getBoundingClientRect().top - label.getBoundingClientRect().bottom;
          if (input && gap >= -20 && gap < 160) {
            roles.add(input.value.trim());
          }
        }
      }
      if (!roles.size) {
        for (const title of document.querySelectorAll('h1, h2, h3, .position-title, .position-name, .job-title, .job-name')) {
          const value = text(title);
              if (title.getClientRects().length && value.length < 80
                  && !title.closest('a, button, [role=link], li, [class*="job-card"], [class*="job-item"], [class*="position-item"]')
              && /工程师|研究员|开发|设计|产品经理|实习/.test(value)) roles.add(value);
        }
      }
      return roles.size === 1 ? [...roles][0] : '';
    }""")
    if isinstance(value, str) and value:
        return value
    if "/resume/applicationView" not in urlparse(page.url).path:
        return ""
    lines = [line.strip() for line in page.locator("body").inner_text().splitlines()[:40]]
    roles = list(dict.fromkeys(line for line in lines if len(line) < 80
                               and re.search(r"工程师|研究员|开发|设计|产品经理|实习", line)
                               and not re.search(r"招聘岗位|职位描述|专业要求|岗位要求", line)))
    return roles[0] if len(roles) == 1 else ""


def _button(page: Any, pattern: re.Pattern[str]) -> Any | None:
    matches = page.get_by_role("button", name=pattern)
    visible = [matches.nth(index) for index in range(min(matches.count(), 20))
               if matches.nth(index).is_visible() and matches.nth(index).is_enabled()]
    return visible[0] if len(visible) == 1 else None


def _entry(page: Any, pattern: re.Pattern[str] = ENTRY, *, links_only: bool = False) -> Any | None:
    if pattern is ENTRY and not links_only and is_hotjob_page(page.url, "posDetail"):
        entry = page.locator(HOTJOB_ENTRY)
        if _visible_one(entry) and ENTRY.search(entry.inner_text()) and entry.is_enabled():
            return entry
        return None
    matches = []
    for kind in (("link",) if links_only else ("button", "link")):
        locator = page.get_by_role(kind, name=pattern)
        matches.extend(locator.nth(index) for index in range(min(locator.count(), 20))
                       if locator.nth(index).is_visible())
    return matches[0] if len(matches) == 1 else None


def _hotjob_login_ready(page: Any, host: str) -> bool:
    if page.is_closed():
        raise ValueError("招聘页面已关闭，无法继续微信扫码登录")
    parsed = urlparse(page.url)
    return (parsed.scheme == "https" and parsed.hostname == host
            and bool(page.locator(HOTJOB_LOGOUT).count()) and not page.locator(".login-reg-modal:visible").count())


def _hotjob_success_visible(page: Any, *, after_submit: bool = False) -> bool:
    return (bool(page.locator(HOTJOB_SUCCESS_MODAL).count()) or page.get_by_text(HOTJOB_SUCCESS).first.is_visible()
            or bool(after_submit and page.locator(HOTJOB_LOGOUT).count() and page.locator(HOTJOB_APPLIED).count()))


def _hotjob_resume_editor(page: Any, detail_url: str) -> bool:
    target, detail = urlparse(page.url), urlparse(detail_url)
    resume_role = parse_qs(target.query).get("pid")
    detail_role = parse_qs(detail.query).get("postId")
    return (target.scheme == "https" and target.netloc == detail.netloc
            and target.path == detail.path.rsplit("/", 1)[0] + "/resumeOperation.html"
            and (not resume_role or not detail_role or resume_role == detail_role))


def _hotjob_role_description(task: Any, page: Any, role: str) -> str:
    modules = page.locator(".pos-detail-bd .post-detail__module:visible").filter(
        has=page.locator(".detail"), has_not=page.locator(".site-item"))
    description = "\n".join(text.strip() for text in modules.all_inner_texts() if text.strip())
    return description


def _hotjob_resume_payload(resume: dict[str, Any], role: str, upload: Any, field: Any) -> dict[str, Any]:
    formats = accepted_resume_formats(field.get_attribute("accept") or "", upload.inner_text())
    if not formats:
        raise ValueError("招聘网站要求的简历格式暂不支持自动转换，已停止自动投递")
    return reviewed_resume_file(resume, formats, role)


def _hotjob_upload_file(task: Any, field: Any, payload: dict[str, Any]) -> None:
    task.check_cancelled()
    file_format = Path(payload["name"]).suffix[1:].upper()
    task.set_step("fill_form", f"正在导入已核验的 {file_format} 简历")
    field.set_input_files(payload, timeout=4000)


def _hotjob_upload_response(response: Any, detail_url: str, path: str) -> bool:
    url = urlparse(response.url)
    return (response.request.method == "POST" and url.scheme == "https"
            and url.netloc == urlparse(detail_url).netloc and url.path.startswith(path))


def _import_hotjob_modal_resume(task: Any, page: Any, detail_url: str, field: Any, payload: dict[str, Any]) -> str:
    from playwright.sync_api import Error as PlaywrightError

    try:
        with page.expect_response(
            lambda response: _hotjob_upload_response(response, detail_url, "/resume/upload/file/save/"), timeout=180000,
        ) as uploaded:
            _hotjob_upload_file(task, field, payload)
        response = uploaded.value
        result = response.json() if response.ok else {}
    except (PlaywrightError, ValueError):
        task.check_cancelled()
        raise ValueError("Hotjob 未确认保存上传的简历，已停止自动投递") from None
    if not isinstance(result, dict) or str(result.get("state")) != "200":
        raise ValueError("Hotjob 未确认保存上传的简历，已停止自动投递")
    data = result.get("data")
    resume_id = data.get("resumeId") if isinstance(data, dict) else None
    if not isinstance(resume_id, (str, int)) or isinstance(resume_id, bool) or not resume_id:
        raise ValueError("Hotjob 未返回本次上传的简历 ID，已停止自动投递")
    return str(resume_id)


def _hotjob_editor_id(editor: Any, detail_url: str) -> str:
    if not _hotjob_resume_editor(editor, detail_url):
        raise ValueError(UNVERIFIED_RESUME)
    ids = parse_qs(urlparse(editor.url).query, keep_blank_values=True).get("resumeId", [])
    if len(ids) > 1:
        raise ValueError(HOTJOB_DELIVERY_MISMATCH)
    return ids[0].strip() if ids else ""


def _import_hotjob_editor_resume(task: Any, editor: Any, detail_url: str, upload: Any, field: Any,
                                 payload: dict[str, Any]) -> str:
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    try:
        with editor.expect_response(
            lambda response: _hotjob_upload_response(response, detail_url, "/wecruit/resume/upload/file/"), timeout=45000,
        ) as imported:
            _hotjob_upload_file(task, field, payload)
            confirm = editor.locator(".upload-status-modal .confirm-wrap:visible").filter(has_text=HOTJOB_REPLACE_RESUME)
            try:
                confirm.wait_for(state="visible", timeout=2500)
            except PlaywrightTimeout:
                pass
            else:
                proceed = _button(confirm, re.compile(r"^(?:继续|繼續)$"))
                if proceed is None:
                    raise ValueError("未找到 Hotjob 的简历替换确认按钮，已停止自动投递")
                task.check_cancelled()
                proceed.click(timeout=4000)
        response = imported.value
        try:
            result = response.json() if response.ok else {}
        except ValueError:
            result = {}
        parsed = result.get("data") if isinstance(result, dict) else None
        if not isinstance(parsed, dict) or str(result.get("state")) != "200" or not parsed.get("resumeDetail"):
            raise ValueError("Hotjob 未确认解析这份简历，已停止自动投递")
        resume_id = parsed.get("resumeId")
        if resume_id is not None and (type(resume_id) not in (str, int) or not resume_id or not str(resume_id).strip()):
            raise ValueError(HOTJOB_DELIVERY_MISMATCH)
        upload.locator(".resumeFileName").filter(has_text=re.compile(rf"^{re.escape(payload['name'])}$")).wait_for(
            state="visible", timeout=8000)
        editor.wait_for_load_state("networkidle", timeout=10000)
    except (PlaywrightError, TypeError):
        task.check_cancelled()
        raise ValueError("Hotjob 未确认将本次上传的简历导入编辑页，已停止自动投递") from None
    return str(resume_id).strip() if resume_id is not None else ""


def _prepare_hotjob_resume(task: Any, browser: Any, page: Any, detail_url: str, action: Any,
                           contact: dict[str, Any], role: str, *, playwright: Any) -> tuple[str, str]:
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    if not parse_qs(urlparse(detail_url).query).get("postId"):
        raise ValueError(UNVERIFIED_RESUME)
    description = _hotjob_role_description(task, page, role)
    task.set_step("optimize_resume", f"正在查找并检查“{role}”的投递简历")
    resume = task.optimize_resume(role, description[:50000], playwright=playwright)
    reviewed_resume_pdf(resume, role)
    task.check_cancelled()
    if page.is_closed() or page.url != detail_url:
        raise ValueError(UNVERIFIED_RESUME)
    existing = {tab: tab.url for tab in browser.pages if not tab.is_closed()}
    if action is not None:
        action.click(timeout=4000)
    uploaded_id = ""
    editor_seen = False
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        task.check_cancelled()
        for editor in reversed(browser.pages):
            if (editor.is_closed() or not _hotjob_resume_editor(editor, detail_url)
                    or (existing.get(editor) == editor.url and editor.opener() != page)):
                continue
            editor_seen = True
            editor_id = _hotjob_editor_id(editor, detail_url)
            if uploaded_id:
                if editor_id != uploaded_id:
                    raise ValueError(HOTJOB_DELIVERY_MISMATCH)
            else:
                upload = editor.locator(HOTJOB_EDITOR_UPLOAD)
                if not _visible_one(upload):
                    continue
                field = upload.locator("input[type=file]")
                if field.count() != 1 or not field.is_enabled():
                    continue
                editor_url = editor.url
                payload = _hotjob_resume_payload(resume, role, upload, field)
                if editor.url != editor_url or _hotjob_editor_id(editor, detail_url) != editor_id:
                    raise ValueError(UNVERIFIED_RESUME)
                uploaded_id = _import_hotjob_editor_resume(task, editor, detail_url, upload, field, payload)
                if editor_id and uploaded_id and editor_id != uploaded_id:
                    raise ValueError(HOTJOB_DELIVERY_MISMATCH)
            expected_id = uploaded_id or editor_id
            if not expected_id:
                raise ValueError("无法确认 Hotjob 导入的简历 ID，已停止自动投递")

            def verify_editor() -> None:
                nonlocal editor_id
                current = _hotjob_editor_id(editor, detail_url)
                if (current and current != expected_id) or (editor_id and not current):
                    raise ValueError(HOTJOB_DELIVERY_MISMATCH)
                editor_id = current

            verify_editor()
            try:
                editor.locator(APPLICATION_FIELDS).first.wait_for(state="visible", timeout=12000)
            except PlaywrightTimeout:
                raise ValueError("简历编辑表单尚未加载，已停止自动投递") from None
            verify_editor()
            editor.bring_to_front()
            fill_known_fields(editor, contact, resume_values(contact, role))
            while missing := _missing_required(editor, resume_editor=True):
                _wait_for_fields(task, editor, editor, missing, editor=True)
                verify_editor()
            save = _button(editor, HOTJOB_SAVE_RESUME)
            saved = editor.get_by_text(HOTJOB_RESUME_SAVED).first
            if save is None or saved.is_visible():
                raise ValueError(UNVERIFIED_RESUME)
            task.check_cancelled()
            verify_editor()
            save.click(timeout=4000)
            try:
                saved.wait_for(state="visible", timeout=5000)
            except PlaywrightError:
                task.check_cancelled()
                raise ValueError("招聘网站未确认保存导入的简历，已停止自动投递") from None
            params = parse_qs(urlparse(editor.url).query)
            if _hotjob_editor_id(editor, detail_url) != expected_id:
                raise ValueError(HOTJOB_DELIVERY_MISMATCH)
            task.set_step("fill_form", "已确认 Hotjob 保存本次导入的简历")
            return expected_id, "fast" if params.get("quickResume") == ["true"] else "full"
        if not uploaded_id and not page.is_closed() and page.url == detail_url:
            upload = page.locator(HOTJOB_RESUME_UPLOAD)
            if _visible_one(upload):
                if page.locator(".agreementUploadCon:visible input[type=checkbox]:not(:checked)").count():
                    wait_for_user(task, page, "declaration", "请在 Chrome 的简历上传窗口阅读上传声明，若同意请本人勾选声明前的复选框。",
                                  lambda: _visible_one(upload) and page.locator(".agreementUploadCon:visible input[type=checkbox]:checked").count()
                                  and not page.locator(".agreementUploadCon:visible input[type=checkbox]:not(:checked)").count())
                    if page.locator(".agreementUploadCon:visible input[type=checkbox]:not(:checked)").count():
                        raise ValueError(UNVERIFIED_RESUME)
                    deadline = time.monotonic() + 12
                    continue
                field = upload.locator("input[type=file]")
                if field.count() == 1 and field.is_enabled():
                    payload = _hotjob_resume_payload(resume, role, upload, field)
                    if page.url != detail_url:
                        raise ValueError(UNVERIFIED_RESUME)
                    uploaded_id = _import_hotjob_modal_resume(task, page, detail_url, field, payload)
                    deadline = time.monotonic() + 40
        browser_page = page if not page.is_closed() else next((tab for tab in browser.pages if not tab.is_closed()), None)
        if browser_page is None:
            break
        browser_page.wait_for_timeout(250)
    if editor_seen and not uploaded_id:
        raise ValueError("Hotjob 在线简历编辑页未提供可用的简历导入入口，已停止自动投递")
    raise ValueError(UNVERIFIED_RESUME)


class _HotjobDeliveryCheck:
    def __init__(self, detail_url: str, resume_id: str, resume_type: str) -> None:
        detail = urlparse(detail_url)
        self.pattern = re.compile(rf"^https://{re.escape(detail.netloc)}/delivery/resume/[^/?#]+(?:\?.*)?$")
        self.post_id = parse_qs(detail.query)["postId"][0]
        self.resume_id = resume_id
        self.resume_type = resume_type
        self.sent = False
        self.rejected = False
        self.before_send: Callable[[], None] | None = None
        self.error = HOTJOB_DELIVERY_MISMATCH

    def check_request(self, route: Any) -> None:
        from playwright.sync_api import Error as PlaywrightError

        if route.request.method != "POST":
            route.fallback()
            return
        if self.sent or self.rejected:
            route.abort()
            return
        try:
            data = route.request.post_data_json
        except (ValueError, TypeError, PlaywrightError):
            data = None
        if (isinstance(data, dict) and str(data.get("resumeId")) == self.resume_id
                and str(data.get("postId")) == self.post_id):
            if self.before_send:
                try:
                    self.before_send()
                except Exception as exc:
                    self.error = f"无法锁定投递记录，已阻止提交：{exc}"
                    self.rejected = True
                    route.abort()
                    return
            self.sent = True
            route.fallback()
            return
        self.rejected = True
        route.abort()

    def select_resume_type(self, delivery: Any) -> None:
        options = delivery.locator(".resumeSelect:visible input[type=radio]")
        if options.count():
            selected = delivery.locator(f'.resumeSelect:visible input[type=radio][value="{self.resume_type}"]')
            if selected.count() != 1:
                raise ValueError("Hotjob 当前投递窗口未提供刚保存的简历类型，已停止自动投递")
            if not selected.is_checked():
                selected.check(timeout=4000)


def _form_role_selector(page: Any) -> Any | None:
    selector = page.get_by_label(ROLE_FIELD)
    if _visible_one(selector) and selector.evaluate(
        "element => element.matches('select, [role=combobox]')"
    ):
        return selector
    selector = page.locator('select[name="position" i]:visible, select[name="role" i]:visible, '
                            'select[name="job" i]:visible, select[name="jobId" i]:visible, '
                            '[role=combobox][placeholder*="岗位"]:visible, [role=combobox][placeholder*="职位"]:visible')
    return selector if _visible_one(selector) else None


def _match_form_role(page: Any, selector: Any, requested: str, saved: list[str], rank: Any) -> tuple[str, str] | None:
    native = selector.evaluate("element => element.tagName") == "SELECT"
    if native:
        options = selector.locator('option:not([value=""])')
    else:
        if selector.get_attribute("aria-expanded") != "true":
            selector.click()
        options = page.get_by_role("option")
        options.first.wait_for(state="visible", timeout=3000)
    match = match_role(role_options(options), requested, saved, rank, exact_only=rank is None)
    if match is None:
        return None
    candidate, reason = match
    option = candidate["locator"]
    if native:
        if not option.evaluate("option => option.selected"):
            selector.select_option(index=option.evaluate("option => option.index"))
    else:
        option.click()
    return candidate["title"], reason


def _fill_contact(page: Any, contact: dict[str, Any]) -> None:
    for key, pattern in FIELDS.items():
        value = str(contact.get(key) or "").strip()
        if not value:
            continue
        candidates = [page.get_by_label(pattern), page.get_by_placeholder(pattern)]
        if key in {"email", "phone"}:
            candidates.append(page.locator(f"input[type={'email' if key == 'email' else 'tel'}]"))
        for field in candidates:
            if _visible_one(field):
                if not field.input_value().strip():
                    field.fill(value)
                break


def _wait_for_fields(task, page, scope, missing, *, editor=False):
    section = "简历编辑页" if editor else "岗位报名表"
    names = "、".join(missing)
    wait_for_user(task, page, "resume_fields" if editor else "form_fields",
                  f"请在 Chrome 的{section}中补齐或更正（{names}）。如有声明，请本人阅读后决定是否勾选。",
                  settled_fields(scope, lambda: not _missing_required(scope, resume_editor=editor)))


def _selected_option(selector):
    if not _visible_one(selector):
        return ""
    value = selector.evaluate("""el => el.value && (el.selectedOptions?.[0]?.label || el.value) || ''""").strip()
    return "" if value.startswith(("请", "--")) else value


def _wait_for_role(task, page, selector, role):
    if role:
        wait_for_user(task, page, "select_role", f"请在 Chrome 报名表的“应聘职位”下拉框中选择“{role}”。",
                      lambda: _selected_option(selector) == role)
    else:
        task.pause("无法唯一匹配岗位。请在 Chrome 报名表的“应聘职位”中选定一个岗位，核对无误后点“我已完成，继续自动投递”。",
                   step="select_role")
    chosen = _selected_option(selector)
    return chosen if not role or role == chosen else ""


def _logged_in(page):
    if LOGIN_PATH.search(urlparse(page.url).path) or page.locator(
            'input[type=password]:visible,input[autocomplete=one-time-code]:visible,input[placeholder*="验证码"]:visible').count():
        return False
    return (page.get_by_text(re.compile(r"^(?:安全退出|退出登录|注销登录|我的简历|个人中心|我的投递)$")).filter(visible=True).count()
            or page.locator('form:visible:has(input[type=file]), input[placeholder*="应聘职位"]:visible').count()
            or _opened_role(page)
            or page.get_by_text(re.compile(r"^(?:招聘岗位|岗位列表|职位列表|在线报名|岗位职责|职位描述)$")).filter(visible=True).count())


def _missing_required(page: Any, *, resume_editor: bool = False) -> list[str]:
    missing = []
    required = "input[required], select[required], textarea[required]"
    fields = page.locator(required + (", input[aria-required=true], select[aria-required=true], "
                                     "textarea[aria-required=true]" if resume_editor else ", [aria-required=true]"))
    for index in range(min(fields.count(), 50)):
        field = fields.nth(index)
        if not field.is_visible():
            continue
        kind = (field.get_attribute("type") or "").lower()
        if not field.is_enabled():
            continue
        if kind == "file" and not resume_editor:
            continue
        if kind == "radio":
            empty = field.evaluate("""field => !field.checked && (!field.name ||
                ![...document.getElementsByName(field.name)].some(option =>
                  option.type === 'radio' && option.form === field.form && option.checked))""")
        elif kind == "checkbox":
            empty = not field.is_checked()
        else:
            empty = field.evaluate("""el => !el.value?.trim() || el.matches(':invalid,[aria-invalid=true]') ||
                (el.tagName === 'SELECT' && /^(请选择|--)/.test(el.selectedOptions[0]?.label || ''))""")
        if empty:
            label = field.evaluate("""el => (el.getAttribute('aria-label') || el.labels?.[0]?.innerText ||
                el.closest('.el-form-item,.ant-form-item')?.querySelector('label')?.innerText ||
                el.placeholder || el.name || '').trim()""")
            if not label or len(label) > 36 or re.search(r"@|\d{7}", label):
                label = f"第{index + 1}个必填项"
            missing.append(label)
    return list(dict.fromkeys(missing))


def _match_list_role(page: Any, candidates: list[dict[str, Any]], task: Any,
                     saved_roles: list[str], report: Callable[[str, str], None]) -> tuple[dict[str, Any], str] | None:
    if not candidates or not getattr(task, "rank_roles", None):
        return match_role(candidates, task.role, saved_roles, exact_only=True)

    # 初筛只调整读取顺序，不能在看完全部候选前决定投递目标。
    choices = []
    if len(candidates) > ROLE_SHORTLIST_LIMIT and getattr(task, "shortlist_roles", None):
        task.check_cancelled()
        report("shortlist_roles", f"正在确定岗位详情读取顺序（共 {len(candidates)} 个岗位）")
        try:
            choices = task.shortlist_roles([item["title"] for item in candidates])
        except (ModelError, ValueError):
            report("shortlist_roles", "未取得优先顺序，继续读取全部候选岗位")
    pending = [candidates[index] for index in choices]
    remaining = [item for index, item in enumerate(candidates) if index not in choices]
    pending.extend(sorted(remaining, key=lambda item: not BROAD_ROLE.fullmatch(item["title"])))

    available = []
    for start in range(0, len(pending), ROLE_SHORTLIST_LIMIT):
        task.check_cancelled()
        details = read_role_details(
            page, pending[start:start + ROLE_SHORTLIST_LIMIT],
            report=lambda index, total, title: report(
                "read_role_details", f"正在读取岗位详情（{start + index}/{len(pending)}）：{title}"
            ),
            check_cancelled=task.check_cancelled,
        )
        available.extend(item for item in details if not item.get("unsafe_detail"))
    if not available:
        raise ValueError("无法核对岗位详情链接或岗位身份，请确认招聘网站的岗位列表")
    task.check_cancelled()
    report("rank_roles", f"正在核对 {len(available)} 个岗位的硬性条件并选择相对最匹配的岗位")
    match = match_role(available, task.role, rank=task.rank_roles)
    if match is None:
        raise ValueError("所选岗位在列表中不唯一，无法确认投递目标")
    return match


def _application_origin(url, entry):
    current, original = urlparse(url), urlparse(entry)
    return same_http_origin(url, entry) or (
        current.scheme == original.scheme == "https" and current.netloc == original.netloc
    )


def _application_title(page, expected):
    opened = _opened_role(page)
    if opened or not expected:
        return opened
    titles = page.locator("h1:visible,h2:visible,h3:visible,.job-title:visible,.position-title:visible")
    matches = titles.evaluate_all("""(nodes, expected) => nodes.filter(el =>
        !el.closest('li,a,button,[role=link],tr,[class*=job-card],[class*=job-item]') &&
        el.innerText.trim() === expected).length""", expected)
    return expected if matches == 1 else ""


def _prepare_http_form(page: Any, task: Any, role: str, contact: dict[str, Any],
                      state: JsonStateStore, record: ApplicationRecord, playwright: Any):
    url = page.url
    form = page.locator('form:visible:has(input[type=file])')
    if form.count() != 1:
        wait_for_user(task, page, "open_form", f"请在 Chrome 打开“{role}”的报名表，确保页面显示简历上传框。",
                      lambda: _visible_one(form) and _application_title(page, role) == role, navigate=True)
        return None
    field = form.locator('input[type=file]')
    submit = form.get_by_role("button", name=re.compile(r"^(提交申请|确认提交|提交报名|确认投递|提交简历|立即投递|提交)$"))

    destination = form.evaluate("form => form.action")

    def verify_form() -> None:
        if (page.url != url or form.count() != 1 or form.evaluate("form => form.action") != destination
                or not _application_origin(url, task.job.application_url)
                or not _visible_one(submit) or not submit.evaluate("""button => {
                    const form = button.form;
                    if (!form || form !== button.closest('form') || button.type !== 'submit'
                        || button.hasAttribute('formaction') || button.hasAttribute('formmethod')
                        || button.hasAttribute('formenctype')) return false;
                    return form.method === 'post' && new URL(form.action).origin === location.origin
                        && form.enctype === 'multipart/form-data';
                }""")):
            raise ValueError("无法核对报名表的提交地址或按钮，已停止自动投递")
        selector = _form_role_selector(form)
        current = (selector.evaluate("el => el.selectedOptions?.[0]?.label || el.value || ''")
                   if selector else _application_title(page, role))
        if current.strip() != role or _success(page):
            raise ValueError("无法确认当前报名表的岗位或提交状态，已停止自动投递")

    verify_form()
    if field.count() != 1 or not field.evaluate("""el => !el.files.length && el.name &&
            el.form === el.closest('form') && /简历|resume/i.test([el.name, el.id, el.ariaLabel,
                ...Array.from(el.labels || [], label => label.innerText)].join(' '))"""):
        raise ValueError("未找到唯一且为空的简历上传字段，已停止自动投递")
    if page.locator("form:visible").count() != 1:
        raise ValueError("当前页面有多个表单，无法确认资料填写范围")
    fill_known_fields(page, contact, resume_values(contact, role))
    missing = _missing_required(form)
    if missing:
        _wait_for_fields(task, page, form, missing)
        return None
    resume = task.prepare_application_resume(role, playwright=playwright)
    verify_file = attach_reviewed_resume(page, field, resume, role, before_upload=verify_form)
    if not submit.is_enabled() or not form.evaluate("form => form.checkValidity()"):
        raise ValueError("报名表未通过网站校验，已停止自动投递")

    def send():
        task.set_step("submit", "正在提交已核验的报名表并核对结果")
        verify_form()
        verify_file()
        if not submit.is_enabled() or not form.evaluate("form => form.checkValidity()"):
            raise ValueError("报名信息已变化，未提交")
        task.check_cancelled()
        state.begin_submission(record)
        submit.click()

    return send


def _submit_http_form(page, task, role, contact, state, record, playwright):
    send = _prepare_http_form(page, task, role, contact, state, record, playwright)
    if send is None:
        return False
    send()
    return True


def run_generic(task: Any, contact: dict[str, Any],
                state: JsonStateStore, browser_profile: str | Path) -> dict[str, str]:
    def report(step: str, message: str) -> None:
        if hasattr(task, "set_step"):
            task.set_step(step, message)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("请先安装 Playwright：pip install -e '.[apply]'") from exc

    job, requested_role = task.job, task.role
    initial = state.application_status(job.record_id, requested_role)
    if initial == "已投递":
        return {"status": "already_submitted"}
    if initial == "提交中":
        task.set_opened_role(requested_role)
        return {"status": "unverified", "detail": "上次提交结果待核实，已停止重复提交"}

    profile = Path(browser_profile).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            str(profile), headless=False, channel="chrome"
        )
        try:
            trusted_host = urlparse(job.application_url).hostname
            recent_form = _recent_form_visit(profile, trusted_host)
            last_form_visit = recent_form[1] if recent_form else 0
            page = next((candidate for candidate in reversed(browser.pages)
                         if not candidate.is_closed()
                         and urlparse(candidate.url).hostname == trusted_host
                         and "/resume/applicationView" in urlparse(candidate.url).path), None)
            if page is None:
                page = browser.new_page()
                page.goto(recent_form[0] if recent_form else job.application_url,
                          wait_until="domcontentloaded")
            report("open_site", "已打开招聘网站，正在检查页面")
            agent = agent_for(task)
            hotjob_tool = None
            entry_opened = False
            role_confirmed = False
            role_clicked = False
            checked_direct_role = ""
            selected_form = None
            hotjob_job_page = None
            reviewed_scope = None
            delivery_check = None
            visited_entries = set()
            saved_editors = set()
            opened_editors = set()
            role = getattr(task, "opened_role", "") or requested_role
            saved_roles = getattr(task, "target_roles", None) or [getattr(task, "target_role", "")]
            rank = getattr(task, "rank_roles", None)
            account_mode = getattr(task, "account_mode", "manual")
            while True:
                task.check_cancelled()
                if delivery_check is not None and delivery_check.rejected:
                    return {"status": "failed", "detail": delivery_check.error}
                page = (hotjob_job_page if hotjob_job_page is not None and not hotjob_job_page.is_closed()
                        else _active_page(browser, page))
                parsed = urlparse(page.url)
                if agent and agent.prepared and agent.prepared[0] != (page, page.url):
                    raise ValueError("上传后报名页面已变化，未提交")
                if parsed.scheme != "https" and not same_http_origin(page.url, job.application_url):
                    task.pause(f"当前页面与原投递地址不符。请在 Chrome 返回原招聘网站（{trusted_host}），核对地址后点“已核对网站，继续自动投递”。", step="site_check")
                    continue
                if parsed.hostname != trusted_host:
                    task.pause(f"招聘网站从 {trusted_host} 跳转到 {parsed.hostname}。请对照招聘公告核对新域名，确认可信后点“已核对网站，继续自动投递”。无法确认请取消任务。", step="site_check")
                    if page.url != parsed.geturl():
                        continue
                    trusted_host = parsed.hostname
                    continue
                hotjob_detail = parsed.scheme == "https" and is_hotjob_page(page.url, "posDetail")
                if hotjob_detail and page.locator(HOTJOB_WECHAT).filter(has_text="微信扫码").count():
                    page.bring_to_front()
                    task.pause("请用微信扫描自动投递打开的 Chrome 窗口中的登录二维码。登录成功后会自动继续投递。", step="wechat_login",
                               resume_when=lambda: _hotjob_login_ready(page, trusted_host))
                    entry_opened = False
                    continue
                if hotjob_detail:
                    title = page.locator(HOTJOB_TITLE).filter(has_text=re.compile(r"\S"))
                    try:
                        title.first.wait_for(state="visible", timeout=15000)
                    except Exception:
                        task.check_cancelled()
                        wait_for_user(task, page, "job_detail", "请在 Chrome 保持 Hotjob 岗位详情页打开。若页面空白，请刷新并等待岗位名称出现。", lambda: _visible_one(title))
                        continue
                if (parsed.hostname == "careersite.tupu360.com"
                        and "/resume/applicationView" in parsed.path
                        and not page.locator("input:visible").count()):
                    try:
                        page.locator("input:visible").first.wait_for(state="visible", timeout=20000)
                    except Exception:
                        wait_for_user(task, page, "open_form", "请在 Chrome 打开网申报名表，等待姓名等输入框显示。", lambda: page.locator("input:visible").count())
                    continue
                if job.application_url == lnjttz.LOGIN and lnjttz.account_page(page.url):
                    if agent and not agent.delegate(page, "account", "按用户已选的登录或注册方式进入招聘系统"):
                        continue
                    lnjttz.handle_account(page, task, contact, account_mode)
                    account_mode = "manual"
                    continue
                if (job.application_url == lnjttz.LOGIN and same_http_origin(page.url, lnjttz.LOGIN)
                        and parsed.path.rstrip("/") == "/jtzp_web"):
                    return lnjttz.apply_table(page, task, state, playwright, contact, agent=agent)
                password_count = page.locator("input[type=password]:visible").count()
                if LOGIN_PATH.search(parsed.path) or password_count:
                    if agent and not agent.delegate(page, "login", "检查已有登录状态，需要验证时请用户登录"):
                        continue
                    report("login", "正在检查招聘网站登录状态")
                    if parsed.scheme == "https" and _try_saved_login(page):
                        if "/resume/applicationView" not in urlparse(page.url).path:
                            page.goto(recent_form[0] if recent_form else job.application_url,
                                      wait_until="domcontentloaded")
                        continue
                    recent_form = _recent_form_visit(profile, trusted_host)
                    if recent_form and recent_form[1] > last_form_visit:
                        last_form_visit = recent_form[1]
                        page.goto(recent_form[0], wait_until="domcontentloaded")
                        continue
                    page.bring_to_front()

                    def login_complete():
                        if not browser.pages:
                            raise ValueError("招聘窗口已关闭，请重新打开任务")
                        browser.pages[-1].wait_for_timeout(1)
                        active = _active_page(browser, page)
                        return urlparse(active.url)[:2] == parsed[:2] and _logged_in(active)

                    task.pause(f"请在自动投递打开的 Chrome 窗口中登录招聘网站（{parsed.hostname}）。"
                               "登录成功后会自动继续。若仍停在此处，请点击“我已登录，继续自动投递”。", step="login",
                               resume_when=login_complete)
                    continue
                if _restore_tupu_draft(page):
                    continue
                if agent and not hotjob_detail:
                    if delivery_check is not None or is_hotjob_page(page.url, "resumeOperation"):
                        raise ValueError(HOTJOB_DELIVERY_MISMATCH)
                    result = agent.turn(page, contact, state, playwright)
                    if result is not None:
                        return result
                    continue
                if agent and hotjob_tool != (page, page.url):
                    if agent.selected and _opened_role(page) != agent.selected:
                        wait_for_user(task, page, "job_detail", f"请在 Chrome 返回 Hotjob 的“{agent.selected}”详情页，核对页面顶部岗位名称。",
                                      lambda: _opened_role(page) == agent.selected, navigate=True)
                        continue
                    if not agent.delegate(page, "hotjob", "使用 Hotjob 工具核对岗位、优化简历并投递"):
                        continue
                    hotjob_tool = (page, page.url)
                    if agent.selected:
                        role, role_confirmed, role_clicked = agent.selected, True, True
                editor_key = (page, page.url)
                if (not hotjob_detail and editor_key not in saved_editors and getattr(page, "frames", None)
                        and not is_hotjob_page(page.url, "resumeOperation")
                        and state.application_status(job.record_id, role) not in ("已投递", "提交中")):
                    if complete_visible_resume(page, task, contact, role):
                        saved_editors.add(editor_key)
                        entry_opened = False
                        continue
                    if editor_key not in opened_editors and open_requested_resume(page, task):
                        opened_editors.add(editor_key)
                        continue
                selector = _form_role_selector(page)
                if selector is not None and selected_form != (page, page.url):
                    report("rank_roles", "正在匹配表单中的可选岗位")
                    try:
                        if role_clicked or role_confirmed:
                            form_match = _match_form_role(page, selector, role, [], None)
                        else:
                            form_match = _match_form_role(page, selector, role, saved_roles, rank)
                    except NoSuitableRole:
                        raise
                    except Exception:
                        task.check_cancelled()
                        form_match = None
                    if form_match is None:
                        manual_role = _wait_for_role(task, page, selector, role if role_clicked or role_confirmed else "")
                        if _active_page(browser, page) != page or page.url != parsed.geturl():
                            continue
                        if not manual_role or manual_role.startswith("请"):
                            continue
                        form_match = (manual_role, "用户已确认")
                    role, reason = form_match
                    role_confirmed = True
                    selected_form = (page, page.url)
                    report("select_role", f"已选择表单岗位：{role}（{reason}）")
                    if hasattr(task, "set_opened_role"):
                        task.set_opened_role(role)
                    continue
                opened_role = role if selector is not None else _opened_role(page)
                if opened_role:
                    if role_clicked:
                        if not match_role([{"title": opened_role, "context": opened_role}], role, exact_only=True):
                            wait_for_user(task, page, "job_detail", f"当前显示“{opened_role}”。请在 Chrome 返回“{role}”的详情页。",
                                          lambda: _opened_role(page) == role, navigate=True)
                            continue
                    role = opened_role
                    role_confirmed = True
                    report("select_role", f"已确认页面岗位：{role}")
                    if hasattr(task, "set_opened_role"):
                        task.set_opened_role(role)
                match_error = ""
                hotjob_list = is_hotjob_page(page.url, "school", "social")
                if not role_confirmed and not role_clicked:
                    try:
                        if hotjob_list:
                            report("open_site", "正在读取招聘网站的职位列表和分页")
                        candidates = visible_role_candidates(page, requested_role, job.company)
                        if hotjob_list and not candidates:
                            raise ValueError(f"招聘网站未显示“{job.company}”的可选岗位")
                        match = _match_list_role(page, candidates, task, saved_roles, report)
                        if match is not None:
                            candidate, reason = match
                            task.check_cancelled()
                            report("select_role", f"正在打开匹配岗位：{candidate['title']}（{reason}）")
                            role_confirmed = click_role_candidate(page, candidate)
                            role = candidate["title"]
                            role_clicked = True
                            if hasattr(task, "set_target_role"):
                                task.set_target_role(role, candidate.get("description", ""))
                            continue
                    except NoSuitableRole:
                        raise
                    except (ValueError, ModelError) as exc:
                        if page.url != parsed.geturl():
                            continue
                        match_error = str(exc)
                    except Exception as exc:
                        task.check_cancelled()
                        wait_for_user(task, page, "job_detail", f"岗位页面读取中断。请从 Chrome 岗位列表重新打开“{role}”的详情页。",
                                      lambda: _application_title(page, role) == role, navigate=True)
                        continue
                if (parsed.hostname == "careersite.tupu360.com"
                        and "/resume/applicationView" in parsed.path and not opened_role):
                    wait_for_user(task, page, "open_form", "请在 Chrome 打开网申表，等待“应聘职位”显示具体岗位名称。", lambda: _opened_role(page))
                    continue
                if not role_confirmed and (match_error or not _role_visible(page, role)):
                    navigation = None if hotjob_list else _entry(page, ROLE_LIST)
                    if not hotjob_list and navigation is None and not page.locator(APPLICATION_FIELDS).count():
                        navigation = _entry(page, NAVIGATION_ENTRY) or _entry(page, links_only=True)
                    if navigation is not None and page.url not in visited_entries:
                        visited_entries.add(page.url)
                        report("open_form", "正在打开招聘网站的岗位列表或报名入口")
                        navigation.click()
                        continue
                    failure = match_error or f"未能自动确认“{role}”岗位"
                    wait_for_user(task, page, "job_detail", f"{failure}。请在 Chrome 打开“{role}”的岗位详情或报名表。",
                                  lambda: _application_title(page, role) == role, navigate=True)
                    if (_active_page(browser, page) == page and page.url == parsed.geturl()
                            and page.locator(APPLICATION_FIELDS).count()):
                        role_confirmed = True
                    role_clicked = False
                    continue
                status = state.application_status(job.record_id, role)
                if status == "已投递":
                    return {"status": "already_submitted"}
                record = ApplicationRecord.submission(job, role, requested_role)
                if hotjob_detail and _hotjob_success_visible(page, after_submit=True):
                    break
                if status == "提交中":
                    return {"status": "unverified", "detail": "上次提交结果待核实，已阻止重复投递"}
                if rank and not role_clicked and selected_form is None and checked_direct_role != role:
                    report("rank_roles", f"正在核对“{role}”的硬性条件")
                    description = _hotjob_role_description(task, page, role) if hotjob_detail else ""
                    match_role([{"title": role, "context": description or job.company}], role, rank=rank)
                    task.check_cancelled()
                    checked_direct_role = role
                delivery = None
                if hotjob_detail:
                    if page.locator(HOTJOB_NOTICE).count():
                        wait_for_user(task, page, "declaration", "请在 Chrome 阅读“投递须知”，若同意请本人确认并进入简历选择窗口。",
                                      lambda: not page.locator(HOTJOB_NOTICE).count() and page.locator(HOTJOB_DELIVERY).count())
                        continue
                    dialog = page.locator(HOTJOB_DELIVERY)
                    if _visible_one(dialog):
                        delivery = dialog
                        empty = dialog.locator(".resumeEmpty:visible")
                        incomplete = dialog.locator(".resumeCon .contentTitle-complete:visible").filter(
                            has_text="不符合投递要求")
                        if reviewed_scope != (page.url, role):
                            detail_url = page.url
                            if empty.count():
                                action = (_button(empty, HOTJOB_CREATE_FULL_RESUME)
                                          or _button(empty, HOTJOB_CREATE_RESUME))
                            else:
                                edit = dialog.locator(".resumeCon .resumeEdit p:visible")
                                action = edit if _visible_one(edit) else None
                            if action is None and not _visible_one(page.locator(HOTJOB_RESUME_UPLOAD)):
                                return {"status": "failed", "detail": UNVERIFIED_RESUME}
                            report("fill_form", "正在准备当前岗位的投递简历")
                            editor_resume = _prepare_hotjob_resume(task, browser, page, detail_url, action, contact, role,
                                                                  playwright=playwright)
                            if delivery_check is not None:
                                browser.unroute(delivery_check.pattern, delivery_check.check_request)
                            delivery_check = _HotjobDeliveryCheck(detail_url, *editor_resume)
                            delivery_check.before_send = lambda record=record: state.begin_submission(record)
                            browser.route(delivery_check.pattern, delivery_check.check_request)
                            reviewed_scope = (detail_url, role)
                            task.check_cancelled()
                            if page.is_closed() or page.url != detail_url:
                                page = browser.new_page()
                                page.goto(detail_url, wait_until="domcontentloaded")
                            else:
                                page.reload(wait_until="domcontentloaded")
                            hotjob_job_page = page
                            entry_opened = False
                            continue
                        if delivery_check is not None:
                            delivery_check.select_resume_type(dialog)
                        if empty.count() or incomplete.count():
                            return {"status": "failed", "detail": "网站仍显示简历不符合投递要求，已停止自动投递"}
                if delivery is None and not entry_opened and not page.locator(APPLICATION_FIELDS).count():
                    entry = _entry(page) if hotjob_detail else _entry(page, links_only=True)
                    if entry is not None:
                        report("open_form", "正在打开投递表单")
                        entry.click()
                        entry_opened = True
                        if hotjob_detail and page.url == parsed.geturl():
                            outcome = page.locator(f"{HOTJOB_WECHAT}, {HOTJOB_DELIVERY}, {HOTJOB_NOTICE}, "
                                                   f"{HOTJOB_APPLIED}, {HOTJOB_SUCCESS_MODAL}")
                            try:
                                outcome.first.wait_for(state="visible", timeout=12000)
                            except Exception:
                                task.check_cancelled()
                        continue
                if hotjob_detail and delivery is None:
                    wait_for_user(task, page, "open_form", f"请在 Chrome 的“{role}”详情页打开简历选择窗口，停在选择简历这一步。",
                                  lambda: page.locator(f"{HOTJOB_DELIVERY}, {HOTJOB_NOTICE}, {HOTJOB_WECHAT}").count())
                    continue
                if same_http_origin(page.url, job.application_url) or (
                    not hotjob_detail and _application_origin(page.url, job.application_url)
                    and page.locator('form:visible[method="post" i][enctype="multipart/form-data" i]:has(input[type=file])').count() == 1
                ):
                    if not _submit_http_form(page, task, role, contact, state, record, playwright):
                        continue
                    try:
                        page.get_by_text(SUCCESS).first.wait_for(state="visible", timeout=15000)
                    except Exception:
                        return {"status": "unverified", "detail": "已点击投递，但未确认成功，请在招聘网站核实"}
                    if _application_origin(page.url, job.application_url) and _success(page):
                        break
                    return {"status": "unverified", "detail": "无法核对投递结果，请在招聘网站核实"}
                if delivery is None or reviewed_scope != (page.url, role):
                    return {"status": "failed", "detail": UNVERIFIED_RESUME}
                report("fill_form", "正在识别并填写资料字段")
                fill_known_fields(page, contact, resume_values(contact, role))
                missing = _missing_required(page)
                if missing:
                    _wait_for_fields(task, page, page, missing)
                    continue
                next_step = _button(delivery, HOTJOB_NEXT) if delivery is not None else None
                if next_step is not None:
                    before = delivery.inner_text()
                    task.check_cancelled()
                    next_step.click()
                    try:
                        page.wait_for_function("text => document.querySelector('.deliveryModal')?.innerText !== text",
                                               arg=before, timeout=10000)
                    except Exception:
                        task.check_cancelled()
                        if delivery_check is not None and delivery_check.rejected:
                            return {"status": "failed", "detail": delivery_check.error}
                        wait_for_user(task, page, "open_form", "请在 Chrome 的投递窗口按红色提示更正资料，点击网站的“下一步”，停在下一页。",
                                      lambda: _visible_one(delivery) and _button(delivery, HOTJOB_SUBMIT) is not None)
                    continue
                submit = _button(delivery, HOTJOB_SUBMIT)
                if submit is None:
                    return {"status": "failed", "detail": "未找到唯一可用的投递按钮，已停止自动投递"}
                task.check_cancelled()
                if agent:
                    agent.selected = role
                    if not agent.delegate(page, "submit", "复核 Hotjob 岗位和简历版本后提交一次"):
                        raise ValueError(HOTJOB_DELIVERY_MISMATCH)
                report("submit", "正在点击招聘网站的投递按钮并核对结果")
                submit.click()
                if hotjob_job_page is None or page.is_closed():
                    page = _active_page(browser, page)
                try:
                    if hotjob_detail and is_hotjob_page(page.url, "posDetail"):
                        page.get_by_text(HOTJOB_SUCCESS).or_(page.locator(f"{HOTJOB_APPLIED}, {HOTJOB_SUCCESS_MODAL}")).first.wait_for(
                            state="visible", timeout=15000)
                        if _hotjob_success_visible(page, after_submit=True):
                            break
                    else:
                        page.get_by_text(re.compile("投递成功|申请成功|提交成功|提交完成|报名成功|已投递|已报名|问卷已提交|答卷已提交|感谢参与|感谢填写")).first.wait_for(
                            state="visible", timeout=15000
                        )
                except Exception:
                    if delivery_check is not None and delivery_check.rejected:
                        return {"status": "failed", "detail": delivery_check.error}
                    return {"status": "unverified", "detail": "已点击投递，但未确认成功；请在招聘网站核实"}
                if _success(page):
                    break
                return {"status": "unverified", "detail": "网站出现提示，但未确认投递成功；请人工核实"}
        finally:
            browser.close()

    if delivery_check is not None and not delivery_check.sent:
        return {"status": "unverified", "detail": "未确认 Hotjob 的投递请求使用已核验的简历版本"}
    state.upsert_application(record)
    return {"status": "submitted"}
