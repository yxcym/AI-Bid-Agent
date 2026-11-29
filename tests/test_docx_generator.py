# -*- coding: utf-8 -*-
"""Word 成色（外部评审 P1-2）：真超链接、标题层级、文件名不互相覆盖。全部离线。"""

from __future__ import annotations

import re
import zipfile
from datetime import datetime
from xml.sax.saxutils import unescape

from docx import Document
from docx.oxml.ns import qn

import app.docx_gen.generator as gen_module
from app.config import AppConfig
from app.docx_gen.generator import WordDocGenerator
from app.models import Notice, ParsedIntent

_INTENT = ParsedIntent(raw_query="储能 电站 招标", keyword="储能")


def _notice(i: int, content: str = "第一行正文\n第二行正文") -> Notice:
    return Notice(
        source_code="demo",
        source_name="演示站",
        title=f"第{i}个储能电站招标公告",
        url=f"https://example.com/notice/{i}?a=1&b=2",
        publish_date="2026-11-28",
        content=content,
    )


def _gen(tmp_path) -> WordDocGenerator:
    cfg = AppConfig()
    cfg.app.output_dir = str(tmp_path / "out")
    return WordDocGenerator(cfg)


def _rels(path) -> dict[str, tuple[str, str]]:
    """rId -> (Type, Target)。"""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/_rels/document.xml.rels").decode("utf-8")
    out = {}
    for m in re.finditer(r"<Relationship\b([^>]*)/>", xml):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        # 属性值里的 & 在 XML 里是 &amp;，还原成 URL 原文再比
        out[attrs["Id"]] = (attrs["Type"], unescape(attrs["Target"]))
    return out


# ---------------------------------------------------------------- 真超链接


def test_origin_links_are_real_hyperlinks(tmp_path):
    """原文链接必须是外部 relationship：只上颜色的纯文本在 Word 里点不动。"""
    path = _gen(tmp_path).generate(_INTENT, [_notice(1), _notice(2)])
    doc_xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf-8")
    rels = _rels(path)

    used = re.findall(r'<w:hyperlink [^>]*r:id="([^"]+)"', doc_xml)
    assert len(used) == 2, "两条公告各应有一个 w:hyperlink"
    for r_id in used:
        rel_type, target = rels[r_id]
        assert rel_type.endswith("/hyperlink")
        assert re.fullmatch(r"https://example\.com/notice/\d\?a=1&b=2", target), target
    # 链接文字（URL 本身）确实包在 w:hyperlink 里
    assert doc_xml.count("https://example.com/notice/1?a=1&amp;b=2") >= 1


def test_link_text_is_still_readable(tmp_path):
    path = _gen(tmp_path).generate(_INTENT, [_notice(1)])
    link_p = next(p for p in Document(path).paragraphs if p.text.startswith("原文链接"))
    assert "https://example.com/notice/1" in link_p.text or link_p.text == "原文链接："


# ---------------------------------------------------------------- 标题层级


def test_headings_give_navigation_structure(tmp_path):
    """文档名、重点速览是 Heading 1，每条公告是 Heading 2：导航窗格里才有东西可点。"""
    summary = {"overview": "概况", "model": "demo", "picks": [{"index": 1, "title": "甲", "why": "w", "risk": "r"}]}
    path = _gen(tmp_path).generate(_INTENT, [_notice(1), _notice(2)], summary)
    paras = [(p.style.name, p.text) for p in Document(path).paragraphs]

    assert paras[0] == ("Heading 1", "招投标信息汇总")
    assert ("Heading 1", "重点速览") in paras
    item_heads = [t for style, t in paras if style == "Heading 2"]
    assert item_heads == ["1. 第1个储能电站招标公告", "2. 第2个储能电站招标公告"]
    # 大纲级别是 Heading 样式自带的，导航窗格靠它；别在改样式时弄丢
    styles_xml = zipfile.ZipFile(path).read("word/styles.xml").decode("utf-8")
    for level in ("0", "1"):
        assert f'<w:outlineLvl w:val="{level}"/>' in styles_xml


def test_heading_styles_use_document_fonts_and_black(tmp_path):
    """默认模板的标题是蓝色主题字体，必须改成正文同款：英文 Times New Roman、中文宋体、黑色。"""
    path = _gen(tmp_path).generate(_INTENT, [_notice(1)])
    doc = Document(path)
    for name in ("Heading 1", "Heading 2"):
        style = doc.styles[name]
        rFonts = style.element.get_or_add_rPr().find(qn("w:rFonts"))
        assert rFonts.get(qn("w:ascii")) == "Times New Roman"
        assert rFonts.get(qn("w:eastAsia")) == "宋体"
        # 主题字体属性优先级高于具体字体名，残留一个字体就不生效
        for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
            assert rFonts.get(qn(attr)) is None, f"{name} 残留 {attr}"
        color = style.element.get_or_add_rPr().find(qn("w:color"))
        assert color.get(qn("w:val")) == "000000"
        assert color.get(qn("w:themeColor")) is None


def test_body_keeps_line_breaks(tmp_path):
    path = _gen(tmp_path).generate(_INTENT, [_notice(1, "第一行\n第二行\n第三行")])
    body = next(p for p in Document(path).paragraphs if p.text.startswith("第一行"))
    assert body._p.xml.count("<w:br/>") == 2


# ---------------------------------------------------------------- 文件名


class _FrozenDatetime:
    """生成器现在按配置时区取时（datetime.now(ZoneInfo(...))），冻结版也接住这个参数。"""

    @staticmethod
    def now(tz=None) -> datetime:
        return datetime(2026, 11, 28, 21, 30, 0)


def test_filename_has_seconds_and_never_overwrites(tmp_path, monkeypatch):
    """原来精确到分钟：同一分钟两轮互相覆盖。现在带秒，同一秒再出一版追加序号。"""
    monkeypatch.setattr(gen_module, "datetime", _FrozenDatetime)
    gen = _gen(tmp_path)
    first = gen.generate(_INTENT, [_notice(1)])
    assert first.name == "储能_电站_招标_20261128213000.docx"

    second = gen.generate(_INTENT, [_notice(1), _notice(2)])
    assert second.name == "储能_电站_招标_20261128213000-2.docx"

    third = gen.generate(_INTENT, [_notice(1)])
    assert third.name == "储能_电站_招标_20261128213000-3.docx"
    # 第一份还在，内容没被后两份动过
    assert len(Document(first).paragraphs) < len(Document(second).paragraphs)
    assert sorted(p.name for p in first.parent.glob("*.docx")) == sorted(
        [first.name, second.name, third.name]
    )


def test_generation_time_uses_configured_timezone(tmp_path):
    """容器系统时钟是 UTC：不按配置时区取时，文件名和「生成时间」会慢 8 小时
    （2026-11-28 实测：本地 21:35 生成，文档写 13:35）。"""
    from datetime import timedelta

    gen = _gen(tmp_path)
    now = gen._now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=8)


def test_illegal_query_still_produces_usable_name(tmp_path):
    gen = _gen(tmp_path)
    path = gen.generate(ParsedIntent(raw_query='a/b:c*d?e"f<g>h|i  j', keyword="ab"), [_notice(1)])
    assert re.fullmatch(r"[_a-z]+_\d{14}(-\d+)?\.docx", path.name), path.name
