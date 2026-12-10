from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .form_autofill import fill_known_fields
from .storage import ApplicationRecord, JsonStateStore


ENTRY = re.compile(r"报名入口|立即报名|立即申请|立即投递|投递简历|申请职位|应聘岗位")
SUBMIT = re.compile(r"提交申请|提交简历|确认投递|立即投递|投递简历|提交报名|提交审核|申请职位|^提交$")
SUCCESS = re.compile(r"(?:^|\n)\s*(?:投递成功|申请成功|提交成功|提交完成|报名成功|已投递|已报名|问卷已提交|答卷已提交|感谢参与|感谢填写)\s*(?:\n|$)")
LOGIN_PATH = re.compile(r"/(?:login|signin|sign-in|register|signup)(?:/|$)", re.I)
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
        if candidate.url.startswith(("about:blank", "chrome://newtab")):
            continue
        return candidate
    return current


def _success(page: Any) -> bool:
    return bool(SUCCESS.search(page.locator("body").inner_text()))


def _role_visible(page: Any, role: str) -> bool:
    matches = page.get_by_text(role, exact=True)
    if any(matches.nth(index).is_visible() for index in range(min(matches.count(), 10))):
        return True
    headings = page.locator("h1,h2")
    return any(role in text for text in headings.all_text_contents()[:10]) if headings.count() else False


def _button(page: Any, pattern: re.Pattern[str]) -> Any | None:
    matches = page.get_by_role("button", name=pattern)
    visible = [matches.nth(index) for index in range(min(matches.count(), 20))
               if matches.nth(index).is_visible() and matches.nth(index).is_enabled()]
    return visible[0] if len(visible) == 1 else None


def _entry(page: Any) -> Any | None:
    matches = []
    for kind in ("button", "link"):
        locator = page.get_by_role(kind, name=ENTRY)
        matches.extend(locator.nth(index) for index in range(min(locator.count(), 20))
                       if locator.nth(index).is_visible())
    return matches[0] if len(matches) == 1 else None


def _select_role(page: Any, role: str) -> bool:
    selector = page.get_by_label(re.compile(r"岗位|职位"))
    if selector.count() != 1 or not selector.is_visible():
        return True
    if selector.evaluate("element => element.tagName") != "SELECT":
        return False
    if role not in [item.strip() for item in selector.locator("option").all_text_contents()]:
        return False
    selector.select_option(label=role)
    return True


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


def _missing_required(page: Any) -> list[str]:
    missing = []
    fields = page.locator("input[required], select[required], textarea[required], [aria-required=true]")
    for index in range(min(fields.count(), 50)):
        field = fields.nth(index)
        if not field.is_visible():
            continue
        kind = (field.get_attribute("type") or "").lower()
        if kind == "file":
            continue
        if kind in {"checkbox", "radio"}:
            empty = not field.is_checked()
        else:
            empty = not field.input_value().strip()
        if empty:
            label = field.get_attribute("aria-label") or field.get_attribute("placeholder") or field.get_attribute("name") or "必填项"
            missing.append(label)
    return list(dict.fromkeys(missing))


def run_generic(task: Any, contact: dict[str, Any],
                state: JsonStateStore, browser_profile: str | Path) -> dict[str, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("请先安装 Playwright：pip install -e '.[apply]'") from exc

    job, role = task.job, task.role
    application_id = f"{job.record_id}:{role}"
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
            page = browser.new_page()
            page.goto(job.application_url, wait_until="domcontentloaded")
            trusted_host = urlparse(job.application_url).hostname
            manual_upload = False
            manual_submit = False
            entry_opened = False
            role_confirmed = False
            while True:
                task.check_cancelled()
                page = _active_page(browser, page)
                parsed = urlparse(page.url)
                if parsed.scheme != "https":
                    task.pause("当前页面不是 HTTPS；请在安全的招聘页面完成投递后继续")
                    continue
                if parsed.hostname != trusted_host:
                    task.pause(f"已跳转到 {parsed.hostname}；请确认这是该岗位的招聘网站，确认后点继续")
                    trusted_host = parsed.hostname
                    continue
                if LOGIN_PATH.search(parsed.path) or page.locator("input[type=password]:visible").count():
                    task.pause("请在招聘网站完成注册、登录和验证码，完成后点继续")
                    continue
                if manual_submit and _success(page):
                    break
                if not role_confirmed and not _role_visible(page, role):
                    role_link = page.get_by_role("link", name=role, exact=True)
                    if _visible_one(role_link):
                        role_link.click()
                        continue
                    task.pause(f"请进入“{role}”的投递页面并确认岗位，完成后点继续")
                    role_confirmed = True
                    continue
                if not entry_opened and not page.locator("input:not([type=hidden]):not([type=file]),textarea,select").count():
                    entry = _entry(page)
                    if entry is not None:
                        entry.click()
                        entry_opened = True
                        continue
                if not _select_role(page, role):
                    task.pause(f"请在表单中选择“{role}”岗位，完成后点继续")
                    continue
                fill_known_fields(page, contact)
                uploads = page.locator("input[type=file]")
                if uploads.count() and not manual_upload:
                    task.pause("请在招聘网站手动上传所需文件，完成后点继续")
                    manual_upload = True
                    continue
                missing = _missing_required(page)
                if missing:
                    task.pause("请填写必填项：" + "、".join(missing[:8]) + "；完成后点继续")
                    continue
                submit = _button(page, SUBMIT)
                if submit is None:
                    task.pause("请核对全部必填项并在招聘网站手动提交，看到成功结果后点继续")
                    manual_submit = True
                    continue
                task.check_cancelled()
                submit.click()
                page = _active_page(browser, page)
                try:
                    page.get_by_text(re.compile("投递成功|申请成功|提交成功|提交完成|报名成功|已投递|已报名|问卷已提交|答卷已提交|感谢参与|感谢填写")).first.wait_for(
                        state="visible", timeout=15000
                    )
                except Exception:
                    return {"status": "unverified", "detail": "已点击投递，但未确认成功；请在招聘网站核实"}
                if _success(page):
                    break
                return {"status": "unverified", "detail": "网站出现提示，但未确认投递成功；请人工核实"}
        finally:
            browser.close()

    state.upsert_application(ApplicationRecord(
        application_id=application_id, company=job.company, role=role,
        jd_link=job.announcement_url, applied_at=date.today().isoformat(),
        match_score=None, role_type="", status="已投递",
    ))
    return {"status": "submitted"}
