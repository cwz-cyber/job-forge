from __future__ import annotations

import re
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .form_autofill import _field_key
from .wechat_articles import application_page_url, web_fetch_application_page


MAX_DOCUMENT_BYTES = 12 * 1024 * 1024
FORM_NAME = re.compile(r"应聘人员信息登记表|应聘登记表|报名登记表|报名表")
DOCUMENT_EXT = re.compile(r"\.(?:docx|xlsx)(?:$|[?#])", re.I)


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        application_page_url(new_url)
        return super().redirect_request(request, fp, code, message, headers, new_url)


def form_required(flow: dict[str, Any]) -> bool:
    return any(FORM_NAME.search(str(step.get("text", "")) + str(step.get("evidence", "")))
               and re.search(r"下载|填写", str(step.get("text", "")) + str(step.get("evidence", "")))
               for step in flow.get("steps", []))


def form_link(links: list[dict[str, str]]) -> str | None:
    matches = []
    files = []
    for link in links:
        url, label = link.get("url", ""), link.get("text", "")
        try:
            safe_url = application_page_url(url)
        except ValueError:
            continue
        if FORM_NAME.search(label) or (FORM_NAME.search(unquote(url)) and DOCUMENT_EXT.search(url)):
            matches.append(safe_url)
        elif DOCUMENT_EXT.search(url):
            files.append(safe_url)
    matches = list(dict.fromkeys(matches))
    if len(matches) == 1:
        return matches[0]
    files = list(dict.fromkeys(files))
    return files[0] if not matches and len(files) == 1 else None


def qr_links(images: list[str]) -> list[dict[str, str]]:
    if sys.platform != "darwin" or not shutil.which("swift"):
        return []
    paths = []
    with tempfile.TemporaryDirectory(prefix="openhaven-qr-") as folder:
        opener = build_opener(_SafeRedirect())
        for index, url in enumerate(images[:20]):
            try:
                application_page_url(url)
                request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with opener.open(request, timeout=12) as response:
                    if response.headers.get("Content-Type", "").split(";", 1)[0].lower() not in {
                        "image/png", "image/jpeg", "image/webp",
                    }:
                        continue
                    data = response.read(8 * 1024 * 1024 + 1)
                if len(data) > 8 * 1024 * 1024:
                    continue
                path = Path(folder) / f"{index}.img"
                path.write_bytes(data)
                paths.append(path)
            except (OSError, ValueError):
                continue
        if not paths:
            return []
        cache = Path(tempfile.gettempdir()) / "openhaven-swift-cache"
        clang_cache = Path(tempfile.gettempdir()) / "openhaven-clang-cache"
        command = ["swift", "-module-cache-path", str(cache), "-Xcc", f"-fmodules-cache-path={clang_cache}",
                   str(Path(__file__).with_name("qr.swift")), *(str(path) for path in paths)]
        try:
            output = subprocess.run(command, capture_output=True, text=True, timeout=120, check=True)
            decoded = json.loads(output.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        links = []
        for payloads in decoded:
            for value in payloads:
                try:
                    safe_url = application_page_url(value)
                except ValueError:
                    continue
                links.append({"text": "公告二维码", "url": safe_url})
        return links


def download_document(url: str) -> tuple[bytes, str]:
    application_page_url(url)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/octet-stream,*/*"})
    with build_opener(_SafeRedirect()).open(request, timeout=20) as response:
        application_page_url(response.geturl())
        data = response.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("登记表文件超过 12 MB")
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            names = set(archive.namelist())
            if len(names) > 2000 or sum(item.file_size for item in archive.infolist()) > 50 * 1024 * 1024:
                raise ValueError("登记表文件内容过大")
            if "[Content_Types].xml" not in names:
                raise ValueError("下载结果不是受支持的登记表文件")
            if "word/document.xml" in names:
                return data, ".docx"
            if "xl/workbook.xml" in names:
                return data, ".xlsx"
    except zipfile.BadZipFile as exc:
        raise ValueError("下载结果不是 DOCX 或 XLSX 登记表") from exc
    raise ValueError("登记表格式暂不支持，请提供 DOCX 或 XLSX 文件")


def _value_for(label: str, profile: dict[str, str]) -> tuple[str, str] | None:
    key = _field_key(label)
    if key and profile.get(key):
        return key, profile[key]
    return None


def _fill_docx(source: Path, target: Path, profile: dict[str, str]) -> list[str]:
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError("填写 DOCX 需要安装依赖：pip install -e '.[apply]'") from exc
    document = Document(source)
    filled = []
    for table in document.tables:
        for row in table.rows:
            cells = row.cells
            for index, cell in enumerate(cells[:-1]):
                label = cell.text.strip()
                if len(label) > 30 or not label:
                    continue
                match = _value_for(label, profile)
                next_cell = cells[index + 1]
                if match and next_cell._tc is not cell._tc and not next_cell.text.strip():
                    next_cell.text = match[1]
                    filled.append(match[0])
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        match = re.fullmatch(r"([^：:]{1,25})[：:]\s*[_＿□\s]{2,}", text)
        if match and (value := _value_for(match.group(1), profile)):
            paragraph.text = f"{match.group(1)}：{value[1]}"
            filled.append(value[0])
    document.save(target)
    return list(dict.fromkeys(filled))


def _fill_xlsx(source: Path, target: Path, profile: dict[str, str]) -> list[str]:
    try:
        from openpyxl import load_workbook
        from openpyxl.cell.cell import MergedCell
    except ImportError as exc:
        raise RuntimeError("填写 XLSX 需要安装依赖：pip install -e '.[apply]'") from exc
    book = load_workbook(source)
    filled = []
    for sheet in book.worksheets:
        for row in sheet:
            for cell in row:
                if not isinstance(cell.value, str) or len(cell.value.strip()) > 30:
                    continue
                match = _value_for(cell.value.strip(), profile)
                if not match:
                    continue
                for column in range(cell.column + 1, min(cell.column + 4, sheet.max_column + 2)):
                    target_cell = sheet.cell(cell.row, column)
                    if isinstance(target_cell, MergedCell):
                        continue
                    if target_cell.value is None or str(target_cell.value).strip() in {"", "____", "＿＿"}:
                        target_cell.value = match[1]
                        filled.append(match[0])
                    break
    book.save(target)
    return list(dict.fromkeys(filled))


def prepare_document(url: str, profile: dict[str, str], directory: Path) -> dict[str, Any]:
    try:
        data, suffix = download_document(url)
    except ValueError as exc:
        if "下载结果不是" not in str(exc) and "格式暂不支持" not in str(exc):
            raise
        page = web_fetch_application_page(url)
        linked = form_link(page["links"]) if page else None
        if not linked or linked == url:
            raise
        data, suffix = download_document(linked)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    document_id = uuid.uuid4().hex
    source = directory / f"{document_id}-original{suffix}"
    target = directory / f"{document_id}{suffix}"
    source.write_bytes(data)
    try:
        filled = (_fill_docx if suffix == ".docx" else _fill_xlsx)(source, target, profile)
    except Exception:
        source.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise
    source.unlink(missing_ok=True)
    os.chmod(target, 0o600)
    if not filled:
        target.unlink(missing_ok=True)
        raise ValueError("登记表已下载，但未识别出可自动填写的空白字段；请核对表格格式和设置中的个人资料")
    return {
        "id": document_id,
        "filename": f"应聘人员信息登记表-自动填写待核对{suffix}",
        "filled_fields": filled,
        "url": f"/api/applications/{{task_id}}/documents/{document_id}",
    }
