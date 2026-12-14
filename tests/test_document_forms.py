import sys
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.document_forms import form_link, form_required, prepare_document  # noqa: E402
from openhaven.application_tasks import ApplicationTaskManager  # noqa: E402
from openhaven.lark_jobs import Job  # noqa: E402
from openhaven.storage import JsonStateStore  # noqa: E402


class DocumentFormTests(unittest.TestCase):
    def test_finds_unique_form_link(self) -> None:
        flow = {"steps": [{"text": "下载并填写《应聘人员信息登记表》", "evidence": "请下载并填写《应聘人员信息登记表》"}]}
        self.assertTrue(form_required(flow))
        self.assertEqual(form_link([
            {"text": "招聘主页", "url": "https://example.com/"},
            {"text": "应聘人员信息登记表", "url": "https://example.com/form.docx"},
        ]), "https://example.com/form.docx")
        self.assertIsNone(form_link([
            {"text": "应聘人员信息登记表", "url": "https://example.com/a.docx"},
            {"text": "应聘人员信息登记表", "url": "https://example.com/b.docx"},
        ]))

    def test_fills_docx_table_without_overwriting_existing_cells(self) -> None:
        from docx import Document

        document = Document()
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "姓名"
        table.cell(1, 0).text = "手机号"
        table.cell(1, 1).text = "已有内容"
        data = BytesIO()
        document.save(data)
        with tempfile.TemporaryDirectory() as folder, patch(
            "openhaven.document_forms.download_document", return_value=(data.getvalue(), ".docx")
        ):
            result = prepare_document("https://example.com/form.docx", {"name": "张三", "phone": "123"}, Path(folder))
            output = Document(Path(folder) / f"{result['id']}.docx")
            self.assertEqual(output.tables[0].cell(0, 1).text, "张三")
            self.assertEqual(output.tables[0].cell(1, 1).text, "已有内容")
            self.assertEqual(result["filled_fields"], ["name"])

    def test_fills_xlsx_adjacent_blank_cell(self) -> None:
        from openpyxl import Workbook, load_workbook

        book = Workbook()
        sheet = book.active
        sheet["A1"] = "姓名"
        sheet["C1"] = "邮箱"
        data = BytesIO()
        book.save(data)
        with tempfile.TemporaryDirectory() as folder, patch(
            "openhaven.document_forms.download_document", return_value=(data.getvalue(), ".xlsx")
        ):
            result = prepare_document("https://example.com/form.xlsx", {"name": "张三", "email": "a@example.com"}, Path(folder))
            output = load_workbook(Path(folder) / f"{result['id']}.xlsx")
            self.assertEqual(output.active["B1"].value, "张三")
            self.assertEqual(output.active["D1"].value, "a@example.com")

    def test_application_agent_waits_for_link_then_prepares_document(self) -> None:
        flow = {"method": "邮箱投递", "steps": [
            {"text": "下载并填写《应聘人员信息登记表》", "evidence": "下载并填写《应聘人员信息登记表》"},
        ], "note": ""}

        def parser(task):
            return {"source_url": task.job.announcement_url, "source_type": "announcement",
                    "flow": flow, "links": []}

        with tempfile.TemporaryDirectory() as folder, patch(
            "openhaven.application_tasks.prepare_document", return_value={
                "id": "a" * 32, "filename": "应聘人员信息登记表-已填写.xlsx",
                "filled_fields": ["name"], "url": "/api/applications/{task_id}/documents/" + "a" * 32,
            }
        ) as prepare:
            state = JsonStateStore(Path(folder) / "state.json")
            manager = ApplicationTaskManager(state, Path(folder) / "browser", runner=lambda *_: {"status": "unverified"}, flow_parser=parser)
            job = Job("rec1", "示例公司", "工程师", "https://example.com/apply",
                      "https://example.com/notice", "", "", (), ())
            task_id = manager.start(job, "工程师", {"name": "张三"}, None)["task_id"]
            for _ in range(100):
                if manager.get(task_id)["current_step"] == "document_link":
                    break
                time.sleep(0.01)
            self.assertEqual(manager.get(task_id)["status"], "waiting_user")
            manager.provide_document_url(task_id, "https://example.com/form.xlsx")
            for _ in range(100):
                if manager.get(task_id)["status"] == "unverified":
                    break
                time.sleep(0.01)
            result = manager.get(task_id)
            self.assertEqual(result["documents"][0]["filled_fields"], ["name"])
            self.assertIn(task_id, result["documents"][0]["url"])
            self.assertEqual(prepare.call_args.args[0], "https://example.com/form.xlsx")


if __name__ == "__main__":
    unittest.main()
