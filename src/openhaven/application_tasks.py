from __future__ import annotations

import hashlib
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .job_apply import SiteConfig, apply_job
from .document_forms import form_link, form_required, prepare_document
from .generic_apply import _fill_contact, run_generic
from .llm import ModelError
from .resume_check import UNVERIFIED_RESUME
from .resume_upload import attach_reviewed_resume
from .role_selection import NoSuitableRole, match_role, role_options
from .lark_jobs import Job
from .storage import ApplicationRecord, JsonStateStore


HOSPITAL_HOST = "ynrszp.mvwchina.com"
ACTIVE_STATUSES = {"queued", "running", "waiting_user"}


def application_browser_profile(base: str | Path, record_id: str) -> Path:
    return Path(f"{base}-applications") / hashlib.sha256(
        record_id.encode("utf-8")
    ).hexdigest()[:16]


class TaskCancelled(Exception):
    pass


@dataclass
class ApplicationTask:
    task_id: str
    job: Job
    role: str
    status: str = "queued"
    message: str = "正在准备投递"
    current_step: str = "prepare"
    opened_role: str = ""
    target_role: str = ""
    target_roles: list[str] = field(default_factory=list)
    target_role_descriptions: dict[str, str] = field(default_factory=dict)
    flow_source_url: str = ""
    flow_source_type: str = ""
    application_flow: dict[str, Any] = field(default_factory=dict)
    flow_context: dict[str, Any] = field(default_factory=dict, repr=False)
    events: list[dict[str, str]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)
    document_url: str = field(default="", repr=False)
    contact_token: str = field(default="", repr=False)
    _on_change: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False)
    _on_flow_change: Callable[[str, str, dict[str, Any], dict[str, Any]], None] | None = field(default=None, repr=False)
    _on_target_role_change: Callable[[str, str], None] | None = field(default=None, repr=False)
    _role_ranker: Callable[[ApplicationTask, list[dict[str, str]]], dict[str, Any]] | None = field(default=None, repr=False)
    _role_shortlister: Callable[[ApplicationTask, list[str]], list[int]] | None = field(default=None, repr=False)
    _resume_optimizer: Callable[..., dict[str, Any]] | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _resume: threading.Event = field(default_factory=threading.Event, repr=False)
    _cancelled: bool = field(default=False, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "record_id": self.job.record_id,
            "company": self.job.company,
            "role": self.role,
            "opened_role": self.opened_role,
            "target_role": self.target_role,
            "target_roles": self.target_roles.copy(),
            "target_role_descriptions": self.target_role_descriptions.copy(),
            "flow_source_url": self.flow_source_url,
            "flow_source_type": self.flow_source_type,
            "application_flow": self.application_flow.copy(),
            "events": [event.copy() for event in self.events],
            "documents": [document.copy() for document in self.documents],
            "status": self.status,
            "current_step": self.current_step,
            "message": self.message,
        }

    def persisted_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._persisted_snapshot_locked()

    def _persisted_snapshot_locked(self) -> dict[str, Any]:
        return {**self._snapshot_locked(), "job": asdict(self.job),
                "contact_token": self.contact_token, "document_url": self.document_url,
                "flow_context": self.flow_context.copy()}

    def _save_locked(self) -> None:
        if self._on_change:
            self._on_change(self._persisted_snapshot_locked())

    def update(self, status: str, message: str) -> None:
        with self._lock:
            if not self._cancelled:
                if (status, message) != (self.status, self.message):
                    self._add_event_locked("agent", "执行步骤", message)
                self.status = status
                self.message = message
                self.current_step = "prepare" if status == "queued" else "open_site" if status == "running" else "finished"
                self._save_locked()

    def set_step(self, step: str, message: str) -> None:
        with self._lock:
            if not self._cancelled:
                if (step, message) != (self.current_step, self.message):
                    self._add_event_locked("agent", "执行步骤", message)
                self.status = "running"
                self.current_step = step
                self.message = message
                self._save_locked()

    def _add_event_locked(self, kind: str, title: str, content: str) -> None:
        self.events.append({
            "kind": kind, "title": title, "content": content,
            "time": datetime.now(timezone.utc).isoformat(),
        })

    def add_event(self, kind: str, title: str, content: str) -> None:
        with self._lock:
            self._add_event_locked(kind, title, content)
            self._save_locked()

    def rank_roles(self, candidates: list[dict[str, str]]) -> dict[str, Any]:
        if self._role_ranker is None:
            raise ValueError("岗位匹配模型尚未配置")
        return self._role_ranker(self, candidates)

    def shortlist_roles(self, titles: list[str]) -> list[int]:
        if self._role_shortlister is None:
            raise ValueError("岗位初筛模型尚未配置")
        return self._role_shortlister(self, titles)

    def optimize_resume(self, role: str, jd_text: str, *, playwright: Any | None = None) -> dict[str, Any]:
        if self._resume_optimizer is None:
            raise ValueError("简历优化工具尚未配置")

        def progress(message: str) -> None:
            self.check_cancelled()
            if message:
                self.set_step("optimize_resume", message)

        result = self._resume_optimizer({"record_id": self.job.record_id, "role": role, "jd_text": jd_text,
                                         "major_requirement": self.job.major_requirement},
                                        self.task_id, playwright=playwright, on_progress=progress)
        self.check_cancelled()
        report = result.get("quality_check")
        if report:
            messages = [check["message"] for check in report["checks"].values()]
            if report.get("repair_attempts"):
                messages.insert(0, f'自动返修 {report["repair_attempts"]} 轮')
            self.add_event("agent", "简历检查", "；".join(messages))
        return result

    def prepare_application_resume(self, role: str, jd_text: str = "", *, playwright: Any) -> dict[str, Any]:
        description = jd_text or self.target_role_descriptions.get(role, "")
        self.set_step("optimize_resume", f"正在查找并检查“{role}”的投递简历")
        return self.optimize_resume(role, description[:50000], playwright=playwright)

    def check_cancelled(self) -> None:
        with self._lock:
            if self._cancelled:
                raise TaskCancelled

    def mark_unsuitable(self, state: JsonStateStore, reason: str) -> None:
        with self._lock:
            if self._cancelled:
                return
            state.mark_application_unsuitable(self.job.record_id, self.job.company, self.role,
                                               self.job.announcement_url, reason)
            self.status, self.message, self.current_step = "unsuitable", reason, "finished"
            self._add_event_locked("agent", "不合适", reason)
            self._save_locked()

    def set_opened_role(self, role: str) -> None:
        with self._lock:
            changed = role != self.opened_role
            self.opened_role = role
            if role and (role != self.target_role or not self.target_roles
                         or self.target_roles[-1] != role):
                self._set_target_role_locked(role)
            elif changed:
                self._save_locked()

    def set_target_role(self, role: str, description: str = "") -> None:
        with self._lock:
            if role and (role != self.target_role or not self.target_roles
                         or self.target_roles[-1] != role
                         or description and description != self.target_role_descriptions.get(role, "")):
                self._set_target_role_locked(role, description)

    def _set_target_role_locked(self, role: str, description: str = "") -> None:
        self.target_role = role
        if role in self.target_roles:
            self.target_roles.remove(role)
        self.target_roles.append(role)
        if description:
            self.target_role_descriptions[role] = description
        self._save_locked()
        if self._on_target_role_change:
            self._on_target_role_change(role, self.target_role_descriptions.get(role, ""))

    def set_application_flow(self, source_url: str, source_type: str, flow: dict[str, Any],
                             links: list[dict[str, str]] | None = None,
                             document_candidate: str | None = None) -> None:
        with self._lock:
            if not self._cancelled:
                self.flow_source_url = source_url
                self.flow_source_type = source_type
                self.application_flow = flow.copy()
                self.flow_context = {"links": links or [], "document_candidate": document_candidate}
                self._save_locked()
                if self._on_flow_change:
                    self._on_flow_change(source_url, source_type, self.application_flow, self.flow_context)

    def add_document(self, document: dict[str, Any]) -> None:
        with self._lock:
            self.documents.append(document)
            self._add_event_locked("agent", "登记表已自动填写，待核对",
                                   "已填写字段：" + "、".join(document["filled_fields"]))
            self._save_locked()

    def pause(self, message: str, step: str = "user_action", *,
              resume_when: Callable[[], bool] | None = None) -> None:
        with self._lock:
            if self._cancelled:
                raise TaskCancelled
            self._resume.clear()
            self.status = "waiting_user"
            self.message = message
            self.current_step = step
            self._add_event_locked("agent", "等待用户操作", message)
            self._save_locked()
        ready = False
        if resume_when is None:
            self._resume.wait()
        else:
            while not self._resume.wait(1):
                if resume_when():
                    ready = True
                    break
        with self._lock:
            if self._cancelled:
                raise TaskCancelled
            self.status = "running"
            self.message = "已检测到登录成功，正在继续投递" if ready else "正在继续投递"
            self.current_step = "continue"
            self._add_event_locked("agent", "继续执行", self.message)
            self._save_locked()

    def provide_document_url(self, url: str) -> dict[str, Any]:
        from .wechat_articles import application_page_url
        safe_url = application_page_url(url)
        with self._lock:
            if self.status != "waiting_user" or self.current_step != "document_link":
                raise ValueError("任务当前没有等待登记表链接")
            self.document_url = safe_url
            self.status = "running"
            self.current_step = "download_document"
            self.message = "正在下载并填写登记表"
            self._add_event_locked("user_action", "提供登记表链接", safe_url)
            self._save_locked()
            self._resume.set()
        return self.snapshot()

    def resume(self) -> dict[str, str]:
        with self._lock:
            if self.status != "waiting_user":
                raise ValueError("任务当前不在待用户操作状态")
            if self.current_step == "document_link":
                raise ValueError("请先提供登记表下载链接")
            self.status = "running"
            self.message = "正在继续投递"
            self.current_step = "continue"
            self._add_event_locked("user_action", "用户已确认继续", "我已完成，继续自动投递")
            self._save_locked()
            self._resume.set()
        return self.snapshot()

    def cancel(self) -> dict[str, str]:
        with self._lock:
            if self.status not in ACTIVE_STATUSES:
                raise ValueError("任务已经结束")
            self._cancelled = True
            self.status = "cancelled"
            self.message = "已取消投递"
            self.current_step = "finished"
            self._add_event_locked("user_action", "取消任务", self.message)
            self._save_locked()
            self._resume.set()
        return self.snapshot()


class ApplicationTaskManager:
    def __init__(
        self,
        state: JsonStateStore,
        browser_profile: str | Path,
        runner: Callable[..., dict[str, str]] | None = None,
        job_loader: Callable[[str], Job] | None = None,
        site_loader: Callable[[str | None], SiteConfig | None] | None = None,
        flow_parser: Callable[[ApplicationTask], dict[str, Any] | None] | None = None,
        role_ranker: Callable[[ApplicationTask, list[dict[str, str]]], dict[str, Any]] | None = None,
        role_shortlister: Callable[[ApplicationTask, list[str]], list[int]] | None = None,
        resume_optimizer: Callable[..., dict[str, Any]] | None = None,
    ):
        self.state = state
        self.browser_profile = browser_profile
        self.runner = runner or run_application
        self.job_loader = job_loader
        self.site_loader = site_loader
        self.flow_parser = flow_parser
        self.role_ranker = role_ranker
        self.role_shortlister = role_shortlister
        self.resume_optimizer = resume_optimizer
        self._tasks: dict[str, ApplicationTask] = {}
        self._pending_recovery: dict[str, tuple[dict[str, str], SiteConfig | None]] = {}
        self._lock = threading.Lock()

    def start(
        self,
        job: Job,
        role: str,
        contact: dict[str, Any],
        site: SiteConfig | None,
    ) -> dict[str, str]:
        if not job.application_url or urlparse(job.application_url).scheme != "https":
            raise ValueError("此记录没有 HTTPS 投递链接")
        if role.strip() not in (item.strip() for item in re.split(r"[,，、;；\n]+", job.roles)):
            raise ValueError("指定岗位不在飞书记录中")
        for saved in self.state.list_active_tasks():
            if saved.get("record_id") == job.record_id:
                existing = self.get(saved["task_id"])
                if existing["status"] == "already_submitted":
                    return existing
                if existing["status"] in ACTIVE_STATUSES:
                    if existing["role"] == role:
                        return existing
                    raise ValueError("此岗位已有投递任务，请先完成或取消")
        with self._lock:
            for task in self._tasks.values():
                if task.job.record_id == job.record_id and task.snapshot()["status"] in ACTIVE_STATUSES:
                    if task.role == role:
                        return task.snapshot()
                    raise ValueError("此岗位已有投递任务，请先完成或取消")
            previous = self.state.latest_task_for_record(job.record_id)
            flow_record = self.state.get_application_flow(job.record_id, job.application_url)
            cached = self._cached_flow(flow_record, job) if flow_record else None
            if not cached and previous:
                cached = self._cached_flow(previous, job)
            if cached and not (flow_record and self._cached_flow(flow_record, job)):
                self.state.save_application_flow(
                    job.record_id, job.application_url, cached["source_url"], cached["source_type"],
                    cached["flow"], {"links": cached["links"],
                                      "document_candidate": cached["document_candidate"]},
                )
            target_roles = self._stored_target_roles(flow_record, role)
            target_role_descriptions = self._stored_target_role_descriptions(flow_record, role)
            if not target_roles:
                old_target = self.state.latest_target_role_for_record(job.record_id, role, job.application_url)
                if old_target:
                    target_roles = [old_target]
            if (not target_roles and previous and previous.get("role") == role
                    and (previous.get("job") or {}).get("application_url") == job.application_url):
                old_target = previous.get("opened_role") or ""
                if old_target:
                    target_roles = [old_target]
            if target_roles and not self._stored_target_roles(flow_record, role):
                self.state.add_flow_target_role(job.record_id, job.application_url, role, target_roles[-1])
            token = self.state.encrypt_task_contact(contact)
            task = ApplicationTask(uuid.uuid4().hex, job, role, contact_token=token,
                                   target_role=target_roles[-1] if target_roles else "",
                                   target_roles=target_roles, target_role_descriptions=target_role_descriptions,
                                   flow_source_url=cached["source_url"] if cached else "",
                                   flow_source_type=cached["source_type"] if cached else "",
                                   application_flow=cached["flow"] if cached else {},
                                   flow_context={"links": cached.get("links", []),
                                                 "document_candidate": cached.get("document_candidate")} if cached else {},
                                   _on_change=self.state.save_task, _role_ranker=self.role_ranker,
                                   _role_shortlister=self.role_shortlister,
                                   _resume_optimizer=self.resume_optimizer,
                                   _on_flow_change=lambda source, source_type, flow, context:
                                       self.state.save_application_flow(job.record_id, job.application_url,
                                                                        source, source_type, flow, context),
                                   _on_target_role_change=lambda title, description:
                                       self.state.add_flow_target_role(job.record_id, job.application_url, role, title, description))
            task.add_event("user_action", "开始自动投递", f"投递岗位：{role}")
            self._tasks[task.task_id] = task
        thread = threading.Thread(
            target=self._work,
            args=(task, contact, site),
            daemon=True,
        )
        thread.start()
        return task.snapshot()

    def get(self, task_id: str) -> dict[str, str]:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is not None:
            return task.snapshot()
        saved = self.state.load_task(task_id)
        if saved is None:
            raise ValueError("投递任务不存在")
        if saved["status"] in ACTIVE_STATUSES:
            return self._restore(saved)
        return self._public_snapshot(saved)

    def list_active(self) -> list[dict[str, str]]:
        return [self._public_snapshot(saved) for saved in self.state.list_active_tasks()]

    @staticmethod
    def _public_snapshot(saved: dict[str, Any]) -> dict[str, str]:
        return {key: saved[key] for key in (
            "task_id", "record_id", "company", "role", "opened_role", "target_role", "target_roles", "target_role_descriptions", "flow_source_url", "flow_source_type",
            "application_flow", "events", "documents", "status", "current_step", "message"
        ) if key in saved}

    @staticmethod
    def _stored_target_roles(flow_record: dict[str, Any] | None, role: str) -> list[str]:
        roles = (flow_record or {}).get("target_roles") or {}
        values = roles.get(role, []) if isinstance(roles, dict) else []
        return [value for value in values if isinstance(value, str) and value] if isinstance(values, list) else []

    @staticmethod
    def _stored_target_role_descriptions(flow_record: dict[str, Any] | None, role: str) -> dict[str, str]:
        descriptions = (flow_record or {}).get("target_role_descriptions") or {}
        values = descriptions.get(role, {}) if isinstance(descriptions, dict) else {}
        return {title: text for title, text in values.items()
                if isinstance(title, str) and isinstance(text, str)} if isinstance(values, dict) else {}

    @staticmethod
    def _cached_flow(saved: dict[str, Any], job: Job) -> dict[str, Any] | None:
        source_url = saved.get("flow_source_url")
        flow = saved.get("application_flow")
        if (not isinstance(source_url, str) or not source_url
                or source_url not in {job.announcement_url, job.application_url}
                or not isinstance(flow, dict) or not isinstance(flow.get("method"), str)
                or not flow["method"].strip()
                or (flow["method"] == "待确认" and not flow.get("steps"))):
            return None
        context = saved.get("flow_context") or {}
        if not isinstance(context, dict):
            context = {}
        return {"source_url": source_url, "source_type": saved.get("flow_source_type", ""),
                "flow": flow.copy(), "links": context.get("links") if isinstance(context.get("links"), list) else [],
                "document_candidate": context.get("document_candidate")}

    def _restore(self, saved: dict[str, Any]) -> dict[str, str]:
        job_data = saved.get("job")
        if isinstance(job_data, dict):
            job = Job(**{**job_data, "cohorts": tuple(job_data.get("cohorts") or ()),
                         "locations": tuple(job_data.get("locations") or ())})
        elif self.job_loader:
            job = self.job_loader(saved["record_id"])
        else:
            raise ValueError("缺少岗位资料，无法恢复投递任务")
        application_id = f"{job.record_id}:{saved['role']}"
        if any(item.application_id == application_id and item.status == "已投递"
               for item in self.state.list_applications()):
            saved.update(status="already_submitted", current_step="finished",
                         message="已在投递台账中记录，未重复提交")
            self.state.save_task(saved)
            return self._public_snapshot(saved)
        token = saved.get("contact_token")
        contact = self.state.decrypt_task_contact(token) if token else self.state.get_candidate_info()
        site = self.site_loader(job.application_url) if self.site_loader else None
        flow_record = self.state.get_application_flow(job.record_id, job.application_url)
        target_roles = saved.get("target_roles") or self._stored_target_roles(flow_record, saved["role"])
        target_role_descriptions = saved.get("target_role_descriptions") or self._stored_target_role_descriptions(flow_record, saved["role"])
        target_role = saved.get("target_role") or saved.get("opened_role", "")
        if target_role and target_role not in target_roles:
            target_roles = [*target_roles, target_role]
        task = ApplicationTask(
            saved["task_id"], job, saved["role"], status="waiting_user",
            message="服务已重启。请先在招聘网站核对是否已提交；未提交再继续，已提交请标记为已投递。",
            current_step="recovery_check", opened_role=saved.get("opened_role", ""),
            target_role=target_role, target_roles=target_roles,
            target_role_descriptions=target_role_descriptions,
            flow_source_url=saved.get("flow_source_url", ""),
            flow_source_type=saved.get("flow_source_type", ""),
            application_flow=saved.get("application_flow") or {},
            flow_context=saved.get("flow_context") or {},
            events=saved.get("events") or [],
            documents=saved.get("documents") or [],
            document_url=saved.get("document_url") or "",
            contact_token=token or self.state.encrypt_task_contact(contact),
            _on_change=self.state.save_task,
            _on_flow_change=lambda source, source_type, flow, context:
                self.state.save_application_flow(job.record_id, job.application_url,
                                                 source, source_type, flow, context),
            _on_target_role_change=lambda title, description:
                self.state.add_flow_target_role(job.record_id, job.application_url, saved["role"], title, description),
            _role_ranker=self.role_ranker,
            _role_shortlister=self.role_shortlister,
            _resume_optimizer=self.resume_optimizer,
        )
        with self._lock:
            existing = self._tasks.get(task.task_id)
            if existing is not None:
                return existing.snapshot()
            self._tasks[task.task_id] = task
            self._pending_recovery[task.task_id] = (contact, site)
            task.add_event("agent", "服务重启后待核对", task.message)
        return task.snapshot()

    def resume(self, task_id: str) -> dict[str, str]:
        task = self._task(task_id)
        with self._lock:
            pending = self._pending_recovery.pop(task_id, None)
        if pending is None:
            return task.resume()
        task.add_event("user_action", "用户已确认继续", "已确认未投递，继续自动投递")
        task.update("queued", "正在重新打开招聘网站")
        threading.Thread(target=self._work, args=(task, *pending), daemon=True).start()
        return task.snapshot()

    def provide_document_url(self, task_id: str, url: str) -> dict[str, Any]:
        return self._task(task_id).provide_document_url(url)

    def document_path(self, task_id: str, document_id: str) -> tuple[Path, str]:
        snapshot = self.get(task_id)
        document = next((item for item in snapshot.get("documents", [])
                         if item.get("id") == document_id), None)
        if document is None:
            raise ValueError("登记表不存在")
        suffix = Path(document["filename"]).suffix
        path = Path(f"{self.browser_profile}-documents") / task_id / f"{document_id}{suffix}"
        if not path.is_file():
            raise ValueError("登记表文件不存在，请重新生成")
        return path, document["filename"]

    def cancel(self, task_id: str) -> dict[str, str]:
        with self._lock:
            task = self._tasks.get(task_id)
            self._pending_recovery.pop(task_id, None)
        if task is None:
            saved = self.state.load_task(task_id)
            if saved is None:
                raise ValueError("投递任务不存在")
            if saved["status"] not in ACTIVE_STATUSES:
                raise ValueError("任务已经结束")
            saved.update(status="cancelled", current_step="finished", message="已取消投递")
            saved.setdefault("events", []).append({
                "kind": "user_action", "title": "取消任务", "content": "已取消投递",
                "time": datetime.now(timezone.utc).isoformat(),
            })
            self.state.save_task(saved)
            return self._public_snapshot(saved)
        return task.cancel()

    def confirm_submitted(self, record_id: str, role: str) -> None:
        with self._lock:
            tasks = [task for task in self._tasks.values()
                     if task.job.record_id == record_id and task.role == role
                     and task.task_id in self._pending_recovery]
            for task in tasks:
                self._pending_recovery.pop(task.task_id, None)
        for task in tasks:
            task.add_event("user_action", "已提交，记录结果", "已在招聘网站确认投递")
            task.update("submitted", "已在招聘网站确认投递并记录")
        restored_ids = {task.task_id for task in tasks}
        for saved in self.state.list_active_tasks():
            if (saved.get("record_id") != record_id or saved.get("role") != role
                    or saved.get("task_id") in restored_ids):
                continue
            saved.setdefault("events", []).append({
                "kind": "user_action", "title": "已提交，记录结果",
                "content": "已在招聘网站确认投递",
                "time": datetime.now(timezone.utc).isoformat(),
            })
            saved.update(status="submitted", current_step="finished",
                         message="已在招聘网站确认投递并记录")
            self.state.save_task(saved)

    def _task(self, task_id: str) -> ApplicationTask:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            self.get(task_id)
            with self._lock:
                task = self._tasks.get(task_id)
        if task is None:
            raise ValueError("任务已经结束")
        return task

    def _work(
        self,
        task: ApplicationTask,
        contact: dict[str, Any],
        site: SiteConfig | None,
    ) -> None:
        task.update("running", "正在准备投递")
        try:
            from .auto_apply_graph import build_auto_apply_graph

            def parse_flow() -> dict[str, Any]:
                cached = self._cached_flow(task.persisted_snapshot(), task.job)
                if cached:
                    task.add_event("agent", "沿用已解析投递流程", "已从任务记录读取投递流程，继续后续步骤")
                    return cached
                if self.flow_parser is None:
                    return {}
                task.set_step("parse_flow", "正在解析招聘公告与投递流程")
                parsed = self.flow_parser(task)
                if not parsed:
                    raise ValueError("未能解析投递流程，请核对公告和投递链接后重试")
                task.set_application_flow(
                    parsed["source_url"], parsed.get("source_type", ""), parsed["flow"],
                    parsed.get("links"), parsed.get("document_candidate"),
                )
                task.check_cancelled()
                return parsed

            def apply() -> dict[str, str]:
                flow = task.application_flow
                if form_required(flow) and not task.documents:
                    links = parsed_flow.get("links", [])
                    url = task.document_url or form_link(links) or parsed_flow.get("document_candidate")
                    error = "公告未提供可读取的登记表下载链接"
                    while True:
                        if not url:
                            task.pause(f"{error}。请提供《应聘人员信息登记表》的 HTTPS 下载链接。",
                                       step="document_link")
                            url = task.document_url
                        task.set_step("download_document", "正在下载并填写应聘人员信息登记表")
                        try:
                            document = prepare_document(
                                url, contact,
                                Path(f"{self.browser_profile}-documents") / task.task_id,
                            )
                            break
                        except (OSError, ValueError) as exc:
                            error = str(exc).splitlines()[0][:200]
                            task.add_event("agent", "登记表处理失败", error)
                            url = ""
                    document["url"] = document["url"].replace("{task_id}", task.task_id)
                    task.add_document(document)
                task.set_step("open_site", "正在打开招聘网站")
                return self.runner(
                    task, contact, site, self.state,
                    application_browser_profile(self.browser_profile, task.job.record_id),
                )

            parsed_flow: dict[str, Any] = {}

            def parse_and_remember() -> dict[str, Any]:
                parsed_flow.update(parse_flow())
                return parsed_flow

            try:
                result = build_auto_apply_graph(task.check_cancelled, parse_and_remember, apply).invoke({})["result"]
            except NoSuitableRole as exc:
                task.mark_unsuitable(self.state, str(exc))
                return
            status = result["status"]
            task.update(status, result.get("detail") or {
                "submitted": "投递成功，已记录到本地台账",
                "already_submitted": "该岗位已投递，未重复提交",
                "unverified": "已尝试提交，但未确认成功，请在招聘网站核实",
            }.get(status, status))
        except TaskCancelled:
            task.update("cancelled", "已取消投递")
        except Exception as exc:
            task.update("failed", str(exc))


def run_application(
    task: ApplicationTask,
    contact: dict[str, Any],
    site: SiteConfig | None,
    state: JsonStateStore,
    browser_profile: str | Path,
) -> dict[str, str]:
    host = urlparse(task.job.application_url or "").hostname
    if host == HOSPITAL_HOST:
        return run_hospital(task, state, browser_profile, contact, require_reviewed_pdf=True)
    if site is None:
        return run_generic(task, contact, state, browser_profile)
    return apply_job(
        task.job, task.role, contact, site, state, browser_profile,
        check_cancelled=task.check_cancelled,
        pause_for_upload=task.pause,
        rank_roles=task.rank_roles,
        saved_roles=task.target_roles,
        on_role_selected=task.set_opened_role,
        prepare_resume=task.prepare_application_resume,
    )


def _visible(locator: Any) -> bool:
    return locator.count() > 0 and locator.first.is_visible()


def _select_option(page: Any, placeholder: str, value: str, task: ApplicationTask) -> None:
    while True:
        control = page.get_by_placeholder(placeholder)
        if control.count() == 1:
            if control.input_value().strip() == value:
                return
            control.click()
            option = page.get_by_role("option", name=value, exact=True)
            if option.count() == 1:
                option.click()
                return
        task.pause(f"请在招聘网站选择“{value}”，完成后点继续")


def _select_hospital_role(page: Any, task: ApplicationTask) -> str:
    control = page.get_by_placeholder("请选择岗位名称")
    while True:
        task.check_cancelled()
        if _visible(control) and control.count() == 1:
            control.click()
            options = page.get_by_role("option")
            try:
                options.first.wait_for(state="visible", timeout=5000)
            except Exception:
                task.check_cancelled()
            else:
                try:
                    match = match_role(role_options(options), task.role, task.target_roles, task.rank_roles)
                except NoSuitableRole:
                    raise
                except (ValueError, ModelError):
                    match = None
                if match is not None:
                    candidate, _ = match
                    candidate["locator"].click()
                    return candidate["title"]
        task.pause(f"未能自动匹配“{task.role}”岗位。请在报名表中选择并确认岗位，完成后点继续")
        if _visible(control) and control.count() == 1:
            chosen = control.input_value().strip()
            if chosen:
                return chosen


def _open_hospital_form(page: Any, job: Job, task: ApplicationTask) -> None:
    form_tab = page.get_by_role("tab", name="考生报名")
    if _visible(form_tab):
        return
    if not _visible(page.get_by_role("button", name="查询", exact=True)):
        task.check_cancelled()
        page.goto("https://ynrszp.mvwchina.com/recruitManage/applyManage", wait_until="domcontentloaded")
    while not _visible(form_tab):
        task.check_cancelled()
        if "/login" in urlparse(page.url).path:
            task.pause("请在招聘网站完成登录和验证码，完成后点继续")
            continue
        query = page.get_by_role("button", name="查询", exact=True)
        if _visible(query):
            _select_option(page, "请选择招聘单位", job.company, task)
            query.click()
            rows = page.locator(".el-table__body tr").filter(has_text="2027")
            try:
                rows.first.wait_for(state="visible", timeout=10000)
            except Exception:
                task.pause("未找到 2027 年招聘项目；请在网站确认项目并打开报名页，完成后点继续")
                continue
            if rows.count() == 1:
                entry = rows.first.get_by_role("button", name="报名/打印报名表/打印准考证")
                if _visible(entry):
                    entry.click()
        if not _visible(form_tab):
            task.pause("请在网站阅读并自行处理报名承诺书；如项目有多个，请选择云南省第一人民医院的 2027 年项目。进入报名页后点继续")


def run_hospital(
    task: ApplicationTask,
    state: JsonStateStore,
    browser_profile: str | Path,
    contact: dict[str, Any],
    *,
    require_reviewed_pdf: bool = False,
) -> dict[str, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("请先安装 Playwright：pip install -e '.[apply]'") from exc

    job = task.job
    role = task.role
    application_id = f"{job.record_id}:{role}"
    if any(item.application_id == application_id and item.status == "已投递"
           for item in state.list_applications()):
        return {"status": "already_submitted"}
    profile_dir = Path(browser_profile).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(
            str(profile_dir), headless=False, channel="chrome"
        )
        try:
            page = browser.pages[0] if browser.pages else browser.new_page()
            page.goto(job.application_url, wait_until="domcontentloaded")
            task.check_cancelled()
            while "/login" in urlparse(page.url).path or _visible(page.get_by_placeholder("验证码")):
                task.pause("请在打开的招聘网站完成注册、登录和验证码；完成后点“继续自动投递”")
            if urlparse(page.url).hostname != HOSPITAL_HOST:
                raise ValueError("登录后页面域名与招聘网站不一致")

            _open_hospital_form(page, job, task)

            page.get_by_role("tab", name="考生报名").click()
            _select_option(page, "请选择招聘单位", job.company, task)
            task.set_step("rank_roles", "正在匹配报名表中的可选岗位")
            role = _select_hospital_role(page, task)
            task.set_opened_role(role)
            application_id = f"{job.record_id}:{role}"
            if any(item.application_id.startswith(f"{job.record_id}:") and item.role == role
                   and item.status == "已投递" for item in state.list_applications()):
                return {"status": "already_submitted"}
            _fill_contact(page, contact)

            verify_resume = None
            if require_reviewed_pdf:
                main_form = page.locator(".form-form:visible")
                form = main_form if main_form.count() == 1 else page
                label = page.locator(".el-form-item__label").filter(
                    has_text=re.compile(r"^[*\s]*(?:上传\s*)?(?:(?:个人|应聘|求职)\s*)?(?:简历|履历)(?:附件|文件|上传)?[：:\s]*$"))
                field_group = form.locator(".el-form-item:visible").filter(has=label)
                upload = field_group.locator('input[type="file"]')
                if upload.count() != 1:
                    raise ValueError("医院报名表没有可确认的简历上传字段，请核对报名表")
                form_url = page.url
                reviewed = task.prepare_application_resume(role, playwright=playwright)
                task.check_cancelled()
                role_field = form.get_by_placeholder("请选择岗位名称")

                def verify_role() -> None:
                    if page.url != form_url or role_field.input_value().strip() != role:
                        raise ValueError(UNVERIFIED_RESUME)

                verify_role()
                verify_attachment = attach_reviewed_resume(
                    page, upload, reviewed, role, hint=field_group.inner_text(),
                    uploaded_items=field_group.locator(".el-upload-list__item.is-success"),
                    before_upload=verify_role,
                )

                def verify_resume() -> None:
                    verify_attachment()
                    verify_role()
            elif page.locator("input[type=file]").count():
                task.pause("请在招聘网站手动上传 PDF 版简历及所需附件，完成后点继续")

            while True:
                task.check_cancelled()
                save = page.get_by_role("button", name="编辑/保存")
                if not _visible(save) or not save.is_enabled():
                    task.pause("请检查报名表是否可编辑，完成后点继续")
                    continue
                success = page.get_by_text("提交成功", exact=True)
                if _visible(success):
                    success.wait_for(state="hidden", timeout=5000)
                if verify_resume is not None:
                    verify_resume()
                save.click()
                try:
                    success.wait_for(state="visible", timeout=10000)
                    break
                except Exception:
                    errors = page.locator(".el-form-item__error").all_text_contents()
                    details = "；".join(dict.fromkeys(item.strip() for item in errors if item.strip()))
                    task.pause(f"请补全报名表必填信息及附件{f'：{details}' if details else ''}，完成后点继续")

            confirm = page.locator(".againCheckInfo:visible")
            submit_scope = confirm if confirm.count() == 1 else page
            submit = submit_scope.get_by_role("button", name="提交审核", exact=True)
            task.check_cancelled()
            if not _visible(submit) or not submit.is_enabled():
                return {"status": "unverified", "detail": "报名信息已保存，但提交审核按钮不可用"}
            if verify_resume is not None:
                verify_resume()
            submit.click()
            cancel_submit = page.get_by_role("button", name="撤销提交")
            for _ in range(20):
                if _visible(cancel_submit) and cancel_submit.is_enabled():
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
                    return {"status": "submitted"}
                page.wait_for_timeout(500)
            return {"status": "unverified", "detail": "已点击提交审核，但未检测到已提交状态；请人工核实"}
        finally:
            browser.close()
