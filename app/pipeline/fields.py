"""公告关键字段抽取：规则优先，抽不到就不写。

只从已清洗的标题与正文里取事实，不做推断、不让模型补：
  budget    预算金额（原文带单位）
  deadline  投标截止时间（规范化到 YYYY-MM-DD 或 YYYY-MM-DD HH:MM）
  open_time 开标时间
  buyer     采购人 / 采购单位 / 招标人
  method    采购方式（公开招标 / 竞争性磋商 / 单一来源等）

抽不到返回空，前端与 Word 显示「未提取到」而不是猜。
"""

from __future__ import annotations

import re
from datetime import date

FIELD_LABELS: dict[str, str] = {
    "budget": "预算",
    "deadline": "投标截止",
    "open_time": "开标时间",
    "buyer": "采购人",
    "method": "采购方式",
}

_DATE = r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?"
_TIME = r"(?:[ \t]*(\d{1,2})\s*[:：时点]\s*(\d{1,2})?\s*分?)?"

_DEADLINE_KEYWORDS = (
    r"提交投标文件截止时间",
    r"投标文件提交截止时间",
    r"递交投标文件截止时间",
    r"投标文件递交截止时间",
    r"响应文件提交截止时间",
    r"投标截止时间",
    r"截止时间",
)
_OPEN_KEYWORDS = (r"开标时间", r"开启时间", r"开标日期")
_BUDGET_RE = re.compile(
    r"(?:预算金额|采购预算|项目预算|预算)\s*[：:]\s*(?:人民币|￥|¥)?\s*"
    r"([0-9][0-9,，]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))"
)
# 表格被压成「字段 值」一行、或分标包列预算时，冒号会消失/金额不在开头
# 例：「预算金额（万元）:78.0」「预算金额：第1包45万元，第2包33万元」
_BUDGET_LABEL_RE = re.compile(
    r"(?:预算金额|采购预算|项目预算)\s*(?:[（(](亿元|万元|元)[）)])?\s*[：:]?\s*([^\n。；;]{1,60})"
)
_BUDGET_AMOUNT_RE = re.compile(
    r"(?:人民币|￥|¥)?\s*([0-9][0-9,，]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))"
)
_BUYER_RE = re.compile(
    r"(?:采购人|采购单位|招标人)(?:名称)?\s*(?:[：:]\s*|\s{2,})([^\n。；;]{2,60})"
)
_BUYER_CUT_RE = re.compile(
    r"\s*(?:地\s*址|联系人|联系地址|联系方式|联系电话|电\s*话|代理机构|采购代理|"
    r"财政委托编号|采购项目编号|项目编号|预算金额|最高限价|交易平台)"
)
_METHODS = (
    "公开招标",
    "邀请招标",
    "竞争性磋商",
    "竞争性谈判",
    "询价采购",
    "单一来源采购",
    "框架协议采购",
    "询价",
    "单一来源",
    "框架协议",
    "议标",
)


def _normalize_date_time(m: re.Match) -> str:
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return ""
    base = f"{y:04d}-{mo:02d}-{d:02d}"
    if m.group(4):
        h = int(m.group(4))
        mi = int(m.group(5) or 0)
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f"{base} {h:02d}:{mi:02d}"
    return base


def _match_time(text: str, keywords: tuple[str, ...]) -> str:
    pat = re.compile(
        "(?:" + "|".join(keywords) + r")[）)]?\s*[：:]?\s*[^0-9]{0,12}" + _DATE + _TIME
    )
    m = pat.search(text)
    return _normalize_date_time(m) if m else ""


def _extract_budget(text: str) -> str:
    if m := _BUDGET_RE.search(text):
        return re.sub(r"\s+", "", m.group(1))
    if not (m := _BUDGET_LABEL_RE.search(text)):
        return ""
    unit, clause = m.group(1) or "", m.group(2).strip()
    if unit and re.fullmatch(r"[0-9][0-9,，]*(?:\.[0-9]+)?", clause):
        return f"{clause}{unit}"
    amounts = [re.sub(r"\s+", "", a) for a in _BUDGET_AMOUNT_RE.findall(clause)]
    if not amounts:
        return ""
    if len(amounts) == 1:
        return amounts[0]
    # 多标包预算：保留“第1包45万元，第2包33万元”这种分项语义
    clause = clause.replace("人民币", "").replace("￥", "").replace("¥", "")
    return re.sub(r"\s+", "", clause).strip("，,、")


def extract_fields(title: str, content: str) -> dict[str, str]:
    text = "\n".join(x for x in (title or "", content or "") if x)
    if not text:
        return {}
    fields: dict[str, str] = {}

    if budget := _extract_budget(text):
        fields["budget"] = budget

    deadline = _match_time(content or text, _DEADLINE_KEYWORDS)
    if deadline:
        fields["deadline"] = deadline
    open_time = _match_time(content or text, _OPEN_KEYWORDS)
    if open_time:
        fields["open_time"] = open_time

    if m := _BUYER_RE.search(content or text):
        buyer = _BUYER_CUT_RE.split(m.group(1), maxsplit=1)[0]
        buyer = re.sub(r"\s+", " ", buyer).strip(" ：:，,、")
        buyer = re.sub(r"^(?:采购人|采购单位|招标人)\s*", "", buyer)
        if 2 <= len(buyer) <= 40:
            fields["buyer"] = buyer

    head = f"{title}\n{(content or '')[:300]}"
    for method in _METHODS:
        if method in head:
            fields["method"] = method
            break
    return fields


def merge_fields(existing: dict[str, str] | None, incoming: dict[str, str] | None) -> dict[str, str]:
    """只补空缺，不用后抓到的内容覆盖已有字段。"""
    out = dict(existing or {})
    for k, v in (incoming or {}).items():
        if v and not out.get(k):
            out[k] = v
    return out


def brief_fields(fields: dict[str, str] | None) -> str:
    """推送/摘要里的一行关键字段；没有字段返回空串。"""
    parts = []
    for key, label in FIELD_LABELS.items():
        value = str((fields or {}).get(key) or "").strip()
        if value:
            parts.append(f"{label} {value}")
    return "；".join(parts)


def deadline_date(fields: dict[str, str] | None) -> date | None:
    raw = (fields or {}).get("deadline", "")[:10]
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None