from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import threading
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
from .lark_jobs import DEFAULT_BASE_URL, Job, LarkJobs
from .llm import ModelError, OpenAICompatibleClient
from .role_selection import choose_role, shortlist_role_titles
from .resume import optimize_resume, read_resume, parse_resume_photo
from .storage import ApplicationRecord, open_state_store
from .wechat_articles import (
    ArticleReadTaskManager, application_page_url, article_url,
    browser_fetch_application_page, parse_application_flow, recognize_image_text,
    read_article, web_fetch_application_page, web_fetch_article,
)


MAX_REQUEST_BYTES = 8 * 1024 * 1024


def _target_url(job: Any) -> str | None:
    url = job.application_url
    parsed = urlparse(url or "")
    return url if parsed.scheme == "https" and parsed.hostname else None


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

    def _rank_roles(self, task: ApplicationTask, candidates: list[dict[str, str]]) -> dict[str, Any]:
        llm = self._article_llm(on_event=task.add_event)
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        profile = self.state.get_candidate_info()
        return choose_role(candidates, profile, llm, task.task_id, task.role)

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
                    if used_browser:
                        break
                    report("read_announcement", f"{label}需要浏览器读取或验证，正在打开浏览器")
                    reader = SimpleNamespace(
                        url=url,
                        check_cancelled=task.check_cancelled,
                        pause=lambda message: task.pause(message.replace("继续读取", "继续自动投递")),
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
        applied = {item.application_id for item in records if item.status == "已投递"}
        unsuitable = {item.application_id: item.notes or "" for item in records if item.status == "不合适"}
        rows = []

        def job_row(job: Any) -> dict[str, Any]:
            roles = list(dict.fromkeys(role.strip() for role in re.split(r"[,，、;；\n]+", job.roles) if role.strip()))
            applied_roles = [role for role in roles if f"{job.record_id}:{role}" in applied]
            unsuitable_roles = {role: unsuitable[f"{job.record_id}:{role}"]
                                for role in roles if f"{job.record_id}:{role}" in unsuitable}
            if applied_roles:
                application_status = "submitted" if len(applied_roles) == len(roles) else "partial"
            else:
                application_status = "unsuitable" if roles and len(unsuitable_roles) == len(roles) else "not_submitted"
            target_url = _target_url(job)
            site = self._site_for(target_url)
            parsed = urlparse(target_url or "")
            hospital = parsed.scheme == "https" and parsed.hostname == HOSPITAL_HOST
            return {
                **job.to_dict(),
                "can_apply": target_url is not None,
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
        if role not in (item.strip() for item in re.split(r"[,，、;；\n]+", job.roles)):
            raise ValueError("指定岗位不在飞书记录中")
        application_id = f"{job.record_id}:{role}"
        opened_role = next((task.get("opened_role") for task in self.tasks.list_active()
                            if task.get("record_id") == job.record_id and task.get("role") == role
                            and task.get("opened_role")), None) or role
        if not any(item.application_id == application_id and item.status == "已投递"
                   for item in self.state.list_applications()):
            self.state.upsert_application(ApplicationRecord(
                application_id=application_id, company=job.company, role=opened_role,
                jd_link=job.announcement_url, applied_at=date.today().isoformat(),
                match_score=None, role_type="", status="已投递", notes="用户手动标记",
            ))
        self.tasks.confirm_submitted(job.record_id, role)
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
        applied = {item.application_id for item in self.state.list_applications() if item.status == "已投递"}
        candidates = [role for role in roles if f"{job.record_id}:{role}" not in applied]
        if not candidates:
            raise ValueError("这条招聘记录的岗位均已投递")
        if len(candidates) == 1:
            return candidates[0]
        llm = self._article_llm()
        if llm is None:
            raise ValueError("请先在设置中配置岗位匹配模型")
        choices = shortlist_role_titles(candidates, profile, llm)
        if not choices:
            raise ValueError("招聘记录中没有与现有职业规划或专业背景匹配的岗位")
        return candidates[choices[0]]

    def apply(self, payload: dict[str, Any]) -> dict[str, str]:
        record_id = str(payload.get("record_id") or "")
        role = str(payload.get("role") or "").strip()
        contact = self.state.get_candidate_info()
        if "contact" in payload:
            contact.update(normalize_contact_overrides(payload["contact"]))
        for key in RESUME_PROFILE_FIELDS:
            contact.pop(key, None)
        job = LarkJobs(self.base_url).get_job(record_id)
        target_url = _target_url(job)
        if not target_url:
            raise ValueError("该岗位没有可用的 HTTPS 投递链接")
        site = self._site_for(target_url)
        return self.tasks.start(job, role or self._application_role(job, contact), contact, site)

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

    def optimize_resume(self, payload: dict[str, Any]) -> dict[str, Any]:
        llm = self._article_llm()
        if llm is None:
            raise ValueError("请先在设置中配置解析模型")
        role, jd_text = payload.get("role"), payload.get("jd_text")
        if not isinstance(role, str) or not isinstance(jd_text, str):
            raise ValueError("请填写目标岗位和岗位描述")
        return optimize_resume(self.state.get_candidate_info(), role, jd_text, llm)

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

    def resume_task(self, task_id: str) -> dict[str, str]:
        return self.tasks.resume(task_id)

    def provide_document_url(self, task_id: str, url: str) -> dict[str, Any]:
        return self.tasks.provide_document_url(task_id, url)

    def application_document(self, task_id: str, document_id: str) -> tuple[Path, str]:
        return self.tasks.document_path(task_id, document_id)

    def cancel_task(self, task_id: str) -> dict[str, str]:
        return self.tasks.cancel(task_id)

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

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            task_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})", parsed.path)
            document_match = re.fullmatch(r"/api/applications/([0-9a-f]{32})/documents/([0-9a-f]{32})", parsed.path)
            article_match = re.fullmatch(r"/api/articles/([0-9a-f]{32})", parsed.path)
            if parsed.path not in {"/api/jobs", "/api/model-settings", "/api/candidate-info", "/api/candidate-info/resume", "/api/applications/active", "/api/applications/latest"} and not task_match and not article_match and not document_match:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            try:
                if parsed.path == "/api/candidate-info/resume":
                    filename, data = service.base_resume_file()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename))
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if document_match:
                    path, filename = service.application_document(*document_match.groups())
                    data = path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if path.suffix == ".docx" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename))
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if task_match:
                    result = service.get_task(task_match.group(1))
                elif parsed.path == "/api/applications/latest":
                    query = parse_qs(parsed.query)
                    result = service.latest_application_task(query.get("record_id", [""])[0])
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
                    else:
                        operation = service.resume_task if action == "resume" else service.cancel_task
                    result = operation(match.group(1))
                    self._send(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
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
