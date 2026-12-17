from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv(Path(".env"))
DEFAULT_BASE_URL = os.getenv("OPENHAVEN_LARK_BASE_URL", "").strip()
JOB_FIELDS = (
    "公司名称",
    "招聘岗位",
    "专业要求",
    "投递链接",
    "公告链接",
    "截止时间",
    "更新时间",
    "届次",
    "工作地点",
)
MARKDOWN_LINK = re.compile(r"^\[[^]]*\]\((https?://.+)\)$")


def application_entry(url: str | None) -> str | None:
    if not url or re.search(r"[\s\\\x00-\x1f]", url):
        return None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme not in {"http", "https"} or not host or parsed.port == 0
                or parsed.username is not None or parsed.password is not None):
            return None
    except ValueError:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (not re.fullmatch(r"[\w.-]+\.[a-zA-Z]{2,}", host)
                or host.endswith((".local", ".localhost", ".internal"))):
            return None
    else:
        if not address.is_global or address.is_multicast:
            return None
    return url


def same_http_origin(url: str, entry: str) -> bool:
    if not application_entry(url) or not application_entry(entry):
        return False
    current, original = urlparse(url), urlparse(entry)
    return (current.scheme == original.scheme == "http" and current.hostname == original.hostname
            and (current.port or 80) == (original.port or 80))


@dataclass(frozen=True, slots=True)
class Job:
    record_id: str
    company: str
    roles: str
    application_url: str | None
    announcement_url: str | None
    deadline: str
    updated_at: str
    cohorts: tuple[str, ...]
    locations: tuple[str, ...]
    major_requirement: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    match = MARKDOWN_LINK.fullmatch(value)
    url = match.group(1) if match else value
    parsed = urlparse(url)
    return url if parsed.scheme in {"http", "https"} and parsed.netloc else None


def _items(value: Any) -> tuple[str, ...]:
    if isinstance(value, list):
        return tuple(str(item) for item in value)
    return (str(value),) if value else ()


class LarkJobs:
    def __init__(self, base_url: str = DEFAULT_BASE_URL):
        if not base_url:
            raise ValueError("请在 .env 中配置 OPENHAVEN_LARK_BASE_URL，或传入 --base-url")
        self.base_url = base_url
        resolved = self._run("+url-resolve", "--url", base_url)["data"]
        self.base_token = resolved["base_token"]
        self.table_id = resolved.get("table_id")
        self.view_id = resolved.get("view_id")
        if not self.table_id:
            raise ValueError("飞书链接未指定数据表")

    @staticmethod
    def _run(command: str, *args: str) -> dict[str, Any]:
        result = subprocess.run(
            ["lark-cli", "base", command, *args, "--as", "user"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        try:
            response = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("飞书命令未返回有效 JSON") from exc
        if not response.get("ok"):
            raise RuntimeError(str(response.get("error") or response))
        return response

    def list_jobs(
        self,
        limit: int = 20,
        keyword: str | None = None,
        role_keyword: str | None = None,
        major_keyword: str | None = None,
        offset: int = 0,
    ) -> tuple[list[Job], bool]:
        if not 1 <= limit <= 200:
            raise ValueError("limit 必须在 1 到 200 之间")
        if offset < 0:
            raise ValueError("offset 不能为负数")
        filters = [
            ("公司名称", keyword),
            ("招聘岗位", role_keyword),
            ("专业要求", major_keyword),
        ]
        conditions = [[field, "intersects", value.strip()] for field, value in filters if value and value.strip()]
        if conditions and self.view_id:
            view_filter = self._run(
                "+view-get-filter",
                "--base-token", self.base_token,
                "--table-id", self.table_id,
                "--view-id", self.view_id,
            )["data"].get("filter") or {}
            if view_filter.get("logic", "and") != "and":
                raise ValueError("当前视图的复杂筛选条件无法与搜索条件组合")
            conditions = list(view_filter.get("conditions") or []) + conditions
        args = [
            "--base-token", self.base_token,
            "--table-id", self.table_id,
            "--limit", str(limit),
            "--offset", str(offset),
            "--format", "json",
        ]
        if self.view_id:
            args.extend(("--view-id", self.view_id))
        if conditions:
            args.extend(("--filter-json", json.dumps({"logic": "and", "conditions": conditions}, ensure_ascii=False)))
        for field in JOB_FIELDS:
            args.extend(("--field-id", field))
        data = self._run("+record-list", *args)["data"]
        return self._parse_jobs(data), bool(data.get("has_more"))

    def get_job(self, record_id: str) -> Job:
        jobs = self.get_jobs([record_id])
        if not jobs:
            raise ValueError(f"未找到记录：{record_id}")
        return jobs[0]

    def get_jobs(self, record_ids: list[str]) -> list[Job]:
        if any(not record_id.startswith("rec") for record_id in record_ids):
            raise ValueError("record_id 必须是飞书记录 ID")
        if not record_ids:
            return []
        args = [
            "--base-token", self.base_token,
            "--table-id", self.table_id,
            "--format", "json",
        ]
        for record_id in record_ids:
            args.extend(("--record-id", record_id))
        for field in JOB_FIELDS:
            args.extend(("--field-id", field))
        return self._parse_jobs(self._run("+record-get", *args)["data"])

    @staticmethod
    def _parse_jobs(data: dict[str, Any]) -> list[Job]:
        fields = data["fields"]
        jobs = []
        for record_id, row in zip(data["record_id_list"], data["data"], strict=True):
            values = dict(zip(fields, row, strict=True))
            jobs.append(Job(
                record_id=record_id,
                company=str(values.get("公司名称") or ""),
                roles=str(values.get("招聘岗位") or ""),
                application_url=_url(values.get("投递链接")),
                announcement_url=_url(values.get("公告链接")),
                deadline=str(values.get("截止时间") or ""),
                updated_at=str(values.get("更新时间") or ""),
                cohorts=_items(values.get("届次")),
                locations=_items(values.get("工作地点")),
                major_requirement=str(values.get("专业要求") or ""),
            ))
        return jobs
