# -*- coding: utf-8 -*-
"""读侧聚合：把同一项目的招标 / 更正 / 中标候选人 / 中标结果 / 见证书收成一组。

只做「读」这一层——指纹仍按条记、推送仍按条算新增（新出的中标结果本来就是新事件），
这里只负责给结果列表与 Word 文档按项目重新归组展示。三条约定：
  - 键 = 归一化标题（去空白、去事件后缀），不拿采购人当键（没存），不做跨组模糊匹配；
  - 同一组只占一行，标题用最短的那条，组内按日期倒序排出各阶段；
  - 剥后缀后剩余不足 MIN_BASE_LEN 字的不剥（「电梯采购公告」这种泛称宁可各算各的，也不能误并）。
"""

from __future__ import annotations

import re
from typing import Any

from app.models import Notice

# 事件后缀：长的在前，避免「中标结果公示」先被「公示」截胡
EVENT_SUFFIXES: tuple[str, ...] = (
    "中标候选人公示",
    "中标结果公示",
    "中标结果公告",
    "成交结果公示",
    "成交结果公告",
    "评标结果公示",
    "竞争性磋商公告",
    "竞争性谈判公告",
    "公开招标公告",
    "候选人公示",
    "招标答疑",
    "答疑澄清",
    "答疑变更",
    "合同公示",
    "合同公告",
    "履约信息",
    "开标记录",
    "结果公示",
    "结果公告",
    "成交公告",
    "采购公告",
    "更正公告",
    "变更公告",
    "终止公告",
    "流标公告",
    "废标公告",
    "招标公告",
    "结果变更",
    "招标",
    "见证书",
    "公示",
    "公告",
)
# 剥完后仍以这些词收尾的（「…招标答疑2」这类带编号的尾巴）再剥一次
_TRAILING_VARIANT = re.compile(r"(答疑|澄清|补遗|变更)\d*$")
_WHITESPACE = re.compile(r"\s+")

# 剥完后缀至少还剩这么多字才剥：太短的多半是品类词，跟别的项目撞上就是误并
MIN_BASE_LEN = 6

DEFAULT_STAGE = "公告"


def strip_whitespace(title: str) -> str:
    return _WHITESPACE.sub("", title or "")


def project_key(title: str) -> str:
    """同项目的归并键：去空白、去事件后缀的标题。

    剥完一轮可能露出新的尾巴（「…安装招标答疑2」先剥答疑2、再剥招标），
    所以两套规则轮流试到不再变化为止。
    """
    t = strip_whitespace(title)
    while True:
        before = t
        for suffix in EVENT_SUFFIXES:
            if t.endswith(suffix) and len(t) - len(suffix) >= MIN_BASE_LEN:
                t = t[: -len(suffix)]
                break
        if t == before:
            m = _TRAILING_VARIANT.search(t)
            if m and len(t) - len(m.group(0)) >= MIN_BASE_LEN:
                t = t[: -len(m.group(0))]
        if t == before:
            break
    return t


def event_label(title: str) -> str:
    """给「阶段徽标」用的短标签：取原标题剥掉项目名后的那截事件词，没有就记「公告」。"""
    base = project_key(title)
    t = strip_whitespace(title)
    if base and t.startswith(base) and len(t) > len(base):
        return t[len(base):]
    return DEFAULT_STAGE


def _pick_display_title(titles: list[str]) -> str:
    """同组标题用最短的那条；同样长取出现次数多的，再按字典序稳定排序。"""
    counts: dict[str, int] = {}
    for t in titles:
        counts[t] = counts.get(t, 0) + 1
    return min(counts, key=lambda t: (len(strip_whitespace(t)), -counts[t], t))


def group_notices(notices: list[Notice]) -> list[dict[str, Any]]:
    """按 project_key 归并，返回可直接进 JSON 的分组列表。

    组内 stages 按发布日期倒序；组与组之间按「最新日期倒序」排，同日按键排。
    单条自成一组（count == 1），调用方不用分两套逻辑。
    """
    buckets: dict[str, list[Notice]] = {}
    for n in notices:
        buckets.setdefault(project_key(n.title), []).append(n)

    groups: list[dict[str, Any]] = []
    for key, items in buckets.items():
        ordered = sorted(items, key=lambda n: (n.publish_date or "", n.title), reverse=True)
        groups.append(
            {
                "key": key,
                "title": _pick_display_title([n.title for n in ordered]),
                "count": len(ordered),
                "has_new": any(n.is_new for n in ordered),
                "latest_date": ordered[0].publish_date or "",
                "sources": sorted({n.source_name for n in ordered if n.source_name}),
                "stages": [
                    {
                        "title": n.title,
                        "stage": event_label(n.title),
                        "date": n.publish_date or "",
                        "url": n.url,
                        "fingerprint": n.fingerprint,
                        "is_new": n.is_new,
                        "source_name": n.source_name,
                        "content": n.content,
                        "fields": dict(n.fields),
                    }
                    for n in ordered
                ],
            }
        )
    groups.sort(key=lambda g: g["key"])
    groups.sort(key=lambda g: g["latest_date"], reverse=True)
    return groups