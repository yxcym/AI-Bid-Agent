"""第七十一轮发版前实测抓出的两处缺陷的回归测试：
1. demo 启动清空沙箱账本改为 SQL clear() 而非 unlink 文件（避免 Windows 重启时 WinError 32 启动即退出）；
2. make_offline_bundle.materialize 给 check.ps1 补 BOM 幂等（源文件已带 BOM 时不得叠成双 BOM）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.config import AppConfig, SiteConfig
from app.main import AppContext

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_make_offline_bundle():
    spec = importlib.util.spec_from_file_location(
        "make_offline_bundle", REPO_ROOT / "scripts" / "make_offline_bundle.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _demo_cfg(tmp_path: Path) -> AppConfig:
    cfg = AppConfig()
    cfg.app.demo_mode = True
    cfg.app.db_path = str(tmp_path / "prod.db")
    cfg.app.output_dir = str(tmp_path / "out")
    cfg.crawler.sites = [
        SiteConfig(
            code="demo", name="演示站", base_url="https://demo.example.com",
            list_url="https://demo.example.com", detail_enabled=False,
        )
    ]
    cfg.crawler.mock = True
    cfg.intent.parser = "rule"
    return cfg


def test_demo_sandbox_startup_clears_via_sql_without_unlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _demo_cfg(tmp_path)
    sandbox_file = tmp_path / "demo_sandbox_fingerprints.db"
    ctx1 = AppContext(cfg)
    ctx1._demo_dedup.add("fp_old", "旧标题", "https://demo.example.com/1", "演示站")
    assert ctx1._demo_dedup.count() == 1

    # 模拟 Windows 旧进程刚结束、句柄未释放导致任何 unlink 都抛 PermissionError(WinError 32)
    orig_unlink = Path.unlink

    def guarded_unlink(self: Path, *args, **kwargs):
        if self.name == "demo_sandbox_fingerprints.db":
            raise PermissionError(32, "文件正被另一进程使用")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", guarded_unlink)
    ctx2 = AppContext(cfg)
    assert ctx2.pipeline._dedup.count() == 0  # 启动语义仍是干净账本
    assert sandbox_file.exists()              # 复用原文件，没有删库重建


def test_materialize_check_ps1_single_bom_even_if_source_has_bom(tmp_path: Path) -> None:
    mod = _load_make_offline_bundle()
    src_ps1 = tmp_path / "src_check.ps1"
    # 与仓库内 deploy/quickstart/check.ps1 一样，源文件本身已带 UTF-8 BOM
    body = "# AI-Bid-Agent 自检：中文注释\nWrite-Host \"OK 中文\"\n"
    src_ps1.write_bytes(b"\xef\xbb\xbf" + body.encode("utf-8"))

    out_dir = tmp_path / "bundle"
    mod.materialize(out_dir, [(src_ps1, "check.ps1")])
    raw = (out_dir / "check.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "出现了双 BOM"
    assert raw[3:].decode("utf-8") == body

    # 对已带 BOM 的输入再次 materialize 到另一目录，同样只保留一个 BOM
    out_dir2 = tmp_path / "bundle2"
    mod.materialize(out_dir2, [(out_dir / "check.ps1", "check.ps1")])
    raw2 = (out_dir2 / "check.ps1").read_bytes()
    assert not raw2.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
