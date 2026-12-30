"""判断层入口：把公告正文 → 条款切片 → 五槽位 → 三档结论，一次跑完。

刻意不做的事：不抓取、不生成 Word、不写数据库。阶段一先证明「判断本身可信」，
接进主链路是下一步；这样规则出问题不会污染现有增量账本。
"""

from __future__ import annotations

from datetime import date

from app.judge.clauses import ClauseSet, split_clauses
from app.judge.profile import CompanyProfile, profile_hash
from app.judge.rules import DISCLAIMER, V_LIKELY, V_PASS, V_RISK, analyze_clause, is_requirement


def judge_text(
    full_text: str,
    profile: CompanyProfile | None = None,
    now_year: int | None = None,
    limit: int | None = None,
) -> dict:
    """返回可直接 JSON 化的判断结果；limit 用于演示时只取前 N 条。"""
    clause_set: ClauseSet = split_clauses(full_text or "")
    current_year = now_year or date.today().year
    items: list[dict] = []
    for clause in clause_set.clauses:
        if not is_requirement(clause.text):
            continue
        judgement = analyze_clause(clause, profile, current_year)
        items.append(
            {
                "index": len(items) + 1,
                "clause_index": clause.index,
                "package_scope": judgement.slots.get("package_scope", "未标注"),
                "heading": clause.heading,
                "clause_type": judgement.slots.get("clause_type", ""),
                "subject": judgement.slots.get("subject", ""),
                "operator_value": judgement.slots.get("operator_value", ""),
                "precondition": judgement.slots.get("precondition", ""),
                "clause": clause.text,
                "verdict": judgement.verdict,
                "reason": judgement.reason,
                "start": clause.start,
                "end": clause.end,
            }
        )
        if limit and len(items) >= limit:
            break

    summary = {V_PASS: 0, V_LIKELY: 0, V_RISK: 0}
    for item in items:
        summary[item["verdict"]] = summary.get(item["verdict"], 0) + 1
    return {
        "total": len(items),
        "summary": summary,
        "profile_name": profile.name if profile else "",
        "profile_hash": profile_hash(profile),
        "now_year": current_year,
        "disclaimer": DISCLAIMER,
        "items": items,
    }
