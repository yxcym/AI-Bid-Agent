"""AI 判断层（阶段一：投标资格条件逐条匹配）。

对外只暴露四个东西：条款切片、企业画像、单条判断、整体判断。
阶段一不接主链路、不调用模型；下一步再在这层之上加模型复核与前端卡片。
"""

from app.judge.clauses import Clause, ClauseSet, split_clauses
from app.judge.profile import CompanyProfile, ProfileError, load_profile, profile_from_dict, profile_hash
from app.judge.rules import DISCLAIMER, analyze_clause
from app.judge.service import judge_text

__all__ = [
    "Clause",
    "ClauseSet",
    "CompanyProfile",
    "DISCLAIMER",
    "ProfileError",
    "analyze_clause",
    "judge_text",
    "load_profile",
    "profile_from_dict",
    "profile_hash",
    "split_clauses",
]
