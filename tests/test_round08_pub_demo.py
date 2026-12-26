"""第08轮：公网演示沙箱收口与 BIDAGENT_DEMO_MODE 环境变量覆盖测试。"""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.config as config_mod
from app.config import AppConfig, SiteConfig, _env_demo_override, load_config
from app.main import AppContext
from app.models import RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.intent.rule_parser import RuleIntentParser
from app.pipeline.service import PipelineService


class _SpyChannel:
    kind = "email"
    label = "邮件"
    enabled = True

    def __init__(self) -> None:
        self.sent = 0

    def send_digest(self, intent, notices, doc_path, summary=None):
        self.sent += 1
        return "spy@example.com"


class _SpyPusher:
    def __init__(self) -> None:
        self.ch = _SpyChannel()
        self.channels = [self.ch]


class _FixedCrawler:
    last_detail_budget_exceeded = False

    def __init__(self, notices: list[RawNotice]) -> None:
        self._notices = notices
        self.calls = 0

    def fetch(self, site, intent):
        self.calls += 1
        # 每次返回独立对象，避免上一轮的 content/is_new 被改后污染下一轮
        return [copy.deepcopy(n) for n in self._notices]

    def fetch_details(self, site, notices, limit=None, budget_seconds=None):
        return []


class _FakeDocGen:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def generate(self, intent, notices, summary=None, coverage=None) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        p = self.out_dir / f"demo_{len(list(self.out_dir.glob('*.docx'))) + 1}.docx"
        p.write_bytes(b"demo-docx")
        return p


def _raw_items() -> list[RawNotice]:
    return [
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title="某单位服务器采购招标公告第1号",
            url="https://demo.example.com/item/1",
            publish_date="2026-12-25",
            content="摘要",
        ),
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title="某医院服务器扩容采购招标公告第2号",
            url="https://demo.example.com/item/2",
            publish_date="2026-12-25",
            content="摘要",
        ),
    ]


def _make_service(cfg: AppConfig, store, pusher: _SpyPusher, out_dir: Path, crawler=None) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com", detail_enabled=False)
    ]
    svc._config = cfg
    svc._crawler = crawler or _FixedCrawler(_raw_items())
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = RuleIntentParser()
    svc._dedup = store
    svc._pushers = [pusher]
    svc._summarizer = None
    svc._history = None
    svc._scheduler = None
    svc._docgen = _FakeDocGen(out_dir)
    site = cfg.crawler.sites[0]
    svc._pick_sites = lambda intent: [site]
    return svc


def test_env_demo_override_strict_and_load_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config_mod, "SECRETS_PATH", tmp_path / "no_secrets.yaml")
    # 构造最小 config.yaml
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text("app:\n  demo_mode: false\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_PATH", cfg_file)

    for raw in ("1", "true", "YES", "on"):
        monkeypatch.setenv(config_mod.ENV_DEMO_MODE, raw)
        assert _env_demo_override() == {"demo_mode": True}
        load_config.cache_clear()
        assert load_config().app.demo_mode is True

    for raw in ("0", "false", "NO", "off"):
        monkeypatch.setenv(config_mod.ENV_DEMO_MODE, raw)
        assert _env_demo_override() == {"demo_mode": False}
        load_config.cache_clear()
        assert load_config().app.demo_mode is False

    monkeypatch.setenv(config_mod.ENV_DEMO_MODE, "maybe")
    with pytest.raises(ValueError, match="BIDAGENT_DEMO_MODE"):
        _env_demo_override()
    load_config.cache_clear()
    with pytest.raises(ValueError, match="BIDAGENT_DEMO_MODE"):
        load_config()

    # 显式指定路径时按原约定不读环境变量，保证测试可复现
    monkeypatch.setenv(config_mod.ENV_DEMO_MODE, "1")
    assert load_config(path=cfg_file).app.demo_mode is False

    monkeypatch.delenv(config_mod.ENV_DEMO_MODE, raising=False)
    assert _env_demo_override() == {}
    load_config.cache_clear()


def test_pipeline_demo_forces_no_push_and_normal_mode_unaffected(tmp_path: Path) -> None:
    # demo=True：显式要求 all 也绝不推送
    cfg_demo = AppConfig()
    cfg_demo.app.demo_mode = True
    spy_demo = _SpyPusher()
    svc_demo = _make_service(cfg_demo, SqliteFingerprintStore(tmp_path / "d.db"), spy_demo, tmp_path / "out_d")
    res = svc_demo.run("最近3天的服务器采购招标", write_doc=True, allow_schedule=False, push_channels="all")
    assert res.fresh == 2 and res.doc_path is not None
    assert spy_demo.ch.sent == 0
    assert res.pushed_to == []
    assert any("演示模式沙箱" in n and "不向外部渠道推送" in n and "临时沙箱账本" in n for n in res.notes)

    # demo=False：正常业务推送不被误伤
    cfg_prod = AppConfig()
    cfg_prod.app.demo_mode = False
    spy_prod = _SpyPusher()
    svc_prod = _make_service(cfg_prod, SqliteFingerprintStore(tmp_path / "p.db"), spy_prod, tmp_path / "out_p")
    res_p = svc_prod.run("最近3天的服务器采购招标", write_doc=True, allow_schedule=False, push_channels="all")
    assert res_p.fresh == 2
    assert spy_prod.ch.sent == 1
    assert res_p.pushed_to == ["spy@example.com"]


def _app_config(tmp_path: Path, demo: bool) -> AppConfig:
    cfg = AppConfig()
    cfg.app.demo_mode = demo
    cfg.app.db_path = str(tmp_path / "prod.db")
    cfg.app.output_dir = str(tmp_path / "out")
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com", detail_enabled=False)
    ]
    cfg.crawler.mock = True
    cfg.intent.parser = "rule"
    return cfg


def test_app_context_demo_sandbox_isolates_prod_fingerprints_and_background_jobs(tmp_path: Path, monkeypatch) -> None:
    cfg = _app_config(tmp_path, demo=True)
    # 预置 1 条正式库历史指纹（模拟挂载了已有 data/ 目录启动 demo）
    prod_store = SqliteFingerprintStore(tmp_path / "prod.db")
    prod_store.add("prod_only_fp", "已有正式公告", "https://demo.example.com/old", "演示站")

    ctx = AppContext(cfg)
    # 换掉默认 mock 爬虫为固定假爬虫，方便精确断言抓取次数与去重结果
    crawler = _FixedCrawler(_raw_items())
    ctx.pipeline._crawler = crawler
    ctx.pipeline._docgen = _FakeDocGen(tmp_path / "out")

    assert ctx.pipeline._dedup is not ctx.dedup
    assert ctx._demo_dedup is not None
    assert (tmp_path / "demo_sandbox_fingerprints.db").exists()
    assert ctx.dedup.count() == 1  # 正式库只有预置那 1 条

    # 第一轮：全量新增，但不写正式库、不推送
    r1 = ctx.pipeline.run("最近3天的服务器采购招标", write_doc=True, allow_schedule=False, push_channels="all")
    assert r1.fresh == 2 and r1.deduplicated == 0
    assert r1.pushed_to == []
    assert ctx.dedup.count() == 1
    assert ctx.pipeline._dedup.count() == 2

    # 第二轮同关键词：沙箱每轮重置账本（评委 A 搜过不挡评委 B），两轮都能出完整 Word，正式库仍不变
    r2 = ctx.pipeline.run("最近3天的服务器采购招标", write_doc=True, allow_schedule=False, push_channels="all")
    assert r2.fresh == 2 and r2.deduplicated == 0 and r2.doc_path is not None
    assert ctx.dedup.count() == 1

    # 后台自动订阅任务与截止提醒在 demo 下静默（即使调度表里已有旧任务也不会触发抓取/推送）
    calls_before = crawler.calls
    ctx._run_scheduled("最近3天的服务器采购招标")
    ctx._send_deadline_reminders()
    assert crawler.calls == calls_before

    # 新 AppContext 沙箱账本同样干净，正式库仍原封不动
    ctx2 = AppContext(cfg)
    assert ctx2.pipeline._dedup.count() == 0
    assert ctx2.dedup.count() == 1


def test_app_context_non_demo_uses_prod_store_and_runs_scheduled(tmp_path: Path) -> None:
    cfg = _app_config(tmp_path, demo=False)
    ctx = AppContext(cfg)
    assert ctx._demo_dedup is None
    assert ctx.pipeline._dedup is ctx.dedup
    assert not (tmp_path / "demo_sandbox_fingerprints.db").exists()

    called: list[str] = []
    monkeypatch_pipe_run = lambda q, write_doc=True, allow_schedule=False, push_channels=None: called.append(q)
    ctx.pipeline.run = monkeypatch_pipe_run  # type: ignore[method-assign]
    ctx._run_scheduled("每日订阅测试")
    assert called == ["每日订阅测试"]


def _load_pub_demo_module():
    script = Path(__file__).resolve().parent.parent / "scripts" / "pub_demo.py"
    spec = importlib.util.spec_from_file_location("pub_demo", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pub_demo"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_pub_demo_check_lock_files_and_env(tmp_path: Path, monkeypatch) -> None:
    mod = _load_pub_demo_module()
    monkeypatch.setattr(mod, "DEPLOY", tmp_path / "deploy")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    (tmp_path / "deploy").mkdir()
    (tmp_path / "frontend" / "dist").mkdir(parents=True)
    (tmp_path / "frontend" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")

    # 缺 htpasswd：拒绝放行
    errs = mod.check_lock_files()
    assert any("htpasswd" in e for e in errs)

    # htpasswd 被 PowerShell 重定向损坏（UTF-16 无 $2 或内容为空）：拒绝放行
    ht = tmp_path / "deploy" / "htpasswd"
    ht.write_bytes("judge:bad\n".encode("utf-16"))
    assert any("bcrypt" in e for e in mod.check_lock_files())

    # 合法 bcrypt 哈希（测试占位串）：通过文件检查
    ht.write_text("judge:$2y$05$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ012345\n", encoding="utf-8")
    assert mod.check_lock_files() == []

    # HTTPS 缺证书拦截；补齐后通过
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    errs_https = mod.check_lock_files(https=True, cert_dir=cert_dir)
    assert len(errs_https) == 2
    (cert_dir / "fullchain.pem").write_text("CERT", encoding="utf-8")
    (cert_dir / "privkey.pem").write_text("KEY", encoding="utf-8")
    assert mod.check_lock_files(https=True, cert_dir=cert_dir) == []

    # 默认绑定回环 127.0.0.1 与默认端口，HTTPS 层不覆盖基础白名单文件顺序
    args = mod.build_parser().parse_args(["up"])
    env = mod._compose_env(args)
    assert env["PUB_DEMO_BIND"] == "127.0.0.1"
    assert env["PUB_DEMO_PORT"] == "18080"
    files = mod._docker_compose_base(https=True)
    idx = [files[i] for i, x in enumerate(files) if x == "-f"]
    assert [Path(files[i + 1]).name for i, x in enumerate(files) if x == "-f"] == [
        "docker-compose.yml",
        "docker-compose.pub-demo.yml",
        "docker-compose.pub-demo-https.yml",
    ]
    assert idx
