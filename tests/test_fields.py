"""关键字段抽取：只取原文事实，抽不到留空，不猜。"""

from __future__ import annotations

from datetime import date

from app.pipeline.fields import brief_fields, classify_stage, deadline_date, extract_fields, merge_fields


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


# ---------------- D1：投标截止不误抓非投标截止时间 ----------------

def test_deadline_ignores_download_register_and_bid_bond_deadlines() -> None:
    content = (
        "获取招标文件截止时间：2026年12月25日 17:00\n"
        "报名截止时间：2026年12月26日 17:00\n"
        "提问截止时间：2026年12月27日 12:00\n"
        "质疑截止时间：2026年12月27日 12:00\n"
        "保证金缴纳截止时间：2026年12月28日 17:00\n"
        "投标截止时间：2026年12月30日 09:30\n"
    )
    f = extract_fields("某项目公开招标公告", content)
    assert f["deadline"] == "2026-12-30 09:30"


def test_deadline_never_matches_bare_deadline_word() -> None:
    f = extract_fields(
        "某项目采购公告",
        "获取招标文件截止时间：2026年12月25日 17:00\n公示截止时间：2026年12月28日\n截止时间：2026年12月29日",
    )
    assert "deadline" not in f


def test_deadline_does_not_borrow_next_line_open_time() -> None:
    f = extract_fields(
        "某项目公开招标公告",
        "投标截止时间：待定\n开标时间：2026-12-25 09:30",
    )
    assert "deadline" not in f
    assert f["open_time"] == "2026-12-25 09:30"


def test_deadline_supports_competitive_consultation_response_deadline() -> None:
    f = extract_fields("某项目竞争性磋商公告", "响应文件递交截止时间：2027年1月5日 14:00")
    assert f["deadline"] == "2027-01-05 14:00"


# ---------------- D2：公告阶段隔离与金额口径 ----------------

def test_classify_stage() -> None:
    assert classify_stage("某项目公开招标公告") == "招标中"
    assert classify_stage("某项目竞争性磋商公告") == "招标中"
    assert classify_stage("某项目招标更正公告") == "更正答疑"
    assert classify_stage("某项目中标结果公告") == "结果公示"
    assert classify_stage("某项目交易见证书") == "结果公示"
    assert classify_stage("某项目终止公告") == "终止废标"
    assert classify_stage("某部门2027年采购意向公开") == "意向公开"
    assert classify_stage("某项目合同公示") == "合同公示"


def test_result_notice_extracts_deal_amount_and_no_deadline() -> None:
    f = extract_fields(
        "某服务器采购中标结果公告",
        "预算金额：150.0万元\n中标（成交）金额：148.5万元\n"
        "投标截止时间：2026-12-20 09:30\n开标时间：2026-12-20 09:30\n采购方式：公开招标",
    )
    assert f["deal_amount"] == "148.5万元"
    assert f["budget"] == "150.0万元"
    assert "deadline" not in f
    assert "open_time" not in f
    assert brief_fields(f).startswith("预算 150.0万元；成交金额 148.5万元")


def test_correction_notice_prefers_new_deadline_over_original() -> None:
    f = extract_fields(
        "某项目招标更正公告",
        "原投标截止时间：2026年12月20日 09:30，现变更为2026年12月28日 09:30\n"
        "开标时间同步调整为2026年12月28日 09:30",
    )
    assert f["deadline"] == "2026-12-28 09:30"

    f2 = extract_fields(
        "某项目更正公告",
        "投标文件提交截止时间由2026年12月20日 09:30调整为2026年12月29日 14:00",
    )
    assert f2["deadline"] == "2026-12-29 14:00"


def test_deadline_upload_bracket_variant_in_revision() -> None:
    f = extract_fields(
        "安徽省某服务器采购第2包更正公告",
        "1.本项目第2包获取招标文件截止时间变更为2026年12月24日17:30。\n"
        "2.本项目第2包提交（上传）投标文件截止时间（开标时间）变更为2026年12月30日9：30。",
    )
    assert f["deadline"] == "2026-12-30 09:30"
    assert f["open_time"] == "2026-12-30 09:30"


def test_deadline_ccgp_overview_submit_phrase() -> None:
    f = extract_fields(
        "某充电桩采购公开招标公告",
        "项目概况 某项目招标项目的潜在投标人应在政采云平台线上获取招标文件，"
        "并于2027年01月15日 09点30分（北京时间）前提交响应文件。一、项目基本情况 预算金额：50万元",
    )
    assert f["deadline"] == "2027-01-15 09:30"


def test_deadline_submit_non_bid_materials_not_matched() -> None:
    f = extract_fields(
        "某采购意向说明",
        "请于2026年12月20日 17:00（北京时间）前提交报名材料或资格预审申请。",
    )
    assert "deadline" not in f


def test_classify_stage_xunjia_notice() -> None:
    assert classify_stage("某单位服务器硬盘采购项目询价公告") == "招标中"


def test_original_deadline_only_without_change_is_not_used_as_current() -> None:
    f = extract_fields(
        "某项目答疑公告",
        "原投标截止时间：2026年12月20日 09:30\n招标文件其他内容不变。",
    )
    assert "deadline" not in f