from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .form_autofill import fill_known_fields
from .llm import ModelError
from .resume_check import UNVERIFIED_RESUME
from .resume_upload import accepted_resume_formats, reviewed_resume_file, reviewed_resume_pdf
from .role_selection import (
    NoSuitableRole, RoleMatchUncertain, click_role_candidate, is_hotjob_page, match_role, read_role_details,
    role_options, visible_role_candidates,
)
from .storage import ApplicationRecord, JsonStateStore


ENTRY = re.compile(r"报名入口|立即报名|立即申请|立即投递|投递简历|申请职位|应聘岗位")
NAVIGATION_ENTRY = re.compile(r"^(?:报名入口|网上报名|前往报名|进入报名|进入网申|网申入口)$")
ROLE_LIST = re.compile(r"^(?:查看职位|查看岗位|岗位列表|职位列表|招聘岗位|招聘职位|校招岗位|在招职位|岗位查询|职位搜索|校园招聘)$")
ROLE_FIELD = re.compile(r"^(?:请选择)?(?:应聘|申请|投递|报考|招聘)?(?:岗位|职位)(?:名称)?[：:*\s]*$")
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
    return description or task.target_role_descriptions.get(role, "")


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


def _import_hotjob_editor_resume(task: Any, editor: Any, detail_url: str, upload: Any, field: Any,
                                 payload: dict[str, Any]) -> None:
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
        upload.locator(".resumeFileName").filter(has_text=re.compile(rf"^{re.escape(payload['name'])}$")).wait_for(
            state="visible", timeout=8000)
        editor.wait_for_load_state("networkidle", timeout=10000)
    except (PlaywrightError, TypeError):
        task.check_cancelled()
        raise ValueError("Hotjob 未确认将本次上传的简历导入编辑页，已停止自动投递") from None
    if not _hotjob_resume_editor(editor, detail_url):
        raise ValueError(UNVERIFIED_RESUME)


def _prepare_hotjob_resume(task: Any, browser: Any, page: Any, detail_url: str, action: Any,
                           contact: dict[str, Any], role: str, *, playwright: Any) -> tuple[str, str]:
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    if not parse_qs(urlparse(detail_url).query).get("postId"):
        raise ValueError(UNVERIFIED_RESUME)
    description = _hotjob_role_description(task, page, role)
    if not description.strip():
        raise ValueError(f"未读取到“{role}”的岗位职责或任职要求")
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
            if uploaded_id:
                if parse_qs(urlparse(editor.url).query).get("resumeId") != [uploaded_id]:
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
                if editor.url != editor_url:
                    raise ValueError(UNVERIFIED_RESUME)
                _import_hotjob_editor_resume(task, editor, detail_url, upload, field, payload)
            try:
                editor.locator(APPLICATION_FIELDS).first.wait_for(state="visible", timeout=12000)
            except PlaywrightTimeout:
                raise ValueError("简历编辑表单尚未加载，已停止自动投递") from None
            if not _hotjob_resume_editor(editor, detail_url):
                raise ValueError(UNVERIFIED_RESUME)
            editor.bring_to_front()
            fill_known_fields(editor, contact)
            save = _button(editor, HOTJOB_SAVE_RESUME)
            missing = _missing_required(editor, resume_editor=True)
            if missing:
                raise ValueError("招聘网站的简历编辑器缺少必填项（" + "、".join(missing[:6]) + "），已停止自动投递")
            saved = editor.get_by_text(HOTJOB_RESUME_SAVED).first
            if save is None or saved.is_visible():
                raise ValueError(UNVERIFIED_RESUME)
            task.check_cancelled()
            save.click(timeout=4000)
            try:
                saved.wait_for(state="visible", timeout=5000)
            except PlaywrightError:
                task.check_cancelled()
                raise ValueError("招聘网站未确认保存导入的简历，已停止自动投递") from None
            params = parse_qs(urlparse(editor.url).query)
            resume_id = params.get("resumeId", [""])[0]
            if not _hotjob_resume_editor(editor, detail_url) or not resume_id:
                raise ValueError("未能确认 Hotjob 保存后的在线简历版本，已停止自动投递")
            if uploaded_id and resume_id != uploaded_id:
                raise ValueError(HOTJOB_DELIVERY_MISMATCH)
            task.set_step("fill_form", "已确认 Hotjob 保存本次导入的简历")
            return resume_id, "fast" if params.get("quickResume") == ["true"] else "full"
        if not uploaded_id and not page.is_closed() and page.url == detail_url:
            upload = page.locator(HOTJOB_RESUME_UPLOAD)
            if _visible_one(upload):
                if page.locator(".agreementUploadCon:visible input[type=checkbox]:not(:checked)").count():
                    task.pause("招聘网站需要确认简历上传声明。请阅读并按需确认，完成后点继续")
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
    match = match_role(role_options(options), requested, saved, rank)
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
        if resume_editor and not field.is_enabled():
            continue
        if kind == "file" and not resume_editor:
            continue
        if resume_editor and kind == "radio":
            empty = field.evaluate("""field => !field.checked && (!field.name ||
                ![...document.getElementsByName(field.name)].some(option =>
                  option.type === 'radio' && option.form === field.form && option.checked))""")
        elif kind in {"checkbox", "radio"}:
            empty = not field.is_checked()
        else:
            empty = not field.input_value().strip()
        if empty:
            label = field.get_attribute("aria-label") or field.get_attribute("placeholder") or field.get_attribute("name") or "必填项"
            missing.append(label)
    return list(dict.fromkeys(missing))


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
    application_id = f"{job.record_id}:{requested_role}"
    if any(item.application_id == application_id and item.status == "已投递"
           for item in state.list_applications()):
        return {"status": "already_submitted"}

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
            entry_opened = False
            role_confirmed = False
            role_clicked = False
            selected_form = None
            hotjob_job_page = None
            reviewed_scope = None
            delivery_check = None
            visited_entries = set()
            role = getattr(task, "opened_role", "") or requested_role
            saved_roles = getattr(task, "target_roles", None) or [getattr(task, "target_role", "")]
            rank = getattr(task, "rank_roles", None)
            shortlist = getattr(task, "shortlist_roles", None)
            while True:
                task.check_cancelled()
                if delivery_check is not None and delivery_check.rejected:
                    return {"status": "failed", "detail": HOTJOB_DELIVERY_MISMATCH}
                page = (hotjob_job_page if hotjob_job_page is not None and not hotjob_job_page.is_closed()
                        else _active_page(browser, page))
                parsed = urlparse(page.url)
                if parsed.scheme != "https":
                    task.pause("当前页面不是 HTTPS；请在安全的招聘页面完成投递后继续")
                    continue
                if parsed.hostname != trusted_host:
                    task.pause(f"已跳转到 {parsed.hostname}；请确认这是该岗位的招聘网站，确认后点继续")
                    trusted_host = parsed.hostname
                    continue
                hotjob_detail = is_hotjob_page(page.url, "posDetail")
                if hotjob_detail and page.locator(HOTJOB_WECHAT).filter(has_text="微信扫码").count():
                    page.bring_to_front()
                    task.pause("请在招聘网站用微信扫码登录，登录成功后会自动继续投递。", step="wechat_login",
                               resume_when=lambda: _hotjob_login_ready(page, trusted_host))
                    entry_opened = False
                    continue
                if hotjob_detail:
                    title = page.locator(HOTJOB_TITLE).filter(has_text=re.compile(r"\S"))
                    try:
                        title.first.wait_for(state="visible", timeout=15000)
                    except Exception:
                        task.check_cancelled()
                        task.pause("招聘网站的岗位详情尚未加载，请确认页面显示后点继续")
                        continue
                if (parsed.hostname == "careersite.tupu360.com"
                        and "/resume/applicationView" in parsed.path
                        and not page.locator("input:visible").count()):
                    try:
                        page.locator("input:visible").first.wait_for(state="visible", timeout=20000)
                    except Exception:
                        task.pause("网申页面尚未加载出表单，请确认页面显示后点继续")
                    continue
                password_count = page.locator("input[type=password]:visible").count()
                if LOGIN_PATH.search(parsed.path) or password_count:
                    report("login", "正在检查招聘网站登录状态")
                    if _try_saved_login(page):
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
                    task.pause("请在自动投递打开的 Chrome 窗口完成登录；当前任务页面仍显示登录表单，完成后点继续")
                    continue
                if _restore_tupu_draft(page):
                    continue
                selector = _form_role_selector(page)
                if selector is not None and selected_form != (page, page.url):
                    report("rank_roles", "正在匹配表单中的可选岗位")
                    try:
                        form_match = _match_form_role(page, selector, role, saved_roles, rank)
                    except NoSuitableRole:
                        raise
                    except Exception:
                        task.check_cancelled()
                        form_match = None
                    if form_match is None:
                        task.pause(f"表单中未能自动匹配“{role}”。请在招聘网站选择并确认岗位，完成后点继续")
                        if _active_page(browser, page) != page or page.url != parsed.geturl():
                            continue
                        manual_role = selector.evaluate("""element =>
                            element.selectedOptions?.[0]?.label || element.value || ''""").strip()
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
                        if not match_role([{"title": opened_role, "context": opened_role}], role):
                            task.pause(f"当前页面的岗位是“{opened_role}”。请打开“{role}”的投递页面后点继续")
                            continue
                    else:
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
                        match = match_role(candidates, requested_role, saved_roles, exact_only=True)
                        if match is None and candidates and rank is not None and shortlist is not None:
                            task.check_cancelled()
                            report("shortlist_roles", f"正在按岗位名称与职业规划初筛（共 {len(candidates)} 个岗位）")
                            choices = shortlist([item["title"] for item in candidates])
                            if not choices:
                                raise ValueError("岗位名称初筛未找到与职业规划匹配的候选")
                            task.check_cancelled()
                            details = read_role_details(
                                page, [candidates[index] for index in choices],
                                report=lambda index, total, title: report(
                                    "read_role_details", f"正在读取岗位详情（{index}/{total}）：{title}"
                                ),
                                check_cancelled=task.check_cancelled,
                            )
                            readable = [item for item in details if item.get("description") and item.get("detail_url")]
                            if not readable:
                                raise ValueError("初筛岗位的详情未读到职责或任职要求")
                            report("rank_roles", f"正在结合职业规划比较 {len(readable)} 个岗位的职责与任职要求")
                            try:
                                match = match_role(readable, "", rank=rank)
                            except (NoSuitableRole, RoleMatchUncertain) as exc:
                                if len(readable) < len(choices):
                                    raise ValueError("部分候选岗位详情未读取，暂无法确认是否有合适岗位") from exc
                                raise NoSuitableRole(str(exc)) from exc
                            if match is None:
                                raise ValueError("根据岗位详情无法确认唯一匹配的岗位")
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
                        task.pause(f"岗位页面读取中断：{str(exc).splitlines()[0][:160]}。请确认页面可打开后点继续")
                        continue
                if (parsed.hostname == "careersite.tupu360.com"
                        and "/resume/applicationView" in parsed.path and not opened_role):
                    task.pause("未能读取当前表单的“应聘职位”，请确认页面已加载后点继续")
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
                    task.pause(f"{failure}。请打开对应岗位的详情或投递表单并确认岗位，完成后点继续")
                    if (_active_page(browser, page) == page and page.url == parsed.geturl()
                            and page.locator(APPLICATION_FIELDS).count()):
                        role_confirmed = True
                    role_clicked = False
                    continue
                if any(item.application_id.startswith(f"{job.record_id}:")
                       and item.role == role and item.status == "已投递"
                       for item in state.list_applications()):
                    return {"status": "already_submitted"}
                delivery = None
                if hotjob_detail:
                    if _hotjob_success_visible(page):
                        break
                    if page.locator(HOTJOB_NOTICE).count():
                        task.pause("请阅读并确认招聘网站的投递须知，完成后点继续")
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
                    task.pause("请在招聘网站打开该岗位的投递表单，显示后点继续自动投递")
                    continue
                if delivery is None or reviewed_scope != (page.url, role):
                    return {"status": "failed", "detail": UNVERIFIED_RESUME}
                report("fill_form", "正在识别并填写资料字段")
                fill_known_fields(page, contact)
                missing = _missing_required(page)
                if missing:
                    task.pause("请填写必填项：" + "、".join(missing[:8]) + "；完成后点继续")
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
                            return {"status": "failed", "detail": HOTJOB_DELIVERY_MISMATCH}
                        task.pause("招聘网站没有进入投递的下一步，请检查当前步骤的资料，完成后点继续")
                    continue
                submit = _button(delivery, HOTJOB_SUBMIT)
                if submit is None:
                    return {"status": "failed", "detail": "未找到唯一可用的投递按钮，已停止自动投递"}
                task.check_cancelled()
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
                        return {"status": "failed", "detail": HOTJOB_DELIVERY_MISMATCH}
                    return {"status": "unverified", "detail": "已点击投递，但未确认成功；请在招聘网站核实"}
                if _success(page):
                    break
                return {"status": "unverified", "detail": "网站出现提示，但未确认投递成功；请人工核实"}
        finally:
            browser.close()

    if delivery_check is not None and not delivery_check.sent:
        return {"status": "unverified", "detail": "未确认 Hotjob 的投递请求使用已核验的简历版本"}
    state.upsert_application(ApplicationRecord(
        application_id=application_id, company=job.company, role=role,
        jd_link=job.announcement_url, applied_at=date.today().isoformat(),
        match_score=None, role_type="", status="已投递",
    ))
    return {"status": "submitted"}
