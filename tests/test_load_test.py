# -*- coding: utf-8 -*-
"""压测脚本纯函数单测：分位数、时延汇总、错误率与 Markdown 报告渲染。"""

from scripts.load_test import error_rate_percent, percentile, render_markdown, summarize_latencies


def test_percentile_linear():
    vals = [10.0, 20.0, 30.0, 40.0]
    assert percentile(vals, 50) == 25.0
    assert percentile([], 95) == 0.0
    assert percentile([7.0], 95) == 7.0
    assert percentile(vals, 0) == 10.0 and percentile(vals, 100) == 40.0


def test_summarize_latencies_and_error_rate():
    s = summarize_latencies([100, 200, 300, 400])
    assert s["min_ms"] == 100 and s["max_ms"] == 400 and s["mean_ms"] == 250
    assert error_rate_percent(0, 20) == 0.0
    assert error_rate_percent(1, 20) == 5.0
    assert error_rate_percent(1, 0) == 100.0


def test_render_markdown_has_measured_numbers():
    res = {
        "meta": {"date": "2026-12-30", "os": "Windows 10", "cpu_logical": 16, "python": "3.12",
                 "mode": "本地受控", "per_site_items": 4, "mock_list_delay_ms": 80, "mock_detail_delay_ms": 30,
                 "rounds": 20},
        "cold_start_seconds": 3.5,
        "gate": {"concurrent_requests": 20, "http_200": 1, "http_409": 19, "other_codes": {},
                 "rejected_409_latency_ms": summarize_latencies([5, 6]), "sample_409_message": "忙碌",
                 "post_gate_status": 200, "pass_nonblocking_mutex": True},
        "throughput": {"rounds_planned": 20, "http_200": 20, "business_failures": 0, "error_rate_percent": 0.0,
                       "wall_seconds": 40.0, "throughput_rounds_per_hour_serial": 1800.0,
                       "latency_ms": summarize_latencies([1000, 2000]), "detail_items_supplemented": 150,
                       "project_groups_total": 100, "docx_files_on_disk": 20, "docx_files_valid": 20,
                       "mock_list_hits": 40, "mock_detail_hits": 150, "pass_error_rate_lt_2pct": True},
    }
    md = render_markdown(res)
    assert "HTTP 200（正常执行完成） | 1" in md
    assert "任务错误率 | 0.0%" in md
    assert "1800.0 轮/小时" in md
