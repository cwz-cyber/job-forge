"""辽宁交投个人简历页签与 EasyUI 控件。"""
from __future__ import annotations

import re

from .application_wait import wait_for_user
from .resume import parse_resume_photo
from .resume_fields import education_rows, resume_values
from .resume_form import action, fill_save
from .web_controls import controls


_TABS = ("基本情况", "学习经历", "家庭主要成员及社会关系", "工作经历", "专业技能")
_EDITABLE = "textarea:visible,select:visible:not(.pagination-page-list),input:visible:not([type=button],[type=submit],[type=reset],[type=checkbox],[type=file],.pagination-num)"
_ROWS = ".datagrid-view2 .datagrid-body tr:visible,table:has(thead) tbody tr:visible"
_EASYUI = r"""({place, graduation}) => {
    const $ = window.jQuery;
    if (!$ || !$.fn.combobox) return true;
    const norm = s => String(s || '').replace(/[\s*＊：:]/g,'');
    for (const cell of document.querySelectorAll('td,th')) {
        if (!cell.getClientRects().length || !cell.nextElementSibling) continue;
        const title = norm(cell.innerText);
        const next = cell.nextElementSibling;
        if (title === '籍贯' && place) {
            const boxes = [...next.querySelectorAll('.combobox-f')];
            if (boxes.length !== 2) continue;
            let rest = norm(place);
            for (const el of boxes) {
                const box = $(el), opts = box.combobox('options');
                if (opts.disabled || opts.readonly) break;
                const rows = box.combobox('getData');
                if (!rows.length) return false;
                const matches = rows.filter(r => {
                    const name = norm(r[opts.textField]).replace(/[省市]$/,'');
                    return name && rest.startsWith(name);
                });
                if (matches.length !== 1) break;
                const row = matches[0], value = row[opts.valueField];
                const old = box.combobox('getValue');
                if (old && String(old) !== String(value)) break;
                if (!old) box.combobox('select', value);
                const name = norm(row[opts.textField]).replace(/[省市]$/,'');
                rest = rest.slice(name.length).replace(/^[省市、,，/-]+/,'');
            }
        }
        if (title === '毕业时间' && /^\d{4}-\d{2}-\d{2}$/.test(graduation)) {
            const box = $(next).find('.datebox-f');
            if (box.length === 1 && !box.datebox('getValue') && !box.datebox('options').disabled
                && !box.datebox('options').readonly) box.datebox('setValue', graduation);
        }
    }
    return true;
}"""


def _photo(frame, photo):
    if not photo.startswith("data:image/jpeg;base64,"):
        return
    field = frame.locator('input[type=file]')
    if field.count() != 1 or not field.evaluate(r"""el => {
        const box = el.closest('td,.photo,.portrait,.avatar');
        if (!box || el.disabled || el.files.length || !box.getClientRects().length) return false;
        if (el.form?.getAttribute('action') && new URL(el.form.action).origin !== self.origin) return false;
        const image = box.querySelector('img');
        const empty = !image || !image.getAttribute('src') || /placeholder|default|no[-_]?photo/i.test(image.src);
        return empty && /一寸照片|免冠照|证件照/.test(box.innerText + (image?.alt || ''));
    }"""):
        return
    data, _, _ = parse_resume_photo(photo)
    if len(data) <= 500 * 1024:
        field.set_input_files({"name": "photo.jpg", "mimeType": "image/jpeg", "buffer": data}, timeout=4000)


def _basic(page, frame, contact, values, photo):
    _photo(frame, photo)
    for _ in range(8):
        if frame.evaluate(_EASYUI, {"place": contact.get("native_place"), "graduation": values.get("graduation")}):
            break
        page.wait_for_timeout(150)


def _tab(frames, title):
    pattern = re.compile(title + r"(?:[（(].*?[）)])?")
    matches = [item for frame in frames for item in controls(frame)
               if not item.disabled and pattern.fullmatch(item.title)]
    if len(matches) == 1:
        return matches[0]


def _wait(page, task, read):
    for _ in range(25):
        task.check_cancelled()
        result = read()
        if result:
            return result
        page.wait_for_timeout(200)


def _record_editor(frames):
    for frame in reversed(frames):
        if frame.locator(_EDITABLE).count():
            return frame


def _education(page, task, frames, frame, contact, agent):
    records = education_rows(contact)
    if not records and not frame.locator(_ROWS).count():
        wait_for_user(task, page, "resume_save", "请在辽宁交投“个人简历 → 学习经历”点击“新增”，填写最近的学习经历并保存，返回列表查看新增记录。",
                      lambda: frame in frames() and frame.locator(_ROWS).count() > 0)
        return
    for row in records:
        rows = frame.locator(_ROWS).all_inner_texts()
        school, major = row["school"], row["major"]
        if not school or not major:
            task.pause(f"本地资料缺少{row['education_level']}阶段的学校或专业。请在“学习经历”中补齐并保存全部学历记录，核对后点“已核对简历，继续自动投递”。", step="resume_save")
            return
        existing = [text for text in rows if school in text and major in text]
        if existing:
            if any(row["education_level"] in text for text in existing):
                continue
            task.pause(f"“学习经历”中已有同校同专业记录。请核对{row['education_level']}阶段的学历及起止日期，确认所有记录都已保存后点“已核对简历，继续自动投递”。", step="resume_save")
            return
        add = action(frame, re.compile(r"^\s*(?:新增|增加|添加)(?:学习经历|教育经历|记录)?\s*$"))
        if add:
            task.check_cancelled()
            add.click(timeout=4000)
        editor = _wait(page, task, lambda: _record_editor(list(frames())))
        if not editor:
            wait_for_user(task, page, "resume_section",
                          f"请在“个人简历 → 学习经历”打开{row['education_level']}阶段的新增编辑框，系统将填写并保存。已有记录请勿重复新增。",
                          lambda: _record_editor(list(frames())) is not None)
            editor = _record_editor(list(frames()))
            if not editor:
                return
        fill_save(page, editor, task, "学习经历", {}, row, agent=agent)
        if not _wait(page, task, lambda: any(school in s and major in s for s in frame.locator(_ROWS).all_inner_texts())):
            wait_for_user(task, page, "resume_save",
                          f"请在“学习经历”列表核对{row['education_level']}阶段的学校和专业，若未保存请保存并返回列表。请勿重复新增。",
                          lambda: frame in frames() and any(school in s and major in s for s in frame.locator(_ROWS).all_inner_texts()))


def complete(page, task, contact, role, frames, open_menu, photo="", *, agent=None):
    task.check_cancelled()
    if not any(open_menu(frame, "个人简历") for frame in list(frames())):
        return False
    values = resume_values(contact, role)

    def current():
        if previous is not None and previous.is_visible():
            return None
        for frame in reversed(list(frames())):
            if (frame.locator(_EDITABLE).count() or
                    frame.locator(".datagrid-view2:visible,table:visible:has(thead)").count()):
                return frame

    for title in _TABS:
        tab = _wait(page, task, lambda: _tab(list(frames()), title))
        if tab is None:
            if title == "基本情况":
                wait_for_user(task, page, "resume_section", "请在辽宁交投左侧点击“个人简历”，打开“基本情况”页签。",
                              lambda: _tab(list(frames()), title) is not None)
                tab = _tab(list(frames()), title)
                if not tab:
                    raise ValueError("仍未识别到基本情况，未投递")
            else:
                continue
        previous = None
        if not tab.active:
            if agent and not agent.delegate(page, "resume_tab", f"切换至“{title}”，核对并填写该页资料"):
                raise ValueError("站内简历已变化，未切换页签")
            current_tab = _tab(list(frames()), title)
            if current_tab != tab:
                raise ValueError("简历页签已变化，已停止填写")
            task.check_cancelled()
            if title != "基本情况":
                prior_frame = current()
                if prior_frame:
                    prior = prior_frame.locator(_EDITABLE + ",.datagrid-view2:visible,table:visible:has(thead)")
                    if prior.count():
                        previous = prior.first.element_handle(timeout=1000)
            current_tab.node.click(timeout=4000)
            page.wait_for_timeout(350)
        frame = _wait(page, task, current)
        if not frame:
            wait_for_user(task, page, "resume_section", f"请在“个人简历”中点击“{title}”，让该页的编辑框或记录列表显示出来。", current)
            frame = current()
            if not frame:
                raise ValueError(f"仍未识别到“{title}”，未投递")
        if frame.locator(".datagrid-mask:visible,.datagrid-mask-msg:visible").count():
            if not _wait(page, task, lambda: not frame.locator(".datagrid-mask:visible,.datagrid-mask-msg:visible").count()):
                wait_for_user(task, page, "resume_section", f"“{title}”仍在加载。请保持此页签打开，等待加载提示消失。",
                              lambda: current() == frame and not frame.locator(".datagrid-mask:visible,.datagrid-mask-msg:visible").count())
        if title == "基本情况":
            fill_save(page, frame, task, title, contact, values, agent=agent, prepare=lambda: _basic(page, frame, contact, values, photo))
        elif title == "学习经历":
            _education(page, task, frames, frame, contact, agent)
        elif not frame.locator(_ROWS).count():
            key = {"工作经历": "employment", "专业技能": "skills"}.get(title)
            data = {key: values[key]} if key in values else {}
            if not frame.locator(_EDITABLE).count() and (data or not key):
                add = action(frame, re.compile(r"^\s*(?:新增|增加|添加)(?:家庭成员|工作经历|专业技能|记录)?\s*$"))
                if add:
                    task.check_cancelled()
                    add.click(timeout=4000)
                    frame = _wait(page, task, lambda: _record_editor(list(frames())))
            if frame and frame.locator(_EDITABLE).count():
                fill_save(page, frame, task, title, {}, data, agent=agent)
            elif data or not key:
                wait_for_user(task, page, "resume_save", f"请在“个人简历 → {title}”中补充真实资料，点击“保存”并返回该页签的记录列表。",
                              lambda: any(scope.locator(_ROWS).count() for scope in frames()))
    task.check_cancelled()
    task.set_step("fill_form", "已检查站内简历，正在返回在线报名核对原岗位")
    any(open_menu(frame, "在线报名") for frame in list(frames()))
    return True
