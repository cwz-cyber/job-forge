from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .candidate_info import normalize_candidate_info
from .local_user import local_user_id
from .profile_crypto import ProfileCipher


VALID_APPLICATION_STATUSES = {
    "待投递",
    "提交中",
    "不合适",
    "已投递",
    "初面",
    "二面",
    "挂掉",
    "offer",
}
TASK_STATUSES = {
    "queued", "running", "waiting_user", "submitted",
    "already_submitted", "unverified", "failed", "cancelled", "unsuitable",
}
ACTIVE_TASK_STATUSES = {"queued", "running", "waiting_user"}


@dataclass(frozen=True, slots=True)
class ApplicationRecord:
    application_id: str
    company: str
    role: str
    jd_link: str | None
    applied_at: str
    match_score: int | None
    role_type: str
    status: str
    notes: str | None = None
    requested_role: str = ""

    @classmethod
    def submission(cls, job: Any, role: str, requested: str) -> "ApplicationRecord":
        return cls(f"{job.record_id}:{role}", job.company, role, job.announcement_url,
                   date.today().isoformat(), None, "", "已投递", requested_role=requested)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ApplicationRecord":
        score = value.get("match_score")
        if score is not None and (not isinstance(score, int) or not 0 <= score <= 100):
            raise ValueError("match_score must be an integer between 0 and 100")
        status = str(value.get("status", "待投递"))
        if status not in VALID_APPLICATION_STATUSES:
            raise ValueError(f"unsupported application status: {status}")
        applied_at = str(value["applied_at"])
        date.fromisoformat(applied_at)
        return cls(
            application_id=str(value["application_id"]),
            company=str(value["company"]),
            role=str(value["role"]),
            jd_link=value.get("jd_link"),
            applied_at=applied_at,
            match_score=score,
            role_type=str(value["role_type"]),
            status=status,
            notes=value.get("notes"),
            requested_role=value.get("requested_role", ""),
        )


class JsonStateStore:
    """Small local store for explicit approvals and application records."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._profile_key_path = self.path.parent / "profile.key"
        self._cipher: ProfileCipher | None = None
        self._user_id: str | None = None

    @property
    def user_id(self) -> str:
        if self._user_id is None:
            self._user_id = local_user_id(self.path.parent)
        return self._user_id

    def _profile_cipher(self, create_if_missing: bool = True) -> ProfileCipher:
        if self._cipher is None:
            self._cipher = ProfileCipher(self._profile_key_path, create_if_missing)
        return self._cipher

    def get_candidate_info(self) -> dict[str, str]:
        data = self._read()
        if token := data.get("candidate_info_by_user", {}).get(self.user_id):
            return self._profile_cipher(False).decrypt(token)
        if token := data.get("candidate_info_encrypted"):
            info = self._profile_cipher(False).decrypt(token)
            self.save_candidate_info(info)
            return info
        if "candidate_info" in data:
            info = normalize_candidate_info(data["candidate_info"])
            self.save_candidate_info(info)
            return info
        return normalize_candidate_info({})

    def save_candidate_info(self, value: dict[str, Any]) -> dict[str, str]:
        info = normalize_candidate_info(value)
        with self._edit_state() as data:
            data.setdefault("candidate_info_by_user", {})[self.user_id] = self._profile_cipher().encrypt(info)
            data.pop("candidate_info", None)
            data.pop("candidate_info_encrypted", None)
        return info

    def _resume_file_path(self) -> Path:
        return self._profile_key_path.parent / "resumes" / f"{self.user_id}.enc"

    def save_resume_file(self, data: bytes) -> None:
        path = self._resume_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".resume-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(self._profile_cipher().encrypt_bytes(data))
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def load_resume_file(self) -> bytes | None:
        path = self._resume_file_path()
        return self._profile_cipher(False).decrypt_bytes(path.read_bytes()) if path.exists() else None

    def remove_resume_file(self) -> None:
        self._resume_file_path().unlink(missing_ok=True)

    def _encrypt_optimized_resume(self, resume: dict[str, Any]) -> bytes:
        return self._profile_cipher().encrypt_bytes(json.dumps(resume, ensure_ascii=False).encode("utf-8"))

    def _decrypt_optimized_resume(self, token: bytes) -> dict[str, Any]:
        return json.loads(self._profile_cipher(False).decrypt_bytes(token))

    def save_optimized_resume(self, record_id: str, resume: dict[str, Any]) -> None:
        token = self._encrypt_optimized_resume(resume).decode("ascii")
        with self._edit_state() as data:
            records = data.setdefault("optimized_resumes", {}).setdefault(self.user_id, {})
            records.setdefault(record_id, {}).setdefault(resume["role"], []).append(token)

    def latest_optimized_resume(self, record_id: str, role: str) -> dict[str, Any] | None:
        records = self._read().get("optimized_resumes", {}).get(self.user_id, {})
        versions = records.get(record_id, {}).get(role, [])
        return self._decrypt_optimized_resume(versions[-1].encode("ascii")) if versions else None

    def get_confirmed_context(self, application_id: str | None) -> dict[str, Any]:
        if not application_id:
            return {}
        data = self._read()
        return dict(data.get("confirmed_context", {}).get(application_id, {}))

    def confirm_context(self, application_id: str, context: dict[str, Any]) -> None:
        """Persist context only after an explicit human approval action."""
        with self._edit_state() as data:
            data.setdefault("confirmed_context", {})[application_id] = context

    def try_application_lock(self, record_id: str):
        """持有到任务退出，进程异常退出时由操作系统释放。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(record_id.encode()).hexdigest()[:32]
        handle = self.path.with_name(f"{self.path.name}.apply-{key}.lock").open("a+b")
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            handle.close()
            if isinstance(exc, (BlockingIOError, PermissionError)):
                return None
            raise
        return handle

    @contextmanager
    def _edit_state(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.with_name(self.path.name + ".lock").open("a+b") as lock:
            if os.name == "posix":
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            data = self._read()
            yield data
            self._write(data)

    @staticmethod
    def _align_applications(data: dict[str, Any], record_id: str) -> dict[str, Any]:
        records = data.setdefault("applications", {})
        # 先计算整条映射，再一次性移动，避免 A→B→C 或互换时覆盖记录。
        moves = {key: f"{record_id}:{item['role']}" for key, item in records.items()
                 if key.startswith(record_id + ":") and item["status"] == "已投递"
                 and key != f"{record_id}:{item['role']}"}
        if (len(set(moves.values())) != len(moves)
                or any(target in records and target not in moves for target in moves.values())):
            raise ValueError("同一岗位存在多条投递记录，已停止提交，请核对台账")
        moved = {target: {**records[key], "application_id": target,
                          "requested_role": records[key].get("requested_role") or key.partition(":")[2]}
                 for key, target in moves.items()}
        for key in moves:
            del records[key]
        records.update(moved)
        return records

    def application_status(self, record_id: str, role: str) -> str:
        records = self._read().get("applications", {})
        if any(key.startswith(record_id + ":") and item["status"] == "已投递"
               and key != f"{record_id}:{item['role']}" for key, item in records.items()):
            with self._edit_state() as data:
                records = self._align_applications(data, record_id)
        return records.get(f"{record_id}:{role}", {}).get("status", "")

    def begin_submission(self, record: ApplicationRecord) -> None:
        with self._edit_state() as data:
            records = self._align_applications(data, record.application_id.partition(":")[0])
            previous = records.get(record.application_id)
            if previous and previous["status"] not in {"待投递", "不合适"}:
                raise ValueError("该岗位已提交或正在核实投递结果，已阻止重复提交")
            records[record.application_id] = asdict(replace(record, status="提交中"))

    def clear_pending_submission(self, record_id: str, role: str) -> None:
        with self._edit_state() as data:
            self._clear_pending(data, record_id, role)

    @staticmethod
    def _clear_pending(data: dict[str, Any], record_id: str, role: str) -> None:
        item = data.get("applications", {}).get(f"{record_id}:{role}")
        if item and item["status"] == "提交中":
            item["status"] = "待投递"

    def upsert_application(self, record: ApplicationRecord) -> None:
        with self._edit_state() as data:
            records = data.setdefault("applications", {})
            if record.requested_role:
                records = self._align_applications(data, record.application_id.partition(":")[0])
            records[record.application_id] = asdict(record)

    def mark_application_unsuitable(self, record_id: str, company: str, role: str,
                                    jd_link: str | None, reason: str) -> None:
        application_id = f"{record_id}:{role}"
        with self._edit_state() as data:
            records = data.setdefault("applications", {})
            previous = records.get(application_id)
            if previous and previous["status"] not in {"待投递", "不合适"}:
                return
            records[application_id] = asdict(ApplicationRecord(
                application_id, company, role, jd_link, date.today().isoformat(),
                None, "", "不合适", reason,
            ))

    def list_applications(self) -> list[ApplicationRecord]:
        values = self._read().get("applications", {}).values()
        return [ApplicationRecord.from_dict(item) for item in values]

    def save_task(self, task: dict[str, Any], *, retry_role: str = "") -> None:
        if task["status"] not in TASK_STATUSES:
            raise ValueError("unsupported task status")
        with self._edit_state() as data:
            if retry_role:
                self._clear_pending(data, task["record_id"], retry_role)
            data.setdefault("tasks", {})[task["task_id"]] = task.copy()

    def load_task(self, task_id: str) -> dict[str, str] | None:
        task = self._read().get("tasks", {}).get(task_id)
        return dict(task) if task else None

    def latest_task_for_record(self, record_id: str) -> dict[str, Any] | None:
        tasks = self._read().get("tasks", {}).values()
        return next((dict(task) for task in reversed(list(tasks))
                     if task.get("record_id") == record_id), None)

    def latest_target_role_for_record(self, record_id: str, role: str, application_url: str) -> str:
        tasks = self._read().get("tasks", {}).values()
        return next((task["target_role"] for task in reversed(list(tasks))
                     if task.get("record_id") == record_id and task.get("role") == role
                     and (task.get("job") or {}).get("application_url") == application_url
                     and isinstance(task.get("target_role"), str) and task["target_role"]), "")

    def get_application_flow(self, record_id: str, application_url: str) -> dict[str, Any] | None:
        value = self._read().get("application_flows", {}).get(record_id, {}).get(application_url)
        return dict(value) if value else None

    def save_application_flow(self, record_id: str, application_url: str, source_url: str,
                              source_type: str, flow: dict[str, Any], context: dict[str, Any]) -> None:
        with self._edit_state() as data:
            saved = data.setdefault("application_flows", {}).setdefault(record_id, {}).setdefault(
                application_url, {"target_roles": {}})
            saved.update(flow_source_url=source_url, flow_source_type=source_type,
                         application_flow=flow, flow_context=context)

    def add_flow_target_role(self, record_id: str, application_url: str,
                             requested_role: str, target_role: str, description: str = "") -> None:
        with self._edit_state() as data:
            saved = data.setdefault("application_flows", {}).setdefault(record_id, {}).setdefault(
                application_url, {"target_roles": {}})
            roles = saved.setdefault("target_roles", {}).setdefault(requested_role, [])
            if target_role in roles:
                roles.remove(target_role)
            roles.append(target_role)
            if description:
                saved.setdefault("target_role_descriptions", {}).setdefault(requested_role, {})[target_role] = description

    def list_active_tasks(self) -> list[dict[str, Any]]:
        return [dict(task) for task in self._read().get("tasks", {}).values()
                if task.get("status") in ACTIVE_TASK_STATUSES]

    def encrypt_task_contact(self, contact: dict[str, str]) -> str:
        return self._profile_cipher().encrypt_fields(contact)

    def decrypt_task_contact(self, token: str) -> dict[str, str]:
        return self._profile_cipher(False).decrypt_fields(token)

    def save_article_task(self, task: dict[str, Any]) -> None:
        with self._edit_state() as data:
            data.setdefault("article_tasks", {})[task["task_id"]] = task.copy()

    def load_article_task(self, task_id: str) -> dict[str, Any] | None:
        task = self._read().get("article_tasks", {}).get(task_id)
        return dict(task) if task else None

    def summarize_applications(
        self,
        today: date | None = None,
        stale_after_days: int = 14,
    ) -> dict[str, Any]:
        current = today or date.today()
        records = self.list_applications()
        status_counts = Counter(item.status for item in records)
        stale = []
        for item in records:
            if item.status not in {"已投递", "初面", "二面"}:
                continue
            age = (current - date.fromisoformat(item.applied_at)).days
            if age >= stale_after_days:
                stale.append(
                    {
                        "application_id": item.application_id,
                        "company": item.company,
                        "role": item.role,
                        "status": item.status,
                        "days_without_update": age,
                    }
                )
        return {
            "total": len(records),
            "status_counts": dict(status_counts),
            "stale_applications": stale,
        }

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "confirmed_context": {}, "applications": {}}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("state file must contain a JSON object")
        return value

    def _write(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=self.path.parent, text=True
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


class PostgresStateStore(JsonStateStore):
    """Store the existing state document in PostgreSQL."""

    def __init__(self, database_url: str, direct_url: str,
                 key_path: str | Path = ".openhaven/profile.key"):
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("请先安装数据库依赖：pip install -e '.[db]'") from exc
        self._psycopg = psycopg
        self._lock = threading.RLock()
        self.database_url = database_url
        self.direct_url = direct_url
        self._profile_key_path = Path(key_path)
        self._cipher: ProfileCipher | None = None
        self._user_id = local_user_id(self._profile_key_path.parent)
        user_uuid = uuid.UUID(self.user_id)
        with psycopg.connect(direct_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS openhaven_state "
                    "(id smallint PRIMARY KEY CHECK (id = 1), data jsonb NOT NULL)"
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS openhaven_users ("
                    "id uuid PRIMARY KEY, identity_source text NOT NULL, "
                    "created_at timestamptz NOT NULL DEFAULT now())"
                )
                cursor.execute(
                    "INSERT INTO openhaven_users (id, identity_source) VALUES (%s, 'local_os') "
                    "ON CONFLICT (id) DO NOTHING", (user_uuid,)
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS candidate_info ("
                    "user_id uuid PRIMARY KEY REFERENCES openhaven_users(id), "
                    "encrypted_data text, "
                    "updated_at timestamptz NOT NULL DEFAULT now())"
                )
                cursor.execute("ALTER TABLE candidate_info ADD COLUMN IF NOT EXISTS encrypted_data text")
                cursor.execute("ALTER TABLE candidate_info ADD COLUMN IF NOT EXISTS user_id uuid")
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'candidate_info'"
                )
                columns = {row[0] for row in cursor.fetchall()}
                if "id" in columns:
                    cursor.execute(
                        "UPDATE candidate_info SET user_id = %s WHERE id = 1 AND user_id IS NULL",
                        (user_uuid,),
                    )
                cursor.execute("SELECT encrypted_data FROM candidate_info WHERE user_id = %s", (user_uuid,))
                encrypted_row = cursor.fetchone()
                token = encrypted_row[0] if encrypted_row else None
                if token:
                    self._profile_cipher(False).decrypt(token)
                elif {"name", "email", "phone"} <= columns:
                    cursor.execute("SELECT name, email, phone FROM candidate_info WHERE user_id = %s", (user_uuid,))
                    legacy_row = cursor.fetchone()
                    if legacy_row:
                        info = normalize_candidate_info(dict(zip(("name", "email", "phone"), legacy_row)))
                        token = self._profile_cipher().encrypt(info)
                        cursor.execute(
                            "UPDATE candidate_info SET encrypted_data = %s WHERE user_id = %s",
                            (token, user_uuid),
                        )
                cursor.execute("SELECT data->'candidate_info' FROM openhaven_state WHERE id = 1")
                legacy_state = cursor.fetchone()
                if legacy_state and legacy_state[0] is not None:
                    if not token:
                        token = self._profile_cipher().encrypt(legacy_state[0])
                        cursor.execute(
                            "INSERT INTO candidate_info (user_id, encrypted_data) VALUES (%s, %s) "
                            "ON CONFLICT (user_id) DO UPDATE SET encrypted_data = EXCLUDED.encrypted_data",
                            (user_uuid, token),
                        )
                    cursor.execute(
                        "UPDATE openhaven_state SET data = data - 'candidate_info' "
                        "WHERE id = 1"
                    )
                if "id" in columns:
                    cursor.execute("ALTER TABLE candidate_info DROP CONSTRAINT IF EXISTS candidate_info_pkey")
                    cursor.execute("ALTER TABLE candidate_info DROP COLUMN id")
                    cursor.execute("ALTER TABLE candidate_info ALTER COLUMN user_id SET NOT NULL")
                    cursor.execute("ALTER TABLE candidate_info ADD CONSTRAINT candidate_info_pkey PRIMARY KEY (user_id)")
                    cursor.execute(
                        "ALTER TABLE candidate_info ADD CONSTRAINT candidate_info_user_id_fkey "
                        "FOREIGN KEY (user_id) REFERENCES openhaven_users(id)"
                    )
                cursor.execute(
                    "ALTER TABLE candidate_info DROP COLUMN IF EXISTS name, "
                    "DROP COLUMN IF EXISTS email, DROP COLUMN IF EXISTS phone"
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS async_tasks ("
                    "task_id varchar(32) PRIMARY KEY, task_type text NOT NULL, "
                    "status text NOT NULL, data jsonb NOT NULL, "
                    "created_at timestamptz NOT NULL DEFAULT now(), "
                    "updated_at timestamptz NOT NULL DEFAULT now(), "
                    "finished_at timestamptz)"
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS application_flows ("
                    "record_id text NOT NULL, application_url text NOT NULL, data jsonb NOT NULL, "
                    "updated_at timestamptz NOT NULL DEFAULT now(), "
                    "PRIMARY KEY (record_id, application_url))"
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS optimized_resumes ("
                    "id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
                    "user_id uuid NOT NULL REFERENCES openhaven_users(id), "
                    "record_id text NOT NULL, role text NOT NULL, encrypted_data bytea NOT NULL, "
                    "created_at timestamptz NOT NULL DEFAULT now())"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS optimized_resumes_lookup "
                    "ON optimized_resumes (user_id, record_id, role, id DESC)"
                )
                cursor.execute("SELECT to_regclass('application_tasks'), to_regclass('article_read_tasks')")
                application_table, article_table = cursor.fetchone()
                if application_table:
                    cursor.execute(
                        "INSERT INTO async_tasks "
                        "(task_id, task_type, status, data, created_at, updated_at, finished_at) "
                        "SELECT task_id, 'application', status, "
                        "jsonb_build_object('task_id', task_id, 'record_id', record_id, "
                        "'role', role, 'status', status, 'current_step', COALESCE(current_step, ''), "
                        "'message', COALESCE(message, ''), 'company', ''), "
                        "created_at, updated_at, finished_at FROM application_tasks "
                        "ON CONFLICT (task_id) DO NOTHING"
                    )
                if article_table:
                    cursor.execute(
                        "INSERT INTO async_tasks "
                        "(task_id, task_type, status, data, created_at, updated_at, finished_at) "
                        "SELECT task_id, 'article_read', data->>'status', data, updated_at, updated_at, "
                        "CASE WHEN data->>'status' IN ('queued', 'running', 'waiting_user') "
                        "THEN NULL ELSE updated_at END FROM article_read_tasks "
                        "ON CONFLICT (task_id) DO NOTHING"
                    )

    def get_candidate_info(self) -> dict[str, str]:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT encrypted_data FROM candidate_info WHERE user_id = %s",
                               (uuid.UUID(self.user_id),))
                row = cursor.fetchone()
        return self._profile_cipher(False).decrypt(row[0]) if row and row[0] else normalize_candidate_info({})

    def save_candidate_info(self, value: dict[str, Any]) -> dict[str, str]:
        info = normalize_candidate_info(value)
        token = self._profile_cipher().encrypt(info)
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO candidate_info (user_id, encrypted_data) VALUES (%s, %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET encrypted_data = EXCLUDED.encrypted_data, "
                    "updated_at = now()",
                    (uuid.UUID(self.user_id), token),
                )
        return info

    def save_optimized_resume(self, record_id: str, resume: dict[str, Any]) -> None:
        token = self._encrypt_optimized_resume(resume)
        try:
            with self._psycopg.connect(self.database_url) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO optimized_resumes (user_id, record_id, role, encrypted_data) "
                        "VALUES (%s, %s, %s, %s)",
                        (uuid.UUID(self.user_id), record_id, resume["role"], token),
                    )
        except self._psycopg.Error as exc:
            raise RuntimeError("无法将优化简历保存到数据库") from exc

    def latest_optimized_resume(self, record_id: str, role: str) -> dict[str, Any] | None:
        try:
            with self._psycopg.connect(self.database_url) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT encrypted_data FROM optimized_resumes "
                        "WHERE user_id = %s AND record_id = %s AND role = %s ORDER BY id DESC LIMIT 1",
                        (uuid.UUID(self.user_id), record_id, role),
                    )
                    row = cursor.fetchone()
        except self._psycopg.Error as exc:
            raise RuntimeError("无法从数据库读取优化简历") from exc
        return self._decrypt_optimized_resume(bytes(row[0])) if row else None

    def _read(self) -> dict[str, Any]:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT data FROM openhaven_state WHERE id = 1")
                row = cursor.fetchone()
        return row[0] if row else {"version": 1, "confirmed_context": {}, "applications": {}}

    def try_application_lock(self, record_id: str):
        # 会话锁必须使用独立直连，避免事务连接池在任务结束前归还连接。
        connection = self._psycopg.connect(self.direct_url, autocommit=True)
        try:
            row = connection.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                                     ("openhaven:apply:" + record_id,)).fetchone()
            if row[0]:
                return connection
        except Exception:
            connection.close()
            raise
        connection.close()
        return None

    @contextmanager
    def _edit_state(self):
        from psycopg.types.json import Jsonb

        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO openhaven_state (id, data) VALUES (1, %s) ON CONFLICT DO NOTHING",
                               (Jsonb({"version": 1, "applications": {}, "confirmed_context": {}}),))
                cursor.execute("SELECT data FROM openhaven_state WHERE id = 1 FOR UPDATE")
                data = cursor.fetchone()[0]
                yield data
                cursor.execute("UPDATE openhaven_state SET data = %s WHERE id = 1", (Jsonb(data),))

    def save_task(self, task: dict[str, Any], *, retry_role: str = "") -> None:
        if task["status"] not in TASK_STATUSES:
            raise ValueError("unsupported task status")
        self._save_async_task("application", task, retry_role=retry_role)

    def load_task(self, task_id: str) -> dict[str, str] | None:
        return self._load_async_task("application", task_id)

    def latest_task_for_record(self, record_id: str) -> dict[str, Any] | None:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data FROM async_tasks WHERE task_type = 'application' "
                    "AND data->>'record_id' = %s ORDER BY created_at DESC LIMIT 1",
                    (record_id,),
                )
                row = cursor.fetchone()
        return row[0] if row else None

    def latest_target_role_for_record(self, record_id: str, role: str, application_url: str) -> str:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data->>'target_role' FROM async_tasks WHERE task_type = 'application' "
                    "AND data->>'record_id' = %s AND data->>'role' = %s "
                    "AND data->'job'->>'application_url' = %s "
                    "AND COALESCE(data->>'target_role', '') <> '' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (record_id, role, application_url),
                )
                row = cursor.fetchone()
        return row[0] if row else ""

    def get_application_flow(self, record_id: str, application_url: str) -> dict[str, Any] | None:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data FROM application_flows WHERE record_id = %s AND application_url = %s",
                    (record_id, application_url),
                )
                row = cursor.fetchone()
        return row[0] if row else None

    def save_application_flow(self, record_id: str, application_url: str, source_url: str,
                              source_type: str, flow: dict[str, Any], context: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb

        data = {"flow_source_url": source_url, "flow_source_type": source_type,
                "application_flow": flow, "flow_context": context}
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO application_flows (record_id, application_url, data) VALUES (%s, %s, %s) "
                    "ON CONFLICT (record_id, application_url) DO UPDATE SET "
                    "data = EXCLUDED.data || jsonb_build_object("
                    "'target_roles', COALESCE(application_flows.data->'target_roles', '{}'::jsonb), "
                    "'target_role_descriptions', COALESCE(application_flows.data->'target_role_descriptions', '{}'::jsonb)), "
                    "updated_at = now()",
                    (record_id, application_url, Jsonb(data)),
                )

    def add_flow_target_role(self, record_id: str, application_url: str,
                             requested_role: str, target_role: str, description: str = "") -> None:
        from psycopg.types.json import Jsonb

        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data FROM application_flows WHERE record_id = %s AND application_url = %s FOR UPDATE",
                    (record_id, application_url),
                )
                row = cursor.fetchone()
                data = row[0] if row else {}
                roles = data.setdefault("target_roles", {}).setdefault(requested_role, [])
                if target_role in roles:
                    roles.remove(target_role)
                roles.append(target_role)
                if description:
                    data.setdefault("target_role_descriptions", {}).setdefault(requested_role, {})[target_role] = description
                cursor.execute(
                    "INSERT INTO application_flows (record_id, application_url, data) VALUES (%s, %s, %s) "
                    "ON CONFLICT (record_id, application_url) DO UPDATE SET data = EXCLUDED.data, updated_at = now()",
                    (record_id, application_url, Jsonb(data)),
                )

    def list_active_tasks(self) -> list[dict[str, Any]]:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data FROM async_tasks WHERE task_type = 'application' "
                    "AND status IN ('queued', 'running', 'waiting_user')"
                )
                return [row[0] for row in cursor.fetchall()]

    def save_article_task(self, task: dict[str, Any]) -> None:
        self._save_async_task("article_read", task)

    def load_article_task(self, task_id: str) -> dict[str, Any] | None:
        return self._load_async_task("article_read", task_id)

    def _save_async_task(self, task_type: str, task: dict[str, Any], *, retry_role: str = "") -> None:
        from psycopg.types.json import Jsonb

        finished = task["status"] not in ACTIVE_TASK_STATUSES
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                if retry_role:
                    path = ["applications", f"{task['record_id']}:{retry_role}", "status"]
                    cursor.execute(
                        "UPDATE openhaven_state SET data = jsonb_set(data, %s::text[], %s) "
                        "WHERE id = 1 AND data #>> %s::text[] = '提交中'",
                        (path, Jsonb("待投递"), path),
                    )
                cursor.execute(
                    "INSERT INTO async_tasks (task_id, task_type, status, data, finished_at) "
                    "VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() ELSE NULL END) "
                    "ON CONFLICT (task_id) DO UPDATE SET "
                    "status = EXCLUDED.status, data = EXCLUDED.data, updated_at = now(), "
                    "finished_at = EXCLUDED.finished_at",
                    (task["task_id"], task_type, task["status"], Jsonb(task), finished),
                )

    def _load_async_task(self, task_type: str, task_id: str) -> dict[str, Any] | None:
        with self._psycopg.connect(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT data FROM async_tasks WHERE task_id = %s AND task_type = %s",
                    (task_id, task_type),
                )
                row = cursor.fetchone()
        return row[0] if row else None


def open_state_store(path: str | Path) -> JsonStateStore:
    if Path(".env").exists():
        try:
            from dotenv import load_dotenv
        except ImportError as exc:
            raise RuntimeError("请先安装数据库依赖：pip install -e '.[db]'") from exc
        load_dotenv()
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        return JsonStateStore(path)
    direct_url = os.getenv("DATABASE_URL_UNPOOLED")
    if not direct_url:
        raise ValueError("DATABASE_URL_UNPOOLED 未设置")
    return PostgresStateStore(database_url, direct_url, Path(path).parent / "profile.key")


def parse_iso_datetime(value: str) -> datetime:
    """Reserved for future event history while keeping ISO parsing centralized."""
    return datetime.fromisoformat(value)

