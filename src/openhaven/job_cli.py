from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .job_apply import SiteConfig, apply_job
from .candidate_info import normalize_contact_overrides
from .lark_jobs import DEFAULT_BASE_URL, LarkJobs
from .storage import open_state_store


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="读取飞书岗位并投递")
    subparsers = parser.add_subparsers(dest="command", required=True)
    jobs_parser = subparsers.add_parser("jobs", help="列出飞书视图中的岗位")
    jobs_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    jobs_parser.add_argument("--keyword", help="按公司名称搜索")
    jobs_parser.add_argument("--role", help="按招聘岗位搜索")
    jobs_parser.add_argument("--major", help="按专业要求搜索")
    jobs_parser.add_argument("--limit", type=int, default=20)

    apply_parser = subparsers.add_parser("apply", help="投递一条飞书记录中的岗位")
    apply_parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    apply_parser.add_argument("--record-id", required=True)
    apply_parser.add_argument("--role", required=True, help="表中招聘岗位的准确名称")
    apply_parser.add_argument("--contact", help="姓名、邮箱、电话等表单值 JSON")
    apply_parser.add_argument("--site-config", required=True, help="目标站点表单选择器 JSON")
    apply_parser.add_argument("--state", default=".openhaven/state.json")
    apply_parser.add_argument("--browser-profile", default=".openhaven/browser-profile")
    apply_parser.add_argument("--pause-for-login", action="store_true", help="登录后手动按回车继续")

    args = parser.parse_args(argv)
    try:
        source = LarkJobs(args.base_url)
        if args.command == "jobs":
            jobs, has_more = source.list_jobs(args.limit, args.keyword, args.role, args.major)
            output = {"jobs": [job.to_dict() for job in jobs], "has_more": has_more}
        else:
            state = open_state_store(args.state)
            contact = state.get_candidate_info()
            if args.contact:
                contact.update(normalize_contact_overrides(json.loads(Path(args.contact).read_text(encoding="utf-8"))))
            output = apply_job(
                job=source.get_job(args.record_id),
                role=args.role,
                contact=contact,
                site=SiteConfig.from_file(args.site_config),
                state=state,
                browser_profile=args.browser_profile,
                pause_for_login=args.pause_for_login,
            )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
