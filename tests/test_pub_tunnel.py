# -*- coding: utf-8 -*-
"""公网隧道安全代理纯函数单测：端点白名单与滑动窗口限流。"""

from scripts.pub_tunnel import SlidingWindowRateLimiter, is_api_allowed


def test_endpoint_whitelist_blocks_side_effects_and_docs():
    assert is_api_allowed("POST", "/api/pipeline/run") is True
    assert is_api_allowed("GET", "/api/health") is True
    assert is_api_allowed("GET", "/api/history/recent/12") is True
    assert is_api_allowed("GET", "/api/files/报告.docx") is True
    # 白名单外一律拒绝
    assert is_api_allowed("POST", "/api/fingerprints/clear") is False
    assert is_api_allowed("POST", "/api/push/test") is False
    assert is_api_allowed("POST", "/api/tasks/job1/pause") is False
    assert is_api_allowed("DELETE", "/api/tasks/job1") is False
    assert is_api_allowed("PATCH", "/api/tasks/job1") is False
    assert is_api_allowed("POST", "/api/health") is False
    assert is_api_allowed("GET", "/api/openapi.json") is False


def test_sliding_window_limiter_per_ip_and_global():
    lim = SlidingWindowRateLimiter(per_ip_limit=2, global_limit=5, window_seconds=60.0)
    assert lim.allow("1.1.1.1", now=1000.0) is True
    assert lim.allow("1.1.1.1", now=1001.0) is True
    assert lim.allow("1.1.1.1", now=1002.0) is False  # 触发单 IP 上限
    assert lim.allow("2.2.2.2", now=1003.0) is True
    assert lim.allow("3.3.3.3", now=1004.0) is True
    assert lim.allow("4.4.4.4", now=1005.0) is True   # 第 5 个通过请求（被拒的不消耗配额）
    assert lim.allow("5.5.5.5", now=1005.5) is False  # 第 6 次触发全局限速
    # 窗口滑动过期后恢复
    assert lim.allow("1.1.1.1", now=1061.5) is True
