"""阶段一规则内核：五槽位抽取 + 三档保守结论。

三条硬约束（对应路线文档 7.1.1 的铁律）：
1. 只有「纯确定性比对」（注册资本、成立年限、同类业绩数量、已登记资质等级）才允许给
   「规则明确符合」；其余一律「倾向符合（需人工核对）」或「不满足风险或待人工核实」。
2. 条款里出现否定词、例外/适用范围、或约束主体不是投标人本身时，禁止下「符合」结论。
3. 评分/加分项不是资格门槛，不能按废标口径判；分值必须回到评分表核算。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from app.judge.clauses import Clause
from app.judge.profile import CompanyProfile

DISCLAIMER = "规则初筛，不替代人工核对；引文命中不等于语义理解正确。"

V_PASS = "规则明确符合"
V_LIKELY = "倾向符合（需人工核对）"
V_RISK = "不满足风险或待人工核实"

NUM = r"([0-9][0-9,，]*(?:\.[0-9]+)?)"
THRESHOLD_RE = re.compile(
    rf"(不低于|不少于|不小于|大于等于|至少|高于|大于|超过|多于|不高于|不超过|最多|低于|小于|≥|≤|>=|<=)"
    rf"\s*(?:人民币)?\s*{NUM}\s*(万元|万|元|项|个|年|名|人)"
)
ESTABLISHED_RE = re.compile(r"(?:成立|注册)\s*(?:满|不少于|不低于)?\s*([0-9]+)\s*年")

OP_MAP = {
    "不低于": "ge", "不少于": "ge", "不小于": "ge", "大于等于": "ge", "至少": "ge", "≥": "ge", ">=": "ge",
    "高于": "gt", "大于": "gt", "超过": "gt", "多于": "gt",
    "不高于": "le", "不超过": "le", "最多": "le", "≤": "le", "<=": "le",
    "低于": "lt", "小于": "lt",
}
OP_SYMBOL = {"ge": "≥", "gt": ">", "le": "≤", "lt": "<"}  # 预留给前端展示

LEVEL_RE = re.compile(r"(特级|一级|二级|三级|甲级|乙级|丙级|A级|B级|C级)")
LEVEL_RANK = {
    "特级": 4, "一级": 3, "甲级": 3, "A级": 3,
    "二级": 2, "乙级": 2, "B级": 2,
    "三级": 1, "丙级": 1, "C级": 1,
}

SUBJECT_PATTERNS = [
    ("项目经理", r"项目经理|项目负责人|项目总监"),
    ("技术负责人", r"技术负责人"),
    ("制造商", r"制造商|生产厂家|生产厂商"),
    ("联合体", r"联合体"),
    ("投标人", r"投标人|供应商|申请人|响应人|承包人"),
]

REQUIREMENT_HINTS = (
    "资质", "资格", "证书", "认证", "许可证", "业绩", "注册资本", "注册资金",
    "成立", "社保", "纳税", "信用", "项目经理", "项目负责人", "建造师",
    "制造商", "生产厂家", "联合体", "授权", "检测报告", "ISO", "CCC", "评分", "得分", "加分",
)


@dataclass
class Threshold:
    metric: str
    operator: str
    value: float
    unit: str
    raw: str


@dataclass
class Judgement:
    verdict: str
    reason: str
    slots: dict[str, str]
    evidence: str


def is_requirement(text: str) -> bool:
    """只把像「资格/资质/业绩/评分」的条款送进判断，避免对公告全文瞎判。"""
    return any(hint in text for hint in REQUIREMENT_HINTS)


def _fmt(value: float) -> str:
    return f"{value:g}"


def _subject(text: str) -> str:
    best = ("投标人", len(text) + 1)
    for name, pattern in SUBJECT_PATTERNS:
        match = re.search(pattern, text)
        if match and match.start() < best[1]:
            best = (name, match.start())
    return best[0]


def _clause_type(clause: Clause) -> str:
    heading = clause.heading
    text = clause.text
    if any(key in heading for key in ("评分", "评审因素", "打分", "加分")) or re.search(r"(得分|加分|分值)", text):
        return "评分加分项"
    if any(key in heading for key in ("资格", "符合性", "废标", "无效")) or re.search(
        r"(废标|无效投标|否决其投标|资格审查不合格|按无效处理)", text
    ):
        return "资格强制门槛"
    if re.search(r"(须|应|必须|应当).{0,15}(具备|具有|提供|取得).{0,25}(资质|证书|认证|许可证)", text):
        return "资格强制门槛"
    return "一般要求"


def _threshold(text: str) -> Threshold | None:
    match = THRESHOLD_RE.search(text)
    if match:
        word, number_text, unit = match.group(1), match.group(2), match.group(3)
        operator = OP_MAP[word]
        value = float(number_text.replace(",", "").replace("，", ""))
        if unit == "元":
            value, unit = value / 10000, "万元"
        elif unit == "万":
            unit = "万元"
        if "注册资本" in text or "注册资金" in text or "实缴资本" in text:
            metric = "registered_capital_wan"
        elif unit == "年" and re.search(r"(成立|注册)", text):
            metric = "established_years"
        elif unit in ("项", "个") and re.search(r"(类似|同类|相似)", text) and re.search(r"(业绩|项目|合同)", text):
            metric = "similar_project_count"
        else:
            metric = "unknown"
        return Threshold(metric=metric, operator=operator, value=value, unit=unit, raw=match.group(0).strip())

    match = ESTABLISHED_RE.search(text)
    if match:
        return Threshold(
            metric="established_years",
            operator="ge",
            value=float(match.group(1)),
            unit="年",
            raw=match.group(0).strip(),
        )
    return None


def _match_qualification(text: str, profile: CompanyProfile | None) -> tuple[str, str]:
    """优先用画像里已登记的资质名做精确匹配，避免凭通用词表瞎认资质。"""
    if profile is None:
        return "", ""
    for key in sorted(profile.qualifications, key=len, reverse=True):
        if key not in text:
            continue
        level_match = re.search(re.escape(key) + r"\s*" + LEVEL_RE.pattern, text)
        return key, (level_match.group(1) if level_match else "")
    return "", ""


def _generic_qualification(text: str) -> str:
    label = re.search(r"([\u4e00-\u9fa5A-Za-z0-9（）()·\-]{2,30}?(?:资质|证书|认证|许可证))", text)
    if not label:
        return ""
    value = label.group(1)
    value = re.sub(r"^(投标人|供应商|申请人|须|应|必须|应当|具备|具有|提供|取得)+", "", value)
    return value


def _level_rank(level: str) -> int:
    match = LEVEL_RE.search(level or "")
    return LEVEL_RANK.get(match.group(1), 0) if match else 0


def _compare(actual: float, operator: str, target: float) -> bool:
    if operator == "ge":
        return actual >= target
    if operator == "gt":
        return actual > target
    if operator == "le":
        return actual <= target
    return actual < target


def _slots(clause: Clause, subject: str, clause_type: str, threshold: Threshold | None, precondition: str) -> dict[str, str]:
    return {
        "package_scope": clause.package or "未标注",
        "subject": subject,
        "clause_type": clause_type,
        "operator_value": f"{threshold.operator} {_fmt(threshold.value)}{threshold.unit}" if threshold else "未抽取到阈值",
        "precondition": precondition,
    }


def _judge_numeric(
    threshold: Threshold,
    profile: CompanyProfile,
    now_year: int,
) -> Judgement | None:
    """只处理三类有画像真值的指标；其余返回 None 交给后面的保守分支。"""
    unit = threshold.unit
    if threshold.metric == "registered_capital_wan":
        actual = profile.registered_capital_wan
        if actual is None:
            return Judgement(V_RISK, "待人工核实：画像未填注册资本，不能按 0 处理", {}, "")
    elif threshold.metric == "established_years":
        if profile.established_year is None:
            return Judgement(V_RISK, "待人工核实：画像未填成立年份", {}, "")
        actual = float(now_year - profile.established_year)
    elif threshold.metric == "similar_project_count":
        if not profile.similar_projects:
            return Judgement(V_RISK, "待人工核实：画像未登记同类业绩，不能按 0 项直接判不满足", {}, "")
        actual = float(len(profile.similar_projects))
    else:
        return None

    target = threshold.value
    if _compare(actual, threshold.operator, target):
        reason = f"画像值 {_fmt(actual)}{unit} 满足要求「{threshold.raw}」；结论仅覆盖这一项可比条件"
        return Judgement(V_PASS, reason, {}, "")
    gap = abs(target - actual)
    reason = f"画像值 {_fmt(actual)}{unit} 不满足「{threshold.raw}」（差 {_fmt(gap)}{unit}）；若画像真实则该项构成风险"
    return Judgement(V_RISK, reason, {}, "")


def analyze_clause(clause: Clause, profile: CompanyProfile | None = None, now_year: int | None = None) -> Judgement:
    """对一条条款给出保守结论；返回的 slots 是五槽位，reason 里写清依据。"""
    now_year = now_year or date.today().year
    text = clause.text
    subject = _subject(text)
    clause_type = _clause_type(clause)
    threshold = _threshold(text)

    negated = bool(re.search(r"(无需|无须|不需|不必|不要求|可不具备|免于)", text))
    conditional = bool(re.search(r"(除非|仅限|只限|境外|进口产品|若|如[^下])", text))
    precondition_parts: list[str] = []
    if negated:
        precondition_parts.append("含否定词")
    if conditional:
        precondition_parts.append("含例外/适用范围")
    if subject != "投标人":
        precondition_parts.append(f"约束主体为{subject}")
    precondition = "；".join(precondition_parts) or "无"
    slots = _slots(clause, subject, clause_type, threshold, precondition)

    if profile is None:
        label = _generic_qualification(text)
        return Judgement(
            V_RISK,
            "待人工核实：未配置企业资质画像，只抽取招标要求，不判断能否投标",
            {**slots, "operator_value": slots["operator_value"] if threshold else (label or "未抽取到阈值")},
            text,
        )
    if negated:
        return Judgement(V_RISK, "待人工核实：条款含否定词（无需/不要求），引文命中不代表要求成立", slots, text)
    if conditional:
        return Judgement(V_RISK, "待人工核实：条款含例外或适用范围，不能按通用条件直接套用", slots, text)
    if clause_type == "评分加分项":
        return Judgement(V_RISK, "待人工核实：属评分/加分项而非资格门槛，分值需按评分表核算", slots, text)
    if subject != "投标人":
        return Judgement(V_RISK, f"待人工核实：约束主体是{subject}，不能用企业整体资质替代", slots, text)

    if threshold is not None:
        numeric = _judge_numeric(threshold, profile, now_year)
        if numeric is not None:
            numeric.slots = slots
            numeric.evidence = text
            return numeric

    qualification, required_level = _match_qualification(text, profile)
    if qualification:
        have_level = profile.qualifications.get(qualification, "")
        required_rank = _level_rank(required_level)
        have_rank = _level_rank(have_level)
        if required_rank and have_rank:
            if have_rank >= required_rank:
                return Judgement(
                    V_PASS,
                    f"画像登记「{qualification} {have_level}」，满足要求 {required_level}；仅覆盖等级可比这一项",
                    slots,
                    text,
                )
            return Judgement(
                V_RISK,
                f"画像登记「{qualification} {have_level}」低于要求 {required_level}",
                slots,
                text,
            )
        return Judgement(
            V_LIKELY,
            f"画像已登记「{qualification}」（{have_level or '未填等级'}），但等级无法结构化比对，需人工核对",
            slots,
            text,
        )

    label = _generic_qualification(text)
    if label:
        return Judgement(
            V_RISK,
            f"待人工核实：条款要求「{label}」，画像未登记对应资质；若实际没有将不满足",
            slots,
            text,
        )
    if clause_type == "资格强制门槛":
        return Judgement(V_RISK, "待人工核实：未命中可规则判定的阈值或已登记资质，需人工或模型按五槽位核验", slots, text)
    return Judgement(V_RISK, "待人工核实：未命中确定性规则，保留原文待人工核对", slots, text)
