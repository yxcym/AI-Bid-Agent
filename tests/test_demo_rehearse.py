"""scripts/demo_rehearse.py 纯函数单测（不依赖网络与真实站点）。"""

from datetime import date, datetime
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("demo_rehearse", ROOT / "scripts" / "demo_rehearse.py")
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _group(no: str = "", stages: int = 2, extended: bool = False, dc: bool = False, budgets: int = 1, ddls: list[str] | None = None):
    ddls = ddls if ddls is not None else ["2026-12-30 09:30"] + [""] * (stages - 1)
    st_list = []
    for i in range(stages):
        fields = {}
        if i < budgets:
            fields["budget"] = "50万元"
        if i < len(ddls) and ddls[i]:
            fields["deadline"] = ddls[i]
        st_list.append({"stage": "招标中" if i == 0 else "更正公告", "fields": fields, "deadline": ddls[i] if i < len(ddls) else ""})
    return {
        "project_no": no,
        "count": stages,
        "stages": st_list,
        "extended": extended,
        "deadline_changed": dc,
    }


def test_parse_date_prefix_handles_time_and_invalid():
    assert mod.parse_date_prefix("2026-12-30 09:30") == date(2026, 12, 30)
    assert mod.parse_date_prefix("2026-12-30") == date(2026, 12, 30)
    assert mod.parse_date_prefix("") is None
    assert mod.parse_date_prefix(None) is None
    assert mod.parse_date_prefix("待定") is None


def test_summarize_result_counts_groups_fields_and_future_deadline():
    data = {
        "fetched": 4, "fresh": 4, "filtered": 0, "detail_fetched": 4,
        "groups": [
            _group("2026BFAHZ51268", 3, extended=True, dc=True, budgets=1, ddls=["2026-12-30 09:30", "2026-12-23 09:30", "2026-12-30"]),
            _group("", 1, budgets=1, ddls=[""]),
        ],
        "summary": {"mode": "rule"},
        "doc_path": "output/合肥服务器.docx",
        "intent": {"keyword": "服务器", "parser": "rule"},
        "failures": [],
    }
    st = mod.summarize_result(data, date(2026, 12, 28))
    assert st["groups"] == 2
    assert st["multi_stage"] == 1
    assert st["by_no"] == 1
    assert st["max_group"] == 3
    assert st["extended"] == 1 and st["deadline_changed"] == 1
    assert st["budget_items"] == 2
    assert st["deadline_items"] == 3  # 三条非空截止：12-30、12-23、12-30
    assert st["future_deadline_items"] == 2  # 12-23 已过期，只算两条 12-30


def test_future_deadline_counts_expired_out():
    st = mod.summarize_result(
        {"fetched": 2, "groups": [_group("no1", 2, budgets=1, ddls=["2026-12-20", "2026-12-31"])]},
        date(2026, 12, 28),
    )
    assert st["deadline_items"] == 2
    assert st["future_deadline_items"] == 1


def test_scores_prefer_rich_small_main_and_reject_zero_fetch():
    empty = mod.summarize_result({"fetched": 0, "groups": []}, date(2026, 12, 28))
    assert mod.score_main_candidate(empty) == -1.0
    assert mod.score_showcase_candidate(empty) == -1.0

    rich = mod.summarize_result(
        {
            "fetched": 4,
            "groups": [
                _group("no1", 3, extended=True, dc=True, budgets=1, ddls=["2026-12-30", "2026-12-30", "2026-12-30"]),
                _group("", 1, budgets=1, ddls=[""]),
            ],
        },
        date(2026, 12, 28),
    )
    plain = mod.summarize_result(
        {"fetched": 4, "groups": [_group("no2", 1, budgets=0, ddls=[""]) for _ in range(4)]},
        date(2026, 12, 28),
    )
    assert mod.score_main_candidate(rich) > mod.score_main_candidate(plain)

    showcase = mod.summarize_result(
        {"fetched": 20, "groups": [_group(f"n{i}", 3, budgets=1, ddls=["2026-12-30", "", ""]) for i in range(8)]},
        date(2026, 12, 28),
    )
    assert mod.score_showcase_candidate(showcase) > 0


def test_site_failures_never_recommended_as_main_or_zero_hit():
    failed_zero = mod.summarize_result(
        {"fetched": 0, "groups": [], "failures": ["站点[合肥]返回非数据响应（疑似触发反爬验证/访问频率限制）"]},
        date(2026, 12, 30),
    )
    assert failed_zero["failures_count"] == 1
    assert mod.score_main_candidate(failed_zero) == -1.0
    assert mod.score_showcase_candidate(failed_zero) == -1.0

    # 有站点失败但第一页 partial 抓到不少条目的词，也不推为主线
    partial_fail = mod.summarize_result({
        "fetched": 20, "doc_path": "output/a.docx", "failures": ["站点B失败——已抓到的 20 条仍计入本轮，其余缺失"],
        "groups": [_group("n1", 3, extended=True, dc=True, budgets=2, ddls=["2027-01-08", "", ""])],
    }, date(2026, 12, 30))
    assert mod.score_main_candidate(partial_fail) == -1.0


def test_can_run_probes_gate_blocks_nondemo_by_default():
    ok, _ = mod.can_run_probes({"demo_mode": True}, False)
    assert ok is True
    ok, msg = mod.can_run_probes({"demo_mode": False}, False)
    assert ok is False and "--i-know-nondemo" in msg
    ok, _ = mod.can_run_probes({"demo_mode": False}, True)
    assert ok is True


def test_pick_main_pair_keeps_p1_when_fresh_and_switches_when_expired():
    p1 = ("P1", mod.PRESET_P1, mod.summarize_result({
        "fetched": 4, "groups": [_group("no1", 3, extended=True, dc=True, budgets=1, ddls=["2026-12-30", "2026-12-30", "2026-12-30"])],
        "doc_path": "output/a.docx",
    }, date(2026, 12, 28)))
    p2 = ("P2", mod.PRESET_P2, mod.summarize_result({
        "fetched": 20, "groups": [_group(f"n{i}", 3, budgets=1, ddls=[""]) for i in range(6)],
        "doc_path": "output/b.docx",
    }, date(2026, 12, 28)))
    main_pick, backup = mod.pick_main_pair([p1, p2])
    assert main_pick[1] == mod.PRESET_P1 and backup[1] == mod.PRESET_P2

    # 跨月后 P1 全部截止过期，且无延期变更亮点之外的未过期截止 → 若最佳词明显更强则换首选
    p1_old = ("P1", mod.PRESET_P1, mod.summarize_result({
        "fetched": 4, "groups": [_group("no1", 3, budgets=0, ddls=["2026-11-01", "2026-11-02", "2026-11-03"])],
        "doc_path": "output/a.docx",
    }, date(2026, 12, 28)))
    p2_strong = ("P2", mod.PRESET_P2, mod.summarize_result({
        "fetched": 20, "groups": [_group(f"n{i}", 3, extended=True, budgets=2, ddls=["2027-01-05", "", ""]) for i in range(8)],
        "doc_path": "output/b.docx",
    }, date(2026, 12, 28)))
    main_pick2, backup2 = mod.pick_main_pair([p1_old, p2_strong])
    assert main_pick2[1] == mod.PRESET_P2 and backup2[1] == mod.PRESET_P1


def test_summarize_excludes_terminated_and_past_time_today():
    # 同日但 09:30 已过当前时刻 13:26：传 datetime 时应判过期；组内最新为「终止废标」时不算有效投标组
    data = {
        "fetched": 6,
        "groups": [
            _group("2026BFAHZ51268", 5, extended=True, dc=True, budgets=0,
                   ddls=["", "", "2026-12-30 09:30", "2026-12-30 09:30", "2026-12-23 09:30"]),
            _group("2027A", 1, budgets=1, ddls=["2027-01-05 09:30"]),
        ],
    }
    data["groups"][0]["stages"][0]["stage"] = "终止废标"
    st = mod.summarize_result(data, datetime(2026, 12, 30, 13, 26))
    assert st["due_in_7_groups"] == 1  # 终止组被排除，只剩 2027A（在 7 天内）
    assert st["active_future_groups"] == 1
    assert st["future_deadline_items"] == 1  # 只剩 2027-01-05 那条，同日 09:30 两条不再算未过期

    # 传 date（纯日期口径）仍兼容原语义：12-30 当天不算过期
    st_date = mod.summarize_result(data, date(2026, 12, 30))
    assert st_date["due_in_7_groups"] == 1  # 终止组同样被排除


def test_pick_main_pair_switches_when_p1_terminated_even_with_old_future_ddl():
    p1_dead_raw = {
        "fetched": 4,
        "groups": [_group("dead1", 3, extended=True, budgets=1, ddls=["2027-01-05", "2026-12-30", "2026-12-30"])],
        "doc_path": "output/a.docx",
    }
    p1_dead_raw["groups"][0]["stages"][0]["stage"] = "终止废标"
    p1_dead = ("P1", mod.PRESET_P1, mod.summarize_result(p1_dead_raw, datetime(2026, 12, 30, 13, 26)))

    strong = ("F1", "最近2个月的合肥医疗设备采购", mod.summarize_result({
        "fetched": 20,
        "groups": [
            _group(f"n{i}", 3, extended=(i == 0), dc=(i == 1), budgets=2, ddls=["2027-01-04 09:30", "", ""])
            for i in range(6)
        ],
        "doc_path": "output/b.docx",
    }, datetime(2026, 12, 30, 13, 26)))
    assert p1_dead[2]["active_future_groups"] == 0
    main_pick, backup = mod.pick_main_pair([p1_dead, strong])
    assert main_pick[1] == strong[1] and backup[1] == mod.PRESET_P1


def test_build_markdown_report_contains_numbers_and_word_status():
    st = mod.summarize_result(
        {"fetched": 4, "fresh": 4, "groups": [_group("no1", 3, extended=True, budgets=1)], "doc_path": "output/a.docx", "summary": {"mode": "rule"}},
        date(2026, 12, 28),
    )
    md = mod.build_markdown_report(
        base_url="http://127.0.0.1:8000",
        generated_at=datetime(2026, 12, 28, 14, 0, 0),
        health={"version": "1.7.1", "demo_mode": True, "parser": "hybrid(no-llm)"},
        mode_note="测试沙箱",
        rows=[("P1", "最近1个月的合肥服务器采购公告", st, 3.4, True)],
        error_test=(400, "没能从这句话里识别出检索关键词"),
        recommendations={"当日主线首选（评分最高）": "`最近1个月的合肥服务器采购公告`"},
    )
    assert "4/4（筛除 0）" in md
    assert "可下载" in md
    assert "HTTP 400" in md
    assert "最近1个月的合肥服务器采购公告" in md
