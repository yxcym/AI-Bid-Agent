"""条款切片：把公告正文切成「完整条款 + 包号 + 小节标题」，并给出原文坐标。

为什么不能只做 `quote in full_text`：原文里确实有这句话，不代表系统理解对了。判断层必须先
拿到这句话所在的完整条款（含第几包、哪一小节），后面才能检查否定、例外、主体和跨包错位。
这里只负责切分与定位，不做任何语义判断。
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

PACKAGE_RE = re.compile(r"第\s*([一二三四五六七八九十百\d]+)\s*包")

HEADING_KEYWORDS = (
    "资格要求", "资格条件", "资格审查", "符合性审查", "评审因素", "评分标准",
    "评分办法", "评分细则", "废标", "无效投标", "投标人须知", "采购需求",
    "技术要求", "商务要求", "合同履行期限",
)

_PACKAGE_LINE_RE = re.compile(r"^第\s*[一二三四五六七八九十百\d]+\s*包\s*[：:、.．]?\s*[^。；;]{0,30}$")
_SENTENCE_RE = re.compile(r"[^。；;]+[。；;]?")


@dataclass(frozen=True)
class Clause:
    """一条条款：text 是原文连续切片，heading/package 是切分时挂上的上下文。"""

    index: int
    text: str
    start: int
    end: int
    norm_start: int
    norm_end: int
    heading: str
    package: str

    @property
    def context(self) -> str:
        parts = [part for part in (self.package, self.heading) if part]
        return " / ".join(parts)


@dataclass
class ClauseSet:
    full_text: str
    norm_text: str
    pos_map: list[int]
    clauses: list[Clause]

    def locate(self, quote: str) -> tuple[int, int] | None:
        """把引文定位回原文坐标（忽略空白差异），定位不到返回 None。"""
        needle = "".join(ch for ch in quote if not ch.isspace())
        if not needle:
            return None
        index = self.norm_text.find(needle)
        if index < 0:
            return None
        return self.pos_map[index], self.pos_map[index + len(needle) - 1] + 1

    def quote_in_clause(self, quote: str, clause: Clause) -> bool:
        """引文必须完整落在这一条条款的连续切片内，不能跨段拼凑。"""
        span = self.locate(quote)
        if span is None:
            return False
        return clause.start <= span[0] and span[1] <= clause.end


def _is_heading(line: str) -> bool:
    if len(line) > 60:
        return False
    if re.match(r"^[一二三四五六七八九十百]+[、.．]", line):
        return True
    if re.match(r"^（[一二三四五六七八九十]+）", line) and any(k in line for k in HEADING_KEYWORDS):
        return True
    if any(k in line for k in HEADING_KEYWORDS) and len(line) <= 24:
        return True
    return False


def split_clauses(full_text: str) -> ClauseSet:
    """按行与句号/分号切条款，并把最近的包号、小节标题挂到每条上。"""
    text = full_text.replace("\r\n", "\n").replace("\r", "\n")
    norm_chars: list[str] = []
    pos_map: list[int] = []
    for idx, char in enumerate(text):
        if char.isspace():
            continue
        norm_chars.append(char)
        pos_map.append(idx)
    norm_text = "".join(norm_chars)

    clauses: list[Clause] = []
    heading = ""
    package = ""
    offset = 0
    index = 0
    for raw_line in text.split("\n"):
        line_start = offset
        offset += len(raw_line) + 1
        line = raw_line.strip()
        if not line:
            continue

        package_match = PACKAGE_RE.search(line)
        if package_match and len(line) <= 60:
            new_package = f"第{package_match.group(1)}包"
            if new_package != package:
                package = new_package
                heading = ""
            if _PACKAGE_LINE_RE.match(line):
                continue

        if _is_heading(line):
            heading = line.rstrip("：: ")
            continue

        base = line_start + raw_line.find(line)
        for match in _SENTENCE_RE.finditer(line):
            segment = match.group(0)
            stripped = segment.strip()
            if len(stripped) < 4:
                continue
            lead = segment.find(stripped)
            start = base + match.start() + lead
            end = start + len(stripped)
            clauses.append(
                Clause(
                    index=index,
                    text=stripped,
                    start=start,
                    end=end,
                    norm_start=bisect.bisect_left(pos_map, start),
                    norm_end=bisect.bisect_left(pos_map, end),
                    heading=heading,
                    package=package,
                )
            )
            index += 1

    return ClauseSet(full_text=text, norm_text=norm_text, pos_map=pos_map, clauses=clauses)
