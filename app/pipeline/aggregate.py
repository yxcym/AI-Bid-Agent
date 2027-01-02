# -*- coding: utf-8 -*-
"""读侧聚合：把同一项目的招标 / 更正 / 中标候选人 / 中标结果 / 见证书收成一组。

只做「读」这一层——指纹仍按条记、推送仍按条算新增（新出的中标结果本来就是新事件），
这里只负责给结果列表与 Word 文档按项目重新归组展示。三条约定：
  - 归并键：优先 `project_no`（`no:编号`，跨来源的漏字标题也能并成一组，如「湖市…」漏「巢」字）；
    没有编号时退回原标题后缀规则 `project_key`（不拿采购人当键，不做标题相似度模糊匹配）；
  - 同一组只占一行，标题用最短的那条，组内 `stages` 按日期倒序排出各阶段；
  - 剥后缀后剩余不足 MIN_BASE_LEN 字的不剥（「电梯采购公告」这种泛称宁可各算各的，也不能误并）。
  - S4 时间线标注（仅 `count >= 2` 多阶段组给非空标签，单条自成组不显示多余标签）：
    返回按时间正序的 `timeline` 摘要、最早招标日 `earliest_tender_date`、最新更正日 `latest_clarify_date`、
    是否延期 `extended`，并在截止日相比更早一条发生变化的阶段上标 `deadline_changed=True`。
"""

from __future__ import annotations

import re
from typing import Any

from app.models import Notice
from app.pipeline.fields import STAGE_CLARIFY, STAGE_TENDER, classify_stage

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
_EXTEND_TITLE_RE = re.compile(r"延期|顺延|推迟")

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


def _group_bucket_key(notice: Notice) -> str:
    pno = str((notice.fields or {}).get("project_no") or "").strip()
    return f"no:{pno}" if pno else project_key(notice.title)


def _pick_display_title(titles: list[str]) -> str:
    """同组标题用最短的那条；同样长取出现次数多的，再按字典序稳定排序。"""
    counts: dict[str, int] = {}
    for t in titles:
        counts[t] = counts.get(t, 0) + 1
    return min(counts, key=lambda t: (len(strip_whitespace(t)), -counts[t], t))


def _annotate_stages(stages: list[dict[str, Any]], project_no: str) -> dict[str, Any]:
    """在 `stages`（已按日期倒序）上打变更标记，并返回组级 S4 摘要字段。"""
    multi = len(stages) > 1
    # 时间正序遍历截止日：后发布的公告截止日与上一次已知截止日不同，视为截止变更；往后推即延期
    chrono_indices = sorted(range(len(stages)), key=lambda i: (stages[i]["date"] or "", stages[i]["title"]))
    prev_deadline = ""
    extended = False
    deadline_changed_any = False
    for idx in chrono_indices:
        s = stages[idx]
        dl = str((s.get("fields") or {}).get("deadline") or "").strip()[:10]
        s["deadline"] = dl
        s["deadline_changed"] = False
        if not multi:
            continue
        if dl and prev_deadline and dl != prev_deadline:
            s["deadline_changed"] = True
            deadline_changed_any = True
            if dl > prev_deadline:
                extended = True
        if dl:
            prev_deadline = dl
        if s["stage_kind"] == STAGE_CLARIFY and _EXTEND_TITLE_RE.search(s["title"]):
            extended = True

    tender_dates = [s["date"] for s in stages if multi and s["stage_kind"] == STAGE_TENDER and s["date"]]
    clarify_dates = [s["date"] for s in stages if multi and s["stage_kind"] == STAGE_CLARIFY and s["date"]]
    timeline = [
        {
            "date": stages[i]["date"],
            "stage": stages[i]["stage"],
            "stage_kind": stages[i]["stage_kind"],
            "title": stages[i]["title"],
            "url": stages[i]["url"],
            "deadline": stages[i]["deadline"],
            "deadline_changed": stages[i]["deadline_changed"],
        }
        for i in chrono_indices
    ]
    return {
        "project_no": project_no,
        "earliest_tender_date": min(tender_dates) if tender_dates else "",
        "latest_clarify_date": max(clarify_dates) if clarify_dates else "",
        "extended": extended if multi else False,
        "deadline_changed": deadline_changed_any if multi else False,
        "timeline": timeline,
    }


def group_notices(notices: list[Notice]) -> list[dict[str, Any]]:
    """优先按 `project_no` 归并、无编号退回 `project_key`，返回可直接进 JSON 的分组列表。

    组内 stages 按发布日期倒序；组与组之间按「最新日期倒序」排，同日按键排。
    单条自成一组（count == 1），调用方不用分两套逻辑。
    """
    buckets: dict[str, list[Notice]] = {}
    for n in notices:
        buckets.setdefault(_group_bucket_key(n), []).append(n)

    groups: list[dict[str, Any]] = []
    for key, items in buckets.items():
        ordered = sorted(items, key=lambda n: (n.publish_date or "", n.title), reverse=True)
        pno = str((ordered[0].fields or {}).get("project_no") or "").strip() if key.startswith("no:") else ""
        stage_items = [
            {
                "title": n.title,
                "stage": event_label(n.title),
                "stage_kind": classify_stage(n.title),
                "date": n.publish_date or "",
                "url": n.url,
                "fingerprint": n.fingerprint,
                "is_new": n.is_new,
                "source_name": n.source_name,
                "content": n.content,
                "fields": dict(n.fields),
                # 资格核对结果（judge.enabled 时才有值；未开启为 None，前端与 Word 据此隐藏）
                "judge": n.judge,
                "deadline": "",
                "deadline_changed": False,
            }
            for n in ordered
        ]
        summary = _annotate_stages(stage_items, pno)
        groups.append(
            {
                "key": key,
                "title": _pick_display_title([n.title for n in ordered]),
                "count": len(ordered),
                "has_new": any(n.is_new for n in ordered),
                "latest_date": ordered[0].publish_date or "",
                "sources": sorted({n.source_name for n in ordered if n.source_name}),
                "stages": stage_items,
                **summary,
            }
        )
    groups.sort(key=lambda g: g["key"])
    groups.sort(key=lambda g: g["latest_date"], reverse=True)
    return groups
