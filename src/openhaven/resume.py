from __future__ import annotations

import base64
import re
from io import BytesIO
from struct import error as StructError
from textwrap import wrap
from typing import Any

from .career_plan import read_career_plan
from .candidate_info import MAX_RESUME_PHOTO_BYTES, RESUME_PROFILE_FIELDS
from .llm import LLMClient, ModelError
from .policy import NUMBER_PATTERN, SENSITIVE_CREDENTIAL_TERMS
from .prompt_config import (RESUME_ADDITIONAL_SECTIONS, RESUME_EXPERIENCE_LIMIT,
                            RESUME_SKILL_CHAR_LIMIT, RESUME_SKILL_LIMIT)
from .prompts import build_resume_optimization_prompt


RESUME_BODY_LINE_BUDGET = 20
RESUME_TEXT_SIZE_PT = 14
RESUME_LINE_SPACING = 1.4

SECTION_ENGLISH = {
    "教育背景": "Education",
    "实习经历": "Internships",
    "项目经验": "Projects",
    "实习与项目经历": "Internships and Projects",
    **RESUME_ADDITIONAL_SECTIONS,
    "核心技能": "Skill",
}


def read_resume(filename: str, data: bytes) -> dict[str, str]:
    try:
        parsed = read_career_plan(filename, data)
    except ValueError as exc:
        raise ValueError(str(exc).replace("职业规划", "基本简历")) from exc
    return {"resume_filename": parsed["career_plan_filename"],
            "resume_text": parsed["career_plan_text"]}


def parse_resume_photo(value: str) -> tuple[bytes, int, int]:
    from docx.image.exceptions import InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError
    from docx.image.image import Image

    message = "请选择有效的 JPG 或 PNG 简历照片（最大 512 KB）"
    if not isinstance(value, str) or len(value) > 4 * ((MAX_RESUME_PHOTO_BYTES + 2) // 3) + 32:
        raise ValueError(message)
    header, _, encoded = value.partition(",")
    if header not in ("data:image/jpeg;base64", "data:image/png;base64"):
        raise ValueError(message)
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > MAX_RESUME_PHOTO_BYTES:
            raise ValueError(message)
        image = Image.from_blob(data)
        if header != f"data:{image.content_type};base64" or not (0 < image.px_width <= 4096 and 0 < image.px_height <= 4096):
            raise ValueError(message)
    except (ValueError, StructError, InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError) as exc:
        raise ValueError(message) from exc
    return data, image.px_width, image.px_height


def optimize_resume(profile: dict[str, str], role: str, jd_text: str,
                    llm: LLMClient) -> dict[str, Any]:
    resume_text = profile.get("resume_text", "").strip()
    role = role.strip()
    jd_text = jd_text.strip()
    if not resume_text:
        raise ValueError("请先在个人信息中上传基本简历")
    if (not role or len(role) > 150 or any(char in role for char in "\r\n\x00")
            or not jd_text or len(jd_text) > 50000):
        raise ValueError("请填写目标岗位和不超过 50000 字的岗位描述")
    error = ""
    for attempt in range(2):
        answer = llm.complete_json(
            build_resume_optimization_prompt(resume_text, role, jd_text, error),
            trace_name="optimize-resume",
        )
        try:
            return _validated_result(profile, role, resume_text, answer)
        except ModelError as exc:
            if attempt:
                raise
            error = str(exc)
    raise ModelError("简历优化结果格式错误")


def _validated_result(profile: dict[str, str], role: str, resume_text: str,
                      answer: dict[str, Any]) -> dict[str, Any]:
    raw_sections = answer.get("sections") if isinstance(answer, dict) else None
    if not isinstance(raw_sections, dict):
        raise ModelError("简历优化结果格式错误")

    education_items = _section_items(raw_sections.get("education", []), "教育背景")
    education = _fit_resume_bullets(_validated_bullets(education_items, "教育背景", resume_text), 4,
                                   preserve_heading=True)
    experience_items = _section_items(raw_sections.get("projects", []), "项目经历")[:RESUME_EXPERIENCE_LIMIT]
    experience = _fit_resume_bullets(_validated_bullets(experience_items, "项目经历", resume_text), 12,
                                    preserve_heading=True)
    kinds = [item.get("kind", "project") for item in experience_items[:len(experience)]]
    if any(kind not in ("internship", "project") for kind in kinds):
        raise ModelError("经历 kind 必须为 internship 或 project")
    experience_title = "项目经验"
    if "internship" in kinds:
        experience_title = "实习与项目经历" if "project" in kinds else "实习经历"
    sections = [_entry_section(experience_title, experience), _entry_section("教育背景", education)]

    additional = raw_sections.get("additional", {"title": "自我评价", "items": raw_sections.get("summary", [])})
    if additional is not None:
        title = additional.get("title") if isinstance(additional, dict) else None
        if not isinstance(title, str) or title not in RESUME_ADDITIONAL_SECTIONS:
            raise ModelError("附加模块必须选择一个有效标题")
        items = _section_items(additional.get("items"), title)
        if title == "核心技能":
            items = items[:RESUME_SKILL_LIMIT]
        bullets = _validated_bullets(items, title, resume_text)
        if title == "核心技能" and any(len(bullet) > RESUME_SKILL_CHAR_LIMIT for bullet in bullets):
            raise ModelError(f"核心技能每条不得超过 {RESUME_SKILL_CHAR_LIMIT} 个字符")
        if bullets:
            used_lines = sum(bullet.count("\n") + 1 for bullet in education + experience)
            fitted = _fit_resume_bullets(bullets, RESUME_BODY_LINE_BUDGET - used_lines,
                                         preserve_text=title == "核心技能")
            sections.insert(0, {"title": title, "bullets": fitted})

    if not any(group["bullets"] for group in sections):
        raise ModelError("模型没有生成可用的简历内容")
    basic_fields = ("name", "phone", "email", "political_status", *RESUME_PROFILE_FIELDS)
    result = {key: profile.get(key, "") for key in basic_fields}
    result.update(role=role, sections=sections)
    result["filename"] = f"{re.sub(r'[/\\\\:*?\"<>|]', '_', role)[:60]}-优化简历.docx"
    result["docx_base64"] = base64.b64encode(_render_docx(result)).decode("ascii")
    return result


def _section_items(raw_items: Any, title: str) -> list[Any]:
    if isinstance(raw_items, dict):
        if {"text", "source"} <= raw_items.keys():
            raw_items = [raw_items]
        else:
            raw_items = raw_items.get("bullets", raw_items.get("items"))
    if not isinstance(raw_items, list) or len(raw_items) > 30:
        raise ModelError(f"{title}格式错误")
    items = []
    for item in raw_items:
        if isinstance(item, dict) and not {"text", "source"} <= item.keys():
            nested = item.get("bullets", item.get("items"))
            if isinstance(nested, list):
                items.extend(nested)
                continue
        items.append(item)
    return items


def _split_entry_heading(line: str) -> list[str]:
    fields = [field.strip() for field in re.split(r"[｜|]", line)]
    return fields if len(fields) == 3 and all(fields) else []


def _entry_section(title: str, bullets: list[str]) -> dict[str, Any]:
    entries = []
    for bullet in bullets:
        first, _, rest = bullet.partition("\n")
        heading = _split_entry_heading(first)
        if not heading:
            entries.append({"heading": [], "details": [{"label": "", "text": bullet}]})
            continue
        if title != "教育背景":
            name, period, role = heading
            heading = [name, role, period]
        details = []
        for line in rest.splitlines():
            label, _, text = line.replace(":", "：", 1).partition("：")
            if label in {"个人职责", "项目业绩"} and text.strip():
                details.append({"label": label, "text": text.strip()})
            else:
                details.append({"label": "", "text": text.strip() if label == "项目描述" else line})
        entries.append({"heading": heading, "details": details})
    section = {"title": title, "bullets": bullets}
    if any(entry["heading"] for entry in entries):
        section["entries"] = entries
    return section


def _fit_resume_bullets(bullets: list[str], line_budget: int, *, preserve_text: bool = False,
                        preserve_heading: bool = False) -> list[str]:
    fitted = []
    for bullet in bullets:
        # Leave room for wide CJK characters and punctuation in both renderers.
        lines = []
        for line in bullet.splitlines():
            lines.extend(wrap(" ".join(line.split()), width=35, break_on_hyphens=False))
        if len(lines) > line_budget and fitted:
            break
        has_heading = preserve_heading and _split_entry_heading(bullet.partition("\n")[0])
        fitted.append(bullet if preserve_text or has_heading else "\n".join(lines))
        line_budget -= len(lines)
        if line_budget <= 0:
            break
    return fitted


def _validated_bullets(items: list[Any], title: str, resume_text: str) -> list[str]:
    bullets = []
    for item in items:
        if not isinstance(item, dict):
            raise ModelError(f"{title}格式错误")
        text = item.get("text")
        source = item.get("source")
        if not isinstance(text, str) or not isinstance(source, str):
            raise ModelError(f"{title}缺少原文依据")
        text, source = text.strip(), source.strip()
        if (not text or len(text) > 500 or not source or len(source) > 1000
                or source not in resume_text):
            raise ModelError(f"{title}的内容或原文依据无效")
        if set(NUMBER_PATTERN.findall(text)) - set(NUMBER_PATTERN.findall(source)):
            raise ModelError(f"{title}出现基本简历未支持的数字")
        if any(term.casefold() in text.casefold() and term.casefold() not in resume_text.casefold()
               for term in SENSITIVE_CREDENTIAL_TERMS):
            raise ModelError(f"{title}出现基本简历未支持的资历")
        bullets.append(text)
    return bullets


def _render_docx(result: dict[str, Any]) -> bytes:
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Inches, Pt, RGBColor
    except ImportError as exc:
        raise RuntimeError("请安装简历导出依赖：pip install -e '.[apply]'") from exc

    green = RGBColor(16, 185, 129)
    dark = RGBColor(32, 41, 56)
    muted = RGBColor(105, 114, 128)
    document = Document()
    section = document.sections[0]
    section.page_width = Pt(595.3)
    section.page_height = Pt(841.9)
    narrow_margin = Inches(0.5)
    section.top_margin = narrow_margin
    section.bottom_margin = narrow_margin
    section.left_margin = narrow_margin
    section.right_margin = narrow_margin
    normal = document.styles["Normal"]
    normal.font.name = "PingFang SC"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "PingFang SC")
    normal.font.size = Pt(RESUME_TEXT_SIZE_PT)
    normal.font.color.rgb = dark
    normal.paragraph_format.space_after = Pt(3)
    normal.paragraph_format.line_spacing = Pt(RESUME_TEXT_SIZE_PT * RESUME_LINE_SPACING)

    banner = document.add_paragraph()
    banner.paragraph_format.space_after = Pt(14)
    banner.paragraph_format.line_spacing = Pt(14)
    tabs = banner.paragraph_format.tab_stops
    tabs.add_tab_stop(Pt(261.65), WD_TAB_ALIGNMENT.CENTER, WD_TAB_LEADER.LINES)
    tabs.add_tab_stop(Pt(518), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.LINES)
    banner.add_run("\t").font.color.rgb = RGBColor(208, 216, 228)
    banner_run = banner.add_run(" Personal Resume ")
    banner.add_run("\t").font.color.rgb = RGBColor(208, 216, 228)
    banner_run.font.name = "Arial"
    banner_run.font.size = Pt(9)
    banner_run.font.color.rgb = muted
    tracking = OxmlElement("w:spacing")
    tracking.set(qn("w:val"), "34")
    banner_run._r.get_or_add_rPr().append(tracking)
    ppr = banner._p.get_or_add_pPr()
    background = OxmlElement("w:shd")
    background.set(qn("w:fill"), "F4F5F6")
    ppr.append(background)
    borders = OxmlElement("w:pBdr")
    top = OxmlElement("w:top")
    for key, value in (("val", "single"), ("sz", "20"), ("color", "10B981")):
        top.set(qn(f"w:{key}"), value)
    borders.append(top)
    ppr.append(borders)

    def add_section_heading(title: str) -> None:
        heading = document.add_paragraph()
        heading.paragraph_format.space_before = Pt(6)
        heading.paragraph_format.space_after = Pt(3)
        heading.paragraph_format.keep_with_next = True
        label = heading.add_run(f" {title} ")
        label.bold = True
        label.font.size = Pt(RESUME_TEXT_SIZE_PT)
        label.font.color.rgb = RGBColor(255, 255, 255)
        shade = OxmlElement("w:shd")
        shade.set(qn("w:fill"), "10B981")
        label._r.get_or_add_rPr().append(shade)
        english = heading.add_run("  " + SECTION_ENGLISH[title])
        english.italic = True
        english.font.name = "Arial"
        english.font.size = Pt(9)
        english.font.color.rgb = green
        heading_borders = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        for key, value in (("val", "single"), ("sz", "4"), ("color", "C8EEDF")):
            bottom.set(qn(f"w:{key}"), value)
        heading_borders.append(bottom)
        heading._p.get_or_add_pPr().append(heading_borders)

    def add_layout_row(widths: tuple[float, ...]):
        table = document.add_table(rows=1, cols=len(widths))
        table.autofit = False
        for column, width_pt in zip(table.columns, widths):
            column.width = column.cells[0].width = Pt(width_pt)
        margins = OxmlElement("w:tblCellMar")
        for edge in ("top", "bottom", "left", "right"):
            margin = OxmlElement(f"w:{edge}")
            margin.set(qn("w:w"), "0")
            margin.set(qn("w:type"), "dxa")
            margins.append(margin)
        table._tbl.tblPr.append(margins)
        return table.rows[0].cells

    details = document
    if result.get("resume_photo"):
        data, width, height = parse_resume_photo(result["resume_photo"])
        details, photo = add_layout_row((439.3, 84))
        name = details.paragraphs[0]
        photo_line = photo.paragraphs[0]
        photo_line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        photo_line.paragraph_format.line_spacing = 1.0
        photo_line.paragraph_format.space_after = Pt(0)
        scale = min(62 / width, 90 / height)
        photo_line.add_run().add_picture(BytesIO(data), width=Pt(width * scale), height=Pt(height * scale))
    else:
        name = details.add_paragraph()
    name.paragraph_format.space_after = Pt(4)
    name.paragraph_format.line_spacing = Pt(30)
    name_run = name.add_run(f"{result['name']}的简历" if result["name"] else "个人简历")
    name_run.bold = True
    name_run.font.size = Pt(24)
    name_run.font.color.rgb = green

    basic_rows = (
        ("    ", True, [("电话：", result["phone"]), ("邮箱：", result["email"])]),
        ("", True, [("求职方向：", result["role"])]),
        (" | ", False, [("求职状态：", result.get("resume_status")),
                         ("政治面貌：", result.get("political_status")), ("", result.get("resume_website"))]),
    )
    for separator, bold, fields in basic_rows:
        fields = [(label, value) for label, value in fields if value]
        if not fields:
            continue
        line = details.add_paragraph()
        for index, (label, value) in enumerate(fields):
            line.add_run(f"{separator if index else ''}{label}").font.color.rgb = muted
            value_run = line.add_run(value)
            value_run.bold = bold
            value_run.font.color.rgb = dark if bold else muted

    def add_detail(text: str, *, bullet: bool = False, label: str = "") -> None:
        item = document.add_paragraph()
        if bullet:
            item.paragraph_format.left_indent = Pt(15)
            item.paragraph_format.first_line_indent = Pt(-11)
            item.paragraph_format.tab_stops.add_tab_stop(Pt(15))
            item.add_run("•\t")
        if label:
            item.add_run(f"{label}：").bold = True
        item.add_run(text)

    for group in result["sections"]:
        add_section_heading(group["title"])
        if "entries" not in group:
            for bullet in group["bullets"]:
                add_detail(bullet, bullet=True)
            continue
        for entry in group["entries"]:
            if entry["heading"]:
                for index, (cell, text) in enumerate(zip(add_layout_row((210, 175, 138.3)), entry["heading"])):
                    line = cell.paragraphs[0]
                    line.paragraph_format.space_before = Pt(3)
                    line.paragraph_format.keep_with_next = bool(entry["details"])
                    if index == 2:
                        line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                    line.add_run(text).bold = index == 0
            for detail in entry["details"]:
                add_detail(detail["text"], bullet=not entry["heading"] or bool(detail["label"]),
                           label=detail["label"])
    output = BytesIO()
    document.save(output)
    return output.getvalue()
