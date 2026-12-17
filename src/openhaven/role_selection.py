from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

from .lark_jobs import same_http_origin
from .llm import LLMClient, ModelError
from .prompt_config import ROLE_SHORTLIST_LIMIT
from .prompts import build_role_selection_prompt


ROLE_WORDS = re.compile(r"工程师|研发|开发|算法|软件|硬件|数据|测试|设计|研究|技术|产品|系统|网络|安全|智能|专员|分析师|运营|审计|财务|法务|管培生|实习生|教师|医师|护士|文员|助理|顾问|经理|主管|会计|销售|岗(?:位)?$")
SKIP_WORDS = re.compile(r"^(首页|登录|注册|校园招聘|社会招聘|实习生招聘|(?:申请|投递|应聘|报考|招聘|查看|选择|搜索|校招|在招)(?:职位|岗位)|(?:职位|岗位)(?:类别|列表|查询|搜索)|筛选条件|清空筛选条件|更多|展开|收起)$")
DETAIL_LABEL = re.compile(
    r"^[ \t]*(?:(?:岗位|工作|职位|主要)职责|职位描述|岗位描述|工作内容|岗位条件|"
    r"任职资格|(?:任职|职位|岗位|专业|学历)要求|招聘条件|"
    r"job description|responsibilities|qualifications|requirements)(?=\s|[:：]|$)",
    re.I | re.M,
)
HOTJOB_CARDS = '.list-card [id][class*="list-card-item"]:visible'


class NoSuitableRole(ValueError):
    pass


class UnsafeRoleDetail(ValueError):
    pass


def is_hotjob_page(url: str, *names: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return (host.endswith(".hotjob.cn") and any(parsed.path.endswith(f"/pb/{name}.html") for name in names))


def _hotjob_candidates(page: Any, company: str) -> list[dict[str, Any]]:
    list_url = page.url
    parsed = urlparse(list_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    cards = page.locator(HOTJOB_CARDS)
    page.locator(".positionNumber:visible").first.wait_for(state="visible", timeout=20000)
    try:
        cards.first.wait_for(state="visible", timeout=20000)
    except Exception:
        if re.search(r"在招职位\s*0\s*个", page.locator(".positionNumber:visible").first.inner_text()):
            return []
        raise ValueError("招聘网站的岗位卡片未加载")
    pages = [int(text.strip()) for text in page.locator(".ant-pagination-item").all_text_contents()
             if text.strip().isdigit()]
    found = {}
    try:
        for number in range(1, max(pages, default=1) + 1):
            if query.get("currentPage", "1") != str(number) or page.url != list_url:
                url = parsed._replace(query=urlencode({**query, "currentPage": str(number)})).geturl()
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                cards.first.wait_for(state="visible", timeout=20000)
            for card in cards.all():
                card_id = card.get_attribute("id") or ""
                if not re.fullmatch(r"[\w-]+", card_id):
                    continue
                title = card.locator(".pos-title-item").inner_text(timeout=3000).strip()
                context = " ".join(card.inner_text().split())
                if title and (query.get("orgCode") or not company or company in context):
                    found[card_id] = {"title": title, "context": context, "list_url": page.url,
                                      "hotjob_id": card_id}
    finally:
        if page.url != list_url:
            page.goto(list_url, wait_until="domcontentloaded", timeout=20000)
    return list(found.values())


def match_role(candidates: list[dict[str, Any]], requested: str, saved: Sequence[str] = (),
               rank: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None, *,
               exact_only: bool = False,
               ) -> tuple[dict[str, Any], str] | None:
    def normalize(title: str) -> str:
        return re.sub(r"[^\w]|_", "", title).casefold()

    if candidates and rank is not None:
        rows = [{"title": item["title"], "context": item.get("context") or item["title"]} for item in candidates]
        choice = rank(rows)
        index = choice.get("index")
        if type(index) is not int or not 0 <= index < len(candidates):
            raise ModelError("岗位匹配结果超出候选列表")
        if rows.count(rows[index]) > 1:
            return None
        return candidates[index], choice.get("reason", "")

    target = normalize(requested)
    for title in (requested, *reversed(saved)):
        key = normalize(title)
        matches = [item for item in candidates if key and normalize(item["title"]) == key]
        if len(matches) == 1:
            return matches[0], "与投递岗位一致" if title == requested else "沿用已选岗位"
        if matches:
            candidates = matches
            break
    if not exact_only and len(target) >= 2:
        matches = [item for item in candidates if target in normalize(item["title"])]
        if len(matches) == 1:
            return matches[0], "岗位名称匹配"
    return None


def role_options(options: Any) -> list[dict[str, Any]]:
    found = []
    for index in range(options.count()):
        option = options.nth(index)
        title = " ".join(option.inner_text().split())
        if (title and not title.startswith(("请选择", "--")) and not SKIP_WORDS.fullmatch(title)
                and option.is_enabled()):
            found.append({"title": title, "context": title, "locator": option})
    return found


def _boshuo_candidates(page: Any) -> list[dict[str, Any]]:
    if (urlparse(getattr(page, "url", "")).hostname != "job.91boshuo.com"
            or urlparse(page.url).path != "/campusRecruitment"):
        return []
    cards = page.locator(".right-content-item")
    try:
        cards.first.wait_for(state="visible", timeout=15000)
    except Exception:
        return []
    pages = [int(text.strip()) for text in page.locator(".el-pager .number").all_text_contents()
             if text.strip().isdigit()]
    last_page = min(max(pages, default=1), 10)
    found = []
    for page_number in range(1, last_page + 1):
        active = page.locator(".el-pager .number.is-active")
        if active.count() and active.inner_text().strip() != str(page_number):
            first_title = cards.first.locator(".right-content-item-header .title").inner_text().strip()
            page.locator(".el-pager .number").filter(has_text=re.compile(rf"^\s*{page_number}\s*$")).click()
            page.wait_for_function("""old => {
              const active = document.querySelector('.el-pager .number.is-active');
              const title = document.querySelector('.right-content-item .right-content-item-header .title');
              return active?.textContent.trim() === String(old.page) && title?.textContent.trim() !== old.title;
            }""", arg={"page": page_number, "title": first_title}, timeout=10000)
        for index in range(min(cards.count(), 30)):
            card = cards.nth(index)
            title = card.locator(".right-content-item-header .title").inner_text().strip()
            if not title:
                continue
            found.append({"title": title, "context": " ".join(card.inner_text().split())[:700],
                          "page_number": page_number})
    return found


def visible_role_candidates(page: Any, category: str, company: str = "") -> list[dict[str, Any]]:
    if is_hotjob_page(getattr(page, "url", ""), "school", "social"):
        return _hotjob_candidates(page, company)
    site_candidates = _boshuo_candidates(page)
    if site_candidates:
        return site_candidates
    selectors = (
        "a[href]:visible, [role=link]:visible, button:visible, [role=button]:visible",
        "[class*='job-item']:visible, [class*='job-card']:visible, "
        "[class*='position-item']:visible, [class*='position-card']:visible, "
        "[data-job-id]:visible, [data-position-id]:visible",
    )
    found = []
    for selector in selectors:
        controls = page.locator(selector)
        for index in range(min(controls.count(), 250)):
            control = controls.nth(index)
            try:
                lines = [" ".join(line.split()) for line in control.inner_text(timeout=1000).splitlines() if line.strip()]
                title = lines[0] if lines else ""
                if (not 2 <= len(title) <= 70 or SKIP_WORDS.fullmatch(title)
                        or not (title == category or ROLE_WORDS.search(title) or selector == selectors[1])):
                    continue
                context = control.evaluate("""element => {
                  const root = element.closest('li, article, [class*="job"], [class*="Job"], [class*="position"], [class*="Position"]') || element.parentElement;
                  return (root?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 700);
                }""")
                href = control.get_attribute("href", timeout=1000)
                context = context or title
                if selector == selectors[1] and any(
                    item["title"] == title and item["context"] == context and (not href or item["href"] == href)
                    for item in found
                ):
                    continue
                found.append({"title": title, "context": context, "locator": control, "href": href})
            except Exception:
                continue
    return found[:80]


def click_role_candidate(page: Any, candidate: dict[str, Any]) -> bool:
    if card_id := candidate.get("hotjob_id"):
        if page.url != candidate["list_url"]:
            page.goto(candidate["list_url"], wait_until="domcontentloaded", timeout=20000)
        title = page.locator(f'{HOTJOB_CARDS}[id="{card_id}"] .pos-title-item')
        title.wait_for(state="visible", timeout=20000)
        if title.inner_text().strip() != candidate["title"]:
            raise UnsafeRoleDetail("岗位列表已更新，点击目标与候选岗位不一致")
        with page.expect_popup(timeout=15000) as popup:
            title.click()
        detail = popup.value
        detail.wait_for_url(lambda url: dict(parse_qsl(urlparse(str(url)).query)).get("postId") == card_id,
                            timeout=15000)
        parsed = urlparse(detail.url)
        if (parsed.scheme != "https" or parsed.hostname != urlparse(page.url).hostname
                or not is_hotjob_page(detail.url, "posDetail")):
            raise UnsafeRoleDetail("岗位详情已跳转到其他页面")
        detail.get_by_text(candidate["title"], exact=True).first.wait_for(state="visible", timeout=15000)
        return True
    page_number = candidate.get("page_number")
    if page_number is None:
        control = candidate["locator"]
        lines = [" ".join(line.split()) for line in control.inner_text(timeout=5000).splitlines() if line.strip()]
        if not lines or lines[0] != candidate["title"]:
            raise UnsafeRoleDetail("岗位列表已更新，点击目标与候选岗位不一致")
        if control.get_attribute("target", timeout=5000) == "_blank":
            with page.expect_popup(timeout=10000) as popup:
                control.click(timeout=10000)
            popup.value.wait_for_load_state("domcontentloaded", timeout=10000)
        else:
            control.click(timeout=10000)
        return False
    active = page.locator(".el-pager .number.is-active")
    if not active.count() or active.inner_text().strip() != str(page_number):
        page.locator(".el-pager .number").filter(has_text=re.compile(rf"^\s*{page_number}\s*$")).click()
    title = page.get_by_text(candidate["title"], exact=True)
    title.wait_for(state="visible", timeout=10000)
    cards = page.locator(".right-content-item").filter(has=title)
    if cards.count() != 1:
        raise UnsafeRoleDetail("推荐岗位在页面上不唯一，无法确认点击目标")
    cards.click()
    page.wait_for_url(lambda url: urlparse(str(url)).path == "/jobDetail", timeout=10000)
    page.locator(".box-align-content").first.wait_for(state="visible", timeout=15000)
    if candidate["title"] not in page.locator("body").inner_text():
        raise UnsafeRoleDetail("岗位详情标题与所选岗位不一致")
    candidate["description"] = _boshuo_description(page)
    return True


def _boshuo_description(page: Any) -> str:
    labels = page.locator(".box-align-title").all_text_contents()
    values = page.locator(".box-align-content").all_text_contents()
    return "\n".join(
        f"{labels[index].strip()}：{value.strip()}" if index < len(labels) and labels[index].strip()
        else value.strip() for index, value in enumerate(values)
        if value.strip()
    )


def _detail_context(content: str) -> str:
    if len(content) <= 2400:
        return content
    starts = [0, *(marker.start() for marker in DETAIL_LABEL.finditer(content) if marker.start()), len(content)]
    sections = [content[start:end].strip() for start, end in zip(starts, starts[1:]) if content[start:end].strip()]
    if len(sections) < 2:
        return content[:2400]
    limit = 2300 // len(sections)
    return "\n".join(section[:limit] for section in sections)


def _read_generic_detail(page: Any, candidate: dict[str, Any]) -> tuple[str, str]:
    list_url = page.url
    host = urlparse(list_url).hostname

    def allowed(url: str) -> bool:
        parsed = urlparse(url)
        return (parsed.scheme == "https" and parsed.hostname == host) or same_http_origin(url, list_url)

    href = candidate.get("href") or ""
    detail_url = urljoin(list_url, href) if href and not href.startswith("#") else ""
    destination = urlparse(detail_url)
    if destination.scheme in {"http", "https"} and not allowed(detail_url):
        raise UnsafeRoleDetail("岗位详情链接不在当前招聘网站")
    original_tabs = page.context.pages
    direct_link = destination.scheme in {"http", "https"} and detail_url != list_url
    separate_tab = False
    try:
        if direct_link:
            detail = page.context.new_page()
            detail.goto(detail_url, wait_until="domcontentloaded", timeout=15000)
        else:
            click_role_candidate(page, candidate)
            popup = next((tab for tab in page.context.pages if tab not in original_tabs), None)
            separate_tab = popup is not None
            detail = popup or page
        if detail.url == "about:blank":
            detail.wait_for_url(lambda url: allowed(str(url)), timeout=5000)
        if not allowed(detail.url):
            raise UnsafeRoleDetail("岗位详情跳转到了其他网站")
        detail.get_by_text(DETAIL_LABEL).first.wait_for(state="visible", timeout=5000)
        body = detail.locator("body").inner_text(timeout=5000)
        if candidate["title"] not in " ".join(body.split()):
            raise UnsafeRoleDetail("岗位详情标题与列表不一致")
        markers = list(DETAIL_LABEL.finditer(body))
        starts = [*(marker.start() for marker in markers), len(body)]
        content = "\n".join(body[start:end].strip() for start, end in zip(starts, starts[1:]))
        if not content:
            raise ValueError("岗位详情未显示职责或要求")
        return content, detail.url
    finally:
        for tab in page.context.pages:
            if tab not in original_tabs:
                tab.close()
        if page.url != list_url or (not direct_link and not separate_tab):
            page.goto(list_url, wait_until="domcontentloaded", timeout=30000)


def read_role_details(page: Any, candidates: list[dict[str, Any]],
                      report=None, check_cancelled=None) -> list[dict[str, Any]]:
    list_url = page.url
    enriched = []
    try:
        for index, candidate in enumerate(candidates, 1):
            if check_cancelled:
                check_cancelled()
            if report:
                report(index, len(candidates), candidate["title"])
            if page.url != list_url:
                page.goto(list_url, wait_until="domcontentloaded", timeout=30000)
            try:
                if candidate.get("page_number") is None:
                    content, url = _read_generic_detail(page, candidate)
                    summary = candidate["context"] if candidate.get("hotjob_id") else ""
                    context = _detail_context(f"{summary}\n{content}".strip())
                    enriched.append({**candidate, "context": context,
                                     "description": content, "detail_url": url})
                    continue
                page.locator(".right-content-item").first.wait_for(state="visible", timeout=15000)
                click_role_candidate(page, candidate)
                page.wait_for_url(lambda url: urlparse(str(url)).path == "/jobDetail", timeout=10000)
                details = page.locator(".box-align-content")
                details.first.wait_for(state="visible", timeout=15000)
                body = page.locator("body").inner_text()
                if candidate["title"] not in body:
                    raise UnsafeRoleDetail("岗位详情标题与列表不一致")
                content = candidate.get("description") or _boshuo_description(page)
                if not content:
                    raise ValueError("岗位详情未显示职责或要求")
                enriched.append({**candidate, "context": _detail_context(content),
                                 "description": content, "detail_url": page.url})
            except UnsafeRoleDetail as exc:
                enriched.append({**candidate, "unsafe_detail": True, "detail_error": str(exc)})
            except Exception as exc:
                enriched.append({**candidate, "detail_error": str(exc).splitlines()[0][:160]})
    finally:
        if page.url != list_url:
            page.goto(list_url, wait_until="domcontentloaded", timeout=30000)
            if candidates and candidates[0].get("page_number") is not None:
                page.locator(".right-content-item").first.wait_for(state="visible", timeout=15000)
    return enriched


def choose_role(candidates: list[dict[str, str]], profile: dict[str, str], llm: LLMClient,
                task_id: str | None = None, requested_role: str = "", *,
                recruitment_notice: str | None = None) -> dict[str, Any]:
    if not candidates:
        raise ValueError("招聘页面没有可识别的具体岗位")
    plan, education = _career_preferences(profile)
    prompt = build_role_selection_prompt(plan, education, candidates, requested_role,
                                         recruitment_notice=recruitment_notice)
    metadata = {"task_id": task_id, "task_type": "role_selection"} if task_id else None
    blocked = set()
    for attempt in range(2):
        answer = llm.complete_json(prompt, trace_metadata=metadata, trace_name="select-job-role")
        if not isinstance(answer, dict) or type(answer.get("choice")) is not int:
            raise ModelError("岗位选择结果格式错误")
        index = answer["choice"]
        exclusions = answer.get("blocked_indices", [])
        if not isinstance(exclusions, list) or any(type(i) is not int or not 0 <= i < len(candidates)
                                                   for i in exclusions):
            raise ModelError("硬性条件排除列表格式错误")
        blocked.update(exclusions)
        if index in blocked:
            raise ModelError("模型选中了已明确不符合硬性条件的岗位，已停止投递")
        if index not in (-1, -2) or (index == -1 and len(blocked) == len(candidates)):
            break
        if attempt:
            raise ModelError("模型复选后仍未给出有效岗位，也未确认全部岗位存在硬性冲突，未投递")
        prompt = replace(prompt, system=prompt.system + (
            f"上次未选出岗位。已经明确排除的 index 为 {sorted(blocked)}。"
            "请重新比较其余岗位，资料缺失只在理由中说明。必须给出一个可选 index，全部硬性冲突时列出所有排除项并返回 -1。"
        ))
    reason = answer.get("reason")
    reason = reason.strip()[:300] if isinstance(reason, str) else ""
    if index == -1:
        raise NoSuitableRole(reason or "全部候选岗位均存在明确的硬性条件冲突")
    if not 0 <= index < len(candidates):
        raise ModelError("模型选择了候选列表之外的岗位")
    selected = candidates[index]
    return {"index": index, "title": selected["title"], "reason": reason}


def _career_preferences(profile: dict[str, str]) -> tuple[str, dict[str, str]]:
    return profile.get("career_plan_text", "").strip(), {key: profile.get(key, "") for key in (
        "highest_education", "highest_education_period", "undergraduate_major", "masters_major", "doctorate_major",
        "undergraduate_major_code", "masters_major_code", "doctorate_major_code",
    )}


def shortlist_role_titles(titles: list[str], profile: dict[str, str], llm: LLMClient,
                          task_id: str | None = None, requested_role: str = "") -> list[int]:
    prompt = build_role_selection_prompt(*_career_preferences(profile), [{"title": title} for title in titles],
                                         requested_role, shortlist=True)
    answer = llm.complete_json(prompt, trace_metadata={"task_id": task_id, "task_type": "role_selection"} if task_id else None,
                               trace_name="shortlist-job-titles")
    choices = answer.get("choices") if isinstance(answer, dict) else None
    if (not isinstance(choices, list) or len(choices) > ROLE_SHORTLIST_LIMIT
            or any(type(index) is not int or not 0 <= index < len(titles) for index in choices)
            or len(set(choices)) != len(choices)):
        raise ModelError("岗位名称初筛结果超出候选列表或格式有误")
    return choices
