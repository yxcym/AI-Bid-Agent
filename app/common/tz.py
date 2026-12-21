"""统一时间口径：所有面向用户的日期/时间都走配置时区（默认 Asia/Shanghai）。

容器里系统时区常常是 UTC，裸 datetime.now() / date.today() 会让：
  - 邮件、群消息里的「生成时间」慢 8 小时；
  - 凌晨 0～8 点跑的定时任务把「今天/本周」算到前一天；
  - 落库的 first_seen / created_at 与运行历史用的时区不一致。
Word 与运行历史此前已按配置时区修过，这里把剩余调用点收口到同一入口。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Shanghai"


def now_in(tz_name: str | None = DEFAULT_TZ) -> datetime:
    """配置时区的当前时间（带 tzinfo）。"""
    return datetime.now(ZoneInfo(tz_name or DEFAULT_TZ))


def today_in(tz_name: str | None = DEFAULT_TZ) -> date:
    """配置时区的今天。"""
    return now_in(tz_name).date()