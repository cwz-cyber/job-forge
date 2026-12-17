from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .lark_jobs import Job
from .llm import ModelError
from .form_autofill import fill_known_fields
from .resume_fields import resume_values
from .resume_check import UNVERIFIED_RESUME
from .resume_upload import attach_reviewed_resume
from .role_selection import NoSuitableRole, match_role, role_options
from .storage import ApplicationRecord, JsonStateStore


@dataclass(frozen=True, slots=True)
class SiteConfig:
    hosts: tuple[str, ...]
    file_selector: str
    fields: dict[str, str]
    submit_selector: str
    success_selector: str
    role_selector: str | None = None
    job_specific_link: bool = False
    job_description_selector: str = ""
    file_success_selector: str = ""

    @classmethod
    def from_file(cls, path: str | Path) -> "SiteConfig":
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("站点配置必须是 JSON object")
        if not isinstance(value.get("hosts"), list) or not isinstance(value.get("fields", {}), dict):
            raise ValueError("hosts 必须是数组，fields 必须是对象")
        hosts = tuple(str(host).lower() for host in value["hosts"])
        fields = {str(selector): str(key) for selector, key in value.get("fields", {}).items()}
        if not hosts or any(not host or "/" in host for host in hosts):
            raise ValueError("hosts 必须包含有效域名")
        if "role" not in fields.values() and not value.get("role_selector") and not value.get("job_specific_link"):
            raise ValueError("站点配置必须填写岗位、选择岗位，或声明链接只对应一个岗位")
        required = ("submit_selector", "success_selector")
        if any(not isinstance(value.get(key), str) or not value[key].strip() for key in required):
            raise ValueError("站点配置缺少投递或成功提示选择器")
        return cls(
            hosts=hosts,
            file_selector=str(value.get("file_selector") or ""),
            fields=fields,
            submit_selector=str(value["submit_selector"]),
            success_selector=str(value["success_selector"]),
            role_selector=value.get("role_selector"),
            job_specific_link=bool(value.get("job_specific_link", False)),
            job_description_selector=str(value.get("job_description_selector") or ""),
            file_success_selector=str(value.get("file_success_selector") or ""),
        )


def _check_host(url: str, hosts: tuple[str, ...]) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in hosts:
        raise ValueError(f"投递页面域名不在站点配置中：{parsed.hostname or url}")


def _select_configured_role(selector: Any, requested: str, saved: Sequence[str],
                            rank: Any, pause: Callable[[str], None] | None) -> str:
    native = selector.count() == 1 and selector.evaluate("element => element.tagName") == "SELECT"
    while True:
        if native:
            options = selector.locator('option:not([value=""])')
        else:
            exact = selector.get_by_text(requested, exact=True)
            if rank is None and exact.count() == 1 and exact.is_visible():
                exact.click()
                return requested
            options = selector.locator('a:visible, button:visible, [role=option]:visible, '
                                       'li:visible:not(:has(a, button, [role=option])), '
                                       '[class*="role-option"]:visible, [class*="job-option"]:visible')
        try:
            match = match_role(role_options(options), requested, saved, rank)
        except NoSuitableRole:
            raise
        except (ValueError, ModelError):
            match = None
        if match is not None:
            candidate, _ = match
            option = candidate["locator"]
            if native:
                selector.select_option(index=option.evaluate("option => option.index"))
            else:
                option.click()
            return candidate["title"]
        message = f"未能自动匹配“{requested}”岗位。请在招聘页面确认可选岗位"
        if pause is None:
            raise ValueError(message)
        pause(message + "。请在岗位选择框中选定一个岗位，核对无误后点“我已完成，继续自动投递”。")
        if native:
            chosen = selector.evaluate("element => element.value && element.selectedOptions[0]?.label")
            if chosen and not chosen.startswith("请"):
                return chosen.strip()


def _configured_role_identity(page: Any, site: SiteConfig, role: str) -> str:
    error = "招聘表单中的岗位已变化或无法确认，已停止自动投递"
    role_fields = [page.locator(key) for key, value in site.fields.items() if value == "role"]
    if any(field.count() != 1 or field.input_value().strip() != role for field in role_fields):
        raise ValueError(error)
    if not site.role_selector:
        return role
    selector = page.locator(site.role_selector)
    count = selector.count()
    if count == 0 and role_fields:
        return role
    if count != 1:
        raise ValueError(error)
    identity = selector.evaluate(r"""(control, role) => {
        const native = control.tagName === 'SELECT';
        const selected = native ? control.selectedOptions : control.querySelectorAll(
            '[aria-selected=true], [aria-checked=true], [aria-pressed=true], input:checked, ' +
            '.is-selected, .selected, .is-active, .active'
        );
        if (selected.length !== 1) return null;
        const item = selected[0];
        const title = native ? item.label : (item.labels?.[0]?.innerText || item.innerText);
        if (title.trim().replace(/\s+/g, ' ') !== role.trim().replace(/\s+/g, ' ')) return null;
        if (native && !item.value) return null;
        return JSON.stringify([control.tagName, item.value, item.dataset.id, item.dataset.value,
                               item.dataset.roleId, item.dataset.jobId, item.id]);
    }""", role)
    if not identity:
        raise ValueError(error)
    return identity


def apply_job(
    job: Job,
    role: str,
    contact: dict[str, Any],
    site: SiteConfig,
    state: JsonStateStore,
    browser_profile: str | Path,
    pause_for_login: bool = False,
    check_cancelled: Callable[[], None] | None = None,
    pause_for_upload: Callable[[str], None] | None = None,
    rank_roles: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
    saved_roles: Sequence[str] = (),
    on_role_selected: Callable[[str], None] | None = None,
    prepare_resume: Callable[..., dict[str, Any]] | None = None,
    agent=None,
) -> dict[str, str]:
    if not job.application_url:
        raise ValueError("此记录没有可用的投递链接")
    if not role.strip():
        raise ValueError("必须指定要投递的岗位")
    if role.strip() not in (item.strip() for item in re.split(r"[,，、;；\n]+", job.roles)):
        raise ValueError("指定岗位不在飞书记录的招聘岗位中")
    if "role" not in site.fields.values() and not site.role_selector and not site.job_specific_link:
        raise ValueError("站点配置未说明如何选择指定岗位")
    _check_host(job.application_url, site.hosts)
    values = {**contact, "role": role}
    missing = [key for key in site.fields.values() if not str(values.get(key, "")).strip()]
    if missing:
        raise ValueError(f"缺少表单数据：{', '.join(sorted(set(missing)))}")
    requested_role = role
    initial_status = state.application_status(job.record_id, role)
    if initial_status == "已投递":
        return {"status": "already_submitted", "company": job.company, "role": role}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("请先安装 Playwright：pip install -e '.[apply]'") from exc

    profile_dir = Path(browser_profile).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    if check_cancelled:
        check_cancelled()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            str(profile_dir), headless=False, channel="chrome"
        )
        try:
            page = browser.pages[0] if browser.pages else browser.new_page()
            page.goto(job.application_url, wait_until="domcontentloaded")
            if pause_for_login:
                try:
                    input("请在浏览器完成登录并进入投递页面，然后按回车继续：")
                except EOFError as exc:
                    raise RuntimeError("--pause-for-login 需要交互终端") from exc
            if agent and initial_status != "提交中":
                _check_host(page.url, site.hosts)
                if not agent.delegate(page, "configured_form", "使用站点配置核对岗位、填写表单并准备简历"):
                    raise ValueError("站点报名入口已变化")
            if initial_status != "提交中" or site.role_selector:
                page.locator(site.role_selector or site.submit_selector).wait_for(
                    state="attached", timeout=120000
                )
            _check_host(page.url, site.hosts)
            if site.role_selector:
                role = _select_configured_role(page.locator(site.role_selector), role,
                                               saved_roles, rank_roles, pause_for_upload)
                _check_host(page.url, site.hosts)
                values["role"] = role
            if on_role_selected:
                on_role_selected(role)
            status = state.application_status(job.record_id, role)
            record = ApplicationRecord.submission(job, role, requested_role)
            if status == "已投递":
                return {"status": "already_submitted", "company": job.company, "role": role}
            if status == "提交中":
                if site.job_specific_link and not site.role_selector and page.url == job.application_url:
                    success = page.locator(site.success_selector)
                    if success.is_visible():
                        state.upsert_application(record)
                        return {"status": "submitted", "company": job.company, "role": role}
                return {"status": "unverified", "detail": "上次提交结果待核实，已阻止重复投递"}
            if not site.role_selector and rank_roles:
                context = ("\n".join(page.locator(site.job_description_selector).all_inner_texts()).strip()
                           if site.job_description_selector else job.company)
                match_role([{"title": role, "context": context}], role, rank=rank_roles)
                if check_cancelled:
                    check_cancelled()
            for selector, key in site.fields.items():
                field = page.locator(selector)
                if field.count() != 1:
                    raise RuntimeError(f"表单字段不唯一或不存在：{selector}")
                field.fill(str(values[key]))
            if prepare_resume and contact.get("resume_text"):
                fill_known_fields(page, contact, resume_values(contact, role))
            file_input = page.locator(site.file_selector or "input[type=file]")
            verify_resume = None
            role_identity = _configured_role_identity(page, site, role)
            form_url = page.url

            def verify_role() -> None:
                if page.url != form_url:
                    raise ValueError(UNVERIFIED_RESUME)
                if _configured_role_identity(page, site, role) != role_identity:
                    raise ValueError("招聘表单中的岗位已变化，已停止自动投递")

            if prepare_resume is not None:
                if file_input.count() != 1:
                    raise ValueError("未找到唯一可用的简历上传字段，请核对招聘站点配置")
                description = ""
                if site.job_description_selector:
                    description = "\n".join(page.locator(site.job_description_selector).all_inner_texts()).strip()
                reviewed = prepare_resume(role, description, playwright=playwright)
                if check_cancelled:
                    check_cancelled()
                verify_role()
                uploaded_items = page.locator(site.file_success_selector) if site.file_success_selector else None
                verify_resume = attach_reviewed_resume(page, file_input, reviewed, role,
                                                       uploaded_items=uploaded_items, before_upload=verify_role)
            elif file_input.count():
                if pause_for_upload:
                    if site.file_success_selector:
                        uploaded = page.locator(site.file_success_selector)
                        pause_for_upload("请在 Chrome 的报名表上传 PDF 简历及所需附件，检测到上传成功后会自动继续。请勿手动提交。",
                                         step="upload", resume_when=lambda: page.url == form_url and uploaded.count() == 1
                                         and uploaded.is_visible() and file_input.evaluate("el => el.files.length === 1"))
                    else:
                        pause_for_upload("请在 Chrome 的报名表上传 PDF 简历及所需附件，确认文件名及上传状态后点“我已完成，继续自动投递”。")
                else:
                    try:
                        input("请在招聘网站手动上传 PDF 版简历及所需附件，完成后按回车继续：")
                    except EOFError as exc:
                        raise RuntimeError("简历上传需要交互终端") from exc
            submit = page.locator(site.submit_selector)
            if submit.count() != 1:
                raise RuntimeError("投递按钮不唯一或不存在")
            if page.locator(site.success_selector).is_visible():
                raise RuntimeError("提交前已出现成功提示，请检查 success_selector")
            if check_cancelled:
                check_cancelled()
            if agent:
                agent.selected = role
                if not agent.delegate(page, "submit", "复核已配置的岗位和简历后提交一次"):
                    raise ValueError(UNVERIFIED_RESUME)
            if verify_resume is not None:
                verify_resume()
            verify_role()
            state.begin_submission(record)
            submit.click()
            try:
                page.locator(site.success_selector).wait_for(state="visible", timeout=15000)
            except Exception:
                return {
                    "status": "unverified",
                    "company": job.company,
                    "role": role,
                    "detail": "已点击投递，但未检测到成功页面；请人工核实后再重试",
                }
        finally:
            browser.close()

    state.upsert_application(record)
    return {"status": "submitted", "company": job.company, "role": role}
