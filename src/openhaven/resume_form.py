"""站内简历编辑。只识别保存操作，投递仍由原来的岗位流程处理。"""
from __future__ import annotations

import re

from .application_wait import settled_fields, wait_for_user
from .form_autofill import INSPECT_FORM, fill_known_fields
from .resume_fields import education_rows, resume_values
from .web_controls import controls


_SAVE = re.compile(r"^\s*保存(?:简历|个人简历|基本信息|基本情况|并返回|修改)?\s*$")
_SAVED = re.compile(r"^\s*(?:个人简历|简历|基本信息|基本情况|数据|信息|记录)?(?:已保存|保存成功|新增成功|添加成功)[！!。\s]*$")
_FAILED = re.compile(r"保存失败|请(?:先)?(?:填写|选择|补充|上传|完善)|不能为空|格式错误|必填项")
_NOTICE = ".messager-body:visible,.layui-layer-content:visible,[role=alert]:visible,.el-message:visible"
_EDIT = re.compile(r"^\s*(?:(?:编辑|完善|创建|填写)(?:个人|在线)?简历|简历编辑|在线简历|个人简历|我的简历)\s*$")


def same_site_frames(page):
    origin = page.evaluate("self.origin")
    if not isinstance(origin, str) or not origin.startswith(("http://", "https://")):
        return
    for frame in page.frames:
        if (frame == page.main_frame or frame.frame_element().is_visible()) and frame.evaluate("self.origin") == origin:
            yield frame


def action(frame, name, *, allow_disabled=False):
    controls = frame.locator("button,a,[role=button],.l-btn").filter(visible=True, has_text=name)
    inputs = frame.locator("input[type=button]:visible,input[type=submit]:visible")
    matches = controls.all() + [el for el in inputs.all() if name.fullmatch(el.input_value())]
    if len(matches) != 1 or (not allow_disabled and not matches[0].is_enabled()):
        return None
    if matches[0].evaluate("""el => {
        const urls = [el.form?.getAttribute('action'), el.getAttribute('formaction'), el.getAttribute('href')];
        return urls.every(s => !s || /^javascript:void\\(0\\);?$/i.test(s) ||
            new URL(s,document.baseURI).origin === self.origin || s.startsWith('#'));
    }"""):
        return matches[0]


def missing_fields(items):
    visible = [i for i in items if i["visible"] and not i["disabled"] and
               i["type"] not in ("hidden", "button", "submit", "reset", "password")]
    missing = []
    for field in visible:
        kind = field["type"]
        if kind == "radio":
            group = [i for i in visible if i["type"] == kind and
                     (i["name"] == field["name"] if field["name"] else i["label"] == field["label"])]
            empty = not any(i["checked"] for i in group)
        elif kind == "checkbox":
            empty = not field["checked"]
        else:
            empty = not field["value"].strip()
        if field["invalid"] or (field["required"] and empty):
            label = re.sub(r"[\s*＊:：]", "", field["label"])
            if not label or len(label) > 36 or re.search(r"@|\d{7}", label):
                label = f"第{field['index'] + 1}项"
            if label not in missing:
                missing.append(label)
    return missing


def _save(page, task, button, origin):
    messages = []

    def dialog(d):
        if d.type == "confirm" and re.fullmatch(r"(?:是否|确定|确认)保存(?:简历|基本信息|修改)?[？?]?", d.message.strip()):
            d.accept()
        else:
            if d.type == "alert":
                messages.append(d.message.strip())
            d.dismiss()

    def notices():
        for scope in same_site_frames(page):
            for node in scope.get_by_text(_SAVED).filter(visible=True).all():
                yield node, True
            for node in scope.locator(_NOTICE).filter(has_text=_FAILED).all():
                yield node, False

    if any(notices()):
        return "stale"
    page.on("dialog", dialog)
    try:
        task.check_cancelled()
        button.click(timeout=4000)
        for _ in range(30):
            page.wait_for_timeout(150)
            task.check_cancelled()
            if page.evaluate("self.origin") != origin:
                raise ValueError("简历保存页面已离开招聘网站")
            if any(_FAILED.search(m) for m in messages):
                return "invalid"
            if any(_SAVED.fullmatch(m) for m in messages):
                return "saved"
            for node, saved in notices():
                modal = node.locator("xpath=ancestor-or-self::*[contains(@class,'messager-window') or @role='dialog'][1]")
                if modal.count():
                    ok = action(modal, re.compile(r"^\s*(?:确定|知道了|OK)\s*$"))
                    if ok:
                        ok.click(timeout=3000)
                return "saved" if saved else "invalid"
        return "unknown"
    finally:
        page.remove_listener("dialog", dialog)


def fill_save(page, frame, task, section, contact, values, *, prepare=None, agent=None):
    from playwright.sync_api import Error as PlaywrightError

    origin = page.evaluate("self.origin")
    url = frame.url
    task.set_step("fill_form", f"正在填写站内简历的“{section}”")

    def inspect():
        if (page.evaluate("self.origin") != origin or frame.url != url or frame not in same_site_frames(page)
                or frame.locator("input[type=password]:visible").count()):
            raise ValueError("简历页面已变化，未保存或投递")
        items = frame.evaluate(INSPECT_FORM)
        if any(i["foreign"] and i["visible"] for i in items):
            raise ValueError("简历表单的保存地址不属于当前招聘网站")
        if not any(i["visible"] and i["type"] not in ("button", "reset", "submit", "hidden") for i in items):
            raise ValueError("未找到可核对的简历编辑字段")
        return items

    original_labels = None
    while True:
        task.check_cancelled()
        items = inspect()
        labels = {i["label"] for i in items if i["visible"] and i["label"] and i["type"] not in ("submit", "button", "reset")}
        if original_labels and not original_labels.intersection(labels):
            raise ValueError("当前简历页签已变化，未保存或投递")
        if original_labels is None:
            original_labels = labels
            try:
                if prepare:
                    prepare()
                fill_known_fields(frame, contact, values)
                page.wait_for_timeout(200)
                if agent and values:
                    inspect()
                    agent.fill_remaining(page, frame, values)
            except PlaywrightError:
                task.pause(f"“{section}”的编辑框已变化。请在 Chrome 的个人简历中打开该页签，核对已填内容后点“我已完成，继续自动投递”。",
                           step="resume_section")
                continue
            items = inspect()
        missing = missing_fields(items)
        if not missing and not any(
            i["visible"] and not i["disabled"] and (i["checked"] if i["type"] in ("radio", "checkbox")
            else i["type"] not in ("button", "reset", "submit", "hidden") and i["value"].strip()) for i in items
        ):
            task.set_step("fill_form", f"“{section}”没有必填项或可保存的资料，已跳过")
            return
        if missing:
            def complete():
                if frame not in same_site_frames(page) or frame.url != url:
                    return False
                updated = inspect()
                labels_now = {i["label"] for i in updated if i["visible"]}
                return (labels.issubset(labels_now) and not missing_fields(updated)
                        and action(frame, _SAVE) is not None)

            note = "涉及声明或调剂，请阅读后按本人情况选择。" if any(
                re.search("承诺|回避|调剂|声明|同意|授权", label) for label in missing) else ""
            wait_for_user(task, page, "resume_fields",
                          f"请在 Chrome 的个人简历“{section}”中补齐或更正（{'、'.join(missing)}）。"
                          f"{note}系统会检查并保存，无需手动保存。", settled_fields(frame, complete))
            continue
        button = action(frame, _SAVE)
        if not button:
            task.pause(f"未找到唯一可用的保存按钮。请在 Chrome 的个人简历“{section}”中手动保存，确认网站显示保存成功后点“已核对简历，继续自动投递”。",
                       step="resume_save")
            return
        task.set_step("fill_form", f"正在保存“{section}”并核对网站反馈")
        result = _save(page, task, button, origin)
        if result == "saved":
            return
        if result == "invalid":
            errors = missing_fields(inspect())
            if errors:
                continue
            task.pause(f"网站未通过“{section}”校验。请按该页签的报错修改资料，修改后点“我已完成，继续自动投递”，系统将重新保存。",
                       step="resume_fields")
            continue
        if result == "stale":
            task.pause(f"“{section}”仍显示上次的提示，系统尚未点击保存。请关闭旧提示，核对并保存本页，确认成功后点“已核对简历，继续自动投递”。",
                       step="resume_save")
            return

        def saved_late():
            return (frame in same_site_frames(page) and frame.url == url and
                    frame.get_by_text(_SAVED).filter(visible=True).count() == 1
                    and not frame.locator(_NOTICE).filter(has_text=_FAILED).count())

        wait_for_user(task, page, "resume_save",
                      f"已点击“{section}”的保存按钮，正在等待网站确认。请勿重复保存。若网站没有提示，请核对记录确已保存后点“已核对简历，继续自动投递”。",
                      saved_late)
        return


def open_requested_resume(page, task):
    for frame in same_site_frames(page):
        prompt = frame.get_by_text(re.compile(r"请(?:您)?先(?:完善|填写|创建|补充)(?:个人|在线)?简历")).filter(visible=True)
        if prompt.count() and not frame.locator("input[type=password]:visible").count():
            entry = action(frame, re.compile(r"^\s*(?:去|立即)?(?:完善|填写|创建|补充)(?:个人|在线)?简历\s*$"))
            if entry:
                task.check_cancelled()
                entry.click(timeout=4000)
                page.wait_for_timeout(500)
                return True
    return False


def visible_resume_editor(page):
    editors = []
    for frame in same_site_frames(page):
        if frame.locator("input[type=password]:visible").count() or frame.locator("form:visible").count() > 1:
            continue
        heading = frame.locator("h1,h2,h3,[role=heading],.panel-title,.dialog-title").filter(visible=True, has_text=_EDIT)
        if not (heading.count() or frame.get_by_text("保存简历", exact=True).filter(visible=True).count()):
            continue
        if (action(frame, _SAVE, allow_disabled=True)
                and frame.locator("textarea:visible,select:visible,input:visible:not([type=submit],[type=button])").count()):
            editors.append(frame)
    return editors[0] if len(editors) == 1 else None


_SECTION = re.compile(
    r"^(基本信息|基本情况|个人信息|联系方式|教育经历|教育背景|学习经历|家庭成员|家庭主要成员及社会关系|"
    r"工作经历|工作经验|实习经历|项目经历|项目经验|校园经历|获奖情况|专业技能|技能特长|资格证书|自我评价)"
    r"(?:[（(].{0,24}[）)])?$")


def _tabs(frame):
    tabs = {}
    for item in controls(frame):
        match = _SECTION.fullmatch(item.title)
        if match and not item.disabled:
            title = match[1]
            if title in tabs:
                raise ValueError(f"发现多个“{title}”页签，无法核对简历编辑范围")
            tabs[title] = item
    return tabs


def _active(tabs):
    active = [title for title, item in tabs.items() if item.active]
    if len(active) > 1:
        raise ValueError("无法核对当前简历页签")
    return active[0] if active else ""


def _section_data(title, contact, values):
    if title.startswith("家庭"):
        return {}, {}
    if title in ("教育经历", "教育背景", "学习经历"):
        records = education_rows(contact)
        return {}, records[0] if records else {}
    if title in ("个人简历", "基本信息", "基本情况", "个人信息", "联系方式"):
        return contact, values
    return {}, {k: v for k, v in values.items() if k in (
        "employment", "internships", "projects", "campus", "skills", "awards", "certificates", "summary")}


def _visible_fields(frame):
    return [(i["index"], i["label"]) for i in frame.evaluate(INSPECT_FORM) if i["visible"]]


def _next_section(page, task, agent, frame, done):
    tabs = _tabs(frame)
    options = {f"tab_{i}": title for i, title in enumerate(tabs) if title not in done}
    if not options:
        return None
    if not done:
        basic = {k: v for k, v in options.items() if v in ("基本信息", "基本情况", "个人信息")}
        options = basic or options
    old = _visible_fields(frame)
    while True:
        name = agent.choose(page, {key: f"切换至“{title}”并填写简历" for key, title in options.items()},
                            facts={"checked_sections": sorted(done)})
        if visible_resume_editor(page) != frame or tabs != _tabs(frame) or old != _visible_fields(frame):
            raise ValueError("简历页签已变化，未切换或保存")
        if name:
            break
    title = options[name]
    task.check_cancelled()
    _tabs(frame)[title].node.click(timeout=4000)
    for _ in range(25):
        page.wait_for_timeout(200)
        task.check_cancelled()
        if visible_resume_editor(page) != frame:
            continue
        active = _active(_tabs(frame))
        if active and active != title:
            continue
        if _visible_fields(frame) != old or (not done and active == title):
            return title
    wait_for_user(task, page, "resume_section", f"请在 Chrome 的个人简历中点击“{title}”，让该页签的编辑框显示出来。",
                  lambda: visible_resume_editor(page) == frame and _active(_tabs(frame)) == title
                  and _visible_fields(frame) != old)
    if visible_resume_editor(page) != frame or _active(_tabs(frame)) not in ("", title):
        raise ValueError("无法确认目标简历页签，已停止填写")
    return title


def complete_visible_resume(page, task, contact, role, *, agent=None):
    frame = visible_resume_editor(page)
    if frame is None:
        return False
    values = resume_values(contact, role)
    tabs = _tabs(frame) if agent else {}
    section = _active(tabs) if tabs else "个人简历"
    done = set()
    if not section:
        # 缺少选中标记时，通过页签标题和可见面板核对当前分区。
        panels = frame.locator('[role=tabpanel]:visible,section:visible')
        headings = panels.locator("h2:visible,h3:visible,legend:visible").all_inner_texts()
        matches = [t for t in tabs if t in headings]
        if len(matches) == 1:
            section = matches[0]
        else:
            section = _next_section(page, task, agent, frame, done)
    while section:
        info, data = _section_data(section, contact, values)
        fill_save(page, frame, task, section, info, data, agent=agent)
        done.add(section)
        if not tabs or visible_resume_editor(page) != frame:
            break
        selected = _active(_tabs(frame))
        section = selected if selected and selected not in done else _next_section(page, task, agent, frame, done)
    if frame in same_site_frames(page):
        back = action(frame, re.compile(r"^\s*返回(?:职位详情|岗位详情|职位列表|岗位列表|报名页面)\s*$"))
        if back:
            task.check_cancelled()
            back.click(timeout=4000)
    return True
