from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .form_autofill import fill_known_fields
from .llm import ModelError
from .role_selection import click_role_candidate, read_role_details, visible_role_candidates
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
    if any(matches.nth(index).is_visible() for index in range(min(matches.count(), 10))):
        return True
    headings = page.locator("h1,h2")
    return any(role in text for text in headings.all_text_contents()[:10]) if headings.count() else False


def _opened_role(page: Any) -> str:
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
            manual_upload = False
            manual_submit = False
            entry_opened = False
            role_confirmed = False
            recommendation_attempted = False
            role = getattr(task, "opened_role", "") or requested_role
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
                opened_role = _opened_role(page)
                if opened_role:
                    role = opened_role
                    role_confirmed = True
                    report("select_role", f"已确认页面岗位：{role}")
                    if hasattr(task, "set_opened_role"):
                        task.set_opened_role(role)
                    if any(item.application_id.startswith(f"{job.record_id}:")
                           and item.role == role and item.status == "已投递"
                           for item in state.list_applications()):
                        return {"status": "already_submitted"}
                if manual_submit and _success(page):
                    break
                if (requested_role.endswith("类") and not opened_role
                        and not recommendation_attempted):
                    report("rank_roles", "正在比较招聘网站上的具体岗位与职业规划")
                    candidates = visible_role_candidates(page, requested_role)
                    if not candidates:
                        task.pause("当前页面没有可识别的具体岗位。请打开岗位列表，确认已显示在招职位后点继续")
                        continue
                    task.add_event("agent", "已读取在招岗位", f"当前网站共识别 {len(candidates)} 个具体岗位")
                    try:
                        candidates = read_role_details(
                            page, candidates,
                            report=lambda index, total, title: report(
                                "read_role_details", f"正在读取岗位详情（{index}/{total}）：{title}"
                            ),
                            check_cancelled=task.check_cancelled,
                        )
                    except Exception as exc:
                        task.check_cancelled()
                        task.pause(f"岗位详情读取中断：{str(exc).splitlines()[0][:160]}；请确认招聘页面可打开后点继续")
                        continue
                    details_read = sum(bool(item.get("detail_url")) for item in candidates)
                    if candidates[0].get("page_number") and details_read != len(candidates):
                        missing_titles = "、".join(item["title"] for item in candidates
                                              if not item.get("detail_url"))
                        task.pause(f"还有 {len(candidates) - details_read} 个岗位详情未读到职责或专业要求：{missing_titles[:120]}。请确认详情页可打开后点继续")
                        continue
                    if details_read:
                        task.add_event("agent", "已读取岗位详情", f"已读取 {details_read}/{len(candidates)} 个岗位的职责与专业要求")
                    try:
                        choice = task.rank_roles([
                            {"title": item["title"], "context": item["context"]}
                            for item in candidates
                        ])
                    except (ValueError, ModelError) as exc:
                        task.pause(f"自动选择岗位暂未完成：{exc}；处理后点继续")
                        continue
                    selected = candidates[choice["index"]]
                    task.add_event("agent", "已选择具体岗位",
                                   f"{choice['title']}：{choice['reason']}。岗位依据：{choice['job_evidence']}；个人资料依据：{choice['profile_evidence']}")
                    report("select_role", f"正在打开推荐岗位：{choice['title']}")
                    click_role_candidate(page, selected)
                    role = choice["title"]
                    recommendation_attempted = True
                    continue
                if (parsed.hostname == "careersite.tupu360.com"
                        and "/resume/applicationView" in parsed.path and not opened_role):
                    task.pause("未能读取当前表单的“应聘职位”，请确认页面已加载后点继续")
                    continue
                if not role_confirmed and not _role_visible(page, role):
                    role_link = page.get_by_role("link", name=role, exact=True)
                    if _visible_one(role_link):
                        report("select_role", f"正在打开“{role}”岗位")
                        role_link.click()
                        continue
                    task.pause(f"请进入“{role}”的投递页面并确认岗位，完成后点继续")
                    role_confirmed = True
                    continue
                if not entry_opened and not page.locator("input:not([type=hidden]):not([type=file]),textarea,select").count():
                    entry = _entry(page)
                    if entry is not None:
                        report("open_form", "正在打开投递表单")
                        entry.click()
                        entry_opened = True
                        continue
                if not opened_role and not _select_role(page, role):
                    task.pause(f"请在表单中选择“{role}”岗位，完成后点继续")
                    continue
                report("fill_form", "正在识别并填写资料字段")
                fill_known_fields(page, contact)
                uploads = page.locator("input[type=file]")
                if uploads.count() and not manual_upload:
                    if _restore_tupu_draft(page):
                        continue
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
                report("submit", "正在点击招聘网站的投递按钮并核对结果")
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
