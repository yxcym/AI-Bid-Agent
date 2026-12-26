"""公告关键字段抽取：规则优先，抽不到就不写。

只从已清洗的标题与正文里取事实，不做推断、不让模型补：
  budget      预算金额（原文带单位；仅认明确「预算」标签）
  deal_amount 中标/成交金额（仅结果公示类公告抽取，不与预算混作同一标签）
  deadline    投标/响应文件截止时间（只认明确投标/响应文件截止词，不认裸「截止时间」）
  open_time   开标时间（结果公示、终止废标等非招标进行中阶段不抽，避免拿历史开标当日程）
  buyer       采购人 / 采购单位 / 招标人
  method      采购方式（公开招标 / 竞争性磋商 / 单一来源等）

公告阶段由标题判定（classify_stage），不写入 fields，只决定哪些字段允许抽取、
哪些条目的截止时间可进入截止提醒。抽不到返回空，前端与 Word 显示「未提取到」而不是猜。
"""

from __future__ import annotations

import re
from datetime import date

FIELD_LABELS: dict[str, str] = {
    "budget": "预算",
    "deal_amount": "成交金额",
    "deadline": "投标截止",
    "open_time": "开标时间",
    "buyer": "采购人",
    "method": "采购方式",
}

# 公告阶段：用于截止提醒隔离与非招标字段口径保护
STAGE_TENDER = "招标中"
STAGE_CLARIFY = "更正答疑"
STAGE_RESULT = "结果公示"
STAGE_TERMINATED = "终止废标"
STAGE_INTENTION = "意向公开"
STAGE_CONTRACT = "合同公示"
STAGE_OTHER = "其他"

# 这些阶段不抽取投标截止、不进投标截止提醒（覆盖库中已存了截止字段的老结果公告）
_NO_DEADLINE_STAGES = frozenset({STAGE_RESULT, STAGE_TERMINATED, STAGE_CONTRACT, STAGE_INTENTION})

_TERMINATED_WORDS = ("终止", "废标", "流标", "取消采购", "招标失败", "采购失败")
_INTENTION_WORDS = ("采购意向", "意向公开")
_CONTRACT_WORDS = ("合同公示", "合同公告", "履约信息", "履约验收", "合同备案")
_RESULT_WORDS = ("结果变更", "中标", "成交", "结果公示", "结果公告", "评标结果", "候选人公示", "定标", "见证书")
_CLARIFY_WORDS = ("更正", "变更", "答疑", "澄清", "补遗", "延期", "顺延")
_TENDER_WORDS = ("招标", "采购公告", "竞争性磋商", "竞争性谈判", "询价采购", "询价公告", "磋商公告", "谈判公告")

_DATE = r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})\s*日?"
_TIME = r"(?:[ \t]*(\d{1,2})\s*[:：时点]\s*(\d{1,2})?\s*分?)?"

# 只收明确的投标/响应文件截止词，去掉裸「截止时间」（避免把获取文件、报名、质疑、保证金截止当成投标截止）
_DEADLINE_KEYWORDS = (
    r"提交投标文件截止时间",
    r"投标文件提交截止时间",
    r"递交投标文件截止时间",
    r"投标文件递交截止时间",
    r"提交[（(](?:上传|递交)[）)]投标文件截止时间",
    r"首次提交响应文件截止时间",
    r"提交响应文件截止时间",
    r"响应文件提交截止时间",
    r"首次响应文件提交截止时间",
    r"递交响应文件截止时间",
    r"响应文件递交截止时间",
    r"投标截止时间",
)
# 即便命中上述词，若紧挨前文出现这些词，多半是「关于XX截止时间的质疑」之类语境
_DEADLINE_EXCLUDE_PREFIX = ("获取", "报名", "领取", "购买", "提问", "质疑", "保证金", "公示期")
# 政采网「项目概况」主流句式：并于2027年01月11日 09点00分（北京时间）前递交投标文件／前提交响应文件。
# 位于正文前 150 字左右，不受正文 600 字截断影响。
_SUBMIT_DEADLINE_RE = re.compile(
    r"(?:(?<!发布)(?<!公开)于|并于)\s*" + _DATE + _TIME
    + r"[^\d\n]{0,16}?前(?:提交|递交)(?:[（(][^）)\n]{0,8}[）)])?(?:投标文件|响应文件)"
)
_OPEN_KEYWORDS = (r"开标时间", r"开启时间", r"开标日期")

# 更正/延期公告中明确给出「新截止时间」的写法，优先于原截止时间抽取
_CHANGE_NOW_RE = re.compile(
    r"(?<!出)(?<!实)(?<!发)现(?:投标截止时间|截止时间)?(?:变更为|调整为|延期至|顺延至|推迟至)?"
    r"\s*(?:为|[：:])?\s*" + _DATE + _TIME
)
_CHANGE_TO_RE = re.compile(
    r"(?:" + "|".join(_DEADLINE_KEYWORDS) + r")[^\n]{1,40}?(?:变更为|调整为|延期至|顺延至|推迟至)\s*(?:为|[：:])?\s*"
    + _DATE + _TIME
)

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
_DEAL_DIRECT_RE = re.compile(
    r"(?:中标[（(]成交[）)]金额|中标金额|成交金额)\s*[：:]\s*(?:人民币|￥|¥)?\s*"
    r"([0-9][0-9,，]*(?:\.[0-9]+)?\s*(?:亿元|万元|元))"
)
_DEAL_LABEL_RE = re.compile(
    r"(?:中标[（(]成交[）)]金额|中标金额|成交金额)\s*(?:[（(](亿元|万元|元)[）)])?\s*[：:]?\s*([^\n。；;]{1,50})"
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


def classify_stage(title: str) -> str:
    """按标题判定公告阶段；只读标题，不猜正文。供抽取口径与截止提醒共同使用。"""
    t = title or ""
    if any(w in t for w in _TERMINATED_WORDS):
        return STAGE_TERMINATED
    if any(w in t for w in _INTENTION_WORDS):
        return STAGE_INTENTION
    if any(w in t for w in _CONTRACT_WORDS):
        return STAGE_CONTRACT
    if any(w in t for w in _RESULT_WORDS):
        return STAGE_RESULT
    if any(w in t for w in _CLARIFY_WORDS):
        return STAGE_CLARIFY
    if any(w in t for w in _TENDER_WORDS):
        return STAGE_TENDER
    return STAGE_OTHER


def is_deadline_remindable(title: str) -> bool:
    """该标题对应的条目是否允许进入投标截止提醒（结果/终止/合同/意向一律排除）。"""
    return classify_stage(title) not in _NO_DEADLINE_STAGES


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


def _match_time(
    text: str,
    keywords: tuple[str, ...],
    exclude_prefix: tuple[str, ...] = (),
) -> str:
    # (?<!原) 防止把「原投标截止时间」当成当前截止时间；[^\d\n] 不允许跨行借下一字段的日期
    pat = re.compile(
        r"(?<!原)(?:" + "|".join(keywords) + r")[）)]?\s*[：:]?\s*[^\d\n]{0,12}" + _DATE + _TIME
    )
    for m in pat.finditer(text):
        before = text[max(0, m.start() - 12) : m.start()]
        if exclude_prefix and any(w in before for w in exclude_prefix):
            continue
        if val := _normalize_date_time(m):
            return val
    return ""


def _extract_changed_deadline(text: str) -> str:
    for pat in (_CHANGE_NOW_RE, _CHANGE_TO_RE):
        if m := pat.search(text):
            if val := _normalize_date_time(m):
                return val
    return ""


def is_deadline_revision(title: str, content: str) -> bool:
    """更正/延期类公告中出现了明确的新截止时间表述（用于允许覆盖库存旧截止时间）。"""
    return classify_stage(title) == STAGE_CLARIFY and bool(_extract_changed_deadline(content or ""))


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


def _extract_deal_amount(text: str) -> str:
    if m := _DEAL_DIRECT_RE.search(text):
        return re.sub(r"\s+", "", m.group(1))
    if m := _DEAL_LABEL_RE.search(text):
        unit, clause = m.group(1) or "", m.group(2)
        if unit and re.fullmatch(r"\s*[0-9][0-9,，]*(?:\.[0-9]+)?\s*", clause):
            return re.sub(r"\s+", "", clause) + unit
        if a := _BUDGET_AMOUNT_RE.search(clause):
            return re.sub(r"\s+", "", a.group(1))
    return ""


# 项目编号：只认明确「项目编号/采购项目编号/招标编号」标签，且值必须含数字（S3）
_PROJECT_NO_RE = re.compile(
    r"(?:采购项目编号|项目编号|招标编号)\s*(?:[（(][^）)\n]{0,12}[）)])?\s*[：:]?\s*"
    r"([A-Za-z0-9一-龥\-—–_./()（）\[\]【】〔〕]{3,40})"
)
# 无冒号粘连下一段字段/标题事件词时，在这里截断（防把「预算金额」「中标公告」等吞进编号）
_PROJECT_NO_CUT_WORDS = (
    "预算金额", "采购预算", "项目预算", "最高限价", "采购人", "采购单位", "招标人",
    "采购方式", "开标时间", "投标截止", "项目概况", "合同履行", "代理机构", "项目内容",
    "中标", "成交", "竞争性磋商", "竞争性谈判", "公开招标", "询价公告", "公告", "公示",
)
_BRACKET_MAP = str.maketrans({"〔": "[", "〕": "]", "【": "[", "】": "]", "（": "(", "）": ")", "—": "-", "–": "-", "－": "-"})


def _normalize_project_no(raw: str) -> str:
    s = (raw or "").strip().strip(" \t\r\n:：，,。；;、\"'“”‘’").translate(_BRACKET_MAP)
    for cut in _PROJECT_NO_CUT_WORDS:
        idx = s.find(cut)
        if idx > 0:
            s = s[:idx]
    # 公文式「…123号」与「…123」统一去掉末尾「号」；外层括号包住的编号会残留不成对的右括号，一并收干净
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1]
    s = s.rstrip("号").rstrip("，,。；;、")
    if not re.search(r"\d", s):
        return ""
    if re.fullmatch(r"(?:19|20)\d{2}", s):
        return ""  # 单独一个年份绝不可能是可靠编号
    min_len = 5 if s.isdigit() else 4
    if not (min_len <= len(s) <= 40):
        return ""
    return s


def extract_project_no(text: str) -> str:
    """抽取并归一项目编号：统一全半角括号与横线、去空白、转大写；抽不到返回空串。"""
    if not text:
        return ""
    m = _PROJECT_NO_RE.search(text)
    if not m:
        return ""
    return _normalize_project_no(m.group(1)).upper()


def extract_fields(title: str, content: str) -> dict[str, str]:
    text = "\n".join(x for x in (title or "", content or "") if x)
    if not text:
        return {}
    fields: dict[str, str] = {}
    stage = classify_stage(title)

    if pno := extract_project_no(text):
        fields["project_no"] = pno

    if budget := _extract_budget(text):
        fields["budget"] = budget
    if stage == STAGE_RESULT:
        if deal := _extract_deal_amount(text):
            fields["deal_amount"] = deal

    if stage not in _NO_DEADLINE_STAGES:
        deadline = ""
        if stage == STAGE_CLARIFY:
            deadline = _extract_changed_deadline(content or text)
        if not deadline:
            deadline = _match_time(
                content or text,
                _DEADLINE_KEYWORDS,
                exclude_prefix=_DEADLINE_EXCLUDE_PREFIX,
            )
        if not deadline:
            m = _SUBMIT_DEADLINE_RE.search(content or text)
            if m:
                deadline = _normalize_date_time(m)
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
