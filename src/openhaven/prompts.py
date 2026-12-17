from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .models import AgentRequest, CandidateProfile, Evidence
from .prompt_config import (
    APPLICATION_FLOW_INPUT_LABELS, APPLICATION_FLOW_SCHEMA, APPLICATION_FLOW_SYSTEM, BASE_RULES,
    IMAGE_OCR_SCHEMA, IMAGE_OCR_SYSTEM, IMAGE_OCR_USER,
    RESPONSE_SCHEMA, ROLE_SELECTION_INPUT_LABELS,
    ROLE_SELECTION_SCHEMA, ROLE_SELECTION_SYSTEM,
    ROLE_DETAIL_SHORTLIST_RULES, ROLE_SHORTLIST_SCHEMA, ROLE_SHORTLIST_SYSTEM,
    RESUME_OPTIMIZE_REPAIR, RESUME_OPTIMIZE_SCHEMA, RESUME_OPTIMIZE_SYSTEM, STYLE_RULES, WORKFLOW_RULES,
)


@dataclass(frozen=True, slots=True)
class PromptPackage:
    system: str
    user: str
    schema_hint: dict[str, Any]
    capture_trace_content: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "user": self.user,
            "schema_hint": self.schema_hint,
        }


def build_prompt_package(
    request: AgentRequest,
    profile: CandidateProfile,
    jd_evidence: list[Evidence],
    prior_context: dict[str, Any] | None = None,
    repair_context: dict[str, Any] | None = None,
) -> PromptPackage:
    system = "\n\n".join(
        [BASE_RULES, STYLE_RULES[request.style], WORKFLOW_RULES[request.workflow]]
    )
    body = {
        "workflow": request.workflow.value,
        "style": request.style.value,
        "application_id": request.application_id,
        "plain_text": request.plain_text,
        "candidate_evidence": [
            {
                "id": item.id,
                "category": item.category,
                "text": item.text,
            }
            for item in profile.evidence
        ],
        "candidate_preferences": {
            "target_roles": profile.target_roles,
            "preferred_regions": profile.preferred_regions,
            "avoided_roles": profile.avoided_roles,
            "travel_preference": profile.travel_preference,
        },
        "jd_evidence": [
            {"id": item.id, "category": item.category, "text": item.text}
            for item in jd_evidence
        ],
        "prior_context": prior_context or {},
        "task_payload": request.payload,
    }
    if repair_context:
        body["repair"] = repair_context
    user = json.dumps(body, ensure_ascii=False, indent=2)
    return PromptPackage(system=system, user=user, schema_hint=RESPONSE_SCHEMA)


def build_role_selection_prompt(
    plan: str, education: dict[str, str], candidates: list[dict[str, str]], requested_role: str = "",
    *, shortlist: bool = False, recruitment_notice: str | None = None,
) -> PromptPackage:
    if shortlist:
        system = ROLE_SHORTLIST_SYSTEM + (ROLE_DETAIL_SHORTLIST_RULES if requested_role else "")
        schema = ROLE_SHORTLIST_SCHEMA
    else:
        system, schema = ROLE_SELECTION_SYSTEM, ROLE_SELECTION_SCHEMA
    return PromptPackage(
        system=system,
        user=json.dumps({
            ROLE_SELECTION_INPUT_LABELS["target"]: requested_role,
            ROLE_SELECTION_INPUT_LABELS["plan"]: plan[:12000],
            ROLE_SELECTION_INPUT_LABELS["education"]: education,
            **({"招聘公告": recruitment_notice} if recruitment_notice is not None else {}),
            ROLE_SELECTION_INPUT_LABELS["candidates"]: [
                {"index": i, "title": item["title"],
                 **({} if shortlist else {"context": (item.get("context") or item["title"])[:2400]})}
                for i, item in enumerate(candidates)
            ],
        }, ensure_ascii=False),
        schema_hint=schema,
    )


def build_resume_optimization_prompt(resume_text: str, role: str, jd_text: str,
                                     error: str = "", *, requirements: tuple[str, ...] = (),
                                     rebuild_context: dict[str, Any] | None = None) -> PromptPackage:
    system = RESUME_OPTIMIZE_SYSTEM
    inputs: dict[str, Any] = {"基本简历": resume_text, "目标岗位": role, "岗位描述": jd_text}
    if requirements:
        system += "\n逐项对照核验要求，从基本简历中选择真实经历作为证据，不得编造缺失的经历或资格。只有专业或学历要求时，如实保留所学专业、学位与相关项目，不推测职责。"
        inputs["核验要求"] = requirements
    if rebuild_context is not None:
        system += ("\n局部返修未能生成有效改动。根据返修资料，从基本简历重新筛选岗位证据并生成完整版本。"
                   "先为未覆盖的岗位要求寻找原文，再决定更换项目、调整顺序或重写项目中的具体职责和成果。"
                   "保留已核对的匹配依据和教育事实。超页时压缩重复背景，内容不足时补充可核验的具体工作。"
                   "版式有问题时按栏目要求重写对应条目。没有原文支持的经历或资质仍应省略。"
                   "返修资料只用于诊断，所有事实仍以基本简历为准。")
        inputs["返修资料"] = rebuild_context
    if error:
        system += "\n" + RESUME_OPTIMIZE_REPAIR.format(error=error)
    return PromptPackage(
        system=system,
        user=json.dumps(inputs, ensure_ascii=False),
        schema_hint=RESUME_OPTIMIZE_SCHEMA,
        capture_trace_content=False,
    )


def build_image_ocr_prompt(count: int) -> PromptPackage:
    return PromptPackage(
        system=IMAGE_OCR_SYSTEM,
        user=IMAGE_OCR_USER.format(count=count),
        schema_hint=IMAGE_OCR_SCHEMA,
    )


def build_application_flow_prompt(
    title: str, source: str, links: list[dict[str, str]], image_count: int, truncated: bool,
) -> PromptPackage:
    return PromptPackage(
        system=APPLICATION_FLOW_SYSTEM,
        user=json.dumps({
            APPLICATION_FLOW_INPUT_LABELS["title"]: title,
            APPLICATION_FLOW_INPUT_LABELS["content"]: source,
            APPLICATION_FLOW_INPUT_LABELS["links"]: links[:100],
            APPLICATION_FLOW_INPUT_LABELS["image_count"]: image_count,
            APPLICATION_FLOW_INPUT_LABELS["truncated"]: truncated,
        }, ensure_ascii=False),
        schema_hint=APPLICATION_FLOW_SCHEMA,
    )


def jd_to_evidence(jd_text: str) -> list[Evidence]:
    chunks = [line.strip(" -•\t") for line in jd_text.splitlines() if line.strip()]
    if not chunks and jd_text.strip():
        chunks = [jd_text.strip()]
    return [
        Evidence(
            id=f"jd.{index:03d}",
            category="job_requirement",
            text=chunk,
            origin="jd",
        )
        for index, chunk in enumerate(chunks, start=1)
    ]

