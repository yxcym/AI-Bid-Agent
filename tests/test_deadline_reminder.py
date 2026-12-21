"""截止提醒：跨轮读指纹表、同天同通道只发一次。"""

from __future__ import annotations

from datetime import timedelta

from app.config import AppConfig
from app.main import AppContext
from app.common.tz import today_in
from app.pipeline.dedup import SqliteFingerprintStore


def _seed(store: SqliteFingerprintStore, fp: str, title: str, deadline: str, source: str = "合肥公共资源交易中心") -> None:
    store.add(fp, title, f"https://example.com/{fp}.html", source)
    store.update_meta(fp, "2026-12-20", "正文", {"deadline": deadline, "budget": "100万元"})


def test_upcoming_deadlines_and_reminder_dedupe(tmp_path) -> None:
    today = today_in("Asia/Shanghai")
    store = SqliteFingerprintStore(tmp_path / "t.db", tz="Asia/Shanghai")
    _seed(store, "fp3", "三天后截止的标", f"{today + timedelta(days=3):%Y-%m-%d} 09:30")
    _seed(store, "fp7", "七天后截止的标", f"{today + timedelta(days=7):%Y-%m-%d}")
    _seed(store, "fp30", "三十天后截止的标", f"{today + timedelta(days=30):%Y-%m-%d}")
    _seed(store, "fpx", "字段缺失的标", "")

    rows = store.upcoming_deadlines(today, today + timedelta(days=7))
    assert {r["fingerprint"] for r in rows} == {"fp3", "fp7"}

    assert store.claim_reminder("fp3", 3, today.isoformat(), "email") is True
    assert store.claim_reminder("fp3", 3, today.isoformat(), "email") is False  # 同天同通道不重发
    assert store.claim_reminder("fp3", 3, today.isoformat(), "webhook") is True  # 另一通道照常
    assert store.claim_reminder("fp3", 3, (today + timedelta(days=1)).isoformat(), "email") is True


def test_reminder_job_sends_once_per_channel(tmp_path, monkeypatch) -> None:
    today = today_in("Asia/Shanghai")
    store = SqliteFingerprintStore(tmp_path / "t.db", tz="Asia/Shanghai")
    _seed(store, "fp1", "三天后截止的标", f"{today + timedelta(days=3):%Y-%m-%d} 09:30")

    sent: list[tuple[str, str]] = []

    class _Pusher:
        enabled = True

        def __init__(self, name: str) -> None:
            self.name = name

        def send_alert(self, title: str, text: str) -> None:
            sent.append((self.name, text))

    ctx = AppContext.__new__(AppContext)
    ctx.config = AppConfig()
    ctx.config.reminder.days_before = [7, 3, 1]
    ctx.dedup = store
    ctx.pusher = _Pusher("email")
    ctx.webhook = _Pusher("webhook")

    ctx._send_deadline_reminders()
    assert [n for n, _ in sent] == ["email", "webhook"]
    assert "还有 3 天截止" in sent[0][1]
    assert "预算 100万元" in sent[0][1]

    # 同一天再跑一次（例如重启或手动触发）不再重复发送
    sent.clear()
    ctx._send_deadline_reminders()
    assert sent == []