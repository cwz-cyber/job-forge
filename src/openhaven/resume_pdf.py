from __future__ import annotations

from contextlib import nullcontext
from html import escape
from pathlib import Path
from re import Pattern
from typing import Any

from .resume import EXPERIENCE_TITLES, RESUME_PAGE_MARGIN_PT, SECTION_ENGLISH
from .resume_keywords import keyword_pattern, keyword_runs


def _section_html(section: dict[str, Any], emphasis: Pattern[str] | None = None) -> str:
    title = section["title"]
    experience = title in EXPERIENCE_TITLES
    entries = section.get("entries")
    bullets = section.get("bullets", [])
    if not entries and not bullets:
        return ""
    css_class = "resume-section resume-experience" if experience else "resume-section"
    if title == "教育背景":
        css_class += " resume-education"

    def marked(text: str) -> str:
        return "".join(f"<strong>{escape(part)}</strong>" if bold else escape(part)
                       for part, bold in keyword_runs(text, emphasis))

    lines = [f'<section class="{css_class}">',
             f'<h4><span>{escape(title)}</span><em lang="en">{escape(SECTION_ENGLISH.get(title, ""))}</em></h4>']
    if entries:
        for entry in entries:
            lines.append('<article class="resume-entry">')
            if entry["heading"]:
                name, role, period = entry["heading"]
                lines.append(f'<div class="resume-entry-heading"><strong>{escape(name)}</strong>'
                             f'<span>{marked(role)}</span><span>{marked(period)}</span></div>')
            for detail in entry["details"]:
                label = f'{escape(detail["label"])}：' if detail["label"] else ""
                is_bullet = (title == "教育背景" or detail["label"] in ("个人职责", "项目业绩")
                             or (not experience and not entry["heading"]))
                bullet = ' class="resume-entry-bullet"' if is_bullet else ""
                lines.append(f'<p{bullet}>{label}{marked(detail["text"])}</p>')
            lines.append("</article>")
    else:
        lines.append("<ul>" + "".join(f"<li>{marked(bullet)}</li>" for bullet in bullets) + "</ul>")
    lines.append("</section>")
    return "".join(lines)


def _resume_html(resume: dict[str, Any]) -> str:
    css = Path(__file__).with_name("resume.css").read_text(encoding="utf-8")
    name = f'{resume["name"]}的简历' if resume.get("name") else "个人简历"
    contact = "".join(
        f"<span>{label}：<strong>{escape(resume[key])}</strong></span>"
        for key, label in (("phone", "电话"), ("email", "邮箱")) if resume.get(key)
    )
    contact_html = f'<p class="resume-contact">{contact}</p>' if contact else ""
    meta = "".join(
        f"<span>{label}{escape(resume[key])}</span>" for key, label in
        (("resume_status", "求职状态："), ("political_status", "政治面貌："), ("resume_website", ""))
        if resume.get(key)
    )
    meta_html = f'<p class="resume-meta">{meta}</p>' if meta else ""
    photo = resume.get("resume_photo") or ""
    photo_html = ""
    if photo.startswith(("data:image/png;base64,", "data:image/jpeg;base64,")):
        photo_html = f'<img class="resume-photo" src="{escape(photo)}" alt="简历照片">'
    emphasis = keyword_pattern(resume.get("matched_keywords", []))
    sections = "".join(_section_html(section, emphasis) for section in resume["sections"])
    return f"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<title>{escape(name)}</title>
<style>
{css}
@page {{ size: A4; margin: {RESUME_PAGE_MARGIN_PT}pt; }}
body {{ margin: 0; font-variant-ligatures: none; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
.resume-sheet {{ width: auto; min-height: 0; padding: 0; }}
.resume-section h4, .resume-entry-heading {{ break-after: avoid; }}
.resume-basics {{ break-inside: avoid; }}
.resume-entry p.resume-entry-bullet {{ display: list-item; position: static; margin-left: 15pt; padding-left: 0; }}
.resume-entry-bullet::before {{ content: none; }}
</style>
<article class="resume-sheet">
  <p class="resume-banner" lang="en">Personal Resume</p>
  <header class="resume-basics">
    <div class="resume-identity">
      <div class="resume-basic-details">
        <h3>{escape(name)}</h3>
        {contact_html}
        <p class="resume-direction">求职方向：<strong>{escape(resume["role"])}</strong></p>
        {meta_html}
      </div>
      {photo_html}
    </div>
  </header>
  {sections}
</article>
</html>"""


def render_resume_pdf(resume: dict[str, Any], *, playwright: Any | None = None) -> bytes:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise RuntimeError("生成 PDF 需要 Playwright 和 Google Chrome") from exc
    try:
        with (sync_playwright() if playwright is None else nullcontext(playwright)) as driver:
            browser = driver.chromium.launch(channel="chrome", headless=True, timeout=15000)
            try:
                page = browser.new_page(offline=True, java_script_enabled=False)
                page.set_content(_resume_html(resume), wait_until="load", timeout=15000)
                return page.pdf(prefer_css_page_size=True, print_background=True, tagged=True)
            finally:
                browser.close()
    except Error as exc:
        raise RuntimeError("无法生成简历 PDF，请确认本机的 Google Chrome 可以启动") from exc
