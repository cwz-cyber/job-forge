from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Any
from xml.sax.saxutils import escape
from zipfile import BadZipFile

from .resume import optimized_resume_filename
from .resume_check import UNVERIFIED_RESUME, _compact, check_resume_layout, resume_content_issues, resume_review_passed, visible_resume_text


_MIME_TYPES = {
    ".pdf": ("application/pdf",),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
    ".doc": ("application/msword",),
    ".rtf": ("application/rtf", "text/rtf", "application/x-rtf"),
    ".txt": ("text/plain",),
}
_EXTENSION = r"\.?(?:pdf|docx?|rtf|txt)(?![a-z0-9])"
_FORMAT_HINT = re.compile(
    rf"(?<!不)(?:支持(?:上传|导入)?|格式(?:为|包括|[：:]))[：:\s]*"
    rf"({_EXTENSION}(?:[、,，/\s]+{_EXTENSION}|\s*(?:及|或|和)\s*{_EXTENSION})*)",
    re.IGNORECASE,
)


def accepted_resume_formats(accept: str, hint: str = "") -> dict[str, str]:
    values = {item.strip().lower() for item in accept.split(",") if item.strip()}
    match = _FORMAT_HINT.search(hint) if all(value.endswith("/*") for value in values) else None
    advertised = ({"." + item.lower().lstrip(".") for item in re.findall(_EXTENSION, match[1], re.IGNORECASE)}
                  if match else _MIME_TYPES.keys())
    formats = {}
    for suffix, mimes in _MIME_TYPES.items():
        if suffix not in advertised:
            continue
        mime = next((kind for kind in mimes if kind in values or kind.split("/")[0] + "/*" in values), None)
        if mime or not values or not values.isdisjoint({suffix, suffix[1:], "*/*"}):
            formats[suffix] = mime or mimes[0]
    return formats


def _docx_text(data: bytes) -> str:
    from docx import Document
    from docx.text.paragraph import Paragraph

    document = Document(BytesIO(data))
    return "\n".join(Paragraph(element, document).text for element in document.element.body.xpath(".//w:p"))


def _office_paths() -> tuple[str, ...]:
    bundled = (Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/bin/override/soffice")
    return tuple(dict.fromkeys(path for path in (which("libreoffice"), which("soffice"),
                                                 str(bundled) if bundled.is_file() else None) if path))


def _office_env(folder: Path) -> dict[str, str] | None:
    if sys.platform != "darwin" or os.environ.get("FONTCONFIG_FILE"):
        return None
    config = folder / "fonts.conf"
    config.write_text(
        '<?xml version="1.0"?><fontconfig><dir>/System/Library/Fonts</dir><dir>/Library/Fonts</dir>'
        f'<cachedir>{escape(str(folder / "font-cache"))}</cachedir>'
        '<alias><family>PingFang SC</family><prefer><family>Hiragino Sans GB</family></prefer></alias></fontconfig>',
        encoding="utf-8",
    )
    return {**os.environ, "FONTCONFIG_FILE": str(config)}


def _render_word(office: str, docx: bytes, suffix: str, text: str) -> tuple[bytes, bytes, str]:
    with TemporaryDirectory(prefix="openhaven-resume-") as directory:
        folder = Path(directory)
        source = folder / "resume.docx"
        source.write_bytes(docx)
        output = source.with_suffix(suffix)
        env = _office_env(folder)
        command = [office, "--headless", f"-env:UserInstallation={(folder / 'profile').as_uri()}",
                   "--convert-to"]
        if suffix != ".docx":
            subprocess.run([*command, suffix[1:], "--outdir", str(folder), str(source)],
                           capture_output=True, check=True, timeout=20, env=env)
            subprocess.run([*command, "txt:Text (encoded):UTF8", "--outdir", str(folder), str(output)],
                           capture_output=True, check=True, timeout=20, env=env)
            text = output.with_suffix(".txt").read_text(encoding="utf-8-sig")
        subprocess.run([*command, "pdf", "--outdir", str(folder), str(output)],
                       capture_output=True, check=True, timeout=20, env=env)
        return output.read_bytes(), output.with_suffix(".pdf").read_bytes(), text


def _verified_word_file(resume: dict[str, Any], docx: bytes, suffix: str, text: str) -> bytes:
    offices = _office_paths()
    if not offices:
        raise ValueError("当前环境缺少用于核对 Word 页数和版式的 LibreOffice")
    label = suffix[1:].upper()
    error = f"无法转换并核对 {label} 简历"
    for office in offices:
        try:
            data, pdf, extracted = _render_word(office, docx, suffix, text)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
        checks = check_resume_layout(resume, pdf, document_text=extracted)
        failed = [check for check in checks if check["status"] != "pass"]
        if not failed:
            _check_content(resume, extracted)
            return data
        issues = [issue for check in failed for issue in (check.get("issues") or [check["message"]])]
        error = f"{label} 复查未通过（{'、'.join(issues)}）"
    raise ValueError(error)


def _check_content(resume: dict[str, Any], extracted: str) -> None:
    expected = [resume["role"], *visible_resume_text(resume)]
    expected.extend(resume[key] for key in ("name", "phone", "email", "resume_status", "political_status", "resume_website")
                    if resume.get(key))
    expected.extend(section["title"] for section in resume["sections"] if section.get("bullets"))
    text = _compact(extracted)
    if not text or any(_compact(part) not in text for part in expected):
        raise ValueError("转换后的简历缺少已通过检查的内容")


def reviewed_resume_pdf(resume: dict[str, Any], role: str) -> bytes:
    report = resume.get("quality_check", {})
    if not resume_review_passed(report):
        reason = report.get("stop_reason") or "请查看简历检查报告"
        raise ValueError(f"简历尚未通过全部检查，已停止自动投递。{reason}")
    issues = resume_content_issues(resume)
    if issues:
        raise ValueError("；".join(issues) + "，已停止自动投递")
    try:
        pdf = base64.b64decode(resume.get("pdf_base64", ""), validate=True)
    except (ValueError, TypeError):
        raise ValueError(UNVERIFIED_RESUME) from None
    if resume.get("role") != role or not pdf.startswith(b"%PDF-"):
        raise ValueError(UNVERIFIED_RESUME)
    return pdf


def reviewed_resume_file(resume: dict[str, Any], formats: dict[str, str], role: str) -> dict[str, Any]:
    pdf = reviewed_resume_pdf(resume, role)

    if ".pdf" in formats:
        suffix, data = ".pdf", pdf
    else:
        try:
            docx = base64.b64decode(resume.get("docx_base64", ""), validate=True)
            text = _docx_text(docx)
        except (KeyError, OSError, ValueError, BadZipFile):
            raise ValueError("无法读取同一版本的 Word 简历，已停止自动投递") from None
        _check_content(resume, text)
        error = "招聘网站未声明可用的简历格式"
        for suffix in formats:
            try:
                if suffix == ".txt":
                    data = text.encode("utf-8-sig")
                else:
                    data = _verified_word_file(resume, docx, suffix, text)
            except ValueError as exc:
                error = str(exc)
                continue
            break
        else:
            raise ValueError(f"{error}，已停止自动投递")

    return {"name": optimized_resume_filename(resume, suffix),
            "mimeType": formats[suffix], "buffer": data}


def _attachment_identity(item: Any, filename: str, digest: str) -> list[str]:
    identity = item.evaluate("""(item, [filename, digest]) => {
        const nodes = [item, ...item.querySelectorAll('*')];
        if (!nodes.some(node => node.textContent.trim() === filename)) return [];
        const ids = [];
        for (const node of nodes) {
            if (node.dataset.sha256 && node.dataset.sha256.toLowerCase() !== digest) return [];
            for (const key of ['data-file-id', 'data-attachment-id', 'data-upload-id', 'data-id',
                               'data-file-url', 'data-url', 'data-sha256']) {
                const value = node.getAttribute(key)?.trim();
                if (value && value !== '#' && value !== filename) ids.push(key + '=' + value);
            }
            if (node.matches('a[href]') && (node.textContent.trim() === filename || node.hasAttribute('download'))
                && /^https?:$/.test(node.protocol)
                && node.href.split('#')[0] !== location.href.split('#')[0]) {
                ids.push('href=' + node.href);
            }
        }
        return ids.sort();
    }""", [filename, digest])
    if not identity:
        raise ValueError("无法核对异步上传的简历文件名及附件标识，已停止自动投递")
    return identity


def attach_reviewed_resume(page: Any, field: Any, resume: dict[str, Any], role: str, *,
                           hint: str = "", uploaded_items: Any = None,
                           before_upload: Callable[[], None] | None = None) -> Callable[[], None]:
    if field.count() != 1 or not field.is_enabled():
        raise ValueError("未找到唯一可用的简历上传字段，已停止自动投递")
    formats = accepted_resume_formats(field.get_attribute("accept") or "", hint)
    if not formats:
        raise ValueError("招聘网站要求的简历格式暂不支持自动转换，已停止自动投递")
    scope = page.url
    payload = reviewed_resume_file(resume, formats, role)
    expected = hashlib.sha256(payload["buffer"]).hexdigest()
    attachment_id = None
    if uploaded_items is not None and uploaded_items.count():
        raise ValueError("简历上传字段已有附件，请清除旧简历后重试")
    if before_upload:
        before_upload()
    field.set_input_files(payload, timeout=8000)
    if uploaded_items is not None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        marker = uploaded_items.filter(has_text=payload["name"])
        try:
            marker.wait_for(state="attached", timeout=45000)
        except PlaywrightTimeout:
            raise ValueError("招聘网站未确认上传本次核验的简历，已停止自动投递") from None
        attachment_id = _attachment_identity(marker, payload["name"], expected)

    def verify() -> None:
        if page.is_closed() or page.url != scope:
            raise ValueError(UNVERIFIED_RESUME)
        if uploaded_items is not None:
            try:
                marker.wait_for(state="attached", timeout=10000)
            except PlaywrightTimeout:
                raise ValueError(UNVERIFIED_RESUME) from None
            if (uploaded_items.count() == 1
                    and _attachment_identity(uploaded_items, payload["name"], expected) == attachment_id):
                return
        elif scope.startswith("http://") and field.count() == 1 and field.is_enabled():
            # HTTP 页面通常没有 Web Crypto，在本地核对浏览器选中的文件。
            encoded = field.evaluate("""async (input, name) => {
                if (input.files?.length !== 1 || input.files[0].name !== name) return null;
                return new Promise((resolve, reject) => {
                    const reader = new FileReader();
                    reader.onload = () => resolve(reader.result.split(',')[1]);
                    reader.onerror = reject;
                    reader.readAsDataURL(input.files[0]);
                });
            }""", payload["name"])
            if encoded and hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest() == expected:
                return
        elif field.count() == 1 and field.is_enabled() and field.evaluate("""async (input, name) => {
            if (input.files?.length !== 1 || input.files[0].name !== name) return null;
            const digest = await crypto.subtle.digest('SHA-256', await input.files[0].arrayBuffer());
            return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
        }""", payload["name"]) == expected:
            return
        raise ValueError(UNVERIFIED_RESUME)

    verify()
    return verify
