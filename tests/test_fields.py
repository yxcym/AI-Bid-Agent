"""关键字段抽取：只取原文事实，抽不到留空，不猜。"""

from __future__ import annotations

from datetime import date

from app.pipeline.fields import brief_fields, deadline_date, extract_fields, merge_fields


def test_extract_all_fields_from_notice() -> None:
    content = (
        "一、项目基本情况\n"
        "项目编号：2026HFCG001\n"
        "项目名称：充电桩设备采购\n"
        "预算金额：人民币 1,280.50 万元\n"
        "采购人：合肥市蜀山区发展和改革委员会 地址：合肥市蜀山区\n"
        "采购方式：公开招标\n"
        "提交投标文件截止时间：2026年12月30日 09:30（北京时间）\n"
        "开标时间：2026年12月30日 09:30\n"
    )
    f = extract_fields("充电桩设备采购公开招标公告", content)
    assert f["budget"] == "1,280.50万元"
    assert f["deadline"] == "2026-12-30 09:30"
    assert f["open_time"] == "2026-12-30 09:30"
    assert f["buyer"] == "合肥市蜀山区发展和改革委员会"
    assert f["method"] == "公开招标"
    assert deadline_date(f) == date(2026, 12, 30)


def test_extract_combined_deadline_open_line() -> None:
    f = extract_fields("某采购公告", "投标截止时间（开标时间）：2026-12-05 14:00\n采购人：某单位")
    assert f["deadline"] == "2026-12-05 14:00"
    assert f["open_time"] == "2026-12-05 14:00"
    assert f["buyer"] == "某单位"


def test_missing_fields_are_not_invented() -> None:
    f = extract_fields("上海市充电桩招标公告", "本公告仅用于意向公开，具体时间另行通知。")
    assert f == {}


def test_merge_fields_only_fills_gaps() -> None:
    a = {"budget": "100万元", "deadline": "2026-12-30"}
    b = {"budget": "999万元", "buyer": "某局"}
    assert merge_fields(a, b) == {"budget": "100万元", "deadline": "2026-12-30", "buyer": "某局"}


def test_brief_fields_readable() -> None:
    assert brief_fields({"budget": "100万元", "deadline": "2026-12-30", "buyer": "某局"}) == "预算 100万元；投标截止 2026-12-30；采购人 某局"
    assert brief_fields({}) == ""


def test_budget_multi_package_and_table_style() -> None:
    multi = extract_fields("某服务器采购公开招标公告", "预算金额：第1包45万元，第2包33万元\n采购人：某单位")
    assert multi["budget"] == "第1包45万元，第2包33万元"
    table = extract_fields("某项目", "预算金额（万元）:78.0\n采购人名称:某市中心医院 财政委托编号:JC001\n采购方式:公开招标")
    assert table["budget"] == "78.0万元"
    assert table["buyer"] == "某市中心医院"
    assert table["method"] == "公开招标"


def test_buyer_table_layout_and_prefix_strip() -> None:
    f = extract_fields("某公告", "采购单位  采购人某市数据局\n预算金额  ￥55.00万元（人民币）")
    assert f["buyer"] == "某市数据局"
    assert f["budget"] == "55.00万元"