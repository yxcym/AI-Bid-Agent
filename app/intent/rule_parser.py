"""规则解析器：不接大模型也能把一句话拆成结构化意图。

为什么先写规则：模型一上就要钱、要 key、要处理幻觉，
而“最近3个月 / 上海 / 充电桩 / 每天9:00”这种表达用正则就能拿到 80% 的准确率。
等 LLM 解析器接上以后，这个类继续当兜底（模型失败时回退到这里）。

D9 词表外置：区域、锚点、噪声词、阶段规则等词表统一来自 config/intent_lexicon.yaml
（LexiconConfig 强校验），改词无需改代码；模块级常量保留默认导出以兼容外部引用。
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from app.common.tz import DEFAULT_TZ, today_in
from app.config import DEFAULT_WINDOW_DAYS, SiteConfig
from app.intent.lexicon import LexiconConfig, default_lexicon, load_default_lexicon
from app.models import ParsedIntent

NAME = "rule"

# 模块级默认词表导出（向后兼容；解析器实例使用 self._lex，由 YAML 配置驱动）
_DEF = default_lexicon()
REGIONS: tuple[str, ...] = tuple(_DEF.regions)
ANCHORS: tuple[str, ...] = tuple(_DEF.anchors)
NOISE_WORDS: tuple[str, ...] = tuple(_DEF.noise_words)
_STAGE_RULES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = _DEF.compiled_stage_rules()
_EXCLUDE_CLAUSE_RE = re.compile(_DEF.exclude_clause_pattern)
_EXCLUDE_STOP_TOKENS = frozenset(_DEF.exclude_stop_tokens)
_TAIL_GENERIC_RE = _DEF.tail_generic_re()

_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_WEEKDAY_CRON = {"日": "0", "天": "0", "一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6"}


# ---------------------------------------------------------------- 入口

class RuleIntentParser:
    name = NAME

    def __init__(self, tz: str = DEFAULT_TZ, lexicon: LexiconConfig | None = None) -> None:
        self._tz = tz
        self._lex = lexicon if lexicon is not None else load_default_lexicon()
        self._stage_rules = self._lex.compiled_stage_rules()
        self._exclude_clause_re = re.compile(self._lex.exclude_clause_pattern)

    def parse(self, query: str, available_sites: list[SiteConfig]) -> ParsedIntent:
        # S1：先在原始标点文本上剥离「只要招标公告 / 不要中标 / 排除中标、废标」等筛选子句，
        # 防止「只要」或「排除」残留进关键词（锚点切词之前必须清干净）。
        exclude_keywords, stage_filter, cleaned = _extract_filters(query, lex=self._lex)
        text = _normalize(cleaned)

        frequency_text, cron = _extract_frequency(text)
        if frequency_text:
            text = text.replace(frequency_text, " ")

        # 「今天/本周/最近3个月」以配置时区的当天为基准，容器沿用系统 UTC 会把凌晨的请求算到前一天
        time_text, start_date, end_date = _extract_time(text, today_in(self._tz))
        if time_text:
            text = text.replace(time_text, " ")

        region, region_phrase = _extract_region(text, lex=self._lex)
        if region_phrase:
            text = text.replace(region_phrase, " ")

        keyword = _extract_keyword(text, lex=self._lex)
        sites = _match_sites(query, available_sites)

        return ParsedIntent(
            raw_query=query,
            keyword=keyword,
            region=region,
            time_range_text=time_text or "最近90天（默认）",
            start_date=start_date,
            end_date=end_date,
            cron=cron,
            frequency_text=frequency_text,
            sites=sites,
            parser=self.name,
            exclude_keywords=exclude_keywords,
            stage_filter=stage_filter,
        )


# ---------------------------------------------------------------- S1：排除词与阶段偏好

def _clean_exclude_tokens(blob: str, lex: LexiconConfig | None = None) -> list[str]:
    lex = lex or default_lexicon()
    stop = set(lex.exclude_stop_tokens)
    tokens: list[str] = []
    for raw_part in re.split(r"[、,，;；/／]+", blob or ""):
        part = raw_part.strip()
        if not part or len(part) > 24:
            continue
        # 「中标和废标」拆开；限制后半段 ≤4 字，防误切长专名里的「和/与」
        subparts = re.split(r"\s+|[和与](?=[^和与]{1,4}$)", part)
        for sp in subparts:
            t = re.sub(r"^(?:相关的?|一些|部分)", "", sp.strip())
            while True:
                before = t
                for suf in lex.exclude_suffixes:
                    if t.endswith(suf) and len(t) - len(suf) >= 2:
                        t = t[: -len(suf)]
                        break
                if t == before:
                    break
            t = t.strip("的了 ")
            if 2 <= len(t) <= 8 and t not in stop and t not in tokens:
                tokens.append(t)
    return tokens


def _extract_filters(
    raw_query: str, lex: LexiconConfig | None = None
) -> tuple[list[str], list[str], str]:
    """返回 (排除词, 阶段偏好, 剥离筛选子句后的剩余查询文本)。"""
    lex = lex or default_lexicon()
    text = (raw_query or "").strip()
    stage_filter: list[str] = []
    for pattern, stages in lex.compiled_stage_rules():
        while True:
            m = pattern.search(text)
            if not m:
                break
            for s in stages:
                if s not in stage_filter:
                    stage_filter.append(s)
            text = text[: m.start()] + " " + text[m.end():]

    exclude_keywords: list[str] = []
    clause_re = re.compile(lex.exclude_clause_pattern)
    while True:
        m = clause_re.search(text)
        if not m:
            break
        for kw in _clean_exclude_tokens(m.group(1), lex=lex):
            if kw not in exclude_keywords:
                exclude_keywords.append(kw)
        text = text[: m.start()] + " " + text[m.end():]

    return exclude_keywords, stage_filter, text


# ---------------------------------------------------------------- 频率

def _extract_frequency(text: str) -> tuple[str | None, str | None]:
    """返回 (频率原文, 标准 cron)。cron 五段: 分 时 日 月 周（周日=0）。

    时段词含"早上/凌晨/清晨"；分钟支持"半"（8点半=8:30）。
    缺这两样时，"每天早上8点半"这类高频口语会静默不注册定时——比报错更坑。
    """
    periods = r"(上午|中午|下午|晚上|早上|清晨|凌晨)?"

    def _to_24h(period: str | None, hour: int) -> int:
        if period in ("下午", "晚上") and hour < 12:
            return hour + 12
        if period == "中午" and hour < 11:
            return hour + 12
        return hour  # 上午/早上/清晨/凌晨不偏移

    # 每天 9:00 / 每天早上8点半 / 每天上午9点30
    m = re.search(r"每(?:天|日)\s*" + periods + r"\s*(\d{1,2})\s*(?:[:：点]\s*(半|\d{1,2})?)?", text)
    if m:
        hour = _to_24h(m.group(1), int(m.group(2)))
        minute = 30 if m.group(3) == "半" else int(m.group(3) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return m.group(0).strip(), f"{minute} {hour} * * *"

    # 每周一 9:00 / 每周一早上8点半
    m = re.search(r"每(?:周|星期)\s*([一二三四五六日天])\s*" + periods + r"\s*(\d{1,2})\s*(?:[:：点]\s*(半|\d{1,2})?)?", text)
    if m:
        weekday = _WEEKDAY_CRON.get(m.group(1), "1")
        hour = _to_24h(m.group(2), int(m.group(3)))
        minute = 30 if m.group(4) == "半" else int(m.group(4) or 0)
        return m.group(0).strip(), f"{minute} {hour} * * {weekday}"

    # 每月 1 号 9:00
    m = re.search(r"每(?:个)?月\s*(\d{1,2})\s*[号日]\s*" + periods + r"\s*(\d{1,2})\s*(?:[:：点]\s*(半|\d{1,2})?)?", text)
    if m:
        day = int(m.group(1))
        hour = _to_24h(m.group(2), int(m.group(3)))
        minute = 30 if m.group(4) == "半" else int(m.group(4) or 0)
        return m.group(0).strip(), f"{minute} {hour} {day} * *"

    # 每小时
    if re.search(r"每(?:个)?小时", text):
        return "每小时", "0 * * * *"

    return None, None


# ---------------------------------------------------------------- 时间

def _extract_time(text: str, today: date | None = None) -> tuple[str | None, date, date]:
    """返回 (时间原文, 起始日, 截止日)。没有明确时间就给最近 90 天。"""
    today = today or today_in()

    m = re.search(r"(?:最近|近|过去)\s*(\d+|[一二三四五六七八九十]+)\s*个?\s*月", text)
    if m:
        n = _cn_to_int(m.group(1))
        return m.group(0).strip(), _shift_months(today, -n), today

    m = re.search(r"(?:最近|近|过去)\s*(\d+|[一二三四五六七八九十]+)\s*(?:天|日)", text)
    if m:
        n = _cn_to_int(m.group(1))
        return m.group(0).strip(), today - timedelta(days=n), today

    m = re.search(r"(?:最近|近|过去)\s*(\d+|[一二三四五六七八九十]+)\s*(?:周|个?星期)", text)
    if m:
        n = _cn_to_int(m.group(1))
        return m.group(0).strip(), today - timedelta(weeks=n), today

    if "上个月" in text:
        first_this_month = today.replace(day=1)
        last_prev_end = first_this_month - timedelta(days=1)
        return "上个月", last_prev_end.replace(day=1), last_prev_end

    if "本月" in text or "这个月" in text:
        return "本月", today.replace(day=1), today

    if "今天" in text or "今日" in text:
        return "今天", today, today

    if "本周" in text or "这周" in text:
        monday = today - timedelta(days=today.weekday())
        return "本周", monday, today

    return None, today - timedelta(days=DEFAULT_WINDOW_DAYS), today


# ---------------------------------------------------------------- 区域

def _extract_region(text: str, lex: LexiconConfig | None = None) -> tuple[str | None, str | None]:
    lex = lex or default_lexicon()
    for region in sorted(lex.regions, key=len, reverse=True):
        if region not in text:
            continue
        # 把“上海区域内 / 上海地区 / 上海市”整段吃掉，避免残字污染关键词
        m = re.search(re.escape(region) + r"(?:市|省|区域|地区|范围内)?", text)
        return region, (m.group(0) if m else region)
    return None, None


# ---------------------------------------------------------------- 关键词

def _trim_generic(segment: str, lex: LexiconConfig | None = None) -> str:
    """剥掉尾部的“的”和泛词；剥完不足两个字就返回空（说明这段本身没信息量）。"""
    lex = lex or default_lexicon()
    trimmed = lex.tail_generic_re().sub("", segment.strip("的")).strip("的")
    return trimmed if len(trimmed) >= 2 else ""


def _extract_keyword(text: str, lex: LexiconConfig | None = None) -> str:
    lex = lex or default_lexicon()
    for noise in lex.noise_words:
        text = text.replace(noise, " ")

    # 截到锚点之前：锚点后面通常只是“都有哪些”“发给我”之类的壳
    head = text
    for anchor in lex.anchors:
        idx = text.find(anchor)
        if idx > 0:
            head = text[:idx]
            break

    # 只留中英文数字，切成片段
    parts = re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]+", head)
    if not parts:
        return ""

    # 从后往前找“剥掉泛词后还有内容”的那一段：业务主题一般在最后，
    # 但最后一段常常是“建设/招标/采购”这种放之四海皆准的词
    tail_re = lex.tail_generic_re()
    picked = ""
    for seg in reversed(parts):
        candidate = _trim_generic(seg, lex=lex)
        if candidate:
            picked = candidate
            break

    if not picked:
        # 整句都是泛词（例如只说“最近的招标公告”），剥完仍没东西就返回空，
        # 让上层直接提示用户补主题，而不是拿去全网搜“公告”两个字
        fallback = tail_re.sub("", parts[-1].strip("的")).strip("的")
        picked = fallback if len(fallback) >= 2 else ""

    if not picked:
        return ""

    # 太长的通常是残留偏正结构，取尾部 8 个字
    return picked[-8:] if len(picked) > 8 else picked


def _match_sites(query: str, available_sites: list[SiteConfig]) -> list[str]:
    """用户点名了站点就只抓它，没点名就交给配置里的全部启用站点。"""
    hit: list[str] = []
    for site in available_sites:
        if site.name and site.name in query:
            hit.append(site.code)
            continue
        # 域名主体（去掉 www 和协议）也算点名
        host = re.sub(r"^https?://", "", site.base_url).split("/")[0].replace("www.", "")
        if host and host in query:
            hit.append(site.code)
    return hit


# ---------------------------------------------------------------- 工具

def _normalize(text: str) -> str:
    text = text.strip()
    # 全角标点归一，保留汉字
    table = str.maketrans("，。；：、（）【】“”‘’", ",,;:,()[]\"\"''")
    return re.sub(r"\s+", " ", text.translate(table))


def _cn_to_int(raw: str) -> int:
    if raw.isdigit():
        return int(raw)
    if raw in _CN_DIGITS:
        return _CN_DIGITS[raw]
    # 十一、十二 这类
    if raw.startswith("十"):
        return 10 + _CN_DIGITS.get(raw[1:], 0)
    return 1


def _shift_months(d: date, delta: int) -> date:
    month_index = d.year * 12 + (d.month - 1) + delta
    year, month = divmod(month_index, 12)
    month += 1
    # 处理 31 号减月越界
    day = min(d.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
    return date(year, month, day)
