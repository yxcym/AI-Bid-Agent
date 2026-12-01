"""清洗模块：把网页正文变成“能进决策文档”的事实。

三件事：
  1. 去掉 HTML 残渣与广告模板行，把表格压平后拆开的「字段 / 值」并回一行
  2. 空白归一、超长截断；标点保持原样，不替原文补句号
  3. 算指纹（标题 + 归一化 URL），供去重使用
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from app.config import AppConfig
from app.models import Notice, RawNotice

_AD_PATTERNS = (
    r"【?广告】?",
    r"推广服务",
    r"友情链接",
    r"版权所有",
    r"Copyright",
    r"ICP\s*备",
    r"免责声明",
    r"扫码关注",
    r"点击下载\s*APP",
)

_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
_BLOCK_RE = re.compile(r"<script.*?</script>|<style.*?</style>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+")

# 「字段名＋冒号」独占一行：表格被压平后，字段与值常被拆到相邻两行（提交节点：/ 2026-11-21）
_KEY_LINE_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z（）()／/·]{1,12}[：:]$")
# 能并到字段行后面的值：短、不含空白、不以冒号结尾。
# 含空白的是「项目联系人 张三」这种自带字段名的行，以冒号结尾的是下一个字段（公告概要：/ 公告信息：）
_VALUE_LINE_RE = re.compile(r"^(?!.*[：:]$)\S{1,30}$")
_DUP_DOT_RE = re.compile(r"。{2,}")  # 连续句号（原文的「。。」）压成一个
# 「字段名： 值」里冒号后的空格：表格压平时单元格间补的空格，全角冒号后不该留
_COLON_SPACE_RE = re.compile(r"([：:])[ \t\u00a0\u3000]+")
# 发布日期字段的截断点：第一个换行或竖线之前才是日期本身
_DATE_CUT_RE = re.compile(r"[\r\n|]")
# 政采网详情页正文容器里的站点级样板行：与公告内容无关，整行命中才丢（2026-12-01 基线实测）
_BOILER_RE = re.compile(r"^(正文开始|正文结束|html\s*公告内容文档|中小微企业融资申请|打印本页|关闭窗口)$")
# 截断时优先找的边界：先换行（字段行/表格行），再句末标点；都离截断点太远就硬截
_SENT_END_RE = re.compile(r"[。！？；]")
_CUT_MIN_RATIO = 0.6


class RuleCleaner:
    def __init__(self, config: AppConfig) -> None:
        self._max_chars = config.doc.max_chars_per_item
        self._ad_re = re.compile("|".join(f"({p})" for p in _AD_PATTERNS), re.I)

    def clean(self, raw: RawNotice) -> Notice:
        content = self._clean_text(raw.content)
        return Notice(
            source_code=raw.source_code,
            source_name=raw.source_name,
            title=self._clean_text(raw.title, limit=120).rstrip("。，；、"),
            url=raw.url.strip(),
            publish_date=_clean_date(raw.publish_date),
            content=content,
            fingerprint=fingerprint(raw.title, raw.url),
        )

    def clean_block(self, text: str, limit: int | None = None) -> str:
        """对一段已脱标签的正文做同样的去广告与截断（详情页正文补抓后走这里）。"""
        return self._clean_text(text, limit=limit)

    def is_relevant(self, notice: Notice, keyword: str) -> bool:
        if not keyword:
            return True
        return keyword in notice.title or keyword in notice.content

    # ------------------------------------------------------ 内部

    def _clean_text(self, text: str, limit: int | None = None) -> str:
        if not text:
            return ""
        text = _BLOCK_RE.sub("", text)
        text = _TAG_RE.sub(" ", text)
        text = _WS_RE.sub(" ", text)

        # 逐行剔广告与站点样板行：整行命中才丢
        lines = [ln.strip() for ln in re.split(r"[\r\n|]+", text) if ln.strip()]
        lines = [ln for ln in lines if not self._ad_re.search(ln) and not _BOILER_RE.match(ln)]
        lines = [ln if ":" not in ln and "：" not in ln else _COLON_SPACE_RE.sub(r"\1", ln) for ln in lines]
        lines = _merge_orphan_values(lines)

        # 单行里夹着广告尾巴时，按句切掉那一句；行与行之间保留换行，
        # 这样详情页正文在 Word 里是分段落的，而不是挤成一整块 600 字。
        # 标点保持原样：不强加句号。原先每段都补「。」，日期、短词后面跟着句号，
        # 字段行更成了「提交节点：。」——网页里本来没有的标点，不该由清洗凭空造出来。
        blocks: list[str] = []
        for ln in lines:
            segs = []
            for seg in re.split(r"(?<=。)", _DUP_DOT_RE.sub("。", ln)):  # 句号后切，句号留在前一句
                seg = seg.strip()
                if not seg or self._ad_re.search(seg):
                    continue
                segs.append(seg)
            if segs:
                blocks.append("".join(segs))
        text = "\n".join(blocks) if blocks else " ".join(lines)

        text = _WS_RE.sub(" ", text).strip()
        cap = limit or self._max_chars
        if len(text) > cap:
            text = _smart_cut(text, cap) + "……（原文过长，已截断）"
        return text


def _last_sent_end(head: str) -> int:
    """head 内最后一个句末标点之后的位置（含标点本身）；没有则 -1。"""
    pos = -1
    for m in _SENT_END_RE.finditer(head):
        pos = m.end()
    return pos


def _smart_cut(text: str, cap: int) -> str:
    """截断优先落在换行或句末边界，避免把一行字段或一句话砍半截。

    政府公告正文多为「字段：值」行和短句，硬截常留半行「项目编号：2026AC…」的残行；
    找到的边界若离截断点太远（不足 60%），说明附近没有自然断点，宁可硬截也不大段丢内容。
    边界截断保留行尾/句尾标点（。；本来就是原文的），只有硬截才剥掉悬挂的逗号冒号。
    """
    head = text[:cap]
    for probe in (head.rfind("\n"), _last_sent_end(head)):
        if probe >= int(cap * _CUT_MIN_RATIO):
            return head[:probe].rstrip()
    return head.rstrip("，。、；:： ")


def _merge_orphan_values(lines: list[str]) -> list[str]:
    """把「字段行」和紧跟其后的「值行」并回一行：提交节点：/ 2026-11-21 → 提交节点：2026-11-21。

    政府站点的办理流程表压平后，每个单元格各占一行，读起来像被切碎的表格。
    只并一行、只并单 token 的值，拿不准就不动——宁可多一行，不把两个字段粘成一个。
    """
    merged: list[str] = []
    for ln in lines:
        if merged and _KEY_LINE_RE.match(merged[-1]) and _VALUE_LINE_RE.match(ln):
            merged[-1] += ln
        else:
            merged.append(ln)
    return merged


def _clean_date(raw: str) -> str:
    """发布日期只留第一行。

    政采网中标/成交类公告的列表项里，日期所在的 <span> 还包着「采购人 / 代理机构」几行，
    每行前面是 40 个空格加竖线的排版缩进。整串会原样进 Word 的「来源 / 发布日期」那一行
    （外部评审说的「残留大段空格与断行」就是它，2026-11-28 实测 50 条里 19 条），
    也会进界面表格、推送摘要和模型摘要的输入。日期本身不含换行和竖线，按它们截即可。
    """
    first = _DATE_CUT_RE.split(raw or "", maxsplit=1)[0]
    return _WS_RE.sub(" ", first).strip()


def fingerprint(title: str, url: str) -> str:
    """标题 + 去掉查询参数与锚点的 URL，哈希成 16 位。

    查询参数里常有 utm_source、时间戳、随机 id，不归一化会导致同一篇文章
    每次抓都算“新”的，去重直接失效。
    """
    parts = urlsplit(url.strip())
    normalized_url = f"{parts.scheme}://{parts.netloc}{parts.path}".lower()
    seed = f"{(title or '').strip()}|{normalized_url}"
    return hashlib.md5(seed.encode("utf-8")).hexdigest()[:16]
