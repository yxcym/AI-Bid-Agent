# -*- coding: utf-8 -*-
"""判断层干跑：拿一份公告正文和一份企业画像，看每条资格条件会怎么判。

用法：
    python scripts/judge_dryrun.py --text 公告.txt
    python scripts/judge_dryrun.py --text 公告.txt --profile config/company_profile.yaml
    python scripts/judge_dryrun.py --text 公告.txt --profile config/company_profile.yaml --json

不抓网、不写库、不出 Word——只验证判断口径，方便答辩时现场跑一段。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.judge import ProfileError, judge_text, load_profile  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="资格条件逐条判断（干跑）")
    parser.add_argument("--text", required=True, help="公告正文 txt 文件路径")
    parser.add_argument("--profile", default="", help="企业画像 YAML；不传则只抽取要求")
    parser.add_argument("--limit", type=int, default=0, help="只输出前 N 条")
    parser.add_argument("--json", action="store_true", help="输出 JSON，便于接前端")
    args = parser.parse_args(argv)

    text_path = Path(args.text)
    if not text_path.exists():
        print(f"正文文件不存在：{text_path}")
        return 1
    profile = None
    if args.profile:
        try:
            profile = load_profile(args.profile)
        except ProfileError as exc:
            print(f"画像不合法：{exc}")
            return 1

    result = judge_text(
        text_path.read_text(encoding="utf-8", errors="ignore"),
        profile=profile,
        limit=args.limit or None,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    summary = result["summary"]
    print(f"条款 {result['total']} 条：明确符合 {summary['规则明确符合']} / "
          f"倾向符合 {summary['倾向符合（需人工核对）']} / 风险或待核实 {summary['不满足风险或待人工核实']}")
    print(f"画像：{result['profile_name'] or '未配置'}（hash {result['profile_hash'][:12] or '-'}）")
    for item in result["items"]:
        print("")
        print(f"[{item['index']}] {item['clause_type']} / 主体：{item['subject']} / {item['package_scope']}")
        print(f"  原文：{item['clause']}")
        print(f"  结论：{item['verdict']}")
        print(f"  依据：{item['reason']}")
    print("")
    print(result["disclaimer"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
