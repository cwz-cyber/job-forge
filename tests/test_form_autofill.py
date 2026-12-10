import sys
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openhaven.form_autofill import _field_key, _fill_city_picker, _fill_month_picker, fill_known_fields  # noqa: E402


def item(identifier, label, *, kind="text", tag="input", value="", option="", name=None,
         visible=True, readonly=False, checked=False, options=None, data_role=""):
    return {
        "id": identifier, "name": name or identifier, "tag": tag, "type": kind,
        "label": label, "option": option, "value": value, "checked": checked,
        "readonly": readonly, "disabled": False, "visible": visible,
        "dataRole": data_role, "className": "",
        "options": options or [],
    }


class FormAutofillTests(unittest.TestCase):
    def test_recognizes_specific_fields_before_broad_labels(self) -> None:
        self.assertEqual(_field_key("本科专业代码"), "undergraduate_major_code")
        self.assertEqual(_field_key("最高学历起止时间（填写示例）"), "highest_education_period")
        self.assertEqual(_field_key("* 4. 身份证号"), "id_number")
        self.assertIsNone(_field_key("个人承诺书"))
        self.assertIsNone(_field_key("紧急联系人姓名"))
        self.assertIsNone(_field_key("上一份工作职位名称"))

    def test_fills_questionnaire_and_ordinary_form_without_replacing_answers(self) -> None:
        fields = [
            item("q1", "1. 姓名"), item("q2", "2. 联系方式"),
            item("q4", "4. 身份证号", value="已填证件号"),
            item("q11_0", "本科毕业学校（全日制）", tag="textarea"),
            item("q6", "出生年月", readonly=True),
            item("q5_1", "性别", kind="radio", option="男", name="q5", visible=False),
            item("q5_2", "性别", kind="radio", option="女", name="q5", visible=False),
            item("q13_1", "意向培养方向", kind="radio", option="法学类", name="q13", visible=False),
            item("q13_8", "意向培养方向", kind="radio", option="人工智能类", name="q13", visible=False),
            item("upload", "个人承诺书", kind="file"),
            item("full_name", "Full Name"),
        ]
        events = []

        class Locator:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def fill(self, value):
                events.append(("fill", self.selector, value))

            def click(self):
                events.append(("click", self.selector))

        class Page:
            def evaluate(self, script):
                return fields

            def locator(self, selector):
                return Locator(selector)

        filled = fill_known_fields(Page(), {
            "name": "张三", "phone": "13800000000", "id_number": "110101199001011234",
            "undergraduate_school": "示例大学", "birth_month": "1990-01", "gender": "男",
            "intended_direction": "人工智能类",
        })
        self.assertEqual(filled, ["phone", "undergraduate_school", "gender", "intended_direction"])
        self.assertEqual(events, [
            ("fill", '[id="q2"]', "13800000000"),
            ("fill", '[id="q11_0"]', "示例大学"),
            ("click", '[for="q5_1"]'),
            ("click", '[for="q13_8"]'),
        ])

    def test_skips_duplicate_labels(self) -> None:
        class Page:
            def evaluate(self, script):
                return [item("name1", "姓名"), item("name2", "姓名")]

            def locator(self, selector):
                raise AssertionError("重复字段不应填写")

        self.assertEqual(fill_known_fields(Page(), {"name": "张三"}), [])

    def test_fills_standard_labelled_form(self) -> None:
        events = []

        class Locator:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def fill(self, value):
                events.append((self.selector, value))

            def select_option(self, **kwargs):
                events.append((self.selector, kwargs["label"]))

        class Page:
            def evaluate(self, script):
                return [
                    item("full_name", "Full Name"),
                    item("education", "最高学历学位", kind="select-one", tag="select",
                         options=["请选择", "硕士研究生", "博士研究生"]),
                ]

            def locator(self, selector):
                return Locator(selector)

        self.assertEqual(fill_known_fields(Page(), {"name": "张三", "highest_education": "硕士"}),
                         ["name", "highest_education"])
        self.assertEqual(events, [('[id="full_name"]', "张三"),
                                  ('[id="education"]', "硕士研究生")])

    def test_readonly_date_and_place_use_widget_adapters(self) -> None:
        class Locator:
            def count(self):
                return 1

        class Page:
            def evaluate(self, script):
                return [item("birth", "出生年月", readonly=True, data_role="datebox"),
                        item("place", "籍贯", readonly=True)]

            def locator(self, selector):
                return Locator()

        with patch("openhaven.form_autofill._fill_month_picker", return_value=True) as month, \
             patch("openhaven.form_autofill._fill_city_picker", return_value=True) as city:
            filled = fill_known_fields(Page(), {"birth_month": "1990-01", "native_place": "浙江杭州"})
        self.assertEqual(filled, ["birth_month", "native_place"])
        self.assertEqual(month.call_args.args[2], "1990-01")
        self.assertEqual(city.call_args.args[2], "浙江杭州")

    def test_month_picker_selects_year_and_month(self) -> None:
        events = []
        year_page = 0

        class Locator:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def locator(self, selector):
                return Locator(selector)

            def all_text_contents(self):
                return [["2019", "2038"], ["1999", "2018"], ["1979", "1990", "1998"]][year_page]

            def click(self):
                nonlocal year_page
                events.append(self.selector)
                if self.selector == ".laydate-prev-y":
                    year_page += 1

            def input_value(self):
                return "1990-01"

        class Page:
            def locator(self, selector):
                return Locator(selector)

        self.assertTrue(_fill_month_picker(Page(), Locator("field"), "1990-01"))
        self.assertEqual(events.count(".laydate-prev-y"), 2)
        self.assertIn('.laydate-year-list li[lay-ym="1990"]', events)
        self.assertIn('.laydate-month-list li[lay-ym="0"]', events)

    def test_city_picker_selects_province_and_city(self) -> None:
        events = []

        class Locator:
            def __init__(self, selector):
                self.selector = selector

            def count(self):
                return 1

            def locator(self, selector):
                return Locator(f"{self.selector} {selector}")

            def all_text_contents(self):
                return ["请选择省份", "浙江", "江苏"] if "province" in self.selector else ["请选择城市", "杭州", "宁波"]

            def nth(self, index):
                return self

            def wait_for(self, **kwargs):
                pass

            def click(self):
                events.append(self.selector)

            def input_value(self):
                return "浙江杭州"

        class Page:
            def locator(self, selector):
                return Locator(selector)

            def get_by_role(self, role, **kwargs):
                return Locator(kwargs["name"])

        self.assertTrue(_fill_city_picker(Page(), Locator("field"), "浙江省杭州市"))
        self.assertIn("浙江", events)
        self.assertIn("杭州", events)
        self.assertEqual(events[-1], ".layer_save_btn a")


if __name__ == "__main__":
    unittest.main()
