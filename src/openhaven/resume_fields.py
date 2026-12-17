"""从已保存的资料生成可核对的站内简历字段。"""
from __future__ import annotations

import re


_SECTIONS = {
    "education": "教育经历|教育背景|学习经历|学历教育",
    "campus": "校园经历|在校经历|校园实践|学生工作|社团经历",
    "awards": "获奖情况|获奖经历|荣誉奖项|所获荣誉|荣誉奖励|学术成果|奖励情况",
    "projects": "项目经历|项目经验|科研项目|项目实践",
    "internships": "实习经历|实习经验|实习实践",
    "employment": "工作经历|工作经验|任职经历",
    "skills": "专业技能|核心技能|技能特长|个人技能|技术技能",
    "certificates": "资格证书|技能证书|专业证书|证书|所获证书",
    "summary": "自我评价|个人优势|个人简介|主要业绩及应聘优势",
    "plan": "对应聘职位的工作设想|工作设想",
    "other": "基本信息|个人信息|联系方式|求职意向|家庭成员|家庭情况|其他信息|兴趣爱好|个人资料",
}
_HEADINGS = {name: key for key, names in _SECTIONS.items() for name in names.split("|")}
_DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)[./年-](\d{1,2})(?:[./月-](\d{1,2}))?(?!\d)")


def _dates(text):
    return ["-".join(x.zfill(2) for x in parts if x) for parts in _DATE.findall(text)]


def _sections(source):
    sections = {}
    active = "other"
    for raw in source.splitlines():
        line = raw.strip().strip("#【】 ").strip()
        key, _, rest = line.replace("：", ":", 1).partition(":")
        heading = _HEADINGS.get("".join(key.split()).strip("【】"))
        if heading:
            active = heading
            line = rest.strip()
        elif re.match(r"^(?:电话|手机(?:号码?)?|邮箱|身份证号?|家庭.*?|户口.*?|籍贯|通讯地址|住址|紧急联系人|政治面貌|婚否|婚姻状况|毕业日期|毕业时间)\s*[：:]", line):
            active = "other"
        if line and active != "other" and not re.search(r"\d{11}|@|身份证|家庭地址|户口所在地", line):
            sections.setdefault(active, []).append(line)
    return {key: "\n".join(lines) for key, lines in sections.items()}


def _excerpt(text, limit=500):
    if len(text) <= limit:
        return text
    end = max(text.rfind(mark, 0, limit) for mark in ("。", "\n", "！"))
    return text[:end + 1].strip() if end > 0 else ""


def education_rows(contact):
    source = _sections(contact.get("resume_text", "")).get("education", "")
    degrees = (("doctorate", "博士"), ("masters", "硕士"), ("undergraduate", "本科"))
    highest = contact.get("highest_education", "")
    rows = []
    for key, degree in degrees:
        school = contact.get(key + "_school", "").strip()
        major = contact.get(key + "_major", "").strip()
        if not school and not major:
            continue
        period = contact.get("highest_education_period", "") if degree in highest else ""
        lines = [line for line in source.splitlines() if school and school in line and
                 (degree in line or (major and major in line and not re.search("本科|硕士|博士", line)))]
        dates = _dates(period or (lines[0] if len(lines) == 1 else ""))
        row = {"school": school, "major": major, "education_level": degree}
        if len(dates) == 2:
            row.update(start=dates[0], end=dates[1])
        if len(lines) == 1:
            for label, field in (("绩点|GPA", "gpa"), ("主修课程", "courses"), ("学校任职情况", "school_role"),
                                 ("取得学位|学位", "degree"), ("是否全日制", "full_time")):
                match = re.search(rf"(?:{label})\s*[：:]\s*([^|｜；;]+)", lines[0])
                if match:
                    row[field] = match[1].strip()
        rows.append(row)
    if all(row.get("start") for row in rows):
        rows.sort(key=lambda row: row["start"], reverse=True)
    return rows


def resume_values(contact, role):
    source = contact.get("resume_text", "")
    values = _sections(source)
    for key, labels in (("home", "家庭详细地址|家庭住址|家庭地址"), ("registered", "户口所在地址|户籍地址|户口所在地"),
                        ("marital", "婚否|婚姻状况"), ("graduation", "毕业时间|毕业日期")):
        match = re.search(rf"(?m)^\s*(?:{labels})\s*[：:]\s*([^\n|｜；;]+)", source)
        if match:
            values[key] = match[1].strip()
    rows = education_rows(contact)
    highest = contact.get("highest_education", "")
    row = next((r for r in rows if not highest or r["education_level"] in highest), None)
    if row:
        values.update({k: v for k, v in row.items() if k not in ("start", "end")})
        if row["school"] and row["major"]:
            values["school_major"] = row["school"] + " " + row["major"]
        if "end" in row:
            values.setdefault("graduation", row["end"])
    dates = _dates(contact.get("highest_education_period", ""))
    if len(dates) == 2:
        values.setdefault("graduation", dates[1])
    if values.get("graduation"):
        dates = _dates(values["graduation"])
        if len(dates) == 1:
            values["graduation"] = dates[0]
    values["strengths"] = _excerpt("\n".join(values[k] for k in
        ("summary", "skills", "projects", "internships", "employment", "awards") if k in values))
    if values.get("plan"):
        values["plan"] = _excerpt(values["plan"])
    elif role and len(role) <= 100:
        values["plan"] = (f"针对{role}岗位，我计划先熟悉所在团队的业务流程、岗位职责和考核要求，"
                          "与同事梳理日常工作中容易出错、耗时较长的环节。"
                          "在明确优先级后，先选一个具体问题试行改进，记录处理过程和结果，"
                          "根据实际反馈调整方案，并把验证有效的方法整理为可复用的操作说明。")
    return values


def resume_key(label):
    label = re.sub(r"[\s*＊:：]|[（(][^()（）]*[）)]", "", label)
    if label in _HEADINGS and _HEADINGS[label] != "other":
        return _HEADINGS[label] if label != "主要业绩及应聘优势" else "strengths"
    for key, pattern in (
        ("school_major", "毕业院校及专业|毕业学校及专业|毕业院校和专业"),
        ("school", "毕业院校|毕业学校|所在院校|学校名称|就读院校|学校"),
        ("major", "所学专业|专业名称|专业"),
        ("graduation", "毕业时间|毕业日期|毕业年月|预计毕业时间"),
        ("education_level", "取得学历|学历|学历层次"), ("degree", "取得学位|学位"),
        ("full_time", "是否全日制"), ("school_role", "学校任职情况"),
        ("start", "入学时间|学习经历开始|学习开始时间|开始时间|起始时间"),
        ("end", "学习结束时间|结束时间|终止时间"),
        ("gpa", "绩点|GPA"), ("courses", "主修课程"),
        ("home", "家庭详细地址|家庭住址|家庭地址"), ("registered", "户口所在地址|户籍地址|户口所在地"),
        ("marital", "婚否|婚姻状况"), ("strengths", "应聘优势|主要业绩|个人优势"),
        ("skills", "专业技能描述|技能描述"), ("certificates", "获证情况|职业资格证书"),
    ):
        if re.fullmatch(pattern, label):
            return key
    return None
