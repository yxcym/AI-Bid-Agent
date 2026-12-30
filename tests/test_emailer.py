"""health 邮箱回显打码：公开接口不吐真实地址。"""

from app.config import AppConfig, EmailPushSection, PushSection
from app.push.emailer import EmailPusher, mask_address


def test_mask_address_keeps_domain_hides_account():
    assert mask_address("someone@example.com") == "so***@example.com"
    assert mask_address("a@163.com") == "a***@163.com"
    assert mask_address("  b@qq.com  ") == "b***@qq.com"


def test_mask_address_handles_bad_input():
    assert mask_address("") == ""
    assert mask_address("no-at-sign") == ""


def test_status_never_returns_raw_address():
    cfg = AppConfig()
    cfg.push = PushSection(
        email=EmailPushSection(
            enabled=True,
            username="someone@163.com",
            password="secret",
            to_addrs=["other@qq.com"],
        )
    )
    status = EmailPusher(cfg).status()
    assert status["username"] == "so***@163.com"
    assert "someone" not in status["username"]
    # 收件人只回数量，不回地址
    assert status["recipients"] == 1
