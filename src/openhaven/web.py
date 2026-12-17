from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from .application_tasks import (
    ApplicationTask, ApplicationTaskManager, HOSPITAL_HOST, application_browser_profile,
)
from .candidate_info import RESUME_PROFILE_FIELDS, normalize_contact_overrides
from .career_plan import MAX_FILE_BYTES, read_career_plan
from .document_forms import form_link, form_required, qr_links
from .job_apply import SiteConfig
from .lark_jobs import DEFAULT_BASE_URL, Job, LarkJobs, application_entry
from .lnjttz import LOGIN as LNJTTZ_LOGIN
from .llm import ModelError, OpenAICompatibleClient
from .prompt_config import RESUME_EXPERIENCE_LIMIT, RESUME_SKILL_LIMIT
from .role_selection import choose_role, shortlist_role_titles
from .resume import (RESUME_LAYOUT_VERSION, count_resume_experiences, count_resume_skills, format_saved_resume_sections,
                     optimize_resume, optimized_resume_filename, parse_resume_photo, project_detail_issues, read_resume,
                     with_resume_docx)
from .resume_check import MissingJobRequirements, check_resume, check_resume_layout, extract_job_requirements, resume_review_passed
from .resume_keywords import reviewed_keywords
from .resume_pdf import render_resume_pdf
from .resume_repair import repair_resume
from .storage import ApplicationRecord, open_state_store
from .wechat_articles import (
    ArticleReadTaskManager, application_page_url, article_url,
    browser_fetch_application_page, parse_application_flow, recognize_image_text,
    read_article, web_fetch_application_page, web_fetch_article,
)


MAX_REQUEST_BYTES = 8 * 1024 * 1024


def _resume_scope(record_id: Any, role: Any) -> tuple[str, str]:
    if not isinstance(record_id, str) or len(record_id) > 256 or re.search(r"[\r\n\x00]", record_id):
        raise ValueError("岗位记录 ID 无效")
    if not isinstance(role, str) or not role.strip() or len(role.strip()) > 150 or re.search(r"[\r\n\x00]", role):
        raise ValueError("请填写有效的目标岗位")
    return record_id.strip(), role.strip()


def _submitted_roles(records: list[ApplicationRecord]) -> dict[str, dict[str, str]]:
    submitted: dict[str, dict[str, str]] = {}
    for item in records:
        if item.status == "已投递":
            record_id, _, original = item.application_id.partition(":")
            submitted.setdefault(record_id, {})[item.role] = item.requested_role or original
    return submitted


def _applied_roles(roles: list[str], submitted: dict[str, str]) -> list[str]:
    covered = {actual if actual in roles else requested for actual, requested in submitted.items()}
    return [role for role in roles if role in covered]


def _announcement_for_role(payload: dict[str, Any], role: str) -> str:
    text = payload.get("announcement_text", "")
    if not text and payload.get("announcement_url"):
        try:
            url = application_page_url(payload["announcement_url"])
            page = web_fetch_article(url) if urlparse(url).hostname == "mp.weixin.qq.com" else web_fetch_application_page(url)
            text = (page or {}).get("content", "")
        except (OSError, ValueError):
            return ""
    # 从完整岗位名开始截取，到下一个岗位为止，避免把其他职位的要求送入检查。
    roles = {r.strip() for r in re.split(r"[,，、;；\n]+", payload.get("roles", "")) if r.strip()}
    roles.add(role)
    names = "|".join(map(re.escape, sorted(roles, key=len, reverse=True)))
    pattern = rf"(?:^|[\s|：:、.（(])({names})(?=$|[\s|：:，,。;；（(])"
    start = None
    for match in re.finditer(pattern, text):
        if match[1] == role:
            if start is None:
                start = match.start(1)
        elif start is not None:
            return text[start:min(match.start(), start + 50000)].strip()
    return text[start:start + 50000].strip() if start is not None else ""


def _job_sources(payload: dict[str, Any], role: str, saved: dict[str, Any] | None):
    yield "岗位详情", payload.get("jd_text")
    yield "招聘公告", _announcement_for_role(payload, role)
    major = payload.get("major_requirement")
    roles = [r.strip() for r in re.split(r"[,，、;；\n]+", payload.get("roles", "")) if r.strip()]
    if isinstance(major, str) and major.strip() and roles == [role]:
        yield "飞书专业要求", "专业要求：" + major.strip()
    yield "已保存的岗位详情", payload.get("saved_description")
    yield "同岗位简历", (saved or {}).get("jd_text")


class JobWebService:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        site_config_dir: str | Path = "site_configs",
        state_path: str | Path = ".openhaven/state.json",
        browser_profile: str | Path = ".openhaven/browser-profile",
    ):
        self.base_url = base_url
        self.site_config_dir = Path(site_config_dir)
        self.state = open_state_store(state_path)
        self.browser_profile = browser_profile
        self.tasks = ApplicationTaskManager(
            self.state, browser_profile, job_loader=self._load_application_job,
            site_loader=self._site_for, flow_parser=self._parse_job_flow,
            role_ranker=self._rank_roles, role_shortlister=self._shortlist_roles,
            resume_optimizer=self.optimize_resume, agent_decider=self._decide_application,
        )
        self._model_lock = threading.Lock()
        self._model_endpoint = os.getenv("OPENHAVEN_LLM_ENDPOINT", "https://heyroute.net/v1/chat/completions")
        self._model_name = os.getenv("OPENHAVEN_LLM_MODEL", "gpt-6.1-sol")
        self._model_key = os.getenv("HEYROUTE_API_KEY", "").strip()
        self._model_settings_path = Path(state_path).parent / "model-settings.json"
        if self._model_settings_path.exists():
            saved = json.loads(self._model_settings_path.read_text(encoding="utf-8"))
            self._model_endpoint = saved["endpoint"]
            self._model_name = saved["model"]
            self._model_key = saved["api_key"]
        self.article_tasks = ArticleReadTaskManager(
            self.state, f"{browser_profile}-wechat", llm=self._article_llm()
        )

    def _article_llm(self, on_event=None) -> OpenAICompatibleClient | None:
        if not self._model_key:
            return None
        return OpenAICompatibleClient(
            endpoint=self._model_endpoint, api_key=self._model_key,
            model=self._model_name, json_mode=False, temperature=None,
            timeout_seconds=180.0, on_event=on_event,
        )

    def _decide_application(self, task, prompt):
        llm = self._article_llm()
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        return llm.complete_json(prompt, trace_name="application-agent",
                                 trace_metadata={"task_id": task.task_id, "task_type": "application_agent"})

    def _rank_roles(self, task: ApplicationTask, candidates: list[dict[str, str]]) -> dict[str, Any]:
        llm = self._article_llm(on_event=task.add_event)
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        profile = self.state.get_candidate_info()
        submitted = _submitted_roles(self.state.list_applications()).get(task.job.record_id, {})
        indices = [i for i, row in enumerate(candidates) if row["title"] not in submitted]
        if not indices:
            raise ValueError("当前候选岗位均已投递，无需重复投递")
        choice = choose_role([candidates[i] for i in indices], profile, llm, task.task_id, task.job.roles,
                             recruitment_notice=task.flow_context.get("announcement_text", ""))
        return {**choice, "index": indices[choice["index"]]}

    def _shortlist_roles(self, task: ApplicationTask, titles: list[str]) -> list[int]:
        llm = self._article_llm(on_event=task.add_event)
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        return shortlist_role_titles(titles, self.state.get_candidate_info(), llm, task.task_id, task.role)

    def _parse_job_flow(self, task: ApplicationTask) -> dict[str, Any] | None:
        def report(step: str, message: str) -> None:
            if hasattr(task, "set_step"):
                task.set_step(step, message)
            elif hasattr(task, "update"):
                task.update("running", message)

        llm = self._article_llm(on_event=getattr(task, "add_event", None))
        if llm is None:
            raise ValueError("请先在设置中配置解析模型，再开始自动投递")
        seen = set()
        errors = []
        for source_type, candidate in (
            ("announcement", task.job.announcement_url),
            ("application", task.job.application_url),
        ):
            if source_type == "application" and application_entry(candidate) and urlparse(candidate).scheme == "http":
                return {"source_url": candidate, "source_type": "application", "links": [],
                        "flow": {"method": "招聘网站投递", "steps": [],
                                 "note": "未能从公告确认流程，将在浏览器中打开飞书记录的 HTTP 投递链接。"}}
            try:
                url = application_page_url(candidate)
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            label = "公告" if source_type == "announcement" else "投递页面"
            task.check_cancelled()
            if urlparse(url).hostname == "mp.weixin.qq.com":
                page = web_fetch_article(url)
            else:
                page = web_fetch_application_page(url) or browser_fetch_application_page(url)
            used_browser = False
            while True:
                if page is None:
                    if (source_type == "application" and getattr(task, "_agent_decider", None)
                            and application_entry(candidate)):
                        return {"source_url": candidate, "source_type": source_type, "links": [],
                                "flow": {"method": "待确认", "steps": [],
                                         "note": "投递页面未列明步骤，智能体将在浏览器中根据当前页面操作。"}}
                    if used_browser:
                        break
                    report("read_announcement", f"{label}需要浏览器读取或验证，正在打开浏览器")
                    reader = SimpleNamespace(
                        url=url,
                        check_cancelled=task.check_cancelled,
                        update=lambda status, message: report("read_announcement", message),
                        pause=lambda message, **kwargs: task.pause(message, step="article" if urlparse(url).hostname == "mp.weixin.qq.com"
                                                                  else "verification", **kwargs),
                    )
                    try:
                        page = read_article(
                            reader, application_browser_profile(self.browser_profile, task.job.record_id)
                        )
                    except Exception as exc:
                        task.check_cancelled()
                        detail = str(exc).splitlines()[0][:200]
                        errors.append(f"{label}在浏览器中仍无法读取：{detail or type(exc).__name__}")
                        break
                    used_browser = True
                image_text = ""
                if page["images"]:
                    image_texts, _ = recognize_image_text(
                        page["images"], llm, task.task_id, task.check_cancelled,
                    )
                    image_text = "\n".join(
                        f"图片 {item['index']}：\n{item['text']}" for item in image_texts
                    )
                try:
                    report("model_parse", f"正在让模型解析{label}的投递流程")
                    flow = parse_application_flow(
                        page["title"], page["content"], page["links"], page["images"],
                        llm, task.task_id, image_text,
                    )
                except ModelError as exc:
                    errors.append(f"{label}模型解析失败：{exc}")
                    break
                task.check_cancelled()
                if flow["method"] == "待确认" and not flow["steps"]:
                    if used_browser:
                        errors.append(f"{label}仍未显示明确投递流程")
                        break
                    page = None
                    continue
                links = page["links"]
                document_candidate = None
                if form_required(flow) and not form_link(links) and page["images"]:
                    report("find_document", "正在检查公告图片中的登记表二维码")
                    discovered = qr_links(page["images"])
                    links = [*links, *discovered]
                    if len(discovered) == 1:
                        document_candidate = discovered[0]["url"]
                return {"source_url": url, "source_type": source_type,
                        "announcement_text": (page["content"] + "\n" + image_text)[:50000] if source_type == "announcement" else "",
                        "flow": flow, "links": links, "document_candidate": document_candidate}
        raise ValueError("未能解析投递流程：" + "；".join(errors or ["公告和投递页面均无可读内容"]))

    def get_model_settings(self) -> dict[str, Any]:
        with self._model_lock:
            return {
                "endpoint": self._model_endpoint, "model": self._model_name,
                "has_api_key": bool(self._model_key),
            }

    def configure_model(self, payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = payload.get("endpoint")
        model = payload.get("model")
        api_key = payload.get("api_key", "")
        if not isinstance(endpoint, str) or len(endpoint) > 2048:
            raise ValueError("请输入 HTTPS 模型接口地址")
        parsed = urlparse(endpoint.strip())
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("模型接口必须是有效的 HTTPS 地址")
        if not isinstance(model, str) or not model.strip() or len(model) > 128 or any(c in model for c in "\r\n\x00"):
            raise ValueError("请输入有效的模型名称")
        if not isinstance(api_key, str) or len(api_key) > 4096:
            raise ValueError("模型密钥格式错误")
        new_key = api_key.strip()
        with self._model_lock:
            old_endpoint = urlparse(self._model_endpoint)
            if (self._model_key and (parsed.hostname, parsed.port) != (old_endpoint.hostname, old_endpoint.port)
                    and not new_key):
                raise ValueError("更换接口域名时，请填写该接口对应的密钥")
            next_endpoint = endpoint.strip()
            next_model = model.strip()
            next_key = new_key or self._model_key
            self._model_settings_path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".model-settings-", dir=self._model_settings_path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    json.dump({"endpoint": next_endpoint, "model": next_model, "api_key": next_key}, output)
                os.chmod(temporary, 0o600)
                os.replace(temporary, self._model_settings_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self._model_endpoint = next_endpoint
            self._model_name = next_model
            self._model_key = next_key
            self.article_tasks.set_llm(self._article_llm())
            return {
                "endpoint": self._model_endpoint, "model": self._model_name,
                "has_api_key": bool(self._model_key),
            }

    def _site_for(self, url: str | None) -> SiteConfig | None:
        parsed = urlparse(url) if url else None
        host = parsed.hostname if parsed else None
        if not host or parsed.scheme != "https" or not self.site_config_dir.exists():
            return None
        for path in sorted(self.site_config_dir.glob("*.json")):
            site = SiteConfig.from_file(path)
            if host in site.hosts:
                return site
        return None

    def list_jobs(
        self, keyword: str = "", limit: int = 20,
        role_keyword: str = "", major_keyword: str = "", status: str = "all",
    ) -> dict[str, Any]:
        if status not in {"all", "not_submitted", "submitted", "unsuitable"}:
            raise ValueError("投递状态筛选条件无效")
        if not 1 <= limit <= 200:
            raise ValueError("limit 必须在 1 到 200 之间")
        source = LarkJobs(self.base_url)
        records = self.state.list_applications()
        submitted = _submitted_roles(records)
        unsuitable = {item.application_id: item.notes or "" for item in records if item.status == "不合适"}
        rows = []

        def job_row(job: Any) -> dict[str, Any]:
            roles = list(dict.fromkeys(role.strip() for role in re.split(r"[,，、;；\n]+", job.roles) if role.strip()))
            applied_roles = _applied_roles(roles, submitted.get(job.record_id, {}))
            if job.application_url == LNJTTZ_LOGIN:
                applied_roles = list(submitted.get(job.record_id, {}))
            unsuitable_roles = {role: unsuitable[f"{job.record_id}:{role}"]
                                for role in roles if f"{job.record_id}:{role}" in unsuitable}
            if applied_roles:
                application_status = ("submitted" if job.application_url == LNJTTZ_LOGIN
                                      or len(applied_roles) == len(roles) else "partial")
            else:
                application_status = "unsuitable" if roles and len(unsuitable_roles) == len(roles) else "not_submitted"
            target_url = application_entry(job.application_url)
            site = self._site_for(target_url)
            parsed = urlparse(target_url or "")
            hospital = parsed.scheme == "https" and parsed.hostname == HOSPITAL_HOST
            return {
                **job.to_dict(),
                "can_apply": target_url is not None,
                "account_assistance": target_url == LNJTTZ_LOGIN,
                "application_mode": "supported" if hospital or site else "guided",
                "required_fields": sorted(set(site.fields.values()) - {"role"}) if site else ([] if hospital else ["name", "email", "phone"]),
                "applied_roles": applied_roles,
                "unsuitable_roles": unsuitable_roles,
                "application_status": application_status,
            }

        if status in {"submitted", "unsuitable"}:
            outcome = "已投递" if status == "submitted" else "不合适"
            record_ids = list(dict.fromkeys(item.application_id.partition(":")[0] for item in records
                                            if item.status == outcome and ":" in item.application_id))
            for start in range(0, len(record_ids), 100):
                for job in source.get_jobs(record_ids[start:start + 100]):
                    if any(term and term.strip().casefold() not in value.casefold() for term, value in (
                        (keyword, job.company), (role_keyword, job.roles), (major_keyword, job.major_requirement)
                    )):
                        continue
                    row = job_row(job)
                    outcome_roles = row["applied_roles"] if status == "submitted" else row["unsuitable_roles"]
                    if outcome_roles:
                        rows.append(row)
                        if len(rows) > limit:
                            return {"jobs": rows[:limit], "has_more": True}
            return {"jobs": rows, "has_more": False}

        offset = 0
        while True:
            page, has_more = source.list_jobs(
                limit=limit if status == "all" else min(200, max(limit + 1, 50)),
                keyword=keyword or None,
                role_keyword=role_keyword or None,
                major_keyword=major_keyword or None,
                offset=offset,
            )
            for job in page:
                row = job_row(job)
                if status == "not_submitted" and (row["application_status"] != "not_submitted" or row["unsuitable_roles"]):
                    continue
                rows.append(row)
                if status != "all" and len(rows) > limit:
                    return {"jobs": rows[:limit], "has_more": True}
            if status == "all" or not has_more:
                return {"jobs": rows[:limit], "has_more": has_more}
            if not page:
                raise RuntimeError("飞书返回空页但仍提示有更多岗位")
            offset += len(page)

    def mark_submitted(self, payload: dict[str, Any]) -> dict[str, str]:
        record_id = payload.get("record_id")
        role = payload.get("role")
        if not isinstance(record_id, str) or not record_id.strip() or not isinstance(role, str) or not role.strip():
            raise ValueError("请选择要标记的岗位")
        job = LarkJobs(self.base_url).get_job(record_id.strip())
        role = role.strip()
        roles = [item.strip() for item in re.split(r"[,，、;；\n]+", job.roles) if item.strip()]
        if role not in roles:
            raise ValueError("指定岗位不在飞书记录中")

        def record_submission(opened_role: str) -> None:
            submitted = _submitted_roles(self.state.list_applications()).get(job.record_id, {})
            pending = self.state.application_status(job.record_id, opened_role) == "提交中"
            if pending or (opened_role not in submitted and (opened_role != role or role not in _applied_roles(roles, submitted))):
                self.state.upsert_application(ApplicationRecord(
                    application_id=f"{job.record_id}:{opened_role}", company=job.company, role=opened_role, requested_role=role,
                    jd_link=job.announcement_url, applied_at=date.today().isoformat(),
                    match_score=None, role_type="", status="已投递", notes="用户手动标记",
                ))

        opened_role = self.tasks.confirm_submitted(
            job.record_id, role, payload.get("task_id", ""), payload.get("recovery_id", ""), record_submission,
        )
        return {"record_id": job.record_id, "role": role, "opened_role": opened_role, "status": "已投递"}

    def _load_application_job(self, record_id: str):
        return LarkJobs(self.base_url).get_job(record_id)

    def _application_role(self, job: Job, profile: dict[str, str]) -> str:
        for task in self.tasks.list_active():
            if task.get("record_id") == job.record_id and task.get("role"):
                return task["role"]
        roles = list(dict.fromkeys(item.strip() for item in re.split(r"[,，、;；\n]+", job.roles) if item.strip()))
        if not roles:
            raise ValueError("招聘记录没有可供匹配的岗位")
        submitted = _submitted_roles(self.state.list_applications()).get(job.record_id, {})
        applied = _applied_roles(roles, submitted)
        candidates = [role for role in roles if role not in applied]
        if not candidates:
            raise ValueError("这条招聘记录的岗位均已投递")
        if len(candidates) == 1 or job.application_url == LNJTTZ_LOGIN:
            return candidates[0]
        llm = self._article_llm()
        if llm is None:
            raise ValueError("请先在设置中配置岗位匹配模型")
        rows = [{"title": title, "context": job.company} for title in candidates]
        return choose_role(rows, profile, llm)["title"]

    def apply(self, payload: dict[str, Any]) -> dict[str, str]:
        record_id = str(payload.get("record_id") or "")
        role = str(payload.get("role") or "").strip()
        contact = self.state.get_candidate_info()
        if "contact" in payload:
            contact.update(normalize_contact_overrides(payload["contact"]))
        for key in RESUME_PROFILE_FIELDS:
            contact.pop(key, None)
        job = LarkJobs(self.base_url).get_job(record_id)
        target_url = application_entry(job.application_url)
        if not target_url:
            raise ValueError("该岗位没有可用的公开 HTTP 或 HTTPS 投递链接")
        mode = payload.get("account_mode", "manual")
        if mode not in ("manual", "login", "register") or (mode != "manual" and target_url != LNJTTZ_LOGIN):
            raise ValueError("该投递地址不支持所选注册或登录方式")
        if mode != "manual" and not contact.get("id_number"):
            raise ValueError("请先在设置中填写身份证号，或选择手动登录")
        if mode == "register" and not (contact.get("name") and contact.get("phone")):
            raise ValueError("首次注册需要在设置中填写姓名和手机号")
        site = self._site_for(target_url)
        return self.tasks.start(job, role or self._application_role(job, contact), contact, site, account_mode=mode)

    def get_task(self, task_id: str) -> dict[str, str]:
        return self.tasks.get(task_id)

    def latest_application_task(self, record_id: str) -> dict[str, Any]:
        if not record_id or len(record_id) > 256:
            raise ValueError("岗位记录 ID 无效")
        saved = self.state.latest_task_for_record(record_id)
        return {"task": self.tasks._public_snapshot(saved) if saved else None}

    def list_active_tasks(self) -> dict[str, Any]:
        return {"tasks": self.tasks.list_active()}

    def get_candidate_info(self) -> dict[str, str]:
        return self.state.get_candidate_info()

    def save_candidate_info(self, payload: dict[str, Any]) -> dict[str, str]:
        saved = self.state.get_candidate_info()
        for key in ("career_plan_filename", "career_plan_text", "resume_filename", "resume_text", *RESUME_PROFILE_FIELDS):
            payload.setdefault(key, saved.get(key, ""))
        if payload["resume_photo"]:
            parse_resume_photo(payload["resume_photo"])
        return self.state.save_candidate_info(payload)

    def save_resume(self, filename: str, data: bytes) -> dict[str, Any]:
        parsed = read_resume(filename, data)
        self.state.save_resume_file(data)
        profile = self.state.get_candidate_info()
        profile.update(parsed)
        self.state.save_candidate_info(profile)
        return {"filename": parsed["resume_filename"], "characters": len(parsed["resume_text"]),
                "preview": parsed["resume_text"][:300]}

    def remove_resume(self) -> dict[str, str]:
        profile = self.state.get_candidate_info()
        profile.update(resume_filename="", resume_text="")
        self.state.save_candidate_info(profile)
        self.state.remove_resume_file()
        return {"status": "removed"}

    def base_resume_file(self) -> tuple[str, bytes]:
        filename = self.state.get_candidate_info().get("resume_filename", "")
        data = self.state.load_resume_file()
        if not filename or data is None:
            raise ValueError("尚未保存基本简历文件")
        return filename, data

    def optimize_resume(self, payload: dict[str, Any], task_id: str = "", *,
                        playwright: Any | None = None,
                        on_progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        record_id, role = _resume_scope(payload.get("record_id", ""), payload.get("role"))
        jd_text = payload.get("jd_text")
        saved = self.state.latest_optimized_resume(record_id, role) if task_id else None
        progress = on_progress or (lambda _: None)
        if not task_id and (not isinstance(jd_text, str) or not 0 < len(jd_text.strip()) <= 50000):
            raise ValueError("请填写不超过 50000 字的岗位描述")
        profile = self.state.get_candidate_info()
        source = profile.get("resume_text", "").strip()
        if not source:
            raise ValueError("没有可用的岗位简历，请先在个人信息中上传基本简历")
        llm = self._article_llm()
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        required: tuple[str, ...] = ()
        education_required: tuple[str, ...] = ()
        if task_id or re.match(r"^\s*(专业|学历)", jd_text):
            candidates = _job_sources(payload, role, saved) if task_id else [("岗位描述", jd_text)]
            seen_text = {role}
            jd_text = ""
            for label, text in candidates:
                if education_required and label != "招聘公告":
                    break
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 50000:
                    continue
                text = text.strip()
                if text in seen_text or re.fullmatch(r"(?:学历|专业|岗位|任职)(?:要求)?[：:]?", text):
                    continue
                seen_text.add(text)
                progress(f"正在从{label}核对“{role}”的职责和任职条件")
                scope, items, education = extract_job_requirements(text, llm, task_id, role=role, source=label)
                education_required = tuple(dict.fromkeys((*education_required, *education)))
                if scope == "education":
                    if not jd_text:
                        jd_text = "\n".join(items) if label == "招聘公告" else text
                if scope == "job":
                    required = items
                    jd_text = "\n".join(items) if label == "招聘公告" else text
                    break
            if not jd_text:
                raise MissingJobRequirements(f"未读取到“{role}”的岗位要求，请在简历优化中补充专业、学历或岗位职责")
            if education_required:
                required = tuple(dict.fromkeys((*education_required, *required)))
                jd_text = "\n".join([jd_text, *(item for item in education_required if item not in jd_text)])
                if required == education_required:
                    progress("仅列出教育条件，按实际专业和学历核验，不推测额外职责")
        jd_text = jd_text.strip()
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        pdf = None
        if saved and saved.get("source_sha256") == source_hash:
            progress(f"已找到“{role}”的简历，正在按当前岗位要求复查")
            resume = format_saved_resume_sections(saved)
            fields = ("name", "phone", "email", "political_status", *RESUME_PROFILE_FIELDS)
            resume.update({key: profile.get(key, "") for key in fields})
            if resume == saved and saved.get("layout_version") == RESUME_LAYOUT_VERSION:
                try:
                    data = base64.b64decode(saved.get("pdf_base64", ""), validate=True)
                    pdf = data if data.startswith(b"%PDF-") else None
                except (ValueError, TypeError):
                    pdf = None
            else:
                resume = with_resume_docx(resume)
            if pdf is None:
                resume.pop("pdf_base64", None)
        else:
            progress("基本简历已更新或原版本缺少来源记录，正在重新生成" if saved
                     else f"未找到“{role}”的简历，正在根据岗位要求生成")
            resume = optimize_resume(profile, role, jd_text, llm, task_id=task_id, requirements=required)
        original = resume
        seen = {tuple(tuple(section["bullets"]) for section in resume["sections"])}
        repair_attempts = 0
        local_attempts = 0
        best_review = None
        retried_review = False
        stop_reason = ""
        while True:
            progress("")
            if pdf is None:
                try:
                    pdf = render_resume_pdf(resume, playwright=playwright)
                except (RuntimeError, OSError, ValueError):
                    pdf = None
            report = check_resume(resume, jd_text, llm, pdf=pdf, task_id=task_id, required=required,
                                  education_required=education_required, source=source)
            if resume_review_passed(report):
                break
            failed = {name: check for name, check in report["checks"].items() if check["status"] != "pass"}
            match = report["checks"].get("match", {})
            if not required and match.get("status") != "unavailable":
                required = tuple(dict.fromkeys((*(item["requirement"] for item in match.get("matched", [])),
                                                *match.get("gaps", []))))
            if not (resume.get("phone") or resume.get("email")):
                stop_reason = "请先在个人信息中补充电话或邮箱"
                break
            unavailable = {name for name, check in failed.items() if check["status"] == "unavailable"}
            if unavailable and not retried_review:
                retried_review = True
                if unavailable.intersection({"pagination", "format", "fullness"}):
                    pdf = None
                continue
            if unavailable.intersection({"pagination", "format", "fullness"}) or unavailable == failed.keys():
                stop_reason = "有检查项未能完成，请稍后重新生成简历"
                break
            failed = {name: check for name, check in failed.items() if name not in unavailable}
            review_score = (len(failed), sum(len(check.get("issues", [])) + len(check.get("gaps", []))
                                             for check in failed.values()))
            if not task_id or best_review is None or review_score < best_review:
                local_attempts = 0
                best_review = review_score
            repair_feedback = ""
            while True:
                rebuilding = local_attempts == 3
                if rebuilding and not task_id:
                    gaps = match.get("gaps", [])
                    stop_reason = "连续返修未得到新的可核验修改，请核对剩余问题"
                    if gaps:
                        stop_reason += "。仍缺少这些岗位要求的证据：" + "、".join(gaps[:3])
                    issues = failed.get("format", {}).get("issues", []) + failed.get("fullness", {}).get("issues", [])
                    if issues:
                        stop_reason += "。" + "、".join(issues[:3])
                    break
                local_attempts = 0 if rebuilding else local_attempts + 1
                repair_attempts += 1
                try:
                    if rebuilding:
                        progress(f"第 {repair_attempts} 轮返修，正在重新筛选岗位证据并重写简历")
                        revised = optimize_resume(profile, role, jd_text, llm, task_id=task_id, rebuild_context={
                            "未通过检查": failed, "复查要求": required, "已核对的岗位证据": match.get("matched", []),
                            "当前栏目": {section["title"]: section["bullets"] for section in resume["sections"]},
                            "上一轮反馈": repair_feedback,
                        })
                    else:
                        progress(f"正在第 {repair_attempts} 轮返修并复查简历")
                        revised = repair_resume(resume, source, jd_text, failed, llm, task_id=task_id,
                                                feedback=repair_feedback)
                except ModelError:
                    repair_feedback = "上一轮未返回有效的修改清单，请重新返回符合格式的修改。"
                else:
                    key = tuple(tuple(section["bullets"]) for section in revised["sections"]) if revised else None
                    if revised is not None and key not in seen:
                        seen.add(key)
                        revised.pop("pdf_base64", None)
                        resume, pdf = revised, None
                        retried_review = False
                        break
                    repair_feedback = ("上一轮改动重复、无效或缺少可核验的原文。请逐项重读依据，"
                                       "尝试修正其他可修项目，或改用原文中更贴合岗位的职责和成果。")
                if local_attempts == 2:
                    repair_feedback += "优先给出一项能确定有效的修改，剩余问题可在下轮继续处理。"
                if rebuilding:
                    repair_feedback += "整版重写也未解决问题，请从当前版逐项补证或调整排版。"
                    progress("本轮重写仍需改进，稍后继续自动返修")
                    for _ in range(10):
                        time.sleep(1)
                        progress("")
            if stop_reason:
                break

        progress("")
        keywords = reviewed_keywords(report, legacy=resume_review_passed(report))
        if keywords != resume.get("matched_keywords", []) and pdf is None:
            resume = {**resume, "matched_keywords": keywords}
        elif keywords != resume.get("matched_keywords", []):
            selections = (keywords, keywords[:min(3, len(keywords) - 1)]) if len(keywords) > 1 else (keywords,)
            for selection in selections:
                highlighted = {**resume, "matched_keywords": selection}
                try:
                    highlighted_pdf = render_resume_pdf(highlighted, playwright=playwright)
                except (RuntimeError, OSError, ValueError):
                    break
                layout = dict(zip(("pagination", "format", "fullness"), check_resume_layout(highlighted, highlighted_pdf)))
                if all(check["status"] == report["checks"][name]["status"] for name, check in layout.items()):
                    resume, pdf = highlighted, highlighted_pdf
                    report = {**report, "checks": {**report["checks"], **layout}}
                    break

        if resume is not original:
            resume = with_resume_docx(resume)
        resume.setdefault("matched_keywords", [])
        resume["source_sha256"] = source_hash
        resume["jd_text"] = jd_text
        if pdf:
            resume["pdf_base64"] = base64.b64encode(pdf).decode("ascii")
        resume["quality_check"] = {**report, "repair_attempts": repair_attempts, "stop_reason": stop_reason}
        progress("")
        if task_id and self.state.get_candidate_info().get("resume_text", "").strip() != source:
            raise ValueError("检查期间基本简历已变更，已停止投递，请重新开始")
        if resume != saved:
            self.state.save_optimized_resume(record_id, resume)
        return resume

    def latest_optimized_resume(self, record_id: str, role: str) -> dict[str, Any]:
        record_id, role = _resume_scope(record_id, role)
        resume = self.state.latest_optimized_resume(record_id, role)
        if not resume:
            return {"resume": None}
        formatted = format_saved_resume_sections(resume)
        issues = project_detail_issues(formatted["sections"])
        count = count_resume_experiences(resume)
        skills_trimmed = count_resume_skills(resume) > RESUME_SKILL_LIMIT
        legacy_keywords = reviewed_keywords(resume.get("quality_check", {}), legacy=True) if "matched_keywords" not in resume else []
        if issues:
            formatted = format_saved_resume_sections(resume, omit_incomplete_projects=True)
        if legacy_keywords:
            formatted["matched_keywords"] = legacy_keywords
        if (issues or count > RESUME_EXPERIENCE_LIMIT or skills_trimmed or legacy_keywords
                or resume.get("layout_version") != RESUME_LAYOUT_VERSION):
            formatted = with_resume_docx(formatted)
            formatted.pop("pdf_base64", None)
            formatted.pop("quality_check", None)
        if issues:
            formatted["quality_check"] = {"status": "warning", "checks": {
                "format": {"status": "warning", "message": "已略过缺少必填内容的项目", "issues": issues},
            }}
        formatted["filename"] = optimized_resume_filename(formatted)
        return {"resume": formatted}

    def optimized_resume_pdf(self, record_id: str, role: str) -> tuple[str, bytes] | None:
        resume = self.latest_optimized_resume(record_id, role)["resume"]
        if resume is None:
            return None
        encoded = resume.get("pdf_base64")
        pdf = base64.b64decode(encoded, validate=True) if encoded else render_resume_pdf(resume)
        return optimized_resume_filename(resume, ".pdf"), pdf

    def save_career_plan(self, filename: str, data: bytes) -> dict[str, Any]:
        plan = read_career_plan(filename, data)
        profile = self.state.get_candidate_info()
        profile.update(plan)
        self.state.save_candidate_info(profile)
        return {"filename": plan["career_plan_filename"], "characters": len(plan["career_plan_text"]),
                "preview": plan["career_plan_text"][:300]}

    def remove_career_plan(self) -> dict[str, str]:
        profile = self.state.get_candidate_info()
        profile.update(career_plan_filename="", career_plan_text="")
        self.state.save_candidate_info(profile)
        return {"status": "removed"}

    def resume_task(self, task_id: str, recovery_id: str = "") -> dict[str, str]:
        return self.tasks.resume(task_id, recovery_id)

    def provide_document_url(self, task_id: str, url: str) -> dict[str, Any]:
        return self.tasks.provide_document_url(task_id, url)

    def application_document(self, task_id: str, document_id: str) -> tuple[Path, str]:
        return self.tasks.document_path(task_id, document_id)

    def cancel_task(self, task_id: str, recovery_id: str = "") -> dict[str, str]:
        return self.tasks.cancel(task_id, recovery_id)

    def read_article(self, url: str | None = None, record_id: str | None = None) -> dict[str, Any]:
        if record_id is not None:
            job = LarkJobs(self.base_url).get_job(record_id)
            for candidate in (job.announcement_url, job.application_url):
                if candidate:
                    try:
                        url = application_page_url(candidate)
                        break
                    except ValueError:
                        continue
            else:
                raise ValueError("该岗位没有可读取的 HTTPS 投递或公告链接")
        else:
            url = article_url(url)
        return self.article_tasks.start(application_page_url(url))

    def get_article_task(self, task_id: str) -> dict[str, Any]:
        return self.article_tasks.get(task_id)

    def resume_article_task(self, task_id: str) -> dict[str, Any]:
        return self.article_tasks.resume(task_id)

    def cancel_article_task(self, task_id: str) -> dict[str, Any]:
        return self.article_tasks.cancel(task_id)


def make_handler(service: JobWebService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: HTTPStatus, value: dict[str, Any]) -> None:
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_attachment(self, filename: str, data: bytes, content_type: str) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            task_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})", parsed.path)
            document_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})/documents/([0-9a-f]{32})", parsed.path)
            article_match = re.fullmatch(r"/api/articles/([0-9a-f]{32})", parsed.path)
            known_paths = {"/api/jobs", "/api/model-settings", "/api/candidate-info", "/api/candidate-info/resume",
                           "/api/applications/active", "/api/applications/latest", "/api/resumes/optimized",
                           "/api/resumes/optimized.pdf"}
            if parsed.path not in known_paths and not task_match and not article_match and not document_match:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            try:
                if parsed.path == "/api/candidate-info/resume":
                    filename, data = service.base_resume_file()
                    self._send_attachment(filename, data, "application/octet-stream")
                    return
                if parsed.path == "/api/resumes/optimized.pdf":
                    query = parse_qs(parsed.query)
                    pdf = service.optimized_resume_pdf(
                        query.get("record_id", [""])[0], query.get("role", [""])[0])
                    if pdf is None:
                        self._send(HTTPStatus.NOT_FOUND, {"error": "该岗位尚未保存优化简历"})
                    else:
                        filename, data = pdf
                        self._send_attachment(filename, data, "application/pdf")
                    return
                if document_match:
                    path, filename = service.application_document(*document_match.groups())
                    content_type = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                                    if path.suffix == ".docx"
                                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    self._send_attachment(filename, path.read_bytes(), content_type)
                    return
                if task_match:
                    result = service.get_task(task_match.group(1))
                elif parsed.path == "/api/applications/latest":
                    query = parse_qs(parsed.query)
                    result = service.latest_application_task(query.get("record_id", [""])[0])
                elif parsed.path == "/api/resumes/optimized":
                    query = parse_qs(parsed.query)
                    result = service.latest_optimized_resume(query.get("record_id", [""])[0], query.get("role", [""])[0])
                elif parsed.path == "/api/applications/active":
                    result = service.list_active_tasks()
                elif article_match:
                    result = service.get_article_task(article_match.group(1))
                elif parsed.path == "/api/model-settings":
                    result = service.get_model_settings()
                elif parsed.path == "/api/candidate-info":
                    result = service.get_candidate_info()
                else:
                    query = parse_qs(parsed.query)
                    limit = int(query.get("limit", ["20"])[0])
                    result = service.list_jobs(
                        query.get("keyword", [""])[0], limit,
                        query.get("role_keyword", [""])[0],
                        query.get("major_keyword", [""])[0],
                        query.get("status", ["all"])[0],
                    )
                self._send(HTTPStatus.OK, result)
            except ValueError as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except (OSError, RuntimeError, KeyError) as exc:
                self._send(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})

        def do_POST(self) -> None:
            task_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})/(resume|cancel)", self.path)
            document_link_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})/document-url", self.path)
            article_match = re.fullmatch(r"/api/articles/([0-9a-f]{32})/(resume|cancel)", self.path)
            if self.path not in {"/api/apply", "/api/articles/read", "/api/model-settings", "/api/candidate-info", "/api/applications/mark-submitted", "/api/resumes/optimize"} and not task_match and not article_match and not document_link_match:
                if self.path not in {"/api/candidate-info/career-plan", "/api/candidate-info/resume"}:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return
            if task_match or article_match:
                try:
                    match = task_match or article_match
                    action = match.group(2)
                    if article_match:
                        operation = service.resume_article_task if action == "resume" else service.cancel_article_task
                        result = operation(match.group(1))
                    else:
                        operation = service.resume_task if action == "resume" else service.cancel_task
                        result = operation(match.group(1), self.headers.get("X-Recovery-Id", ""))
                    self._send(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except (OSError, RuntimeError):
                    self._send(HTTPStatus.BAD_GATEWAY, {"error": "任务操作失败，请刷新后核对任务状态并重试"})
                return
            if self.path in {"/api/candidate-info/career-plan", "/api/candidate-info/resume"}:
                try:
                    if self.headers.get_content_type() != "application/octet-stream":
                        raise ValueError("请上传文件")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_FILE_BYTES:
                        raise ValueError("文件不能为空或超过 4 MB")
                    filename = unquote(self.headers.get("X-File-Name", ""))
                    save = service.save_resume if self.path.endswith("/resume") else service.save_career_plan
                    self._send(HTTPStatus.OK, save(filename, self.rfile.read(length)))
                except ValueError as exc:
                    self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except (OSError, RuntimeError) as exc:
                    self._send(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return
            if self.headers.get_content_type() != "application/json":
                self._send(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "需要 JSON 请求"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_REQUEST_BYTES:
                    raise ValueError("请求过大或为空")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("请求格式错误")
                if document_link_match:
                    result = service.provide_document_url(document_link_match.group(1), payload.get("url", ""))
                elif self.path == "/api/articles/read":
                    result = service.read_article(payload.get("url"), payload.get("record_id"))
                elif self.path == "/api/model-settings":
                    result = service.configure_model(payload)
                elif self.path == "/api/candidate-info":
                    result = service.save_candidate_info(payload)
                elif self.path == "/api/applications/mark-submitted":
                    result = service.mark_submitted(payload)
                elif self.path == "/api/resumes/optimize":
                    result = service.optimize_resume(payload)
                else:
                    result = service.apply(payload)
                self._send(HTTPStatus.OK, result)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except (OSError, RuntimeError, KeyError) as exc:
                self._send(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})

        def do_DELETE(self) -> None:
            if self.path not in {"/api/candidate-info/career-plan", "/api/candidate-info/resume"}:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            try:
                remove = service.remove_resume if self.path.endswith("/resume") else service.remove_career_plan
                self._send(HTTPStatus.OK, remove())
            except (OSError, RuntimeError, ValueError) as exc:
                self._send(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})

    return Handler


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="OpenHaven 本地岗位投递 API")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--site-config-dir", default="site_configs")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    service = JobWebService(args.base_url, args.site_config_dir)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(service))
    print(f"OpenHaven API: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
