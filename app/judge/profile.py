"""企业资质画像：AI 判断层的输入前提。

为什么单列一个文件：没有画像时，系统只能回答「招标要什么」；一旦拿不到真实资质就去猜
「你能不能投」，就是替评委下结论。画像默认落在 `config/company_profile.yaml`（已 gitignore），
仓库里只放 `.example` 模板；判断层只读它，不上传、不写日志。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

TOP_LEVEL_KEYS = {
    "name",
    "registered_capital_wan",
    "established_year",
    "qualifications",
    "similar_projects",
    "personnel",
    "is_small_micro",
    "region",
}


class ProfileError(ValueError):
    """画像文件不合法：中文报错并指出字段，启动即暴露，不静默降级。"""


@dataclass
class SimilarProject:
    name: str
    amount_wan: float | None = None
    year: int | None = None
    category: str = ""


@dataclass
class Personnel:
    role: str
    cert: str = ""
    level: str = ""


@dataclass
class CompanyProfile:
    name: str
    registered_capital_wan: float | None = None
    established_year: int | None = None
    qualifications: dict[str, str] = field(default_factory=dict)
    similar_projects: list[SimilarProject] = field(default_factory=list)
    personnel: list[Personnel] = field(default_factory=list)
    is_small_micro: bool | None = None
    region: str = ""


def _as_number(value: Any, field_name: str, *, minimum: float = 0) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileError(f"画像字段 {field_name} 必须是数字（拿到的是 {value!r}）")
    if value < minimum:
        raise ProfileError(f"画像字段 {field_name} 不能小于 {minimum}（拿到的是 {value}）")
    return float(value)


def _as_text(value: Any, field_name: str, *, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ProfileError(f"画像字段 {field_name} 必须是字符串（拿到的是 {value!r}）")
    if required and not text:
        raise ProfileError(f"画像字段 {field_name} 不能为空")
    return text


def profile_from_dict(data: dict[str, Any]) -> CompanyProfile:
    """从 YAML 字典构造画像，字段类型与取值范围全部显式校验。"""
    if not isinstance(data, dict):
        raise ProfileError("画像文件顶层必须是键值映射")
    unknown = set(data) - TOP_LEVEL_KEYS
    if unknown:
        raise ProfileError(f"画像文件有未知字段：{', '.join(sorted(unknown))}")

    name = _as_text(data.get("name"), "name", required=True)
    capital = _as_number(data.get("registered_capital_wan"), "registered_capital_wan")
    year_raw = data.get("established_year")
    established_year: int | None = None
    if year_raw not in (None, ""):
        if isinstance(year_raw, bool) or not isinstance(year_raw, int):
            raise ProfileError(f"画像字段 established_year 必须是整数年份（拿到的是 {year_raw!r}）")
        if not 1900 <= year_raw <= 2100:
            raise ProfileError(f"画像字段 established_year 不在合理范围：{year_raw}")
        established_year = year_raw

    qualifications_raw = data.get("qualifications") or {}
    if not isinstance(qualifications_raw, dict):
        raise ProfileError("画像字段 qualifications 必须是「资质名称: 等级」映射")
    qualifications: dict[str, str] = {}
    for key, value in qualifications_raw.items():
        key_text = _as_text(key, "qualifications 的键", required=True)
        qualifications[key_text] = _as_text(value, f"qualifications[{key_text}]", required=True)

    projects_raw = data.get("similar_projects") or []
    if not isinstance(projects_raw, list):
        raise ProfileError("画像字段 similar_projects 必须是列表")
    projects: list[SimilarProject] = []
    for index, item in enumerate(projects_raw, start=1):
        if not isinstance(item, dict):
            raise ProfileError(f"similar_projects 第 {index} 项必须是映射")
        projects.append(
            SimilarProject(
                name=_as_text(item.get("name"), f"similar_projects[{index}].name", required=True),
                amount_wan=_as_number(item.get("amount_wan"), f"similar_projects[{index}].amount_wan"),
                year=(
                    int(item["year"])
                    if isinstance(item.get("year"), int) and not isinstance(item.get("year"), bool)
                    else None
                ),
                category=_as_text(item.get("category"), f"similar_projects[{index}].category"),
            )
        )

    personnel_raw = data.get("personnel") or []
    if not isinstance(personnel_raw, list):
        raise ProfileError("画像字段 personnel 必须是列表")
    personnel: list[Personnel] = []
    for index, item in enumerate(personnel_raw, start=1):
        if not isinstance(item, dict):
            raise ProfileError(f"personnel 第 {index} 项必须是映射")
        personnel.append(
            Personnel(
                role=_as_text(item.get("role"), f"personnel[{index}].role", required=True),
                cert=_as_text(item.get("cert"), f"personnel[{index}].cert"),
                level=_as_text(item.get("level"), f"personnel[{index}].level"),
            )
        )

    small_raw = data.get("is_small_micro")
    if small_raw is not None and not isinstance(small_raw, bool):
        raise ProfileError("画像字段 is_small_micro 必须是 true/false 或留空")

    return CompanyProfile(
        name=name,
        registered_capital_wan=capital,
        established_year=established_year,
        qualifications=qualifications,
        similar_projects=projects,
        personnel=personnel,
        is_small_micro=small_raw,
        region=_as_text(data.get("region"), "region"),
    )


def load_profile(path: str | Path) -> CompanyProfile:
    file_path = Path(path)
    if not file_path.exists():
        raise ProfileError(f"画像文件不存在：{file_path}（先复制 config/company_profile.yaml.example）")
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ProfileError(f"画像 YAML 解析失败：{exc}") from exc
    return profile_from_dict(data)


def profile_hash(profile: CompanyProfile | None) -> str:
    """画像指纹：缓存判断结果时用它区分「同一份画像」，画像一改就重新判。"""
    if profile is None:
        return ""
    payload = {
        "name": profile.name,
        "registered_capital_wan": profile.registered_capital_wan,
        "established_year": profile.established_year,
        "qualifications": dict(sorted(profile.qualifications.items())),
        "similar_projects": [
            {"name": item.name, "amount_wan": item.amount_wan, "year": item.year, "category": item.category}
            for item in profile.similar_projects
        ],
        "personnel": [{"role": item.role, "cert": item.cert, "level": item.level} for item in profile.personnel],
        "is_small_micro": profile.is_small_micro,
        "region": profile.region,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
