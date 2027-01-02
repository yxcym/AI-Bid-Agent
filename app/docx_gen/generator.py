"""Word 生成：python-docx，严格按 {查询}_{时间}.docx 命名。

字体按中文/英文分开设置（中文宋体、英文 Times New Roman），
这是正式交付文档的基本要求，不然中文在 Word 里会掉成等线体。

成色上的三条约定（2026-11-28 外部评审 P1-2）：
  - 原文链接是真超链接（外部 relationship），不是只上了颜色的纯文本；
  - 文档名与条目标题用 Heading 样式，Word 的导航窗格里有东西可点；
  - 文件名带秒、撞名加序号，同一分钟出两份不会互相覆盖。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from app.config import AppConfig
from app.models import Notice, ParsedIntent
from app.pipeline.aggregate import group_notices
from app.pipeline.fields import FIELD_LABELS

_ILLEGAL_FILENAME = re.compile(r'[\\/:*?"<>|\s]+')
_LINK_COLOR = RGBColor(0x1F, 0x4E, 0x79)
_GREY = RGBColor(0x59, 0x59, 0x59)
_BLACK = RGBColor(0x00, 0x00, 0x00)
# 关键信息小表：标签列浅底纹 + 值列白底，转发出去比一长串分号文本好读
_KEY_LABEL_WIDTH = Cm(2.6)
_KEY_VALUE_WIDTH = Cm(13.4)
_KEY_LABEL_SHADE = "F2F4F7"
_TABLE_BORDER_COLOR = "D0D7DE"


class WordDocGenerator:
    def __init__(self, config: AppConfig) -> None:
        self._cfg = config
        self._out_dir = config.output_path()

    def generate(
        self,
        intent: ParsedIntent,
        notices: list[Notice],
        summary: dict | None = None,
        coverage: list[str] | None = None,
    ) -> Path:
        self._out_dir.mkdir(parents=True, exist_ok=True)
        doc = Document()
        self._setup_normal_style(doc)
        self._setup_heading_styles(doc)

        # 读侧聚合：同一项目的招标/更正/中标候选人/中标结果/见证书收成一组，按项目出一条
        groups = group_notices(notices)
        self._add_title(doc, intent.raw_query)
        self._add_meta(doc, intent, notices, coverage, group_count=len(groups))
        if summary:
            self._add_summary(doc, summary)

        for i, group in enumerate(groups, start=1):
            self._add_group(doc, i, group)

        target = self._out_dir / self._unique_name(_safe_name(intent.raw_query))
        doc.save(str(target))
        return target

    # ------------------------------------------------------ 版面

    def _setup_normal_style(self, doc: Document) -> None:
        style = doc.styles["Normal"]
        style.font.name = self._cfg.doc.font_en
        style.font.size = Pt(10.5)
        rPr = style.element.get_or_add_rPr()
        rFonts = rPr.find(qn("w:rFonts"))
        if rFonts is None:
            rFonts = OxmlElement("w:rFonts")
            rPr.append(rFonts)
        rFonts.set(qn("w:ascii"), self._cfg.doc.font_en)
        rFonts.set(qn("w:hAnsi"), self._cfg.doc.font_en)
        rFonts.set(qn("w:eastAsia"), self._cfg.doc.font_cn)
        style.paragraph_format.line_spacing = 1.5

    def _setup_heading_styles(self, doc: Document) -> None:
        """标题样式统一成文档字体与黑色。

        默认模板的标题是蓝色 + 主题字体（Calibri Light 一类），跟正文的宋体 / Times New Roman
        是两套观感。只设 font.name 不够：rFonts 上的 asciiTheme 这类主题字体属性优先级更高，
        不删掉的话写进去的具体字体名不生效。
        """
        for name, size in (("Heading 1", 14), ("Heading 2", 12)):
            style = doc.styles[name]
            style.font.name = self._cfg.doc.font_en
            style.font.size = Pt(size)
            style.font.bold = True
            style.font.color.rgb = _BLACK  # python-docx 会连带清掉 themeColor，否则蓝色照旧
            rPr = style.element.get_or_add_rPr()
            rFonts = rPr.find(qn("w:rFonts"))
            if rFonts is None:
                rFonts = OxmlElement("w:rFonts")
                rPr.append(rFonts)
            for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                if rFonts.get(qn(attr)) is not None:
                    del rFonts.attrib[qn(attr)]
            rFonts.set(qn("w:ascii"), self._cfg.doc.font_en)
            rFonts.set(qn("w:hAnsi"), self._cfg.doc.font_en)
            rFonts.set(qn("w:eastAsia"), self._cfg.doc.font_cn)

    def _add_title(self, doc: Document, text: str) -> None:
        p = doc.add_heading("招投标信息汇总", level=1)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        self._style_run(p.runs[0], size=18, bold=True)
        p2 = doc.add_paragraph()
        p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run2 = p2.add_run(text)
        self._style_run(run2, size=11, color=_GREY)

    def _now(self) -> datetime:
        """按配置时区取当前时间（ScheduleSection.timezone，默认 Asia/Shanghai）。

        容器系统时钟是 UTC，直接 datetime.now() 会把文件名和「生成时间」写慢 8 小时
        （2026-11-28 实测：本地 21:35 生成，文档写 13:35）。
        """
        return datetime.now(ZoneInfo(self._cfg.schedule.timezone))

    def _add_meta(
        self,
        doc: Document,
        intent: ParsedIntent,
        notices: list[Notice],
        coverage: list[str] | None = None,
        group_count: int | None = None,
    ) -> None:
        new_line = f"本轮新增：{len(notices)} 条"
        if group_count is not None and group_count < len(notices):
            new_line += f"（归并为 {group_count} 个项目，同项目的招标/更正/中标/见证书收在一组）"
        lines = [
            f"生成时间：{self._now():%Y-%m-%d %H:%M}",
            f"检索条件：关键词「{intent.keyword or '—'}」"
            f" / 区域「{intent.region or '不限'}」"
            f" / 时间「{intent.time_range_text or '—'}」",
            f"来源站点：{'、'.join(sorted({n.source_name for n in notices})) or '—'}",
            new_line,
        ]
        if coverage:
            # 「时间」写的是提问口径，「数据覆盖」才是这批条目真正的日期范围。
            # Word 是主要转发物，只靠界面提示传不到收件人手里，所以两行都要写。
            lines.append(f"数据覆盖：{'；'.join(coverage)}")
        for line in lines:
            p = doc.add_paragraph()
            run = p.add_run(line)
            self._style_run(run, size=9, color=_GREY)
            p.paragraph_format.space_after = Pt(2)

        self._add_divider(doc)

    def _add_summary(self, doc: Document, summary: dict) -> None:
        """重点速览页：模型只给judgement，标题/链接由代码回填（防编造）。

        S11：没有模型（未配 key 或被关掉）或模型失败时，这一页由规则按字段完整度整理，
        标题与页脚都明示「规则整理」，只列预算/截止/采购人等原文事实，不写模型式理由与风险。
        """
        is_rule = (summary.get("mode") or "model") == "rule"
        head = doc.add_heading("重点速览（规则整理）" if is_rule else "重点速览", level=1)
        self._style_run(head.runs[0], size=13, bold=True)
        head.paragraph_format.space_before = Pt(4)
        head.paragraph_format.space_after = Pt(4)

        if summary.get("overview"):
            p = doc.add_paragraph()
            p.paragraph_format.first_line_indent = Pt(21)
            run = p.add_run(summary["overview"])
            self._style_run(run, size=10.5)

        for pick in summary.get("picks") or []:
            title_p = doc.add_paragraph()
            title_p.paragraph_format.space_before = Pt(8)
            title_p.paragraph_format.space_after = Pt(2)
            title_run = title_p.add_run(f"{pick.get('index')}. {pick.get('title', '')}")
            self._style_run(title_run, size=11, bold=True)

            if is_rule:
                key_p = doc.add_paragraph()
                key_run = key_p.add_run(f"关键字段：{pick.get('fields_brief') or '—'}")
                self._style_run(key_run, size=10.5, color=_GREY)
                continue

            why_p = doc.add_paragraph()
            why_run = why_p.add_run(f"为什么值得看：{pick.get('why') or '—'}")
            self._style_run(why_run, size=10.5)

            risk_p = doc.add_paragraph()
            risk_run = risk_p.add_run(f"风险提示：{pick.get('risk') or '未见明显风险'}")
            self._style_run(risk_run, size=10.5, color=_GREY)

        note = doc.add_paragraph()
        note_run = note.add_run(
            "本页由规则按字段完整度整理（未使用模型），不含模型判断与风险提示；"
            "事实与原文以下方逐条列表为准。"
            if is_rule
            else (
                f"本页由模型（{summary.get('model', '—')}）基于标题与正文节选生成，仅供参考；"
                "事实与原文以下方逐条列表为准。"
            )
        )
        self._style_run(note_run, size=8.5, color=_GREY)
        note.paragraph_format.space_before = Pt(8)
        self._add_divider(doc)

    def _add_group(self, doc: Document, index: int, group: dict) -> None:
        """一个项目一条 Heading 2（导航窗格按项目跳，不再按公告条数跳）。

        单条成组就沿用原样（来源 + 发布日期一行、正文、原文链接）；
        多条成组先列一行「阶段一览」，再按日期倒序逐条展开，正文一条不丢。
        """
        stages = group["stages"]
        p = doc.add_heading(f"{index}. {group['title']}", level=2)
        self._style_run(p.runs[0], size=12, bold=True)
        p.paragraph_format.space_before = Pt(10)
        p.paragraph_format.space_after = Pt(3)

        if len(stages) == 1:
            s = stages[0]
            meta = doc.add_paragraph()
            meta_run = meta.add_run(f"来源：{s['source_name']}　发布日期：{s['date'] or '未标注'}")
            self._style_run(meta_run, size=9, color=_GREY)
            meta.paragraph_format.space_after = Pt(3)
            self._add_fields_table(doc, s.get("fields") or {})
            self._add_judge_table(doc, s.get("judge"))
            body = doc.add_paragraph()
            body.paragraph_format.first_line_indent = Pt(21)
            body_run = body.add_run(s["content"])
            self._style_run(body_run, size=10.5)
            link = doc.add_paragraph()
            link_run = link.add_run("原文链接：")
            self._style_run(link_run, size=9, color=_GREY)
            self._add_hyperlink(link, s["url"], s["url"])
            return

        line = doc.add_paragraph()
        stages_txt = "；".join(f"{s['stage']} {s['date'] or '日期未标注'}" for s in stages)
        run = line.add_run(f"同项目 {len(stages)} 条（按日期倒序）：{stages_txt}")
        self._style_run(run, size=9, color=_GREY)
        line.paragraph_format.space_after = Pt(3)

        for s in stages:
            sp = doc.add_paragraph()
            srun = sp.add_run(f"【{s['stage']}】{s['date'] or '日期未标注'}　来源：{s['source_name']}")
            self._style_run(srun, size=10, bold=True)
            sp.paragraph_format.space_before = Pt(4)
            sp.paragraph_format.space_after = Pt(2)
            self._add_fields_table(doc, s.get("fields") or {})
            self._add_judge_table(doc, s.get("judge"))
            body = doc.add_paragraph()
            body.paragraph_format.first_line_indent = Pt(21)
            body_run = body.add_run(s["content"])
            self._style_run(body_run, size=10.5)
            link = doc.add_paragraph()
            link_run = link.add_run("原文链接：")
            self._style_run(link_run, size=9, color=_GREY)
            self._add_hyperlink(link, s["url"], s["url"])

    def _add_fields_table(self, doc: Document, fields: dict) -> None:
        """关键信息改成「标签 | 值」两列浅底纹小表（S12）。

        只列本轮真正抽到值的字段——一个都没有就整张表不出现，不留空壳；
        分标包预算这类长文本在值列内自动换行，比挤在一行分号文本里好读。
        """
        rows = []
        for key, label in FIELD_LABELS.items():
            value = str((fields or {}).get(key) or "").strip()
            if value:
                rows.append((label, value))
        if not rows:
            return

        table = doc.add_table(rows=len(rows), cols=2)
        table.style = "Table Grid"
        table.autofit = False
        self._style_table_borders(table)
        for i, (label, value) in enumerate(rows):
            label_cell, value_cell = table.rows[i].cells
            label_cell.width = _KEY_LABEL_WIDTH
            value_cell.width = _KEY_VALUE_WIDTH
            self._shade_cell(label_cell, _KEY_LABEL_SHADE)
            lp = label_cell.paragraphs[0]
            lp.paragraph_format.line_spacing = 1.15
            lrun = lp.add_run(label)
            self._style_run(lrun, size=9, bold=True, color=_GREY)
            vp = value_cell.paragraphs[0]
            vp.paragraph_format.line_spacing = 1.15
            vrun = vp.add_run(value)
            self._style_run(vrun, size=9)

        # 表后留一点空隙（4pt 字号的小空段），否则下一段正文会贴着表格底边
        gap = doc.add_paragraph()
        space_run = gap.add_run("")
        self._style_run(space_run, size=4)
        gap.paragraph_format.line_spacing = 1.0
        gap.paragraph_format.space_after = Pt(2)

    def _add_judge_table(self, doc: Document, judge: dict | None) -> None:
        """资格条件核对双栏表（路线 7.1.1 第四层：原文与系统理解强制并排，一眼核对有没有曲解）。

        左栏是「公告原文」完整条款切片（带标包与小节标题），右栏是「系统理解」（三档结论+理由+五槽位摘要）。
        未配置画像时只列招标要求清单，标题明示「不做判断」；阶段一没有模型，无「满足/稳过」徽章。
        """
        items = (judge or {}).get("items") or []
        if not items:
            return
        has_profile = bool((judge or {}).get("profile_name"))
        head = doc.add_paragraph()
        head_text = (
            f"资格条件核对（规则初筛，{len(items)} 条）"
            if has_profile
            else f"招标资格要求清单（未配置企业画像，只列要求不做判断，{len(items)} 条）"
        )
        hrun = head.add_run(head_text)
        self._style_run(hrun, size=9, bold=True)
        head.paragraph_format.space_before = Pt(4)
        head.paragraph_format.space_after = Pt(2)

        table = doc.add_table(rows=len(items) + 1, cols=2)
        table.style = "Table Grid"
        table.autofit = False
        self._style_table_borders(table)
        for cell, text in ((table.rows[0].cells[0], "公告原文"), (table.rows[0].cells[1], "系统理解")):
            self._shade_cell(cell, _KEY_LABEL_SHADE)
            p = cell.paragraphs[0]
            p.paragraph_format.line_spacing = 1.15
            run = p.add_run(text)
            self._style_run(run, size=8.5, bold=True, color=_GREY)
        for i, item in enumerate(items, start=1):
            left_cell, right_cell = table.rows[i].cells
            scope_parts = [p for p in (item.get("package_scope"), item.get("heading")) if p and p != "未标注"]
            left_text = ("［" + " · ".join(scope_parts) + "］" if scope_parts else "") + str(item.get("clause") or "")
            lp = left_cell.paragraphs[0]
            lp.paragraph_format.line_spacing = 1.15
            lrun = lp.add_run(left_text)
            self._style_run(lrun, size=8.5)

            rp = right_cell.paragraphs[0]
            rp.paragraph_format.line_spacing = 1.15
            vrun = rp.add_run(f"【{item.get('verdict') or '待人工核实'}】{item.get('reason') or ''}")
            self._style_run(vrun, size=8.5)
            slots = " ｜ ".join(
                f"{label} {item.get(key, '')}"
                for key, label in (
                    ("subject", "对谁"),
                    ("clause_type", "性质"),
                    ("operator_value", "门槛"),
                    ("precondition", "前提"),
                )
                if str(item.get(key, "")).strip() and item.get(key) != "无"
            )
            if slots:
                rp.add_run().add_break(WD_BREAK.LINE)
                srun = rp.add_run(slots)
                self._style_run(srun, size=8, color=_GREY)

        note = doc.add_paragraph()
        nrun = note.add_run("规则初筛，不替代人工核对；引文命中不等于语义理解正确。")
        self._style_run(nrun, size=8, color=_GREY)
        note.paragraph_format.space_before = Pt(2)

    def _style_table_borders(self, table) -> None:
        """默认表格线是纯黑，改成浅灰直线，跟正文观感一致。"""
        tblPr = table._tbl.tblPr
        borders = OxmlElement("w:tblBorders")
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), "4")
            el.set(qn("w:color"), _TABLE_BORDER_COLOR)
            borders.append(el)
        tblPr.append(borders)

    def _shade_cell(self, cell, fill: str) -> None:
        """给单元格加纯色底纹（w:shd）；python-docx 没有现成 API。"""
        tcPr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), fill)
        tcPr.append(shd)

    def _add_divider(self, doc: Document) -> None:
        p = doc.add_paragraph()
        pPr = p._p.get_or_add_pPr()
        borders = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "6")
        bottom.set(qn("w:color"), "BFBFBF")
        borders.append(bottom)
        pPr.append(borders)

    def _add_hyperlink(self, paragraph, url: str, text: str) -> None:
        """真超链接：先在文档部件上登记一条外部关系，再用 w:hyperlink 把这段文字包起来。

        只给文字上蓝色是点不动的（评审原话：Word 里的「原文链接」不可点击）。
        run 先按普通方式建好（字体、字号走 _style_run），再把它的 XML 节点挪进 w:hyperlink。
        """
        r_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), r_id)
        run = paragraph.add_run(text)
        self._style_run(run, size=9, color=_LINK_COLOR)
        run.font.underline = True
        hyperlink.append(run._element)
        paragraph._p.append(hyperlink)

    # ------------------------------------------------------ 工具

    def _unique_name(self, stem: str) -> str:
        """{查询}_{年月日时分秒}.docx；同一秒里再出一版就追加 -2、-3，绝不覆盖上一份。

        原先是精确到分钟：同一分钟连跑两轮，后一份直接盖掉前一份，而两轮的条目可能并不相同。
        """
        stamp = self._now().strftime("%Y%m%d%H%M%S")
        candidate = f"{stem}_{stamp}.docx"
        seq = 2
        while (self._out_dir / candidate).exists():
            candidate = f"{stem}_{stamp}-{seq}.docx"
            seq += 1
        return candidate

    def _style_run(
        self,
        run,
        size: float | None = None,
        bold: bool = False,
        color: RGBColor | None = None,
    ) -> None:
        run.font.name = self._cfg.doc.font_en
        if size:
            run.font.size = Pt(size)
        run.font.bold = bold
        if color:
            run.font.color.rgb = color
        rPr = run._element.get_or_add_rPr()
        rFonts = rPr.find(qn("w:rFonts"))
        if rFonts is None:
            rFonts = OxmlElement("w:rFonts")
            rPr.append(rFonts)
        rFonts.set(qn("w:ascii"), self._cfg.doc.font_en)
        rFonts.set(qn("w:hAnsi"), self._cfg.doc.font_en)
        rFonts.set(qn("w:eastAsia"), self._cfg.doc.font_cn)


def _safe_name(text: str, limit: int = 40) -> str:
    cleaned = _ILLEGAL_FILENAME.sub("_", (text or "bid-agent").strip())
    return cleaned[:limit] or "bid-agent"
