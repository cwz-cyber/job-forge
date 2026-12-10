from __future__ import annotations

import re
from collections import Counter
from typing import Any


FIELD_PATTERNS = (
    ("undergraduate_major_code", r"本科.*(?:专业代码|专业编码)"),
    ("masters_major_code", r"硕士.*(?:专业代码|专业编码)"),
    ("doctorate_major_code", r"博士.*(?:专业代码|专业编码)"),
    ("undergraduate_school", r"本科.*(?:学校|院校)"),
    ("masters_school", r"硕士.*(?:学校|院校)"),
    ("doctorate_school", r"博士.*(?:学校|院校)"),
    ("undergraduate_major", r"本科.*专业"),
    ("masters_major", r"硕士.*专业"),
    ("doctorate_major", r"博士.*专业"),
    ("highest_education_period", r"最高学历.*(?:起止时间|起止日期|就读时间)"),
    ("highest_education", r"最高学历|学历学位"),
    ("intended_direction", r"意向.*(?:方向|类别)|培养方向"),
    ("id_number", r"身份证(?:号|号码)|证件号码|id.?number"),
    ("birth_month", r"出生年月|出生日期|生日"),
    ("native_place", r"籍贯"),
    ("political_status", r"政治面貌"),
    ("gender", r"性别"),
    ("ethnicity", r"民族"),
    ("phone", r"手机号|手机号码|联系电话|联系方式|phone|mobile"),
    ("email", r"邮箱|电子邮件|e.?mail"),
    ("name", r"真实姓名|姓名|full.?name|^name$"),
)

INSPECT_FORM = r"""() => {
  const text = node => (node?.textContent || '').replace(/\s+/g, ' ').trim();
  const labelFor = el => [...document.querySelectorAll('label[for]')].find(label => label.htmlFor === el.id);
  const group = el => el.closest('.field, .el-form-item, .form-group, fieldset, [role="group"], [role="radiogroup"], .question');
  const label = el => {
    const row = el.closest('tr');
    const rowTitle = row?.querySelector('.rowtitlediv, .itemTitleSpan, th, td:first-child');
    if (text(rowTitle)) return text(rowTitle);
    const container = group(el);
    const title = container?.querySelector('.topichtml, .field-label, .el-form-item__label, legend, .question-title');
    if (el.type === 'radio' && text(title)) return text(title);
    const ownLabel = labelFor(el) || el.closest('label');
    if (text(ownLabel)) return text(ownLabel);
    return text(title) || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  return [...document.querySelectorAll('input, textarea, select')].map(el => {
    const radio = el.type === 'radio';
    const option = radio && (labelFor(el) || el.closest('.ui-radio')?.querySelector('.label') || el.closest('label'));
    return {
      id: el.id, name: el.name, tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(),
      label: label(el), option: text(option), value: el.value, checked: !!el.checked,
      readonly: !!el.readOnly, disabled: !!el.disabled,
      dataRole: el.getAttribute('data-role') || '', className: el.className || '',
      visible: !!(el.getClientRects().length),
      options: el.tagName === 'SELECT' ? [...el.options].map(item => text(item)) : [],
    };
  });
}"""

SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _field_key(label: str) -> str | None:
    clean = re.sub(r"^\s*\*?\s*\d+[.、．]\s*", "", label).strip()
    if re.search(r"紧急|家属|亲属|父亲|母亲|配偶|推荐人|介绍人|单位|公司|企业|招聘方|英文姓名|联系人姓名|联系人电话", clean):
        return None
    for key, pattern in FIELD_PATTERNS:
        if re.search(pattern, clean, re.I):
            return key
    return None


def _locator(page: Any, item: dict[str, Any]) -> Any | None:
    for attribute in ("id", "name"):
        value = item.get(attribute) or ""
        if SAFE_IDENTIFIER.fullmatch(value):
            locator = page.locator(f'[{attribute}="{value}"]')
            if locator.count() == 1:
                return locator
    return None


def _choice(value: str, key: str) -> str:
    if key == "highest_education":
        return {"硕士": "硕士研究生", "博士": "博士研究生"}.get(value, value)
    return value


def _fill_month_picker(page: Any, field: Any, value: str) -> bool:
    match = re.fullmatch(r"(\d{4})[-./年](\d{1,2})月?", value)
    if not match:
        return False
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return False
    try:
        field.click()
        picker = page.locator(".layui-laydate:visible")
        if picker.count() != 1:
            return False
        picker.locator(".layui-laydate-header [lay-type=year]").click()
        for _ in range(12):
            years = [int(text) for text in picker.locator(".laydate-year-list li").all_text_contents()
                     if text.strip().isdigit()]
            if year in years:
                break
            if not years:
                return False
            picker.locator(".laydate-prev-y" if year < min(years) else ".laydate-next-y").click()
        else:
            return False
        picker.locator(f'.laydate-year-list li[lay-ym="{year}"]').click()
        picker.locator(f'.laydate-month-list li[lay-ym="{month - 1}"]').click()
        picker.locator(".laydate-btns-confirm").click()
        return bool(re.match(rf"^{year}[-./年]0?{month}(?:月|$)", field.input_value()))
    except Exception:
        return False


def _fill_city_picker(page: Any, field: Any, value: str) -> bool:
    try:
        field.click()
        province = page.locator('select[name="province"]')
        city = page.locator('select[name="city"]')
        if province.count() != 1 or city.count() != 1:
            return False
        provinces = [text.strip() for text in province.locator("option").all_text_contents()]
        raw = re.sub(r"\s+", "", value)
        province_name = next((name for name in sorted(provinces, key=len, reverse=True)
                              if name and raw.startswith(name)), None)
        if not province_name:
            return False
        remainder = raw[len(province_name):]
        remainder = re.sub(r"^(?:壮族自治区|回族自治区|维吾尔自治区|特别行政区|自治区|省|市)", "", remainder)
        province_control = page.locator('select[name="province"] + .select2 .select2-selection')
        city_control = page.locator('select[name="city"] + .select2 .select2-selection')
        if province_control.count() != 1 or city_control.count() != 1:
            return False
        province_control.click()
        page.get_by_role("option", name=province_name, exact=True).click()
        city.locator("option").nth(1).wait_for(state="attached", timeout=3000)
        cities = [text.strip() for text in city.locator("option").all_text_contents()]
        city_name = next((name for name in cities if name and name != "请选择城市"
                          and name.removesuffix("市") == remainder.removesuffix("市")), None)
        if not city_name:
            return False
        city_control.click()
        page.get_by_role("option", name=city_name, exact=True).click()
        confirm = page.locator(".layer_save_btn a")
        if confirm.count() != 1:
            return False
        confirm.click()
        result = field.input_value()
        return province_name in result and city_name in result
    except Exception:
        return False


def fill_known_fields(page: Any, contact: dict[str, Any]) -> list[str]:
    """Fill only uniquely labelled, editable controls; leave uncertain fields to the user."""
    items = page.evaluate(INSPECT_FORM)
    candidates = []
    for item in items:
        key = _field_key(str(item.get("label") or ""))
        value = str(contact.get(key) or "").strip() if key else ""
        if key and value and not item.get("disabled") and item.get("type") not in {"hidden", "file", "checkbox"}:
            candidates.append((item, key, _choice(value, key)))

    counts = Counter(key for item, key, _ in candidates if item.get("type") != "radio")
    radio_groups: dict[str, set[str]] = {}
    for item, key, _ in candidates:
        if item.get("type") == "radio":
            radio_groups.setdefault(key, set()).add(str(item.get("name") or ""))
    filled = []
    for item, key, value in candidates:
        kind = item.get("type")
        if kind == "radio":
            if len(radio_groups[key]) != 1:
                continue
            if item.get("checked") or str(item.get("option") or "").strip() != value:
                continue
            group = [other for other, other_key, _ in candidates
                     if other_key == key and other.get("type") == "radio" and other.get("name") == item.get("name")]
            if any(other.get("checked") for other in group):
                continue
            identifier = item.get("id") or ""
            if SAFE_IDENTIFIER.fullmatch(identifier):
                label = page.locator(f'[for="{identifier}"]')
                if label.count() == 1:
                    label.click()
                    filled.append(key)
            continue
        if counts[key] != 1 or not item.get("visible") or str(item.get("value") or "").strip():
            continue
        field = _locator(page, item)
        if field is None:
            continue
        if item.get("readonly"):
            if key == "birth_month" and (item.get("dataRole") == "datebox" or "datebox" in item.get("className", "")):
                if _fill_month_picker(page, field, value):
                    filled.append(key)
            elif key == "native_place" and _fill_city_picker(page, field, value):
                filled.append(key)
            continue
        if item.get("tag") == "select":
            if value in item.get("options", []):
                field.select_option(label=value)
                filled.append(key)
        elif kind not in {"radio", "submit", "button", "reset"}:
            field.fill(value)
            filled.append(key)
    return filled
