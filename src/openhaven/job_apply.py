from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .lark_jobs import Job
from .llm import ModelError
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
            if exact.count() == 1 and exact.is_visible():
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
        pause(message + "后点继续")
        if native:
            chosen = selector.evaluate("element => element.value && element.selectedOptions[0]?.label")
            if chosen and not chosen.startswith("请"):
                return chosen.strip()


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
    application_id = f"{job.record_id}:{role}"
    for record in state.list_applications():
        if record.application_id == application_id and record.status == "已投递":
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
            page.locator(site.role_selector or site.submit_selector).wait_for(
                state="attached", timeout=120000
            )
            _check_host(page.url, site.hosts)
            if site.role_selector:
                role = _select_configured_role(page.locator(site.role_selector), role,
                                               saved_roles, rank_roles, pause_for_upload)
                _check_host(page.url, site.hosts)
                if any(item.application_id.startswith(f"{job.record_id}:") and item.role == role
                       and item.status == "已投递" for item in state.list_applications()):
                    return {"status": "already_submitted", "company": job.company, "role": role}
                values["role"] = role
            if on_role_selected:
                on_role_selected(role)
            for selector, key in site.fields.items():
                field = page.locator(selector)
                if field.count() != 1:
                    raise RuntimeError(f"表单字段不唯一或不存在：{selector}")
                field.fill(str(values[key]))
            file_input = page.locator(site.file_selector or "input[type=file]")
            if file_input.count():
                if pause_for_upload:
                    pause_for_upload("请在招聘网站手动上传简历及所需附件，完成后点继续")
                else:
                    try:
                        input("请在招聘网站手动上传简历及所需附件，完成后按回车继续：")
                    except EOFError as exc:
                        raise RuntimeError("简历上传需要交互终端") from exc
            submit = page.locator(site.submit_selector)
            if submit.count() != 1:
                raise RuntimeError("投递按钮不唯一或不存在")
            if page.locator(site.success_selector).is_visible():
                raise RuntimeError("提交前已出现成功提示，请检查 success_selector")
            if check_cancelled:
                check_cancelled()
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

    state.upsert_application(ApplicationRecord(
        application_id=application_id,
        company=job.company,
        role=role,
        jd_link=job.announcement_url,
        applied_at=date.today().isoformat(),
        match_score=None,
        role_type="",
        status="已投递",
    ))
    return {"status": "submitted", "company": job.company, "role": role}
