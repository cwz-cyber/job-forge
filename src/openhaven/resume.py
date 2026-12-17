from __future__ import annotations

import base64
import re
from io import BytesIO
from itertools import zip_longest
from struct import error as StructError
from typing import Any
from unicodedata import east_asian_width

from .career_plan import read_career_plan
from .candidate_info import MAX_RESUME_PHOTO_BYTES, RESUME_PROFILE_FIELDS
from .llm import LLMClient, ModelError, ModelResponseError
from .policy import NUMBER_PATTERN, SENSITIVE_CREDENTIAL_TERMS
from .prompt_config import (RESUME_ADDITIONAL_SECTIONS, RESUME_EXPERIENCE_LIMIT, RESUME_EXPERIENCE_SOURCE_LIMIT,
                            RESUME_SKILL_CHAR_LIMIT, RESUME_SKILL_LIMIT, RESUME_SOURCE_CHAR_LIMIT)
from .prompts import build_resume_optimization_prompt
from .resume_keywords import keyword_pattern, keyword_runs


RESUME_BODY_LINE_BUDGET = 36
RESUME_EXPERIENCE_LINE_BUDGET = 30
RESUME_LAYOUT_VERSION = 4
RESUME_PAGE_MARGIN_PT = 30
RESUME_TEXT_SIZE_PT = 11
RESUME_LINE_SPACING = 1.3
EXPERIENCE_TITLES = {"项目经验", "项目经历", "实习经历", "实习与项目经历"}
PROJECT_DETAIL_LABELS = ("项目描述", "个人职责", "项目业绩")
PROJECT_DETAIL_PLACEHOLDERS = {
    "无", "暂无", "无数据", "暂无数据", "无业绩", "暂无业绩", "暂无相关成果", "待补充",
    "未提供", "未填写", "未披露", "未说明", "不详", "不适用", "na", "tbd",
}
EXPERIENCE_DETAIL = re.compile(r"^(?:[•●-]\s*)?(项目描述|个人职责|项目业绩)\s*[：:]\s*(.*)$")
EXPERIENCE_PERIOD = re.compile(r"^(?:19|20)\d{2}(?=$|[.年/\s—–-])")
EDUCATION_AWARD_TERMS = ("特等奖", "金奖", "银奖", "铜奖", "国家级", "省级")

SECTION_ENGLISH = {
    "教育背景": "Education",
    "实习经历": "Internships",
    "项目经验": "Projects",
    "项目经历": "Projects",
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
                    llm: LLMClient, *, task_id: str = "",
                    requirements: tuple[str, ...] = (), rebuild_context: dict[str, Any] | None = None) -> dict[str, Any]:
    resume_text = profile.get("resume_text", "").strip()
    role = role.strip()
    jd_text = jd_text.strip()
    if not resume_text:
        raise ValueError("请先在个人信息中上传基本简历")
    if (not role or len(role) > 150 or any(char in role for char in "\r\n\x00")
            or not jd_text or len(jd_text) > 50000):
        raise ValueError("请填写目标岗位和不超过 50000 字的岗位描述")
    rebuilding = rebuild_context is not None
    trace_metadata = {"task_type": "resume_quality_rebuild" if rebuilding else "resume_optimization"}
    if task_id:
        trace_metadata["task_id"] = task_id
    error = ""
    for attempt in range(2):
        try:
            answer = llm.complete_json(
                build_resume_optimization_prompt(resume_text, role, jd_text, error, requirements=requirements,
                                                 rebuild_context=rebuild_context),
                trace_metadata=trace_metadata,
                trace_name="rebuild-resume" if rebuilding else "optimize-resume",
            )
        except ModelResponseError as exc:
            if attempt:
                raise
            error = str(exc)
            continue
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

    education_items = _section_items(raw_sections.get("education", []), "教育背景")[:3]
    education, education_lines = _education_bullets(education_items, resume_text)
    experience_items = _section_items(raw_sections.get("projects", []), "项目经历")
    experience = _validated_bullets(experience_items, "项目经历", resume_text)
    experience_indexes, experience_lines = _fit_resume_bullets(
        experience, min(RESUME_EXPERIENCE_LINE_BUDGET, RESUME_BODY_LINE_BUDGET - education_lines - 3),
        heading_widths=(36, 30, 24), experience=True, limit=RESUME_EXPERIENCE_LIMIT)
    kinds = [experience_items[index].get("kind", "project") for index in experience_indexes]
    if any(kind not in ("internship", "project") for kind in kinds):
        raise ModelError("经历 kind 必须为 internship 或 project")
    experience_title = "项目经验"
    if "internship" in kinds:
        experience_title = "实习与项目经历" if "project" in kinds else "实习经历"
    experience_section = _entry_section(experience_title, [experience[index] for index in experience_indexes], kinds=kinds)
    issues = project_detail_issues([experience_section])
    if issues:
        raise ModelError("；".join(issues) + "。请选择原简历中三项都有依据的项目")
    sections = [experience_section, _entry_section("教育背景", education)]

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
            remaining = RESUME_BODY_LINE_BUDGET - education_lines - experience_lines
            indexes, _ = _fit_resume_bullets(bullets, min(11, remaining))
            if indexes:
                sections.insert(0, {"title": title, "bullets": [bullets[index] for index in indexes]})

    if not any(group["bullets"] for group in sections):
        raise ModelError("模型没有生成可用的简历内容")
    basic_fields = ("name", "phone", "email", "political_status", *RESUME_PROFILE_FIELDS)
    result = {key: profile.get(key, "") for key in basic_fields}
    result.update(role=role, sections=sections)
    return with_resume_docx(result)


def optimized_resume_filename(resume: dict[str, Any], suffix: str = ".docx") -> str:
    def safe_part(value: str, max_bytes: int) -> str:
        cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', "_", value).strip(". ")
        return cleaned.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore").rstrip(". ")

    name = safe_part(resume.get("name") or "", 80) or "简历"
    role = safe_part(resume.get("role") or "", 240 - len(name.encode("utf-8"))) or "岗位"
    return f"{name}-{role}{suffix}"


def with_resume_docx(resume: dict[str, Any]) -> dict[str, Any]:
    return {**resume, "filename": optimized_resume_filename(resume), "layout_version": RESUME_LAYOUT_VERSION,
            "docx_base64": base64.b64encode(_render_docx(resume)).decode("ascii")}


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
    return fields if len(fields) == 3 and any(fields) else []


def _education_bullets(items: list[Any], resume_text: str) -> tuple[list[str], int]:
    entries = [bullet.splitlines() for bullet in _validated_bullets(items, "教育背景", resume_text)]
    for lines, item in zip(entries, items):
        highlights = _section_items(item.get("highlights", []), "教育亮点")[:2]
        lines.extend(" ".join(text.splitlines()) for text in _validated_bullets(highlights, "教育亮点", resume_text))

    headings = [lines[0] for lines in entries]
    indexes, used_lines = _fit_resume_bullets(headings, 9, heading_widths=(36, 30, 24))
    fitted = [headings[index] for index in indexes]
    notes = [entries[index][1:] for index in indexes]
    for highlights in zip_longest(*notes, fillvalue=""):
        for index, text in enumerate(highlights):
            text = re.sub(r"^\s*(?:[•●]\s*|-\s+)", "", text).strip()
            if not text:
                continue
            fit, lines = _fit_resume_bullets([text], 9 - used_lines)
            if fit:
                fitted[index] += "\n" + text
                used_lines += lines
    return fitted, used_lines


def _experience_heading(line: str, has_details: bool) -> list[str]:
    line = re.sub(r"^(?:[•●-]\s*)?(?:项目名称\s*[：:]\s*)?", "", line).strip()
    if not line or EXPERIENCE_DETAIL.match(line):
        return []
    fields = [field.strip() for field in re.split(r"[｜|]", line)]
    if len(fields) == 3 and fields[0]:
        name, period, role = fields
        return [name, role, period]
    if len(fields) == 2 and fields[0]:
        name, value = fields
        return [name, "", value] if EXPERIENCE_PERIOD.match(value) else [name, value, ""]
    if len(fields) == 1 and has_details and not re.search(r"[。！？；]", line):
        return [line, "", ""]
    return []


def _experience_entry(bullet: str, kind: str) -> dict[str, Any]:
    lines = [line.strip() for line in bullet.splitlines() if line.strip()]
    heading = _experience_heading(lines[0], len(lines) > 1) if lines else []
    details = []
    for line in lines[1:] if heading else lines:
        match = EXPERIENCE_DETAIL.match(line)
        if match:
            label, text = match.groups()
            details.append({"label": label, "text": text})
        elif details:
            details[-1]["text"] = "\n".join(part for part in (details[-1]["text"], line) if part)
        else:
            details.append({"label": "", "text": line})
    return {"kind": kind, "heading": heading, "details": [detail for detail in details if detail["text"]]}


def _entry_section(title: str, bullets: list[str], *, kinds: list[str] | None = None) -> dict[str, Any]:
    if title in EXPERIENCE_TITLES:
        default_kind = "internship" if title == "实习经历" else "project"
        entries = [_experience_entry(bullet, kinds[index] if kinds is not None else default_kind)
                   for index, bullet in enumerate(bullets)]
        return {"title": title, "bullets": bullets, "entries": entries}
    entries = []
    for bullet in bullets:
        lines = [line.strip() for line in bullet.splitlines() if line.strip()]
        if not lines:
            continue
        heading = _split_entry_heading(lines[0])
        notes = [re.sub(r"^(?:[•●]\s*|-\s+)", "", line) for line in (lines[1:] if heading else lines)]
        entries.append({"heading": heading, "details": [{"label": "", "text": note} for note in notes if note]})
    return {"title": title, "bullets": bullets, "entries": entries}


def experience_kind(section: dict[str, Any], index: int) -> str:
    entries = section.get("entries", [])
    if index < len(entries) and entries[index].get("kind"):
        return entries[index]["kind"]
    return "internship" if section["title"] == "实习经历" else "project"


def missing_project_details(entry: dict[str, Any]) -> tuple[str, ...]:
    if entry.get("kind") == "internship":
        return ()
    present = set()
    for detail in entry["details"]:
        text = "".join(char for char in detail["text"] if char.isalnum()).casefold()
        if text and text not in PROJECT_DETAIL_PLACEHOLDERS:
            present.add(detail["label"])
    return tuple(label for label in PROJECT_DETAIL_LABELS if label not in present)


def project_detail_issues(sections: list[dict[str, Any]]) -> list[str]:
    issues = []
    for section in sections:
        if section["title"] not in EXPERIENCE_TITLES:
            continue
        entries = section.get("entries") or _entry_section(section["title"], section.get("bullets", []))["entries"]
        for index, entry in enumerate(entries):
            missing = missing_project_details({**entry, "kind": experience_kind(section, index)})
            if missing:
                heading = entry["heading"]
                name = heading[0] if heading else f"第 {index + 1} 项项目经历"
                issues.append(f"“{name}”缺少{'、'.join(missing)}")
    return issues


def count_resume_experiences(resume: dict[str, Any]) -> int:
    return sum(len(section.get("bullets", section.get("entries", []))) for section in resume["sections"]
               if section["title"] in EXPERIENCE_TITLES)


def count_resume_skills(resume: dict[str, Any]) -> int:
    return sum(len(section.get("entries") or section.get("bullets", [])) for section in resume["sections"]
               if section["title"] == "核心技能")


def format_saved_resume_sections(resume: dict[str, Any], *, omit_incomplete_projects: bool = False) -> dict[str, Any]:
    sections = []
    remaining = RESUME_EXPERIENCE_LIMIT
    remaining_skills = RESUME_SKILL_LIMIT
    for section in resume["sections"]:
        title = section["title"]
        if title in EXPERIENCE_TITLES:
            if "bullets" in section:
                kinds = [experience_kind(section, index) for index in range(len(section["bullets"]))]
                section = _entry_section(title, section["bullets"], kinds=kinds)
            entries = section.get("entries", [])
            indexes = [index for index, entry in enumerate(entries) if not omit_incomplete_projects or
                       not missing_project_details({**entry, "kind": experience_kind(section, index)})][:remaining]
            section = {**section, "entries": [entries[index] for index in indexes]}
            if "bullets" in section:
                section["bullets"] = [section["bullets"][index] for index in indexes]
            remaining -= len(indexes)
        elif title == "教育背景" and "bullets" in section:
            section = _entry_section(title, section["bullets"])
        elif title == "核心技能":
            trimmed = {key: section[key][:remaining_skills] for key in ("bullets", "entries") if key in section}
            section = {**section, **trimmed}
            remaining_skills -= len(section.get("entries") or section.get("bullets", []))
        sections.append(section)
    return {**resume, "sections": sections}


def _fit_resume_bullets(bullets: list[str], line_budget: int, *,
                        heading_widths: tuple[int, ...] = (), experience: bool = False,
                        limit: int | None = None) -> tuple[list[int], int]:
    def line_count(text: str, width: int = 88) -> int:
        columns = sum(2 if east_asian_width(char) in {"W", "F", "A"} else 1 for char in text)
        return max(1, (columns + width - 1) // width)

    fitted = []
    used_lines = 0
    for index, bullet in enumerate(bullets):
        first, *details = bullet.splitlines()
        heading = []
        if heading_widths:
            heading = _experience_heading(first, bool(details)) if experience else _split_entry_heading(first)
        first_lines = max(line_count(field, width) for field, width in zip(heading, heading_widths)) \
            if heading else line_count(first)
        lines = first_lines + sum(line_count(line) for line in details)
        if used_lines + lines <= line_budget:
            fitted.append(index)
            used_lines += lines
            if len(fitted) == limit:
                break
    return fitted, used_lines


def _validated_bullets(items: list[Any], title: str, resume_text: str) -> list[str]:
    credential_terms = SENSITIVE_CREDENTIAL_TERMS
    if title == "教育亮点":
        credential_terms += EDUCATION_AWARD_TERMS
    bullets = []
    for item in items:
        if not isinstance(item, dict):
            raise ModelError(f"{title}格式错误")
        text = item.get("text")
        source = item.get("source")
        if isinstance(source, str):
            fragments = [source]
        elif title in EXPERIENCE_TITLES and isinstance(source, list) and 1 <= len(source) <= RESUME_EXPERIENCE_SOURCE_LIMIT:
            fragments = source
        else:
            raise ModelError(f"{title}缺少有效的原文依据")
        if not isinstance(text, str) or any(not isinstance(fragment, str) for fragment in fragments):
            raise ModelError(f"{title}缺少原文依据")
        text = text.strip()
        evidence = [fragment.strip() for fragment in fragments]
        if not text or len(text) > 500 or any(
            not fragment or len(fragment) > RESUME_SOURCE_CHAR_LIMIT or fragment not in resume_text
            for fragment in evidence
        ):
            raise ModelError(f"{title}的内容或原文依据无效")
        if set(NUMBER_PATTERN.findall(text)) - set(NUMBER_PATTERN.findall("\n".join(evidence))):
            raise ModelError(f"{title}出现基本简历未支持的数字")
        if any(term.casefold() in text.casefold() and term.casefold() not in resume_text.casefold()
               for term in credential_terms):
            raise ModelError(f"{title}出现基本简历未支持的资历")
        bullets.append(text)
    return bullets


def _render_docx(result: dict[str, Any]) -> bytes:
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT, WD_TAB_LEADER
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Pt, RGBColor
    except ImportError as exc:
        raise RuntimeError("请安装简历导出依赖：pip install -e '.[apply]'") from exc

    green = RGBColor(16, 185, 129)
    dark = RGBColor(32, 41, 56)
    muted = RGBColor(105, 114, 128)
    document = Document()
    section = document.sections[0]
    section.page_width = Pt(595.3)
    section.page_height = Pt(841.9)
    narrow_margin = Pt(RESUME_PAGE_MARGIN_PT)
    section.top_margin = narrow_margin
    section.bottom_margin = narrow_margin
    section.left_margin = narrow_margin
    section.right_margin = narrow_margin
    content_width = section.page_width.pt - 2 * narrow_margin.pt
    normal = document.styles["Normal"]
    normal.font.name = "PingFang SC"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "PingFang SC")
    normal.font.size = Pt(RESUME_TEXT_SIZE_PT)
    normal.font.color.rgb = dark
    normal.paragraph_format.space_after = Pt(2)
    normal.paragraph_format.line_spacing = Pt(RESUME_TEXT_SIZE_PT * RESUME_LINE_SPACING)

    banner = document.add_paragraph()
    banner.paragraph_format.space_after = Pt(10)
    banner.paragraph_format.line_spacing = Pt(14)
    tabs = banner.paragraph_format.tab_stops
    tabs.add_tab_stop(Pt(content_width / 2), WD_TAB_ALIGNMENT.CENTER, WD_TAB_LEADER.LINES)
    tabs.add_tab_stop(Pt(content_width - 5), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.LINES)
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
        heading.paragraph_format.space_after = Pt(2)
        heading.paragraph_format.line_spacing = Pt(15)
        heading.paragraph_format.keep_with_next = True
        label = heading.add_run(f" {title} ")
        label.bold = True
        label.font.size = Pt(12)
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
        scale = min(62 / width, 90 / height)
        photo_width = width * scale
        details, photo = add_layout_row((content_width - photo_width - 10, photo_width + 10))
        name = details.paragraphs[0]
        photo_line = photo.paragraphs[0]
        photo_line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        photo_line.paragraph_format.line_spacing = 1.0
        photo_line.paragraph_format.space_after = Pt(0)
        photo_line.add_run().add_picture(BytesIO(data), width=Pt(photo_width), height=Pt(height * scale))
    else:
        name = details.add_paragraph()
    name.paragraph_format.space_after = Pt(4)
    name.paragraph_format.line_spacing = Pt(25)
    name_run = name.add_run(f"{result['name']}的简历" if result.get("name") else "个人简历")
    name_run.bold = True
    name_run.font.size = Pt(20)
    name_run.font.color.rgb = green

    basic_rows = (
        (details, "    ", True, [("电话：", result.get("phone")), ("邮箱：", result.get("email"))]),
        (details, "", True, [("求职方向：", result["role"])]),
        (details, "    ", False, [("求职状态：", result.get("resume_status")),
                                   ("政治面貌：", result.get("political_status")), ("", result.get("resume_website"))]),
    )
    for container, separator, bold, fields in basic_rows:
        fields = [(label, value) for label, value in fields if value]
        if not fields:
            continue
        line = container.add_paragraph()
        for index, (label, value) in enumerate(fields):
            line.add_run(f"{separator if index else ''}{label}").font.color.rgb = muted
            value_run = line.add_run(value)
            value_run.bold = bold
            value_run.font.color.rgb = dark if bold else muted

    emphasis = keyword_pattern(result.get("matched_keywords", []))

    def add_keyword_runs(paragraph: Any, text: str) -> None:
        for fragment, bold in keyword_runs(text, emphasis):
            paragraph.add_run(fragment).bold = bold

    def add_detail(text: str, *, bullet: bool = False, label: str = "", bold_label: bool = True) -> None:
        item = document.add_paragraph()
        if bullet:
            item.paragraph_format.left_indent = Pt(15)
            item.paragraph_format.first_line_indent = Pt(-11)
            item.paragraph_format.tab_stops.add_tab_stop(Pt(15))
            item.add_run("•\t")
        if label:
            item.add_run(f"{label}：").bold = bold_label
        add_keyword_runs(item, text)

    for group in result["sections"]:
        if not (group.get("bullets") or group.get("entries")):
            continue
        add_section_heading(group["title"])
        if "entries" not in group:
            for bullet in group["bullets"]:
                add_detail(bullet, bullet=True)
            continue
        experience = group["title"] in EXPERIENCE_TITLES
        for entry in group["entries"]:
            if entry["heading"]:
                heading_cells = add_layout_row((210, 175, content_width - 210 - 175))
                for index, (cell, text) in enumerate(zip(heading_cells, entry["heading"])):
                    line = cell.paragraphs[0]
                    line.paragraph_format.space_before = Pt(6)
                    line.paragraph_format.keep_with_next = bool(entry["details"])
                    if index == 2:
                        line.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                    if index == 0:
                        line.add_run(text).bold = True
                    else:
                        add_keyword_runs(line, text)
            for detail in entry["details"]:
                add_detail(detail["text"], bullet=group["title"] == "教育背景" or detail["label"] in ("个人职责", "项目业绩")
                           or (not experience and not entry["heading"]),
                           label=detail["label"], bold_label=not experience)
    output = BytesIO()
    document.save(output)
    return output.getvalue()
