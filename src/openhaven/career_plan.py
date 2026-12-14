from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile


MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PLAN_CHARS = 20000
ALLOWED_SUFFIXES = {".txt", ".md", ".docx", ".pdf"}


def read_career_plan(filename: str, data: bytes) -> dict[str, str]:
    name = Path(filename).name
    suffix = Path(name).suffix.lower()
    if not name or len(name) > 180 or suffix not in ALLOWED_SUFFIXES:
        raise ValueError("职业规划仅支持 TXT、MD、DOCX、PDF 文件")
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("职业规划文件不能为空或超过 4 MB")
    if suffix in {".txt", ".md"}:
        try:
            content = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("文本文件请使用 UTF-8 编码") from exc
    elif suffix == ".docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError("文件不是有效的 DOCX 文档")
                if len(archive.infolist()) > 1000 or sum(item.file_size for item in archive.infolist()) > 20 * 1024 * 1024:
                    raise ValueError("DOCX 文件内容过大")
        except BadZipFile as exc:
            raise ValueError("文件不是有效的 DOCX 文档") from exc
        try:
            from docx import Document
        except ImportError as exc:
            raise RuntimeError("请安装文件解析依赖：pip install -e '.[apply]'") from exc
        try:
            document = Document(BytesIO(data))
        except (OSError, ValueError, BadZipFile) as exc:
            raise ValueError("文件不是有效的 DOCX 文档") from exc
        paragraphs = [item.text for item in document.paragraphs]
        for table in document.tables:
            paragraphs.extend(cell.text for row in table.rows for cell in row.cells)
        content = "\n".join(paragraphs)
    else:
        if not data.startswith(b"%PDF-"):
            raise ValueError("文件不是有效的 PDF 文档")
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise RuntimeError("请安装文件解析依赖：pip install -e '.[apply]'") from exc
        try:
            reader = PdfReader(BytesIO(data))
            content = "\n".join(page.extract_text() or "" for page in reader.pages[:80])
        except Exception as exc:
            raise ValueError("无法读取 PDF 文字，请使用未加密且可复制文字的文件") from exc
    content = content.replace("\x00", "").strip()
    if len(content) < 20:
        raise ValueError("未能从职业规划文件中提取足够文字，请使用可复制文字的文件")
    return {"career_plan_filename": name, "career_plan_text": content[:MAX_PLAN_CHARS]}
