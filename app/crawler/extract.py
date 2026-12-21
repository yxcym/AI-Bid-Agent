"""详情页正文抽取：选择器精确优先，通用启发式兜底。

为什么需要这一层：列表页只给标题＋几行摘要，"重点速览"经常只能看到两字标题，
Word 文档里也读不出招标范围、资格要求、预算这类决策信息。补抓详情页正文后，
摘要质量、关键词相关性判断、文档可读性同时改善——一处改动，三处受益。

三层降级：显式选择器 → 常见正文容器命名 → 文本密度评分 → body 兜底。
不引额外依赖（不用 readability/trafilatura），保持零新包，逻辑可审查、可单测。
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, NavigableString

# 页面里注定不是正文的块，直接拆掉，省得参与评分
_NOISE_TAGS = ("script", "style", "nav", "footer", "header", "aside", "form", "iframe", "noscript")

# 只有块级标签才断行；span/a/b 这类内联标签不断，否则"名/称："会被拆成两行
_BREAK_TAGS = {
    "p", "div", "br", "tr", "li", "ul", "ol", "table", "section", "article",
    "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "dt", "dd", "td", "th", "hr",
}

# class/id 里的噪声词：导航、页脚、分享、打印、面包屑、推荐位、广告。
# 按「词元」判断而不是整串正则，因为 class 命名有 nav / header-nav / printBtn / headerWrap 多种形态：
# 驼峰与连字符都要能拆出词元，而 ad 这类短词只能整词命中——否则 addWord（WPS/Word 粘贴到政务站
# 富文本框的标准 class）会被当成广告位，把包在 <samp class="… addWord …"> 里的正文值整块删掉
# （2026-12-01 实测 ccgp 中标公告正文 877 字掉到 313 字，只剩标题骨架）。
_NOISE_WORDS = frozenset(
    {
        "nav", "navbar", "navigation", "navigator", "menu", "menus", "footer", "header",
        "copyright", "breadcrumb", "breadcrumbs", "crumb", "sidebar",
        "share", "print", "banner", "advert", "advertisement", "ad", "ads", "related",
        "recommend", "recommended", "comment", "comments", "login", "search", "toolbar",
        "qrcode", "weixin", "weibo",
    }
)
_SEP_RE = re.compile(r"[^A-Za-z0-9]+")  # 连字符/下划线/空格：header-nav、print_btn
_CAMEL_RE = re.compile(r"[A-Z]+[a-z]*|[a-z]+|[0-9]+")  # 驼峰拆词：printBtn -> print、Btn

# 常见正文容器命名（政府站点与资讯站高频）
_MAIN_ATTR_RE = re.compile(r"content|article|artical|detail|mainbody|main-body|zoom|con-?t", re.I)

# 常见正文容器命名（政府站点与资讯站高频）
_MAIN_ATTR_RE = re.compile(r"content|article|artical|detail|mainbody|main-body|zoom|con-?t", re.I)

_MIN_TEXT = 60  # 低于这个字数不认为抽到了正文
_BLOCK_TAGS = ("div", "article", "section", "td", "body")


def extract_detail(html: str, detail_selector: str, max_chars: int, meta_selector: str = "") -> str:
    """详情页抽取总入口：正文优先，可选的公告概要只补在正文尾部供字段抽取。"""
    if not meta_selector:
        return extract_main_text(html, detail_selector, max_chars)
    meta = extract_meta_text(html, meta_selector, min(650, max(200, max_chars // 2)))
    base = extract_main_text(html, detail_selector, max_chars)
    if not base or not meta:
        return base
    # 只追加正文里没有的概要行，避免重复；正文原本已含概要时整段跳过。
    # 总长允许略超 detail_max_chars：正文仍在前段供 Word 600 字截断展示，
    # 尾部概要只用于字段抽取，不会把正文本体挤掉。
    new_lines = [line for line in meta.splitlines() if line and line not in base]
    if sum(len(x) for x in new_lines) < 20:
        return base
    return f"{base}\n【公告概要】\n" + "\n".join(new_lines)


def extract_meta_text(html: str, selector: str, max_chars: int = 650) -> str:
    """只取公告概要区的元数据文本（预算/采购人/公告时间等），不做正文兜底。"""
    if not html or not selector:
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(_NOISE_TAGS):
        tag.decompose()
    _drop_noise_by_attr(soup)
    _flatten_tables(soup)
    node = soup.select_one(selector)
    if node is None:
        return ""
    return _tidy(_node_text(node), max_chars)


def extract_main_text(html: str, selector: str = "", max_chars: int = 2000) -> str:
    """从详情页 HTML 里取出正文纯文本。取不到返回空串（调用方保留列表页摘要）。"""
    if not html or not html.strip():
        return ""

    soup = BeautifulSoup(html, "lxml")
    for tag in soup(_NOISE_TAGS):
        tag.decompose()
    _drop_noise_by_attr(soup)
    _flatten_tables(soup)

    text = ""
    if selector:
        node = soup.select_one(selector)
        if node is not None:
            text = _node_text(node)
            if len(text.strip()) < _MIN_TEXT:
                # 选择器写错或页面改版时，别把几十字的空壳当正文，退回通用抽取
                text = ""

    if not text:
        text = _by_known_name(soup)
    if not text:
        text = _by_density(soup)
    if not text:
        text = _node_text(soup.body or soup)

    return _tidy(text, max_chars)


# ------------------------------------------------------ 三层候选


def _by_known_name(soup: BeautifulSoup) -> str:
    """按常见 class/id 命名挑正文容器：命中里取文本最长的那个。"""
    best = ""
    for node in soup.find_all(_BLOCK_TAGS):
        attrs = " ".join(_attr_tokens(node))
        if not _MAIN_ATTR_RE.search(attrs):
            continue
        if _has_noise_attr(_attr_tokens(node)):  # content 里夹着 toolbar 之类，跳过
            continue
        text = _node_text(node)
        if len(text) > len(best):
            best = text
    return best if len(best) >= _MIN_TEXT else ""


def _by_density(soup: BeautifulSoup) -> str:
    """文本密度评分：正文通常"字多、链接少、段落多"。

    score = 纯文本长度 - 2×链接文字长度 + 20×段落数
    链接惩罚防止把整页导航容器选成正文；段落加权让真正的正文块胜出。
    """
    best_score = 0
    best_text = ""
    for node in soup.find_all(_BLOCK_TAGS):
        text = _node_text(node)
        if len(text) < _MIN_TEXT:
            continue
        link_len = sum(len(a.get_text(strip=True)) for a in node.find_all("a"))
        p_count = len(node.find_all("p"))
        score = len(text) - 2 * link_len + 20 * p_count
        if score > best_score:
            best_score, best_text = score, text
    return best_text


def _node_text(node) -> str:
    """取节点纯文本，只在块级标签处断行（内联标签连写，避免把词拆碎）。"""
    parts: list[str] = []
    for el in node.descendants:
        if isinstance(el, NavigableString):
            parts.append(str(el))
        elif getattr(el, "name", None) in _BREAK_TAGS:
            parts.append("\n")
    return "".join(parts)


# ------------------------------------------------------ 清洗与截断


def _attr_tokens(node) -> list[str]:
    tokens: list[str] = []
    cls = node.get("class") or []
    if isinstance(cls, str):
        cls = [cls]
    tokens.extend(cls)
    node_id = node.get("id") or ""
    if node_id:
        tokens.append(node_id)
    return [str(t) for t in tokens if t]


def _has_noise_attr(tokens: list[str]) -> bool:
    """class/id 拆成词元后，是否含噪声词——命中即视为导航/页脚/分享/广告位。

    拆两层：先按连字符与下划线切（`header-nav` → header / nav），再按驼峰切
    （`printBtn` → print / Btn）。这样 `printBtn`、`headerWrap`、`menus` 都能命中，
    而 `addWord`（→ add / Word）、`downloadBtn`（→ download / Btn）、`gradient`
    都拆不出 `ad` 这个词元，不会被误判成广告位。
    """
    for token in tokens:
        for chunk in _SEP_RE.split(token):
            for word in _CAMEL_RE.findall(chunk):
                if word.lower() in _NOISE_WORDS:
                    return True
    return False


def _drop_noise_by_attr(soup: BeautifulSoup) -> None:
    doomed = []
    for node in soup.find_all(True):
        if _has_noise_attr(_attr_tokens(node)):
            doomed.append(node)
    for node in doomed:
        node.decompose()


def _flatten_tables(soup: BeautifulSoup) -> None:
    """把表格压成"一行一条记录"的文本。

    政府站点详情页大量用 table 排版，get_text("\\n") 会把每个单元格拆成单独一行，
    正文变成"采购单位 / 安徽某学校 / 地 / 址： / 合肥…"这种碎片，600 字额度全被
    地址电话吃光。按 tr 聚合单元格后，一行就是"字段 值"，可读性和信息密度都回来。
    """
    for table in soup.find_all("table"):
        rows: list[str] = []
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            line = "  ".join(c for c in cells if c)
            if line:
                rows.append(line)
        if rows:
            table.replace_with(soup.new_string("\n" + "\n".join(rows) + "\n"))


_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
# 纯标点/分隔符行，也没有信息
_JUNK_LINE_RE = re.compile(r"^[\W_]+$", re.U)
# 纯英文标识符行（如页面锚点残留的 contentTable、vF_detail_content_container）
# 不含数字才丢：项目编号（GZZD-ZFCG-2026-SJQ-1102-01）也是「字母开头 + 连字符」，
# 但真值一定带数字；判据留给不含数字的裸标识符，避免把编号当真值丢掉（2026-12-01 实测）
_ASCII_ID_RE = re.compile(r"^[A-Za-z][A-Za-z_-]*$")
# Word 列表域代码残渣：网页源码里的 <!--[if !supportLists]-->1.<!--[endif]-->
_MERGE_FIELD_RE = re.compile(r"\[if [^\]]*\]|\[endif\]", re.I)


def _tidy(text: str, max_chars: int) -> str:
    """按行收敛：压缩空白、丢纯符号行、合并重复空行，最后按字数截断。"""
    if not text:
        return ""
    lines: list[str] = []
    for raw in text.splitlines():
        line = _MERGE_FIELD_RE.sub("", raw)
        line = _WS_RE.sub(" ", line).strip()
        if not line or _JUNK_LINE_RE.match(line) or _ASCII_ID_RE.match(line):
            continue
        lines.append(line)

    merged = "\n".join(lines)
    merged = re.sub(r"\n{3,}", "\n\n", merged).strip()
    if len(merged) > max_chars:
        merged = merged[:max_chars].rstrip("，。、；:：") + "……（正文过长，已截断）"
    return merged


# ------------------------------------------------------ 选择器失效自检

# 站点级元数据/样板行：只有「外层容器」（标题＋公告概要＋正文）才带，纯正文容器里不存在。
# 2026-12-01 基线实测：修复前 ccgp 20 条正文每条都顶着「公告概要」，换到 div.vF_detail_content 后 0 条。
_META_MARKERS = re.compile(
    r"公告概要|公告信息|中小微企业融资申请|打印本页|关闭窗口|正文开始|正文结束|html\s*公告内容文档",
    re.I,
)
_META_LINE_SPLIT = re.compile(r"[\r\n|]+")


def count_meta_markers(text: str) -> int:
    """数正文里站点元数据/样板行占了几行（同一行多次命中只算一次）。

    用途是「选择器失效」的自检。selector 写对时这些行在正文容器里根本不存在；页面改版、
    容器 class 改名之后，抽取会静默退回通用层，抓到的就是外层的标题＋概要元数据块——
    文档照常生成、日志不报错，只是正文换成了公告概要。

    必须在清洗之前数：清洗阶段会把「打印本页」这类行整行剔掉，剔完就再也看不见信号了。
    """
    if not text:
        return 0
    hits = 0
    for line in _META_LINE_SPLIT.split(text):
        if line.strip() and _META_MARKERS.search(line):
            hits += 1
    return hits
