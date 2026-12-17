from __future__ import annotations

import re
from functools import partial
from urllib.parse import urlparse

from . import lnjttz_resume
from .application_wait import wait_for_user
from .lark_jobs import same_http_origin
from .resume_check import MissingJobRequirements
from .resume_form import action
from .resume_upload import reviewed_resume_pdf
from .storage import ApplicationRecord
from .web_controls import controls


LOGIN = "http://zp.lnjttz.cn:8090/jtzp_web/login"
ACCOUNT_PATHS = {"/jtzp_web/login", "/jtzp_web/registe1", "/jtzp_web/registe2", "/jtzp_web/registe"}
LIST_RETRIES = 2
LIST_RETRY_SECONDS = 10


class _ListReadError(ValueError):
    pass


def account_page(url: str) -> bool:
    return same_http_origin(url, LOGIN) and urlparse(url).path in ACCOUNT_PATHS


# 密码、密保答案和图形验证码只在招聘页内检查是否填好。
_FORM_STEP = r"""({path, fields, register}) => {
    if (location.origin !== 'http://zp.lnjttz.cn:8090' || location.pathname !== path) return false;
    const form = document.querySelector(register ? '#registeForm' : '#logForm');
    if (!form || form.method !== 'post' || new URL(form.action).origin !== location.origin) return false;
    const input = id => form.querySelector('#' + id);
    const button = form.querySelector(register ? '#registerBtn' : 'a[onclick="loginFun()"]');
    if (!button || !button.getClientRects().length || button.dataset.openhavenSent) return false;
    if (!button.dataset.openhavenWatching) {
        button.dataset.openhavenWatching = '1';
        button.addEventListener('click', () => { button.dataset.openhavenSent = '1'; }, {capture: true});
        form.addEventListener('keydown', e => {
            if (e.key === 'Enter') button.dataset.openhavenSent = '1';
        }, {capture: true});
    }
    for (const [id, value] of Object.entries(fields)) {
        const el = input(id);
        if (!el || !el.getClientRects().length || el.disabled || !value) return false;
        if (!el.value && !el.dataset.openhavenFilled) {
            el.dataset.openhavenFilled = '1';
            if (el.readOnly) el.focus();
            if (el.readOnly) return false;
            el.value = value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.blur();
        }
        if (el.value !== value) return false;
    }
    const password = input('password');
    const code = input(register ? 'code' : 'index_code');
    if (!password?.value || password.type !== 'password' || !code || code.value.trim().length !== 4) return false;
    if (register) {
        const question = input('secrectquestionid')?.value;
        if (input('repassword')?.value !== password.value || !question || question === 'moren'
            || !input('answer')?.value.trim()) return false;
    }
    if (form.querySelector('input[type=checkbox]:not(:checked)') || !form.checkValidity()) return false;
    button.click();
    return true;
}"""


def handle_account(page, task, contact: dict[str, str], mode: str) -> None:
    page.bring_to_front()
    registering = mode == "register"
    if registering and page.url == LOGIN:
        link = page.locator('#logForm a[onclick="registeFun();"]:visible')
        if link.count() == 1:
            link.click()
    sent = set()

    def advance() -> bool:
        if page.is_closed():
            raise ValueError("招聘窗口已关闭，请重新启动投递")
        page.wait_for_timeout(1)
        if not same_http_origin(page.url, LOGIN):
            return False
        path = urlparse(page.url).path
        if path.rstrip("/") == "/jtzp_web":
            return not page.locator("#logForm, #registeForm, input[type=password]:visible").count()
        if mode not in ("login", "register") or path in sent:
            return False
        if path == "/jtzp_web/registe" and registering:
            fields = {"idcard": contact.get("id_number"), "nickname": contact.get("name"),
                      "mobile": contact.get("phone")}
        elif path == "/jtzp_web/login":
            fields = {"username": contact.get("id_number")}
        else:
            return False
        task.check_cancelled()
        try:
            clicked = page.evaluate(_FORM_STEP, {"path": path, "fields": fields, "register": "idcard" in fields})
        except Exception:
            # 页面跳转时可能已提交，交由用户核对，避免重复点击。
            sent.add(path)
            task.add_event("agent", "请核对账号页面", "页面已变化，请在招聘窗口核对并完成当前操作。")
            return False
        if clicked:
            sent.add(path)
            task.add_event("agent", "已点击注册" if "idcard" in fields else "已点击登录",
                           "正在等待网站返回结果，若验证失败请在招聘页面手动重试。")
        return False

    message = "请在自动投递打开的 Chrome 窗口中登录辽宁交投招聘系统。"
    if mode == "manual":
        message += "输入身份证号、密码和图片验证码，点击“登录”。"
    else:
        if registering:
            message += "首次注册请先阅读并确认协议，设置密码和密保，填写验证码后系统会提交注册。"
        message += "在登录页核对身份证号，输入密码，最后填写图片验证码。系统会自动点击“登录”。"
    message += "检测到登录成功后会自动继续。若仍停在此处，请点击“我已登录，继续自动投递”。"
    task.pause(message, step="login", resume_when=advance)


# EasyUI 的行号、表头、数据可能分表渲染，优先用 field 对齐列。
_GRID = r"""({action, expected}) => {
  if (self.origin !== 'http://zp.lnjttz.cn:8090') return null;
  const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const text = el => (el?.innerText || el?.value || '').replace(/\s+/g, ' ').trim();
  const compact = el => text(el).replace(/[\s\u200b-\u200d\ufeff]/g,'');
  const all = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
  const disabled = el => !!el.closest('[disabled], [aria-disabled=true], .disabled, .l-btn-disabled, .pagination-disabled');
  const columns = ['岗位名称','招聘公司','招聘专场','操作'];
  const cellsOf = tr => [...tr.cells].filter(el => visible(el) && !el.matches('.datagrid-td-rownumber'));
  const grids = [];
  for (const head of document.querySelectorAll('tr')) {
    const view = head.closest('.datagrid-view2, .datagrid-view, .datagrid');
    if (!visible(head) && !(visible(view) && head.closest('.datagrid-header'))) continue;
    const cells = visible(head) ? cellsOf(head) : [...head.cells].filter(el => el.style.display !== 'none');
    const names = cells.map(el => compact(el).replace(/[：:↑↓▲▼]*$/, ''));
    if (!columns.every(key => names.includes(key))) continue;
    const root = head.closest('.datagrid') || head.closest('table').parentElement;
    const rows = view?.querySelector('.datagrid-body')
      ? all(view,'.datagrid-body tr').filter(tr => !tr.closest('.datagrid-view1'))
      : [...head.closest('table').rows].filter(visible);
    if (!rows.some(tr => tr !== head)) continue;
    grids.push({head, names, fields:cells.map(el => el.getAttribute('field')), rows, root});
  }
  // 表头被隐藏或与内容分离时，仅在开放岗位列表中按固定的四列识别。
  if (!grids.length && compact(document.body).includes('当前开放投递的岗位列表')) {
    for (const table of all(document, 'table')) {
      const rows = [...table.rows].filter(visible);
      if (!rows.some(tr => cellsOf(tr).length >= 4 && /我要投递|已投递|已报名/.test(compact(cellsOf(tr).at(-1))))) continue;
      if (rows.some(tr => cellsOf(tr).some(el => columns.includes(compact(el))))) continue;
      grids.push({names:columns, rows, root:table.closest('.datagrid') || table.parentElement});
    }
  }
  if (!grids.length) return null;
  if (grids.length !== 1) return {error:'检测到多个岗位列表，请只打开一个在线报名页'};
  const {head,names,fields,rows,root} = grids[0];
  if (all(root,'.datagrid-mask, .datagrid-mask-msg, [aria-busy=true]').length) return null;
  const items = [];
  for (const tr of rows) {
    if (tr === head) continue;
    let cells = cellsOf(tr);
    if (fields?.every(Boolean) && cells.some(el => el.hasAttribute('field'))) {
      const byField = new Map(cells.map(el => [el.getAttribute('field'), el]));
      if (!fields.every(key => byField.has(key))) return {error:'岗位列表字段与表头不一致'};
      cells = fields.map(key => byField.get(key));
    }
    if (cells.length === names.length + 1 && /^\d+$/.test(compact(cells[0]))) cells.shift();
    if (cells.length !== names.length) {
      if (/我要投递|已投递|已报名/.test(compact(tr))) return {error:'岗位列表的列与表头不一致'};
      continue;
    }
    const cell = name => cells[names.indexOf(name)];
    const op = cell('操作');
    const buttons = [op, ...all(op, 'a,button,input[type=button],[role=button],[onclick]')]
        .filter(el => (el !== op || op.hasAttribute('onclick')) && /^[【\[]*我要投递[>＞»\]】]*$/.test(compact(el)) && !disabled(el));
    const apply = buttons.filter(el => !buttons.some(other => other !== el && other.contains(el)));
    const title = text(cell('岗位名称')), company = text(cell('招聘公司')), session = text(cell('招聘专场'));
    if (!title || !company || !session) return {error:'岗位行缺少名称、公司或招聘专场'};
    if (!head && (!/招聘|专场|校招|社招/.test(session) || /有限公司|集团总部/.test(title)))
        return {error:'表头缺失，无法确认岗位、公司和专场的列顺序'};
    if (apply.length > 1 || (!apply.length && compact(op).includes('我要投递') && !op.querySelector('[disabled],.disabled,.l-btn-disabled')))
        return {error:'无法唯一定位岗位行的投递按钮'};
    const description = names.flatMap((name,i) => /职责|工作内容|岗位描述|要求|条件|专业|学历|工作地点/.test(name)
        ? [name+'：'+text(cells[i])] : []).join('\n');
    const detail = all(tr,'a[href]').find(a => (/^(查看详情|岗位详情|职位详情|详情)$/.test(text(a))
        || (text(a) === title && /detail|view/i.test(a.pathname)))
        && a.origin === self.origin && !a.hash && a.href !== location.href
        && !/投递|报名|apply|submit|deliver/i.test(a.pathname+a.search));
    const row = {title, company, session, description, detail:detail?.href || '', available:!!apply.length,
                 target:apply[0]?.getAttribute('onclick') || apply[0]?.getAttribute('href') || '',
                 applied:/已投递|已报名|报名成功/.test(compact(op))};
    items.push({row, button:apply[0]});
  }
  if (!items.length) return null;
  const pager = all(root,'.datagrid-pager,.pagination,.pager,[role=navigation]')[0] || root;
  const controls = all(pager,'a,button,input[type=button],[role=button]');
  const control = (name, label) => controls.find(el => el.matches('.pagination-'+name)
      || el.querySelector('.pagination-'+name) || label.test(text(el)) || label.test(el.title || el.getAttribute('aria-label') || ''));
  const first = control('first',/^(首页|第一页)$/) || (pager !== root && controls.find(el => text(el)==='1'));
  const prev = control('prev',/^(上一页|上页)$/);
  const current = pager.querySelector('.pagination-num, [aria-current=page], .pagination-active, .active');
  const number = Number(current?.value || text(current)) || null;
  const next = control('next',/^(下一页|下页)$/) ||
        (number && controls.find(el => text(el)===String(number+1)));
  const info = text(pager.querySelector('.pagination-info') || (pager !== root ? pager : null));
  const total = Number(info.match(/共\s*(\d+)\s*(条|项|个|记录)/)?.[1]) || null;
  const pages = Number(text(pager === root ? null : pager).match(/共\s*(\d+)\s*页/)?.[1]) || null;
  const result = {rows:items.map(i=>i.row), number,total,pages,
    back:number ? number > 1 : !!((first && !disabled(first)) || (prev && !disabled(prev))),
    next:!!next && !disabled(next)};
  if (action === 'read') return result;
  if (JSON.stringify(result) !== JSON.stringify(expected.snapshot)) return false;
  if (action === 'apply') {
    const item = items[expected.index];
    if (!item?.button || !visible(item.button) || disabled(item.button)) return false;
    if (item.button.tagName === 'A' && /^https?:$/.test(item.button.protocol)
        && item.button.origin !== self.origin) return false;
    item.button.scrollIntoView({block:'center'});
    item.button.click();
    return true;
  }
  const button = action === 'next' ? next : first && !disabled(first) ? first : prev;
  if (!button || disabled(button)) return false;
  button.click();
  return true;
}"""


def _site_frame(frame):
    return same_http_origin(frame.url, LOGIN) or (
        frame.url in ("about:blank", "about:srcdoc") and same_http_origin(frame.evaluate("self.origin"), LOGIN)
    )


def _frames(page):
    if not same_http_origin(page.url, LOGIN):
        raise ValueError("报名窗口已离开辽宁交投网站")
    for frame in page.frames:
        if _site_frame(frame) and (frame == page.main_frame or frame.frame_element().is_visible()):
            yield frame


def _grid(frame, action="read", snapshot=None, index=None):
    if not _site_frame(frame):
        raise ValueError("岗位列表已离开辽宁交投网站")
    result = frame.evaluate(_GRID, {"action": action, "expected": {"snapshot": snapshot, "index": index}})
    if isinstance(result, dict) and result.get("error"):
        raise _ListReadError(result["error"])
    if action in ("next", "back") and not result:
        raise _ListReadError("岗位列表或分页已变化，无法翻页")
    if action != "read" and not result:
        raise ValueError("岗位列表或分页已变化，未点击目标")
    return result


_RESET_FILTERS = r"""({allowReset, refresh}) => {
    if (self.origin !== 'http://zp.lnjttz.cn:8090') return 'skip';
    if (refresh && !document.body?.innerText.replace(/\s/g,'').includes('当前开放投递的岗位列表')) return 'skip';
    const filtered = [...document.querySelectorAll('tr')].some(tr => {
        const labels = [...tr.cells].map(el => el.innerText.replace(/\s/g,''));
        if (!labels.some(s => /^招聘公司[：:]$|^岗位名称[：:]$/.test(s))) return false;
        return [...tr.querySelectorAll('select,input[type=text]')].some(el =>
            el.getClientRects().length && (el.tagName === 'SELECT'
            ? el.selectedIndex > 0 : el.value.trim()));
    });
    if (!filtered && !refresh) return 'clear';
    const controls = [...document.querySelectorAll('a,button,input[type=button]')].filter(el => el.getClientRects().length);
    const named = title => controls.filter(el => (el.innerText || el.value || '').trim() === title);
    const reset = named('重置'), search = named('查询');
    if (search.length !== 1 || (filtered && (!allowReset || reset.length !== 1))) return 'manual';
    if (filtered) reset[0].click();
    search[0].click();
    return 'reset';
}"""


def _open_menu(frame, title="在线报名"):
    for selector in (".tree-title", ".tabs-title", "a,button,[role=menuitem]"):
        menu = frame.locator(selector).filter(visible=True, has_text=re.compile(r"^\s*" + title[:2] + r"\s*" + title[2:] + r"\s*$"))
        if menu.count() == 1:
            menu.click(timeout=4000)
            return True
    menu = frame.get_by_text(title, exact=True).filter(visible=True)
    if menu.count() == 1:
        menu.click(timeout=4000)
        return True
    folder = frame.locator(".tree-node:has(.tree-collapsed)").filter(has_text="考试报名管理")
    if folder.count() == 1:
        folder.locator(".tree-collapsed").click(timeout=4000)
    return False


def _list_ready(page):
    for frame in _frames(page):
        try:
            if _grid(frame) and frame.evaluate(_RESET_FILTERS, {"allowReset": False}) == "clear":
                return True
        except _ListReadError:
            continue
    return False


def _campus(frames):
    return [item for frame in frames for item in controls(frame)
            if item.title == "校园招聘" and not item.disabled and not item.active]


def _open_list(page, task, *, agent=None):
    opened = False
    reset = False
    campus = False
    polls = 0
    while polls < 80:
        polls += 1
        task.check_cancelled()
        frames = list(_frames(page))
        for frame in reversed(frames):
            data = _grid(frame)
            if data:
                status = frame.evaluate(_RESET_FILTERS, {"allowReset": not reset})
                if status == "manual":
                    wait_for_user(task, page, "job_list", "请在辽宁交投“在线报名”点击“重置”，确认招聘公司和岗位名称均已清空，再点击“查询”。",
                                  lambda: _list_ready(page))
                elif status == "reset":
                    reset = True
                    page.wait_for_timeout(500)
                elif status == "clear":
                    return frame, data
                break
        else:
            if not campus:
                options = _campus(frames)
                if len(options) > 1:
                    raise _ListReadError("发现多个校园招聘入口，无法唯一定位")
                if options:
                    if polls < 3:
                        page.wait_for_timeout(200)
                        continue
                    if agent and agent.choose(page, {"open_campus": "点击校园招聘，展开开放投递岗位列表"}) != "open_campus":
                        continue
                    frames = list(_frames(page))
                    if any(_grid(frame) for frame in frames):
                        continue
                    current = _campus(frames)
                    if current != options:
                        continue
                    task.check_cancelled()
                    task.set_step("read_role_details", "正在点击校园招聘并读取岗位列表")
                    current[0].node.click(timeout=4000)
                    campus = True
                    polls = 0
                elif not opened:
                    opened = any(_open_menu(frame) for frame in frames)
        page.wait_for_timeout(200)
    if campus:
        raise _ListReadError("未读到校园招聘岗位行")
    if not opened:
        raise _ListReadError("未找到在线报名入口或岗位列表")
    raise _ListReadError("已点击在线报名，但未识别到岗位行")


def _turn(frame, data, direction, task):
    task.check_cancelled()
    _grid(frame, direction, data)
    for _ in range(75):
        frame.page.wait_for_timeout(200)
        task.check_cancelled()
        new = _grid(frame)
        if not new or new["rows"] == data["rows"]:
            continue
        if data["number"] and new["number"]:
            if data["number"] == new["number"]:
                continue
            if (direction == "next" and new["number"] != data["number"] + 1
                    or direction == "back" and new["number"] >= data["number"]):
                raise _ListReadError("翻页时页码异常，未能核对完整岗位列表")
        return new
    raise _ListReadError("翻页后岗位列表未更新")


def _first(frame, data, task):
    seen = set()
    while data["back"]:
        key = _signature(data)
        if key in seen:
            raise _ListReadError("无法返回岗位列表首页")
        seen.add(key)
        data = _turn(frame, data, "back", task)
    return data


def _identity(row):
    return row["title"], row["company"], row["session"]


def _signature(data):
    return tuple(map(_identity, data["rows"]))


def _collect(page, task, *, agent=None):
    frame, data = _open_list(page, task, agent=agent)
    data = _first(frame, data, task)
    pages = []
    seen = set()
    count = 0
    while True:
        task.check_cancelled()
        signature = _signature(data)
        if signature in seen or data["number"] not in (None, len(pages) + 1):
            raise _ListReadError("岗位列表重复或页码不连续")
        seen.add(signature)
        pages.append(data)
        count += len(data["rows"])
        task.set_step("read_role_details", f"已读取在线报名第 {len(pages)} 页，累计 {count} 条岗位记录")
        if not data["next"]:
            break
        if agent and not agent.delegate(page, "next_page", f"读取在线报名第 {len(pages)+1} 页，继续收集岗位"):
            raise _ListReadError("岗位分页已变化")
        data = _turn(frame, data, "next", task)
    if any(p["total"] not in (None, count) or p["pages"] not in (None, len(pages)) for p in pages):
        raise _ListReadError("网站显示的岗位数或页数与已读取数量不一致")
    return pages


def _select(page, pages, task):
    candidates = []
    locations = []
    for number, data in enumerate(pages):
        for index, row in enumerate(data["rows"]):
            if not row["available"] or row["applied"]:
                continue
            task.check_cancelled()
            description = row["description"]
            if row["detail"] and same_http_origin(row["detail"], LOGIN):
                detail = page.context.new_page()
                try:
                    detail.goto(row["detail"], wait_until="domcontentloaded", timeout=15000)
                    detail.get_by_text(row["title"], exact=False).first.wait_for(timeout=5000)
                    if not same_http_origin(detail.url, LOGIN):
                        raise ValueError("岗位详情跳转到其他网站")
                    description = detail.locator("body").inner_text(timeout=5000).strip()[:50000]
                finally:
                    detail.close()
            context = f"招聘公司：{row['company']}，招聘专场：{row['session']}\n{description}"
            candidates.append({"title": row["title"], "context": context})
            locations.append((number, index, description))
    if not candidates:
        raise ValueError("当前列表没有可投递岗位")
    task.set_step("rank_roles", f"已读完 {len(pages)} 页，正在核对全部 {len(candidates)} 个岗位的硬性条件并选择相对最匹配的岗位")
    choice = task.rank_roles(candidates)
    task.check_cancelled()
    selected = choice.get("index")
    if type(selected) is not int or not 0 <= selected < len(candidates):
        raise ValueError("岗位选择结果超出报名列表")
    number, index, description = locations[selected]
    row = pages[number]["rows"][index]
    if sum(_identity(item) == _identity(row) for data in pages for item in data["rows"]) != 1:
        raise ValueError("选中的岗位名称、招聘公司和专场重复，无法唯一确认投递目标")
    task.set_target_role(row["title"], description)
    task.set_step("select_role", f"选中第 {number+1} 页的{' · '.join(_identity(row))}。{choice.get('reason', '')}")
    return number, index


def _locate(page, pages, number, task, *, agent=None):
    frame, data = _open_list(page, task, agent=agent)
    if data != pages[number]:
        data = _first(frame, data, task)
        for previous in pages[:number]:
            if data != previous:
                raise ValueError("岗位列表已发生变化，无法核对原岗位")
            data = _turn(frame, data, "next", task)
    if data != pages[number]:
        raise ValueError("选中的岗位信息已变化，已停止投递")
    return frame


def _read_with_retry(page, task, read):
    from playwright.sync_api import Error as PlaywrightError

    for attempt in range(LIST_RETRIES + 1):
        task.check_cancelled()
        try:
            if attempt:
                task.set_step("read_role_details", f"正在重新读取辽宁交投岗位列表（{attempt}/{LIST_RETRIES}）")
                for frame in reversed(list(_frames(page))):
                    if frame.evaluate(_RESET_FILTERS, {"allowReset": True, "refresh": True}) == "reset":
                        page.wait_for_timeout(500)
                        break
            return read()
        except (_ListReadError, PlaywrightError) as exc:
            task.check_cancelled()
            if page.is_closed():
                raise ValueError("招聘窗口已关闭，请重新启动投递") from exc
            if not same_http_origin(page.url, LOGIN):
                raise ValueError("报名窗口已离开辽宁交投网站") from exc
            reason = str(exc) if isinstance(exc, _ListReadError) else "报名页面加载或切换失败"
            if attempt == LIST_RETRIES:
                wait_for_user(task, page, "job_list",
                              f"{reason}。已重试 {attempt} 次，请在辽宁交投依次点击“在线报名”和“校园招聘”，"
                              "清空筛选条件并查询，直到出现含“我要投递”的岗位行。请勿点击“我要投递”。",
                              lambda: _list_ready(page))
                task.check_cancelled()
                return read()
            task.set_step("read_role_details", f"{reason}，{LIST_RETRY_SECONDS} 秒后自动重试（{attempt+1}/{LIST_RETRIES}）")
            for _ in range(LIST_RETRY_SECONDS):
                task.check_cancelled()
                page.wait_for_timeout(1000)


_SUCCESS = re.compile(r"^(?:恭喜[您你][，,！! ]*)?(?:简历)?(?:投递成功|报名成功|提交成功|成功投递|成功报名)[！!。\s]*$")
_NEED_RESUME = re.compile(r"请(?:您)?(?:先)?.{0,6}(?:填写|完善|保存|创建|维护|补充).{0,6}简历|简历.{0,8}(?:不完整|未填写|未完善|尚未保存)")
_MESSAGES = (".messager-body:visible, .messager-window:visible .panel-body:visible, .layui-layer-content:visible, "
             "[role=alert]:visible, [role=dialog]:visible")


def _outcome(page, task, row, alerts):
    for _ in range(75):
        task.check_cancelled()
        page.wait_for_timeout(200)
        for frame in _frames(page):
            messages = frame.locator(_MESSAGES).all_inner_texts()
            for message in [*alerts, *messages]:
                if _NEED_RESUME.search(message):
                    return "resume"
                if any(_SUCCESS.fullmatch(line.strip()) for line in message.splitlines()):
                    return "success"
            current = _grid(frame)
            if current and any(r["applied"] and _identity(r) == _identity(row) for r in current["rows"]):
                return "success"
    return "unknown"


def apply_table(page, task, state, playwright, contact=None, *, agent=None):
    job = task.job
    for record in state.list_applications():
        if record.application_id.startswith(job.record_id + ":"):
            if record.status == "已投递":
                return {"status": "already_submitted"}
            if record.status == "提交中":
                raise ValueError(f"“{record.role}”的提交结果待核实，已阻止重复报名")
    if agent and not agent.delegate(page, "match_roles", "进入在线报名，遍历全部分页并比较岗位、公司和专场"):
        raise ValueError("报名入口已变化，请核对当前页面")
    task.set_step("open_site", "正在进入辽宁交投在线报名，读取全部岗位")
    pages = _read_with_retry(page, task, partial(_collect, page, task, agent=agent))
    applied = [row for data in pages for row in data["rows"] if row["applied"]]
    if applied:
        if len(applied) == 1:
            task.set_opened_role(applied[0]["title"])
        return {"status": "already_submitted", "detail": "招聘网站已有报名记录，未重复投递"}
    number, index = _select(page, pages, task)
    row = pages[number]["rows"][index]
    title = row["title"]
    task.set_opened_role(title)
    record = ApplicationRecord.submission(job, title, task.role)
    label = " · ".join(_identity(row))
    try:
        resume = task.prepare_application_resume(title, playwright=playwright)
    except MissingJobRequirements:
        task.set_step("select_role", f"“{title}”缺少可核验的岗位要求，跳过本地 PDF 生成，使用辽宁交投站内简历继续报名")
    else:
        reviewed_resume_pdf(resume, title)

    def complete_resume():
        if contact is None:
            return False
        profile = state.get_candidate_info()
        photo = profile.get("resume_photo", "") if isinstance(profile, dict) else ""
        return lnjttz_resume.complete(page, task, contact, title, partial(_frames, page), _open_menu, photo, agent=agent)

    if agent:
        agent.selected = title
        if not agent.delegate(page, "edit_resume", "检查个人简历的各页签，补全并保存后返回在线报名"):
            raise ValueError("个人简历入口已变化，未投递")
    completed = complete_resume()
    while True:
        task.check_cancelled()
        frame = _read_with_retry(page, task, partial(_locate, page, pages, number, task, agent=agent))
        if agent and not agent.delegate(page, "submit", "核对原岗位、公司及专场后提交一次并检查结果"):
            raise ValueError("在线报名页面已变化，未投递")
        alerts = []

        def on_dialog(dialog):
            if dialog.type == "alert":
                alerts.append(dialog.message)
            dialog.dismiss()

        page.on("dialog", on_dialog)
        try:
            task.set_step("submit", f"已核对岗位、公司和专场，正在投递 {label}")
            task.check_cancelled()
            state.begin_submission(record)
            try:
                _grid(frame, "apply", pages[number], index)
            except ValueError:
                state.clear_pending_submission(job.record_id, title)
                raise
            outcome = _outcome(page, task, row, alerts)
        finally:
            page.remove_listener("dialog", on_dialog)
        if outcome == "success":
            state.upsert_application(record)
            return {"status": "submitted", "detail": f"网站已确认投递成功，已记录 {label}"}
        if outcome != "resume":
            return {"status": "unverified", "detail": f"未确认 {label} 的投递结果，已停止重复点击"}
        state.clear_pending_submission(job.record_id, title)
        if not completed and contact is not None:
            for scope in _frames(page):
                modal = scope.locator(".messager-window:visible,[role=dialog]:visible").filter(has_text=_NEED_RESUME)
                if modal.count() == 1:
                    ok = action(modal, re.compile(r"^\s*(?:确定|知道了|OK)\s*$"))
                    if ok:
                        ok.click(timeout=3000)
            if complete_resume():
                completed = True
                continue

        visited_resume = False

        def returned_to_list():
            nonlocal visited_resume
            if not _list_ready(page):
                visited_resume |= any(lnjttz_resume._tab([scope], "基本情况") is not None for scope in _frames(page))
                return False
            return visited_resume and not any(scope.locator(_MESSAGES).filter(has_text=_NEED_RESUME).count()
                                              for scope in _frames(page))

        wait_for_user(task, page, "job_list", f"网站提示简历未完善。请关闭提示，在“个人简历”补齐并保存资料，再返回“在线报名”打开“校园招聘”。系统会重新核对原岗位“{title}”。",
                      returned_to_list)
