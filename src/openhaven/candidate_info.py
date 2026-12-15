from __future__ import annotations

from typing import Any


MAX_RESUME_PHOTO_BYTES = 512 * 1024
RESUME_PROFILE_FIELDS = ("resume_status", "resume_website", "resume_photo")

FIELD_LIMITS = {
    "name": 100, "phone": 32, "email": 254, "id_number": 32,
    "gender": 16, "birth_month": 7, "ethnicity": 40,
    "native_place": 100, "exam_origin": 100, "political_status": 40,
    "highest_education": 40,
    "undergraduate_school": 150, "masters_school": 150, "doctorate_school": 150,
    "undergraduate_major": 150, "undergraduate_major_code": 32,
    "masters_major": 150, "masters_major_code": 32,
    "doctorate_major": 150, "doctorate_major_code": 32,
    "highest_education_period": 40,
    "career_plan_filename": 180, "career_plan_text": 20000,
    "resume_filename": 180, "resume_text": 30000,
    "resume_status": 80, "resume_website": 254,
    "resume_photo": 4 * ((MAX_RESUME_PHOTO_BYTES + 2) // 3) + 32,
}


def normalize_candidate_info(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("用户基本信息格式错误")
    if set(value) - FIELD_LIMITS.keys():
        raise ValueError("用户基本信息包含不支持的字段")
    result = {}
    for field, limit in FIELD_LIMITS.items():
        item = value.get(field, "")
        forbidden = "\x00" if field in {"career_plan_text", "resume_text"} else "\r\n\x00"
        if not isinstance(item, str) or len(item.strip()) > limit or any(char in item for char in forbidden):
            raise ValueError(f"{field} 格式错误")
        result[field] = item.strip()
    return result


def normalize_contact_overrides(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("联系信息格式错误")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or len(key) > 100:
            raise ValueError("联系信息字段格式错误")
        if not isinstance(item, str) or len(item.strip()) > 2048 or any(char in item for char in "\r\n\x00"):
            raise ValueError(f"{key} 格式错误")
        result[key] = item.strip()
    return result
