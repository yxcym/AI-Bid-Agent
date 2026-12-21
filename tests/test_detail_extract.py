# -*- coding: utf-8 -*-
"""详情页正文抽取与补抓编排的单测（不联网）。"""

from __future__ import annotations

from app.config import AppConfig, SiteConfig
from app.crawler.extract import extract_main_text
from app.models import Notice, PipelineResult, ParsedIntent, RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.service import PipelineService

# 一个带导航、面包屑、正文、页脚的仿真页
_PAGE = """
<html><body>
  <nav class="nav"><a href="/">首页</a><a href="/a">政采法规</a><a href="/b">信息公告</a></nav>
  <div class="breadcrumb">当前位置：首页 » 政采公告</div>
  <div class="vF_detail_main">
    <p>项目编号：2026-HF-001</p>
    <p>项目名称：合肥市充电桩建设项目（二期）</p>
    <p>采购方式：公开招标，预算金额 860 万元。</p>
    <p>投标人资格：具备电力工程施工总承包三级及以上资质，近三年类似业绩不少于两项。</p>
    <p>获取招标文件时间：2026年11月28日至12月5日，每日9:00至17:00。</p>
  </div>
  <footer class="footer">版权所有 中国政府采购网 ICP备000000号</footer>
  <div class="share">分享到：微信 微博</div>
</body></html>
"""


def test_selector_takes_main_block():
    text = extract_main_text(_PAGE, "div.vF_detail_main")
    assert "项目编号：2026-HF-001" in text
    assert "预算金额 860 万元" in text
    assert "版权所有" not in text  # 页脚被剔除
    assert "分享到" not in text


def test_meta_selector_appends_summary_for_fields_only():
    from app.crawler.extract import extract_detail
    html = """
    <html><body>
      <div class="vF_detail_main">
        <table>
          <tr><td>预算金额</td><td>￥55.000000万元（人民币）</td></tr>
          <tr><td>采购单位</td><td>某市数据局</td></tr>
        </table>
        <div class="vF_detail_content"><p>项目概况：本项目采购服务器一批，详见采购文件。投标人须在响应截止时间前提交响应文件，并满足资格要求。本项目不接受联合体投标，具体要求以采购文件为准。</p></div>
      </div>
    </body></html>
    """
    body_only = extract_detail(html, "div.vF_detail_content", 1200)
    with_meta = extract_detail(html, "div.vF_detail_content", 1200, "div.vF_detail_main")
    assert "预算金额" not in body_only
    assert "【公告概要】" in with_meta
    assert with_meta.startswith("项目概况")  # 正文仍在最前，Word 600 字截断不会被概要挤掉
    assert "预算金额" in with_meta and "某市数据局" in with_meta


def test_known_class_without_selector():
    """没配选择器时，靠常见命名（content/detail 等）也能命中正文。"""
    html = '<html><body><div class="nav">菜单</div><div class="content"><p>' + "正文内容。" * 30 + "</p></div></body></html>"
    text = extract_main_text(html)
    assert "正文内容" in text
    assert "菜单" not in text


def test_density_floor_when_naming_is_generic():
    """命名不带线索时，用文本密度评分挑段落最密的块。"""
    html = (
        "<html><body>"
        '<div class="nav"><a href="/x">导航甲</a><a href="/y">导航乙</a></div>'
        "<div>" + "<p>" + "招标范围包括充电桩设备采购与安装调试。" * 6 + "</p>" + "</div>"
        "</body></html>"
    )
    text = extract_main_text(html)
    assert "招标范围" in text


def test_truncate_and_mark():
    text = extract_main_text(_PAGE, "div.vF_detail_main", max_chars=40)
    assert len(text) <= 40 + len("……（正文过长，已截断）")
    assert text.endswith("……（正文过长，已截断）")


def test_empty_html_returns_empty():
    assert extract_main_text("") == ""
    assert extract_main_text("   ") == ""


def test_noise_only_page_does_not_crash():
    html = '<html><body><script>var a=1</script><style>.x{}</style><nav><a href="/">首页</a></nav></body></html>'
    assert isinstance(extract_main_text(html), str)


# ------------------------------------------------------ 编排层：补抓与降级


def _site(code: str = "demo") -> SiteConfig:
    return SiteConfig(code=code, name="演示站", base_url="https://a.com", list_url="https://a.com/list?kw={keyword}")


def _notice(url: str = "https://a.com/1", content: str = "列表页只有标题摘要") -> Notice:
    return Notice(
        source_code="demo", source_name="演示站", title="标题", url=url, publish_date="", content=content
    )


def _service(crawler) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)  # 只测这一个方法，绕过完整装配
    svc._config = AppConfig()
    svc._crawler = crawler
    svc._cleaner = RuleCleaner(AppConfig())
    return svc


def test_clean_block_keeps_paragraphs():
    """正文进 cleaner 后要保留分段，Word 里才不是一整块。"""
    out = RuleCleaner(AppConfig()).clean_block("第一段。\n第二段。\n\n第三段。")
    assert out.count("\n") == 2
    assert "第三段" in out


def test_clean_block_does_not_invent_full_stops():
    """标点保持原样：网页里没有的句号不许由清洗造出来。

    原先每段结尾都补「。」，日期、短词后面跟着句号，字段行更成了「提交节点：。」。
    """
    out = RuleCleaner(AppConfig()).clean_block("2026-11-24\n通过\n第一句。第二句")
    assert out == "2026-11-24\n通过\n第一句。第二句"
    assert "：。" not in RuleCleaner(AppConfig()).clean_block("提交节点：\n下一行另有内容，不是单 token 的值")


def test_clean_block_merges_orphan_value_lines():
    """表格压平后「字段 / 值」各占一行（合肥站办理流程），并回一行；拿不准的不动。"""
    raw = "\n".join(
        [
            "提交节点：",
            "2026-11-21",
            "办理状态：",
            "通过",
            "公告概要：",  # 后面跟的是另一个字段，不并
            "公告信息：",
            "联系人及联系方式：",  # 后面是自带字段名的行，不并
            "项目联系人 张三",
        ]
    )
    out = RuleCleaner(AppConfig()).clean_block(raw)
    lines = out.split("\n")
    assert "提交节点：2026-11-21" in lines
    assert "办理状态：通过" in lines
    assert "公告概要：" in lines and "公告信息：" in lines
    assert "项目联系人 张三" in lines
    assert "联系人及联系方式：项目联系人 张三" not in out


def test_clean_block_collapses_duplicated_full_stops():
    """原文的「。。」压成一个；末尾那个是原文自带的，保留。"""
    out = RuleCleaner(AppConfig()).clean_block("甲。。乙。")
    assert out == "甲。乙。"


def test_clean_block_drops_site_boilerplate_lines():
    """ccgp 详情页正文容器里的站点样板行整行剔除（2026-12-01 基线实测出现在 600 字正文头部）。"""
    raw = "\n".join(
        [
            "正文开始",
            "html 公告内容文档",
            "中小微企业融资申请",
            "项目概况：某充电桩采购项目。",
        ]
    )
    out = RuleCleaner(AppConfig()).clean_block(raw)
    assert "正文开始" not in out
    assert "公告内容文档" not in out
    assert "融资申请" not in out
    assert "项目概况" in out


def test_clean_block_truncates_at_line_boundary():
    """超长截断优先落在换行边界：上一行完整保留，下一行不砍半截。

    硬截会把「项目编号：2026ACCWZ50116」这种字段行切成「项目编号：2026ACC…」残行。
    """
    head = "第一行字段：甲乙丙丁。" * 8  # 约 88 字
    tail_line = "第" * 30 + "二行被截断的行"
    text = head + "\n" + tail_line
    out = RuleCleaner(AppConfig()).clean_block(text, limit=100)
    assert "第一行字段" in out
    assert "被截断的行" not in out  # 断在换行处，尾行整行丢弃而非留半截
    assert out.endswith("……（原文过长，已截断）")


def test_clean_block_truncates_at_sentence_boundary():
    """附近没有换行时退而求句末标点；标点本身保留，句尾碎片不进正文。"""
    text = "这是第一句话。" * 20 + "这是一段没有标点的超长内容" * 10
    out = RuleCleaner(AppConfig()).clean_block(text, limit=80)
    assert out.endswith("……（原文过长，已截断）")
    body = out[: -len("……（原文过长，已截断）")]
    assert body.endswith("。")  # 断在句末标点处


def test_clean_block_hard_cut_when_no_boundary_nearby():
    """边界离截断点太远（不足 60%）时宁可硬截，不大段丢内容。"""
    text = "无标点长句" * 30  # 120 字，无换行无句末标点
    out = RuleCleaner(AppConfig()).clean_block(text, limit=100)
    assert out.endswith("……（原文过长，已截断）")
    assert out.startswith("无标点长句")


def test_publish_date_keeps_only_the_date_line():
    """政采网中标公告：日期所在的 span 还包着「采购人 / 代理机构」几行，带 40 个空格的缩进。

    不截的话，这几行会原样出现在 Word 的「来源 / 发布日期」那一行、界面表格和推送里
    （外部评审说的「残留大段空格与断行」，2026-11-28 实测 50 条里 19 条）。
    """
    gutter = "\n" + " " * 40 + "|"
    raw_date = "2026.11.28 19:26:57" + gutter + " 采购人：乌鲁木齐市天山区幸福路街道办事处" + gutter + " 代理机构：新疆某公司"
    notice = RuleCleaner(AppConfig()).clean(
        RawNotice(source_code="ccgp", source_name="中国政府采购网", title="某电梯更新改造项目", url="https://a.com/1", publish_date=raw_date)
    )
    assert notice.publish_date == "2026.11.28 19:26:57"


def test_publish_date_normal_shape_is_untouched():
    cleaner = RuleCleaner(AppConfig())
    raw = RawNotice(source_code="d", source_name="演示站", title="t", url="https://a.com/2", publish_date="2026-11-28")
    assert cleaner.clean(raw).publish_date == "2026-11-28"
    assert cleaner.clean(RawNotice(source_code="d", source_name="演示站", title="t", url="https://a.com/3")).publish_date == ""


def test_space_after_colon_is_collapsed():
    """表格压平时单元格间补的空格：全角冒号后不该留（2026-11-28 实测 863 行里 150 行）。"""
    cleaner = RuleCleaner(AppConfig())
    out = cleaner.clean_block("项目名称： 名筑花园电梯更新工程")
    assert out == "项目名称：名筑花园电梯更新工程"
    # 普通句子里的空格不动，别把正常行也压扁
    assert cleaner.clean_block("投标截止 时间 以公告为准") == "投标截止 时间 以公告为准"


def test_detail_budget_goes_to_shortest_summaries_first():
    """每站预算不够时，优先补列表摘要最短的条目（获益最大），而不是按抓取顺序。"""
    seen: dict[str, list[str]] = {}

    class Fake:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            seen["order"] = [n.url for n in notices]
            return []

    fresh = [
        _notice("https://a.com/long", content="已经不短的列表页摘要" * 20),
        _notice("https://a.com/short", content="短"),
    ]
    svc = PipelineService.__new__(PipelineService)
    svc._config = AppConfig()
    svc._config.crawler.detail_max_per_site = 1
    svc._crawler = Fake()
    svc._cleaner = RuleCleaner(AppConfig())
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    svc._enrich_details(fresh, [_site()], result)
    assert seen["order"][0] == "https://a.com/short"


def test_detail_budget_covers_single_round_site_volume():
    """每站补抓上限必须盖住单站单轮新增量（实测上限 20 条）。

    合肥政采的列表摘要只有 7～8 字碎片（「采购方式；区域；编号」），补不到正文就等于
    碎片进文档。2026-12-01 泛化验证实测：上限 16 时该站 20 条里有 4 条只留 23～58 字碎片；
    提到 24 后 20/20 全补上（最短 127 字）。这条断言防止上限再被调低。
    """
    assert AppConfig().crawler.detail_max_per_site >= 20


def test_no_detail_method_is_noop():
    """抓取器没实现 fetch_details（如 MockCrawlerClient）时整步跳过。"""

    class Bare:
        def fetch(self, site, intent):
            return []

    fresh = [_notice()]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Bare())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 0
    assert result.warnings == []
    assert fresh[0].content == "列表页只有标题摘要"


def test_detail_fills_content_and_truncates():
    """补到正文后按 doc.max_chars_per_item 截断，口径与文档一致。"""

    class Fake:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            notices[0].content = "招标范围包括设备采购与安装调试。" * 100  # 远超 600 字
            return [notices[0].url]

    fresh = [_notice()]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Fake())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 1
    assert 600 <= len(fresh[0].content) <= 620
    assert fresh[0].content.startswith("招标范围")


def test_detail_failure_becomes_one_warning():
    """详情页整体失败只记一条汇总，不影响主链路。"""

    class Broken:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            raise RuntimeError("连接被重置")

    fresh = [_notice(), _notice("https://a.com/2")]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Broken())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 0
    # 两条：一条说原因，一条说影响（0/2），都不逐条刷屏
    assert len(result.warnings) == 2
    assert "详情页抓取失败" in result.warnings[0]
    assert "0/2" in result.warnings[1]


def test_partial_detail_reports_shortfall():
    class Partial:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            notices[0].content = "正文" * 50
            return [notices[0].url]

    fresh = [_notice(), _notice("https://a.com/2")]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Partial())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 1
    assert any("1/2" in w for w in result.warnings)


# ------------------------------------------------------ 选择器失效自检


def test_meta_marker_counts_outer_container_symptoms():
    """外层容器的正文带「公告概要」等样板行，纯正文容器不带。"""
    from app.crawler.extract import count_meta_markers

    outer = "\n".join(
        [
            "公告概要：",
            "项目编号：2026-HF-001",
            "打印本页",
            "关闭窗口",
            "正文开始",
            "项目概况：本项目为充电桩采购。",
        ]
    )
    assert count_meta_markers(outer) == 4  # 公告概要 / 打印本页 / 关闭窗口 / 正文开始
    # 同一行重复命中只算一次
    assert count_meta_markers("打印本页 关闭窗口 公告概要") == 1
    assert count_meta_markers("项目概况：本项目为充电桩采购与安装调试。") == 0
    assert count_meta_markers("") == 0


def test_selector_fallback_raises_visible_warning():
    """选择器失效退回外层容器时，必须留下一条看得见的告警，而不是安静地变差。

    2026-12-01 实测：ccgp 改版后退回 div.vF_detail_main，20 条正文全部顶着「公告概要」，
    文档照常生成、日志无异常——这正是要防的「静默降级」。
    检测放在清洗之前：清洗会把「打印本页」整行剔掉，剔完信号就没了。
    """

    class Fallback:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            done = []
            for n in notices:
                n.content = "公告概要：项目编号 2026-HF-001\n采购人：某单位\n正文开始\n项目概况：本项目为充电桩采购。" * 3
                done.append(n.url)
            return done

    fresh = [_notice("https://a.com/1"), _notice("https://a.com/2"), _notice("https://a.com/3")]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Fallback())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 3
    assert any("疑似 detail_selector 未命中" in w for w in result.warnings)
    assert any("3/3" in w for w in result.warnings)


def test_clean_detail_does_not_warn():
    """正文干净时不许误报：修复到位后整批都不该出现选择器告警。"""

    class Clean:
        def fetch(self, site, intent):
            return []

        def fetch_details(self, site, notices, limit=None):
            done = []
            for n in notices:
                n.content = "项目概况：本项目为充电桩采购与安装调试，预算 860 万元。\n投标人资格：电力工程施工总承包三级及以上。" * 3
                done.append(n.url)
            return done

    fresh = [_notice("https://a.com/1"), _notice("https://a.com/2")]
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q"))
    _service(Clean())._enrich_details(fresh, [_site()], result)
    assert result.detail_fetched == 2
    assert not any("detail_selector" in w for w in result.warnings)


# ------------------------------------------------------ 噪声规则误伤正文值


def test_word_paste_class_does_not_swallow_values():
    """WPS/Word 粘贴产生的 addWord class 不能被当成广告位删掉。

    2026-12-01 实测：ccgp 中标公告的「项目编号 / 项目名称」值都包在
    <samp class="bookmark-item uuid-... addWord single-line-text-input-box-cls"> 里，
    _NOISE_ATTR_RE 里不带词边界的 `ads?` 命中了 addWord，整块被 decompose，
    正文从 877 字掉到 313 字：只剩「一、项目编号：」这种标题骨架，值全空。
    """
    html = (
        '<html><body><div class="vF_detail_content">'
        "<p><strong>一、项目编号：</strong>"
        '<samp class="bookmark-item uuid-1650446712230 code-00004 addWord single-line-text-input-box-cls">'
        "GZZD-ZFCG-2026-SJQ-1102-01</samp></p>"
        "<p><strong>二、项目名称：</strong>"
        '<span class="bookmark-item uuid-1591615489941 code-00003 addWord">'
        "邵家桥镇渔溪沟村充电桩及配套设施建设项目</span></p>"
        "<p>" + "本项目建设内容包括充电桩设备采购与安装调试，工期四个月。" * 3 + "</p>"
        "</div></body></html>"
    )
    text = extract_main_text(html, "div.vF_detail_content")
    assert "GZZD-ZFCG-2026-SJQ-1102-01" in text
    assert "邵家桥镇渔溪沟村" in text


def test_noise_class_still_drops_navigation():
    """加词边界不能把过滤放宽到失效：导航、页脚、分享仍必须剔除。"""
    html = (
        "<html><body>"
        '<div class="nav"><a href="/">首页</a></div>'
        '<div class="footer">版权所有 某网站</div>'
        '<div class="share">分享到：微信</div>'
        '<div class="vF_detail_content"><p>' + "正文内容。" * 30 + "</p></div>"
        "</body></html>"
    )
    text = extract_main_text(html, "div.vF_detail_content")
    assert "正文内容" in text
    assert "版权所有" not in text
    assert "分享到" not in text


def test_project_code_line_is_not_treated_as_anchor_junk():
    """项目编号这类「字母开头 + 数字 + 连字符」的真值，不能被当作锚点残留丢掉。"""
    html = (
        "<html><body><div class='vF_detail_content'>"
        "<p>项目编号</p><p>GZZD-ZFCG-2026-SJQ-1102-01</p><p>" + "正文内容。" * 30 + "</p>"
        "</div></body></html>"
    )
    text = extract_main_text(html, "div.vF_detail_content")
    assert "GZZD-ZFCG-2026-SJQ-1102-01" in text


def test_bare_anchor_identifier_still_dropped():
    """收紧后仍要丢掉不含数字的裸锚点标识符（如 contentTable）。"""
    html = (
        "<html><body><div class='vF_detail_content'>"
        "<p>contentTable</p><p>" + "正文内容。" * 30 + "</p>"
        "</div></body></html>"
    )
    text = extract_main_text(html, "div.vF_detail_content")
    assert "contentTable" not in text
    assert "正文内容" in text


# ------------------------------------------------------ 噪声词的多形态匹配


def test_noise_words_match_camel_and_compound_class_names():
    """驼峰与复合命名也要认：printBtn / headerWrap / navList / footer-bar / menus。

    上一版给噪声正则加词边界，保住了 addWord 里的正文值，但 printBtn、headerWrap
    这类驼峰写法整串匹配不上，等于把这些导航/打印块放回正文。
    """
    from app.crawler.extract import _has_noise_attr

    for name in ("printBtn", "headerWrap", "navList", "footer-bar", "menus", "shareBox", "toolbarTop"):
        assert _has_noise_attr([name]) is True, name


def test_noise_words_do_not_hit_ordinary_body_class_names():
    """反向：正文里常见的 class 不能被拆出 ad/print 这类词元。

    不加约束的 `ads?` 会在 downloadBtn、gradient、addWord 里命中 ad；
    拆词元之后这些词整串或拆成 download / Btn，都不会落到 ad 上。
    """
    from app.crawler.extract import _has_noise_attr

    for name in ("addWord", "downloadBtn", "gradient", "shadowBox", "bookmark-item", "content", "vF_detail_content"):
        assert _has_noise_attr([name]) is False, name


def test_camel_nav_block_is_removed_from_body():
    """页面级的驼峰导航块要被剔除，正文容器里的普通元素要留下。"""
    html = (
        "<html><body>"
        '<div class="headerWrap">站点首页 政策法规</div>'
        '<div class="vF_detail_content">'
        "<p>" + "正文内容。" * 30 + "</p>"
        '<span class="downloadBtn">下载附件</span>'
        "</div>"
        "</body></html>"
    )
    text = extract_main_text(html, "div.vF_detail_content")
    assert "站点首页" not in text
    assert "下载附件" in text
    assert "正文内容" in text
