"""规则解析词表外置（D9）：词表写进 YAML，改词不用改 Python 代码。

加载顺序：显式 path → 用户配置目录 config/intent_lexicon.yaml（exe 旁可改）→ 内嵌模板 → 内置默认。
任何一处 YAML 存在但校验失败，直接报中文 ValueError（启动/加载即暴露，绝不静默退回默认词表）。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.config import CONFIG_PATH, RESOURCE_ROOT
from app.pipeline.fields import (
    STAGE_CLARIFY,
    STAGE_CONTRACT,
    STAGE_INTENTION,
    STAGE_OTHER,
    STAGE_RESULT,
    STAGE_TENDER,
    STAGE_TERMINATED,
)

VALID_STAGE_NAMES = frozenset({
    STAGE_TENDER, STAGE_CLARIFY, STAGE_RESULT, STAGE_INTENTION,
    STAGE_TERMINATED, STAGE_CONTRACT, STAGE_OTHER,
})

DEFAULT_LEXICON_DICT: dict[str, Any] = {
    "regions": [
        "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江",
        "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
        "广东", "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海", "台湾",
        "内蒙古", "广西", "西藏", "宁夏", "新疆", "香港", "澳门",
        "合肥", "芜湖", "蚌埠", "安庆", "南京", "苏州", "无锡", "常州", "南通",
        "徐州", "杭州", "宁波", "温州", "绍兴", "嘉兴", "金华", "武汉", "长沙",
        "南昌", "郑州", "洛阳", "济南", "青岛", "烟台", "太原", "西安", "成都",
        "绵阳", "昆明", "贵阳", "南宁", "桂林", "福州", "厦门", "泉州", "广州",
        "深圳", "珠海", "佛山", "东莞", "中山", "惠州", "沈阳", "大连", "长春",
        "哈尔滨", "石家庄", "唐山", "呼和浩特", "乌鲁木齐", "兰州", "西宁", "银川",
        "海口", "三亚", "拉萨",
    ],
    "anchors": ["招标信息", "招标公告", "采购公告", "中标公告", "招投标", "招标", "采购", "公告"],
    "noise_words": [
        "帮我找一下", "帮我找", "帮我看一下", "帮我看", "帮帮我", "我想找", "帮我查",
        "查一下", "找一下", "看一下", "看看", "看下", "查查", "帮我", "请帮我",
        "请汇总", "汇总", "发送给我", "发给我", "都有哪些", "有哪些", "有什么",
        "相关信息", "一下", "请",
    ],
    "tail_generic_words": [
        "建设", "工程", "项目", "采购", "招标", "投标", "施工", "安装", "调试", "服务",
        "设备", "货物", "总承包", "信息", "公告", "汇总", "情况", "相关", "最近", "最新",
        "近期", "目前", "现在", "有关", "关于",
    ],
    "exclude_stop_tokens": ["公告", "项目", "信息", "的的"],
    "exclude_suffixes": ["的公告", "公告", "公示", "项目", "信息", "相关", "的", "等"],
    "exclude_clause_pattern": (
        r"(?:排除|剔除|去掉|不要|不想要|不含|不看|屏蔽)\s*(?:掉|去)?\s*"
        r"([^，,。；;\n]+?)"
        r"(?=\s*(?:不要|不想要|排除|剔除|去掉|只要|只看|仅看|给我|发我|发给我|推送|定时|然后|并且|同时|的|$|[，,。；;]))"
    ),
    "stage_rules": [
        {
            "pattern": r"(?:只要|只看|仅看|仅要)\s*招标(?:公告|阶段)?\s*(?:和|与|、|以及|加)\s*(?:更正|答疑|变更|澄清)(?:公告)?",
            "stages": ["招标中", "更正答疑"],
        },
        {"pattern": r"(?:只要|只看|仅看|仅要)\s*(?:招标公告|招标阶段|招标中|招标)", "stages": ["招标中"]},
        {"pattern": r"(?:只要|只看|仅看|仅要)\s*(?:更正|答疑|变更|澄清)(?:公告)?", "stages": ["更正答疑"]},
        {
            "pattern": r"(?:只要|只看|仅看|仅要)\s*(?:结果公示|中标结果|成交结果|结果|中标|成交)(?:公告|公示)?",
            "stages": ["结果公示"],
        },
        {"pattern": r"(?:只要|只看|仅看|仅要)\s*(?:意向公开|采购意向|意向)(?:公告)?", "stages": ["意向公开"]},
    ],
}


def _check_regex(pattern: str, field_name: str) -> str:
    if not pattern or not pattern.strip():
        raise ValueError(f"{field_name} 不能为空")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{field_name} 不是合法正则表达式：{exc}") from exc
    return pattern


class StageRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pattern: str
    stages: list[str] = Field(min_length=1)

    @field_validator("pattern")
    @classmethod
    def _check_pattern(cls, v: str) -> str:
        return _check_regex(v, "stage_rules.pattern")

    @field_validator("stages")
    @classmethod
    def _check_stages(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if s not in VALID_STAGE_NAMES]
        if bad:
            raise ValueError(f"未知阶段名 {bad}，可选：{sorted(VALID_STAGE_NAMES)}")
        return v


class LexiconConfig(BaseModel):
    """规则解析词表；字段不允许写错名字（extra=forbid），写错 YAML 键名立刻报错。"""

    model_config = ConfigDict(extra="forbid")

    regions: list[str] = Field(min_length=1)
    anchors: list[str] = Field(min_length=1)
    noise_words: list[str] = Field(default_factory=list)
    tail_generic_words: list[str] = Field(min_length=1)
    exclude_stop_tokens: list[str] = Field(default_factory=list)
    exclude_suffixes: list[str] = Field(min_length=1)
    exclude_clause_pattern: str
    stage_rules: list[StageRule] = Field(min_length=1)

    @field_validator("exclude_clause_pattern")
    @classmethod
    def _check_clause_re(cls, v: str) -> str:
        return _check_regex(v, "exclude_clause_pattern")

    @model_validator(mode="after")
    def _non_empty_words(self) -> "LexiconConfig":
        for field_name in ("regions", "anchors", "tail_generic_words"):
            vals = getattr(self, field_name)
            if any(not isinstance(x, str) or not x.strip() for x in vals):
                raise ValueError(f"{field_name} 含空词")
        return self

    def compiled_stage_rules(self) -> tuple[tuple[re.Pattern[str], tuple[str, ...]], ...]:
        return tuple((re.compile(r.pattern), tuple(r.stages)) for r in self.stage_rules)

    def tail_generic_re(self) -> re.Pattern[str]:
        alts = "|".join(re.escape(w) for w in sorted(set(self.tail_generic_words), key=len, reverse=True))
        return re.compile(rf"(?:{alts})+$")


@lru_cache(maxsize=1)
def default_lexicon() -> LexiconConfig:
    """不读文件的纯内存默认词表（供模块级函数默认参数与兜底使用）。"""
    return LexiconConfig.model_validate(DEFAULT_LEXICON_DICT)


def _read_yaml(path: Path) -> LexiconConfig:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"词表文件 YAML 语法错误（{path}）：{exc}") from exc
    try:
        return LexiconConfig.model_validate(raw)
    except ValidationError as exc:
        lines = [f"词表配置校验失败（{path}），共 {exc.error_count()} 处："]
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ())) or "(根节点)"
            orig = (err.get("ctx") or {}).get("error")
            msg = str(orig) if orig is not None else str(err.get("msg", "格式不合法"))
            lines.append(f"  - {loc}：{msg}")
        raise ValueError("\n".join(lines)) from exc


def load_lexicon(path: Path | None = None) -> LexiconConfig:
    """加载词表（显式 path 每次实时读文件；无参走缓存默认路径）。"""
    if path is not None:
        return _read_yaml(Path(path))
    return load_default_lexicon()


@lru_cache(maxsize=1)
def load_default_lexicon() -> LexiconConfig:
    user_lex = CONFIG_PATH.parent / "intent_lexicon.yaml"
    embedded = RESOURCE_ROOT / "config" / "intent_lexicon.yaml"
    for candidate in (user_lex, embedded):
        if candidate.exists():
            return _read_yaml(candidate)
    return default_lexicon()


def lexicon_template_text() -> str:
    """把默认词表序列化为带注释的 YAML 模板文本（用于写入 config/intent_lexicon.yaml）。"""
    header = (
        "# 规则意图解析词表（D9 外置词表）\n"
        "# 改这里的词或正则无需改 Python 代码；保存后新启动进程生效（源码直接改本文件即可）。\n"
        "# 字段：regions 区域词 / anchors 关键词锚点 / noise_words 噪声词 /\n"
        "#       tail_generic_words 主题尾部泛词 / exclude_stop_tokens 排除词停用词 /\n"
        "#       exclude_suffixes 排除词后缀 / exclude_clause_pattern 排除子句正则 / stage_rules 阶段偏好规则\n"
        "# 校验规则：正则必须能编译、阶段名必须在合法集合内、不允许未知字段，写错会在启动/加载时明确报错。\n\n"
    )
    return header + yaml.safe_dump(
        LexiconConfig.model_validate(DEFAULT_LEXICON_DICT).model_dump(mode="python"),
        allow_unicode=True, sort_keys=False, width=120,
    )
