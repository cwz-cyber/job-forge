"""同源页面上的导航、页签和翻页控件。"""
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse


UNSAFE = re.compile(r"delete|logout|withdraw|cancel|confirm|submit|deliver|投递成功|撤回|删除", re.I)
_NAV = ('a,button,input[type=button],[role=link],[role=tab],[role=menuitem],[role=button],'
        '.tree-title,.tabs-title,.el-tabs__item,.ant-tabs-tab,.btn-next,.ant-pagination-next,'
        'div[onclick],span[onclick],td[onclick],li[onclick]')
_INSPECT = r"""(els, selector) => els.flatMap((el,index) => {
    if (!el.getClientRects().length || getComputedStyle(el).visibility !== 'visible' ||
        el.closest('[hidden],[inert],[aria-hidden=true],[contenteditable=true],a[download]') ||
        el.querySelector(selector)) return [];
    const host = el.closest('button,input,a') || el;
    const tab = el.closest('[role=tab],.tabs-selected,.el-tabs__item,.ant-tabs-tab,li') || host;
    if (el.closest('label,button:not([type=button])')?.closest('form') ||
        host.hasAttribute('formaction') || host.hasAttribute('form') ||
        (host.form && host.type !== 'button') ||
        el.closest('button[type=submit],button[type=reset],input[type=submit]')) return [];
    const link = el.closest('a');
    const raw = link?.getAttribute('href') || '';
    const href = !raw || raw.startsWith('#') || /^javascript:void\(0\);?$/i.test(raw) ? '' : link.href;
    const panelId = tab.getAttribute('aria-controls') || (raw.startsWith('#') && raw.slice(1));
    const panel = panelId && document.getElementById(panelId);
    const next = el.closest('[rel=next],.btn-next,.ant-pagination-next');
    const text = (el.innerText || el.value || el.getAttribute('aria-label') ||
                  el.title || host.getAttribute('aria-label') || host.title || '').trim();
    const title = text.replace(/\s+/g,' ').replace(/(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])/g,'');
    if (title.length > 50 || (!title && !next)) return [];
    if (!el.matches(selector) && (el.closest(selector) || el.closest('form') ||
        !/^(DIV|SPAN|TD|LI|FONT|P|H[1-6])$/.test(el.tagName))) return [];
    return [{index, title, href, next: !!next,
      link: !!href && !link.hasAttribute('onclick'),
      active: (!!panel && !tab.hasAttribute('aria-selected') && !!panel.getClientRects().length &&
               panel.matches('[role=tabpanel],.tab-pane')) || tab.matches('[aria-selected=true],[aria-current=page],.tabs-selected,.is-active,.ant-tabs-tab-active,.active') ||
              el.matches('[aria-selected=true],[aria-current=page],.is-active,.active'),
      disabled: !!el.closest(':disabled,[aria-disabled=true],.disabled,.is-disabled,.ant-pagination-disabled,.l-btn-disabled')
    }];
})"""


@dataclass
class Control:
    frame: object
    title: str
    href: str
    next: bool
    link: bool
    active: bool
    disabled: bool
    node: object = field(compare=False)


def controls(frame):
    nodes = frame.locator(_NAV)
    # 部分老站仅在文本元素上绑定点击事件。
    campus = frame.get_by_text(re.compile(r"^\s*校园\s*招聘\s*$")).filter(visible=True)
    nodes = nodes.or_(campus)
    for row in nodes.evaluate_all(_INSPECT, _NAV):
        href = row["href"]
        if href and (urlparse(href)[:2] != urlparse(frame.page.url)[:2] or UNSAFE.search(href)):
            continue
        yield Control(frame, node=nodes.nth(row.pop("index")), **row)
