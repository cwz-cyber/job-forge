import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.application_tasks import ApplicationTask, ApplicationTaskManager, run_application  # noqa: E402
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.role_selection import NoSuitableRole  # noqa: E402
from openhaven.storage import ApplicationRecord, JsonStateStore  # noqa: E402


class ApplicationTaskTests(unittest.TestCase):
    def test_other_instance_cannot_resume_live_submission(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            job = Job("rec", "公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
            record = ApplicationRecord.submission(job, job.roles, job.roles)
            started, release = threading.Event(), threading.Event()
            calls = []

            def runner(task, contact, site, state, profile):
                state.begin_submission(record)
                calls.append(task.task_id)
                started.set()
                release.wait(5)
                state.upsert_application(record)
                return {"status": "submitted"}

            first, second = [ApplicationTaskManager(JsonStateStore(path), directory, runner=runner) for _ in range(2)]
            tid = first.start(job, job.roles, {}, None)["task_id"]
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(second.get(tid)["status"], "running")
                with self.assertRaisesRegex(ValueError, "其他实例"):
                    second.resume(tid)
                with self.assertRaisesRegex(ValueError, "其他实例"):
                    second.cancel(tid)
                self.assertEqual(second.state.application_status(job.record_id, job.roles), "提交中")
                self.assertEqual(calls, [tid])
            finally:
                release.set()
                for _ in range(300):
                    if first.get(tid)["status"] == "submitted":
                        break
                    time.sleep(0.01)
            self.assertEqual(second.get(tid)["status"], "submitted")

    def test_failed_recovery_keeps_confirmation_and_submission_for_retry(self) -> None:
        for failure in ("save", "start"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                job = Job("rec", "公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
                state = JsonStateStore(Path(directory) / "state.json")
                record = ApplicationRecord.submission(job, job.roles, job.roles)
                state.begin_submission(record)
                tid = "b" * 32
                state.save_task({"task_id": tid, "record_id": job.record_id, "job": job.to_dict(),
                                 "role": job.roles, "status": "running", "current_step": "submit"})

                def run(*_):
                    state.begin_submission(record)
                    state.upsert_application(record)
                    return {"status": "submitted"}

                runner = Mock(side_effect=run)
                manager = ApplicationTaskManager(state, directory, runner=runner)
                with patch.object(state, "save_task", wraps=state.save_task) as save:
                    before = manager.get(tid)
                    token = before["recovery_id"]
                    saved = state.load_task(tid)
                    if failure == "save":
                        save.side_effect = OSError("模拟写入失败")
                        with self.assertRaises(OSError):
                            manager.resume(tid, token)
                        save.side_effect = None
                    else:
                        with patch.object(threading.Thread, "start", side_effect=RuntimeError("模拟启动失败")):
                            with self.assertRaises(RuntimeError):
                                manager.resume(tid, token)
                    self.assertEqual(manager.get(tid), before)
                    self.assertEqual(state.load_task(tid), saved)
                    self.assertEqual(state.application_status(job.record_id, job.roles), "提交中")
                    with self.assertRaises(ValueError):
                        manager.resume(tid)
                    runner.assert_not_called()
                    manager.resume(tid, token)
                    for _ in range(300):
                        if manager.get(tid)["status"] == "submitted":
                            break
                        time.sleep(0.01)
                    self.assertEqual(manager.get(tid)["status"], "submitted")
                    runner.assert_called_once()

    def test_stale_recovery_cannot_unlock_later_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            job = Job("rec", "公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
            record = ApplicationRecord.submission(job, job.roles, job.roles)
            state = JsonStateStore(path)
            state.begin_submission(record)
            tid = "b" * 32
            state.save_task({"task_id": tid, "record_id": job.record_id, "job": job.to_dict(),
                             "role": job.roles, "status": "running", "current_step": "submit"})

            def runner(task, *_):
                state.begin_submission(record)
                return {"status": "unverified"}

            first, second = [ApplicationTaskManager(JsonStateStore(path), directory, runner=runner) for _ in range(2)]
            for manager in (first, second):
                self.assertEqual(manager.get(tid)["current_step"], "recovery_check")
            recovery_id = first.get(tid)["recovery_id"]
            first.resume(tid, recovery_id)
            for _ in range(300):
                if first.get(tid)["current_step"] == "recovery_check":
                    break
                time.sleep(0.01)
            with self.assertRaisesRegex(ValueError, "状态已变化"):
                second.resume(tid, recovery_id)
            self.assertEqual(state.application_status(job.record_id, job.roles), "提交中")

    def test_cached_recovery_cannot_cancel_other_instance_while_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec", "公司", "工程师", "https://jobs.example/apply", None, "", "", (), ())
            tid = "d" * 32
            state.save_task({"task_id": tid, "record_id": job.record_id, "job": job.to_dict(),
                             "role": job.roles, "status": "running", "current_step": "open_site"})
            started, release = threading.Event(), threading.Event()

            def runner(task, *_):
                started.set()
                release.wait(5)
                task.check_cancelled()
                return {"status": "unverified"}

            owner, other = [ApplicationTaskManager(JsonStateStore(state.path), directory, runner=runner)
                            for _ in range(2)]
            token = owner.get(tid)["recovery_id"]
            self.assertEqual(other.get(tid)["recovery_id"], token)
            owner.resume(tid, token)
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaisesRegex(ValueError, "其他实例"):
                    other.cancel(tid, token)
                self.assertEqual(state.load_task(tid)["status"], "running")
                self.assertEqual(other.get(tid)["status"], "running")
            finally:
                release.set()
                for _ in range(300):
                    if owner.get(tid)["status"] == "unverified":
                        break
                    time.sleep(0.01)
            self.assertEqual(other.get(tid)["status"], "unverified")

    def test_unconfirmed_submission_requires_confirmation_before_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec", "公司", "软件类", "https://jobs.example/apply", None, "", "", (), ())
            record = ApplicationRecord.submission(job, "工程师", job.roles)
            attempts = []

            def run(task, *_):
                task.set_opened_role(record.role)
                attempts.append(state.application_status(job.record_id, record.role))
                state.begin_submission(record)
                if len(attempts) == 1:
                    raise OSError("写入结果失败")
                state.upsert_application(record)
                return {"status": "submitted"}

            manager = ApplicationTaskManager(state, Path(directory) / "browser", runner=run)
            task_id = manager.start(job, job.roles, {}, None)["task_id"]
            for _ in range(300):
                if manager.get(task_id)["current_step"] == "recovery_check":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "waiting_user")
            self.assertEqual(state.application_status(job.record_id, record.role), "提交中")
            manager.resume(task_id, manager.get(task_id)["recovery_id"])
            for _ in range(300):
                if manager.get(task_id)["status"] == "submitted":
                    break
                time.sleep(0.01)
            self.assertEqual(attempts, ["", "待投递"])
            self.assertEqual(state.application_status(job.record_id, record.role), "已投递")

    def test_login_wait_and_confirmation_use_specific_labels(self):
        job = Job("rec", "公司", "工程师", "https://jobs.example/login", None, "", "", (), ())
        task = ApplicationTask("test", job, job.roles)
        with patch.object(task._resume, "wait", side_effect=task.resume):
            task.pause("请登录", step="login")
            task.pause("请填写必填项")
        self.assertEqual(task.events[0]["title"], "等待登录招聘网站")
        self.assertEqual(task.events[1]["content"], "我已登录，继续自动投递")
        self.assertEqual(task.events[3]["title"], "等待用户操作")
        self.assertEqual(task.events[4]["content"], "我已完成，继续自动投递")

    def test_cancel_while_monitoring_stops_the_probe(self):
        from openhaven.application_tasks import TaskCancelled
        job = Job("rec", "公司", "工程师", "https://jobs.example/form", None, "", "", (), ())
        task = ApplicationTask("test", job, job.roles)
        ready = Mock()

        def cancel(seconds):
            task.cancel()
            return True

        with patch.object(task._resume, "wait", side_effect=cancel), self.assertRaises(TaskCancelled):
            task.pause("请打开岗位列表", step="job_list", resume_when=ready)
        ready.assert_not_called()
        self.assertEqual(task.snapshot()["status"], "cancelled")

    def test_wechat_login_resumes_when_browser_reports_login_success(self) -> None:
        detected = threading.Event()
        waiting = threading.Event()
        finished = threading.Event()

        def runner(task, *_):
            def ready():
                waiting.set()
                return detected.is_set()

            task.pause("请用微信扫码", step="wechat_login", resume_when=ready)
            finished.set()
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = JsonStateStore(root / "state.json")
            manager = ApplicationTaskManager(state, root / "browser", runner=runner)
            job = Job("rec123", "示例公司", "运维岗", "https://jobs.example/apply", None, "", "", (), ())
            task_id = manager.start(job, job.roles, {}, None)["task_id"]
            self.assertTrue(waiting.wait(3))
            self.assertEqual(manager.get(task_id)["current_step"], "wechat_login")
            self.assertEqual(manager.get(task_id)["events"][-1]["title"], "等待微信扫码登录")
            self.assertFalse(finished.is_set())
            detected.set()
            self.assertTrue(finished.wait(3))
            for _ in range(100):
                if manager.get(task_id)["current_step"] == "finished":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "unverified")
            self.assertIn("已检测到登录成功，正在继续投递", [event["content"] for event in manager.get(task_id)["events"]])

    def test_unsuitable_finishes_task_and_preserves_reason_after_restart(self) -> None:
        def reject(*_):
            raise NoSuitableRole("缺少软考中级证书")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = JsonStateStore(root / "state.json")
            manager = ApplicationTaskManager(state, root / "browser", runner=reject)
            job = Job("rec123", "示例公司", "系统安全岗", "https://jobs.example/apply", None, "", "", (), ())
            task_id = manager.start(job, job.roles, {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["current_step"] == "finished":
                    break
                time.sleep(0.01)
            reloaded = ApplicationTaskManager(JsonStateStore(state.path), root / "browser")
            task = reloaded.get(task_id)
            self.assertEqual(task["status"], "unsuitable")
            self.assertEqual(task["message"], "缺少软考中级证书")
            self.assertEqual(task["events"][-1]["title"], "不合适")
            self.assertEqual(reloaded.list_active(), [])
            record, = state.list_applications()
            self.assertEqual((record.application_id, record.status, record.notes),
                             ("rec123:系统安全岗", "不合适", "缺少软考中级证书"))

    def test_task_events_are_returned_and_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            manager = ApplicationTaskManager(state, Path(directory) / "browser")
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      None, "", "", (), ())
            from openhaven.application_tasks import ApplicationTask
            task = ApplicationTask("task-1", job, "工程师", _on_change=state.save_task)
            task.set_step("fill_form", "正在填写资料")
            task.add_event("model_request", "发送提示词", "系统提示词")
            self.assertEqual(manager.get("task-1")["current_step"], "recovery_check")
            self.assertEqual([item["kind"] for item in manager.get("task-1")["events"][:2]],
                             ["agent", "model_request"])
            self.assertEqual(state.load_task("task-1")["events"][1]["content"], "系统提示词")

    def test_flow_is_parsed_before_application_runs(self) -> None:
        calls = []

        def parse_flow(task):
            calls.append("parse")
            return {"source_url": task.job.announcement_url, "source_type": "announcement",
                    "flow": {"method": "网上报名", "steps": [], "note": ""}}

        def runner(task, *_):
            calls.append("apply")
            self.assertEqual(task.snapshot()["application_flow"]["method"], "网上报名")
            self.assertEqual(task.job.application_url, "https://jobs.example/apply")
            task.set_target_role("软件研发工程师", "任职要求：系统设计\n专业要求：计算机类")
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            manager = ApplicationTaskManager(
                JsonStateStore(Path(directory) / "state.json"), Path(directory) / "browser",
                runner=runner, flow_parser=parse_flow,
            )
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      "https://jobs.example/notice", "", "", (), ())
            task_id = manager.start(job, "工程师", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "unverified")
            self.assertEqual(calls, ["parse", "apply"])
            self.assertEqual(manager.get(task_id)["flow_source_url"], job.announcement_url)
            self.assertEqual(manager.get(task_id)["flow_source_type"], "announcement")
            self.assertEqual(manager.state.get_application_flow(job.record_id, job.application_url)
                             ["application_flow"]["method"], "网上报名")
            self.assertEqual(manager.state.get_application_flow(job.record_id, job.application_url)
                             ["target_roles"]["工程师"], ["软件研发工程师"])
            self.assertEqual(manager.get(task_id)["target_role_descriptions"]["软件研发工程师"],
                             "任职要求：系统设计\n专业要求：计算机类")
            self.assertEqual(manager.state.get_application_flow(job.record_id, job.application_url)
                             ["target_role_descriptions"]["工程师"]["软件研发工程师"],
                             "任职要求：系统设计\n专业要求：计算机类")

    def test_restart_reuses_saved_flow_without_reading_page(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      "https://jobs.example/notice", "", "", (), ())
            state.save_task({
                "task_id": "a" * 32, "record_id": job.record_id, "company": job.company,
                "role": "工程师", "status": "waiting_user", "current_step": "user_action",
                "message": "请确认岗位", "job": job.to_dict(),
                "contact_token": state.encrypt_task_contact({}),
                "flow_source_url": job.announcement_url, "flow_source_type": "announcement",
                "target_role": "软件研发工程师",
                "application_flow": {"method": "网上报名", "steps": [], "note": ""},
                "flow_context": {"links": [{"text": "入口", "url": job.application_url}]},
            })
            manager = ApplicationTaskManager(
                state, Path(directory) / "browser",
                runner=lambda *_: calls.append("apply") or {"status": "unverified"},
                flow_parser=lambda _: calls.append("parse") or {},
            )
            self.assertEqual(manager.get("a" * 32)["current_step"], "recovery_check")
            self.assertEqual(manager.get("a" * 32)["target_role"], "软件研发工程师")
            manager.resume("a" * 32, manager.get("a" * 32)["recovery_id"])
            for _ in range(100):
                if manager.get("a" * 32)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(calls, ["apply"])
            self.assertTrue(any(event["title"] == "沿用已解析投递流程"
                                for event in manager.get("a" * 32)["events"]))

    def test_new_task_reuses_saved_target_role_for_same_record(self) -> None:
        from openhaven.application_tasks import ApplicationTask

        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "计算机软件类", "https://jobs.example/apply",
                      None, "", "", (), ())
            previous = ApplicationTask("old-task", job, "计算机软件类", status="failed",
                                       _on_change=state.save_task)
            previous.set_target_role("软件研发工程师")
            state.save_task({"task_id": "later-task", "record_id": job.record_id,
                             "role": "计算机软件类", "status": "failed", "job": job.to_dict()})
            seen = []
            manager = ApplicationTaskManager(
                state, Path(directory) / "browser",
                runner=lambda task, *_: seen.append(task.target_role) or {"status": "unverified"},
            )
            task_id = manager.start(job, "计算机软件类", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["target_role"], "软件研发工程师")
            self.assertEqual(state.load_task(task_id)["target_role"], "软件研发工程师")
            self.assertEqual(seen, ["软件研发工程师"])
            self.assertEqual(state.get_application_flow(job.record_id, job.application_url)
                             ["target_roles"]["计算机软件类"], ["软件研发工程师"])

    def test_new_task_loads_multiple_roles_from_saved_application_flow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "计算机软件类", "https://jobs.example/apply",
                      "https://jobs.example/notice", "", "", (), ())
            state.save_application_flow(job.record_id, job.application_url, job.announcement_url,
                                        "announcement", {"method": "网上报名", "steps": []}, {})
            state.add_flow_target_role(job.record_id, job.application_url, "计算机软件类", "软件研发工程师")
            state.add_flow_target_role(job.record_id, job.application_url, "计算机软件类", "算法工程师",
                                       "任职要求：算法开发\n专业要求：计算机类")
            seen = []
            manager = ApplicationTaskManager(
                JsonStateStore(state.path), Path(directory) / "browser",
                runner=lambda task, *_: seen.append(task.target_roles.copy()) or {"status": "unverified"},
                flow_parser=lambda _: self.fail("saved flow should be reused"),
            )
            task_id = manager.start(job, "计算机软件类", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(seen, [["软件研发工程师", "算法工程师"]])
            self.assertEqual(manager.get(task_id)["target_role"], "算法工程师")
            self.assertEqual(manager.get(task_id)["target_role_descriptions"]["算法工程师"],
                             "任职要求：算法开发\n专业要求：计算机类")

    def test_new_task_reuses_flow_only_when_source_url_matches(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            state.save_task({
                "task_id": "b" * 32, "record_id": "rec123", "company": "示例公司",
                "role": "工程师", "status": "failed", "current_step": "finished", "message": "失败",
                "flow_source_url": "https://jobs.example/notice", "flow_source_type": "announcement",
                "application_flow": {"method": "网上报名", "steps": [], "note": ""},
            })

            def parser(task):
                calls.append("parse")
                return {"source_url": task.job.announcement_url, "source_type": "announcement",
                        "flow": {"method": "网上报名", "steps": [], "note": ""}}

            manager = ApplicationTaskManager(
                state, Path(directory) / "browser",
                runner=lambda *_: calls.append("apply") or {"status": "unverified"},
                flow_parser=parser,
            )
            matching = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                           "https://jobs.example/notice", "", "", (), ())
            first_id = manager.start(matching, "工程师", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(first_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(calls, ["apply"])
            changed = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                          "https://jobs.example/new-notice", "", "", (), ())
            second_id = manager.start(changed, "工程师", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(second_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(calls, ["apply", "parse", "apply"])

    def test_flow_verification_pauses_before_application(self) -> None:
        opened = threading.Event()

        def parse_flow(task):
            task.pause("请完成公告验证，然后继续自动投递")
            return {"source_url": task.job.announcement_url, "source_type": "announcement",
                    "flow": {"method": "网上报名", "steps": [], "note": ""}}

        def runner(*args):
            opened.set()
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            manager = ApplicationTaskManager(
                JsonStateStore(Path(directory) / "state.json"), Path(directory) / "browser",
                runner=runner, flow_parser=parse_flow,
            )
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      "https://mp.weixin.qq.com/s/notice", "", "", (), ())
            task_id = manager.start(job, "工程师", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "waiting_user")
            events = manager.get(task_id)["events"]
            self.assertEqual(events[0]["kind"], "user_action")
            self.assertEqual(events[-1]["kind"], "agent")
            self.assertFalse(opened.is_set())
            manager.resume(task_id)
            self.assertTrue(opened.wait(2))
            for _ in range(100):
                if manager.get(task_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "unverified")
            self.assertIn("user_action", [event["kind"] for event in manager.get(task_id)["events"]])

    def test_mark_submitted_updates_saved_waiting_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            state.save_task({
                "task_id": "a" * 32, "record_id": "rec123", "company": "示例公司",
                "role": "工程师", "status": "waiting_user",
                "current_step": "recovery_check", "message": "待核对", "recovery_id": "review1",
            })
            manager = ApplicationTaskManager(state, Path(directory) / "browser")
            record = Mock()
            manager.confirm_submitted("rec123", "工程师", "a" * 32, "review1", record)
            record.assert_called_once_with("工程师")
            saved = state.load_task("a" * 32)
            self.assertEqual(saved["status"], "submitted")
            self.assertEqual(saved["events"][-1]["kind"], "user_action")

    def test_accepts_role_from_dunhao_separated_list(self) -> None:
        finished = threading.Event()

        def runner(*args):
            finished.set()
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            manager = ApplicationTaskManager(
                JsonStateStore(Path(directory) / "state.json"),
                Path(directory) / "browser", runner=runner,
            )
            job = Job("rec123", "示例公司", "通导、气象机务岗、气象预报观测岗",
                      "https://jobs.example/apply", None, "", "", (), ())
            result = manager.start(job, "气象机务岗", {}, None)
            self.assertEqual(result["role"], "气象机务岗")
            self.assertTrue(finished.wait(2))
            for _ in range(100):
                if manager.get(result["task_id"])["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(result["task_id"])["status"], "unverified")

    def test_waits_for_user_and_resumes_same_worker(self) -> None:
        completed = threading.Event()

        def runner(task, contact, site, state, browser_profile):
            task.set_opened_role("AI智能体设计与开发工程师")
            task.pause("请完成验证码登录")
            completed.set()
            return {"status": "submitted"}

        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            manager = ApplicationTaskManager(
                state,
                Path(directory) / "browser", runner=runner,
            )
            job = Job("rec123", "云南省第一人民医院", "博士专业技术岗位",
                      "https://ynrszp.mvwchina.com/login", None, "", "", (), ())
            task_id = manager.start(job, "博士专业技术岗位", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "waiting_user")
            self.assertEqual(manager.get(task_id)["opened_role"], "AI智能体设计与开发工程师")
            self.assertIn("验证码", manager.get(task_id)["message"])
            self.assertEqual(state.load_task(task_id)["status"], "waiting_user")
            self.assertEqual(state.load_task(task_id)["opened_role"], "AI智能体设计与开发工程师")
            manager.resume(task_id)
            self.assertTrue(completed.wait(2))
            for _ in range(100):
                if manager.get(task_id)["status"] == "submitted":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "submitted")
            self.assertEqual(state.load_task(task_id)["status"], "submitted")

    def test_cancel_releases_waiting_worker(self) -> None:
        closed = threading.Event()

        def runner(task, contact, site, state, browser_profile):
            try:
                task.pause("请完成登录")
            finally:
                closed.set()
            return {"status": "submitted"}

        with tempfile.TemporaryDirectory() as directory:
            manager = ApplicationTaskManager(
                JsonStateStore(Path(directory) / "state.json"),
                Path(directory) / "browser", runner=runner,
            )
            job = Job("rec123", "云南省第一人民医院", "博士专业技术岗位",
                      "https://ynrszp.mvwchina.com/login", None, "", "", (), ())
            task_id = manager.start(job, "博士专业技术岗位", {}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.cancel(task_id)["status"], "cancelled")
            self.assertTrue(closed.wait(2))
            self.assertEqual(manager.get(task_id)["status"], "cancelled")

    def test_other_job_can_start_while_first_waits(self) -> None:
        profiles = {}

        def runner(task, contact, site, state, browser_profile):
            profiles[task.job.record_id] = browser_profile
            task.pause("请上传附件")
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            manager = ApplicationTaskManager(state, Path(directory) / "browser", runner=runner)
            jobs = [Job(f"rec{index}", f"公司{index}", "工程师", "https://jobs.example/apply",
                        None, "", "", (), ()) for index in (1, 2)]
            first = manager.start(jobs[0], "工程师", {}, None)
            for _ in range(100):
                if manager.get(first["task_id"])["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            second = manager.start(jobs[1], "工程师", {}, None)
            for _ in range(100):
                if manager.get(second["task_id"])["status"] == "waiting_user":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(first["task_id"])["status"], "waiting_user")
            self.assertEqual(manager.get(second["task_id"])["status"], "waiting_user")
            self.assertNotEqual(profiles["rec1"], profiles["rec2"])
            self.assertIsNotNone(state.load_task(first["task_id"]))
            self.assertIsNotNone(state.load_task(second["task_id"]))
            self.assertEqual(manager.start(jobs[0], "工程师", {}, None)["task_id"], first["task_id"])
            manager.cancel(first["task_id"])
            manager.cancel(second["task_id"])

    def test_restart_waits_for_confirmation_before_resuming(self) -> None:
        completed = threading.Event()
        received = {}

        def runner(task, contact, site, state, browser_profile):
            received.update(contact)
            completed.set()
            return {"status": "unverified"}

        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      None, "", "", (), ())
            state.save_task({
                "task_id": "a" * 32, "record_id": "rec123", "company": "示例公司",
                "role": "工程师", "status": "waiting_user",
                "current_step": "user_action", "message": "请完成登录",
            })
            state.save_candidate_info({"name": "张三"})
            manager = ApplicationTaskManager(
                state, Path(directory) / "browser", runner=runner,
                job_loader=lambda record_id: job,
            )
            result = manager.get("a" * 32)
            self.assertEqual(result["status"], "waiting_user")
            self.assertEqual(result["current_step"], "recovery_check")
            self.assertFalse(completed.is_set())
            self.assertEqual(manager.start(job, "工程师", {}, None)["task_id"], "a" * 32)
            manager.resume("a" * 32, manager.get("a" * 32)["recovery_id"])
            self.assertTrue(completed.wait(2))
            for _ in range(100):
                if manager.get("a" * 32)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(received["name"], "张三")
            self.assertEqual(state.load_task("a" * 32)["status"], "unverified")

    def test_restart_keeps_encrypted_one_time_contact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      None, "", "", (), ())
            token = state.encrypt_task_contact({"name": "李四", "intended_direction": "人工智能类"})
            state.save_task({
                "task_id": "b" * 32, "record_id": job.record_id, "company": job.company,
                "role": "工程师", "status": "running", "current_step": "open_site",
                "message": "正在投递", "job": job.to_dict(), "contact_token": token,
            })
            received = {}

            def runner(task, contact, site, state, browser_profile):
                received.update(contact)
                return {"status": "unverified"}

            manager = ApplicationTaskManager(state, Path(directory) / "browser", runner=runner)
            result = manager.get("b" * 32)
            self.assertNotIn("contact_token", result)
            self.assertNotIn("李四", state.path.read_text(encoding="utf-8"))
            active = manager.list_active()
            self.assertEqual([item["task_id"] for item in active], ["b" * 32])
            self.assertNotIn("contact_token", active[0])
            manager.resume("b" * 32, manager.get("b" * 32)["recovery_id"])
            for _ in range(100):
                if manager.get("b" * 32)["status"] == "unverified":
                    break
                time.sleep(0.01)
            self.assertEqual(received["intended_direction"], "人工智能类")

    def test_restart_does_not_repeat_recorded_application(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                      None, "", "", (), ())
            state.save_task({
                "task_id": "c" * 32, "record_id": job.record_id, "company": job.company,
                "role": "工程师", "opened_role": "研发工程师", "status": "running", "current_step": "open_site",
                "message": "正在投递", "job": job.to_dict(),
            })
            state.upsert_application(ApplicationRecord(
                application_id="rec123:研发工程师", company=job.company, role="研发工程师",
                jd_link=None, applied_at="2026-12-10", match_score=None,
                role_type="", status="已投递",
            ))
            manager = ApplicationTaskManager(state, Path(directory) / "browser",
                                             runner=lambda *args: self.fail("should not restart"))
            self.assertEqual(manager.get("c" * 32)["status"], "already_submitted")

    def test_can_cancel_saved_task_when_job_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            state.save_task({
                "task_id": "e" * 32, "record_id": "rec_missing", "company": "示例公司",
                "role": "工程师", "status": "waiting_user",
                "current_step": "user_action", "message": "请上传附件",
            })
            manager = ApplicationTaskManager(state, Path(directory) / "browser")
            self.assertEqual(manager.cancel("e" * 32)["status"], "cancelled")
            self.assertEqual(state.load_task("e" * 32)["status"], "cancelled")

    def test_unconfigured_site_uses_generic_runner(self) -> None:
        job = Job("rec123", "示例公司", "工程师", "https://jobs.example/apply",
                  None, "", "", (), ())
        with tempfile.TemporaryDirectory() as directory:
            manager = ApplicationTaskManager(JsonStateStore(Path(directory) / "state.json"),
                                             Path(directory) / "browser")
            with patch("openhaven.application_tasks.run_generic", return_value={"status": "unverified"}) as generic:
                result = run_application(
                    type("Task", (), {"job": job, "role": "工程师"})(),
                    {}, None,
                    manager.state, manager.browser_profile,
                )
            self.assertEqual(result["status"], "unverified")
            generic.assert_called_once()

    def test_hospital_receives_saved_contact(self) -> None:
        job = Job("rec123", "云南省第一人民医院", "博士专业技术岗位",
                  "https://ynrszp.mvwchina.com/login", None, "", "", (), ())
        contact = {"name": "张三", "email": "a@example.com", "phone": "13800000000"}
        with tempfile.TemporaryDirectory() as directory:
            state = JsonStateStore(Path(directory) / "state.json")
            with patch("openhaven.application_tasks.run_hospital", return_value={"status": "unverified"}) as hospital:
                run_application(
                    type("Task", (), {"job": job, "role": "博士专业技术岗位"})(),
                    contact, None, state, Path(directory) / "browser",
                )
            self.assertEqual(hospital.call_args.args[-1], contact)

    def test_hospital_attaches_reviewed_resume_and_verifies_it_before_save_and_submit(self) -> None:
        job = Job("rec123", "云南省第一人民医院", "护士", "https://ynrszp.mvwchina.com/apply",
                  None, "", "", (), ())
        task = Mock(job=job, role="护士")
        page = Mock(url=job.application_url)
        page.get_by_placeholder.return_value.input_value.return_value = "护士"
        page.get_by_placeholder.return_value.count.return_value = 0
        page.get_by_text.return_value.count.return_value = 0
        field_group = page.locator.return_value.filter.return_value
        upload = Mock()
        upload.count.return_value = 1
        uploaded_items = Mock()
        field_group.locator.side_effect = {'input[type="file"]': upload,
                                          ".el-upload-list__item.is-success": uploaded_items}.__getitem__
        order = []

        def button(*args, name, **kwargs):
            control = Mock()
            control.count.return_value = 1
            control.click.side_effect = lambda: order.append(name)
            return control

        page.get_by_role.side_effect = button
        with tempfile.TemporaryDirectory() as directory, \
             patch("playwright.sync_api.sync_playwright") as start, \
             patch("openhaven.application_tasks._open_hospital_form"), \
             patch("openhaven.application_tasks._select_option"), \
             patch("openhaven.application_tasks._select_hospital_role", return_value="护士"), \
             patch("openhaven.application_tasks._fill_contact"), \
             patch("openhaven.application_tasks.attach_reviewed_resume") as attach:
            playwright = start.return_value.__enter__.return_value
            playwright.chromium.launch_persistent_context.return_value.pages = [page]
            attach.return_value.side_effect = lambda: order.append("verify")
            state = JsonStateStore(Path(directory) / "state.json")
            result = run_application(task, {}, None, state, Path(directory) / "browser")
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(order, ["考生报名", "verify", "编辑/保存", "verify", "提交审核"])
        task.prepare_application_resume.assert_called_once_with("护士", playwright=playwright)
        self.assertEqual(attach.call_args.args[:2], (page, upload))
        self.assertIs(attach.call_args.kwargs["uploaded_items"], uploaded_items)


if __name__ == "__main__":
    unittest.main()
