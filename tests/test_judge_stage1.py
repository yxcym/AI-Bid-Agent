# -*- coding: utf-8 -*-
"""判断层阶段一单测：条款切片、五槽位、否定/跨包/主体/评分四类防歪，以及画像校验。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.judge import ProfileError, judge_text, load_profile, profile_from_dict, profile_hash, split_clauses
from app.judge.rules import V_LIKELY, V_PASS, V_RISK

SAMPLE = """第一章 招标公告
一、申请人的资格要求
1. 投标人须具备电子与智能化工程专业承包一级资质。
2. 注册资本不低于5000万元。
3. 本项目不接受联合体投标。
二、评审因素与评分标准
4. 具有ISO9001质量管理体系认证的，得2分。
第2包：智慧园区
5. 投标人须具备电子与智能化工程专业承包二级资质。
6. 项目经理须具备一级建造师证书。
7. 投标人无需提供社保缴纳证明。
"""

PROFILE_DATA = {
    "name": "示例科技有限公司",
    "registered_capital_wan": 6000,
    "established_year": 2015,
    "qualifications": {"电子与智能化工程专业承包": "一级"},
    "similar_projects": [{"name": "某园区智能化改造", "amount_wan": 860, "year": 2024}],
    "personnel": [{"role": "项目经理", "cert": "一级建造师", "level": "一级"}],
}


def _profile(**overrides):
    data = dict(PROFILE_DATA)
    data.update(overrides)
    return profile_from_dict(data)


def _items_by_text(result, needle: str) -> dict:
    matches = [item for item in result["items"] if needle in item["clause"]]
    assert matches, f"没有找到含「{needle}」的条款：{[i['clause'] for i in result['items']]}"
    return matches[0]


def test_split_clauses_keeps_package_and_heading_context():
    clause_set = split_clauses(SAMPLE)
    by_text = {clause.text: clause for clause in clause_set.clauses}
    first = next(c for t, c in by_text.items() if "电子与智能化工程专业承包一级资质" in t)
    second = next(c for t, c in by_text.items() if "电子与智能化工程专业承包二级资质" in t)
    assert first.package == ""
    assert "资格要求" in first.heading
    assert second.package == "第2包"
    assert "评分" not in second.heading


def test_quote_must_stay_inside_one_clause():
    clause_set = split_clauses(SAMPLE)
    clause = next(c for c in clause_set.clauses if "电子与智能化工程专业承包一级资质" in c.text)
    assert clause_set.quote_in_clause("电子与智能化工程专业承包一级资质", clause)
    # 引文确实在全文里，但不在这条条款里：跨段拼凑必须判 False
    assert clause_set.locate("注册资本不低于5000万元") is not None
    assert not clause_set.quote_in_clause("注册资本不低于5000万元", clause)


def test_numeric_threshold_is_deterministic_only_for_known_profile_value():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    capital = _items_by_text(result, "注册资本不低于5000万元")
    assert capital["verdict"] == V_PASS
    assert "6000" in capital["reason"]

    low = judge_text(SAMPLE, _profile(registered_capital_wan=3000), now_year=2026)
    capital_low = _items_by_text(low, "注册资本不低于5000万元")
    assert capital_low["verdict"] == V_RISK
    assert "差 2000万元" in capital_low["reason"]


def test_qualification_level_and_package_scope():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    first = _items_by_text(result, "专业承包一级资质")
    second = _items_by_text(result, "专业承包二级资质")
    assert first["verdict"] == V_PASS
    assert first["package_scope"] == "未标注"
    assert second["verdict"] == V_PASS
    assert second["package_scope"] == "第2包"


def test_negation_never_gets_pass_even_if_quote_matches():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    item = _items_by_text(result, "无需提供社保")
    assert item["verdict"] == V_RISK
    assert "否定" in item["reason"]


def test_scoring_clause_is_not_a_qualification_gate():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    item = _items_by_text(result, "ISO9001")
    assert item["clause_type"] == "评分加分项"
    assert item["verdict"] != V_PASS


def test_subject_person_cannot_use_company_qualification():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    item = _items_by_text(result, "项目经理须具备")
    assert item["subject"] == "项目经理"
    assert item["verdict"] == V_RISK
    assert "项目经理" in item["reason"] and "企业整体" in item["reason"]


def test_without_profile_only_extracts_requirements():
    result = judge_text(SAMPLE, None, now_year=2026)
    assert result["total"] > 0
    assert all(item["verdict"] == V_RISK for item in result["items"])
    assert any("未配置企业资质画像" in item["reason"] for item in result["items"])


def test_summary_counts_match_items():
    result = judge_text(SAMPLE, _profile(), now_year=2026)
    total = sum(result["summary"].values())
    assert total == result["total"] == len(result["items"])


def test_level_unknown_gives_likely_not_pass():
    profile = _profile(qualifications={"电子与智能化工程专业承包": "已备案"})
    result = judge_text(SAMPLE, profile, now_year=2026)
    item = _items_by_text(result, "专业承包一级资质")
    assert item["verdict"] == V_LIKELY
    assert "等级无法结构化比对" in item["reason"]


def test_profile_validation_rejects_unknown_field():
    with pytest.raises(ProfileError, match="未知字段"):
        profile_from_dict({"name": "示例", "unknown_key": 1})


def test_profile_validation_rejects_bad_capital():
    with pytest.raises(ProfileError, match="registered_capital_wan"):
        profile_from_dict({"name": "示例", "registered_capital_wan": -1})


def test_load_profile_reads_yaml_and_hash_changes_with_value(tmp_path: Path):
    path = tmp_path / "company_profile.yaml"
    path.write_text("name: 示例\nregistered_capital_wan: 1000\n", encoding="utf-8")
    profile = load_profile(path)
    assert profile.name == "示例"
    assert profile_hash(profile) != profile_hash(_profile(registered_capital_wan=1001))
    with pytest.raises(ProfileError, match="不存在"):
        load_profile(tmp_path / "missing.yaml")
