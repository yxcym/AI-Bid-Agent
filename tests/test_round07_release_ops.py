# -*- coding: utf-8 -*-
"""第07轮单测：E2 Dockerfile 层序、E11 站点巡检、E4 留存清理、E3 发版幂等与三行校验和。"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.config import AppConfig, SiteConfig
from app.crawler.base import CrawlError
from app.models import RawNotice

ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hk = _load_script("hk_r07", "housekeeping.py")
cs = _load_script("cs_r07", "check_sites.py")
pr = _load_script("pr_r07", "publish_release.py")


# ---------------------------------------------------------------- E2 Dockerfile 层序


def test_e2_dockerfile_browser_layer_before_copy_app_and_non_root() -> None:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    body = "\n".join(lines)
    idx_pw_install = body.index("RUN python -m playwright install chromium")
    idx_user = body.index("USER app")
    idx_copy_app = body.index("COPY --chown=app:app app ./app")
    assert idx_user < idx_pw_install < idx_copy_app, (
        "浏览器安装必须在 USER app 之后（防双份浏览器层 3.14GB）且在 COPY app 之前（防改代码重下浏览器）"
    )


# ---------------------------------------------------------------- E11 站点巡检


class _FakeCrawler:
    def __init__(self, cfg: AppConfig, behaviors: dict[str, object]) -> None:
        self._cfg = cfg
        self.behaviors = behaviors
        self.seen_max_pages: list[int] = []

    def fetch(self, site: SiteConfig, intent) -> list[RawNotice]:
        self.seen_max_pages.append(self._cfg.crawler.max_pages)
        b = self.behaviors.get(site.code, [])
        if isinstance(b, Exception):
            raise b
        return [RawNotice(site.code, site.name, t, u, "2026-12-01", c) for (t, u, c) in b]  # type: ignore[misc]

    def fetch_details(self, site, notices, limit=None, budget_seconds=None) -> list[str]:
        done = [n.url for n in notices[: (limit or 2)]]
        for n in notices[: (limit or 2)]:
            if "补充正文" not in n.content:
                n.content = n.content + " 补充正文：投标截止时间：2027-01-20 09:30 预算金额：66万元"
        return done


def _mk_sites() -> list[SiteConfig]:
    return [
        SiteConfig(code="s_ok", name="正常站", base_url="https://a.example", list_url="https://a.example/l", enabled=True),
        SiteConfig(code="s_403", name="拦截站", base_url="https://b.example", list_url="https://b.example/l", enabled=True),
        SiteConfig(code="s_empty", name="零条站", base_url="https://c.example", list_url="https://c.example/l", enabled=True),
        SiteConfig(code="s_login", name="登录站", base_url="https://d.example", list_url="https://d.example/l",
                   enabled=True, needs_login=True),
        SiteConfig(code="s_off", name="停用站", base_url="https://e.example", list_url="https://e.example/l", enabled=False),
    ]


def test_e11_partial_failure_exit0_and_zero_hit_is_error(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.app.db_path = str(tmp_path / "should_not_exist.db")
    cfg.crawler.sites = _mk_sites()
    cfg.crawler.max_pages = 2  # 原配置 2 页，脚本内部强制 1 页且不改原 cfg
    good = [("合肥设备采购招标公告", f"https://a.example/{i}", "预算金额：50万元\n投标截止时间：2027-01-15 10:00")
            for i in range(3)]
    fake_holder: dict[str, _FakeCrawler] = {}

    def _build(c):
        fc = _FakeCrawler(c, {"s_ok": good, "s_403": CrawlError("HTTP 403"), "s_empty": []})
        fake_holder["c"] = fc
        return fc

    orig_build = cs.build_crawler
    cs.build_crawler = _build
    try:
        results, code = cs.run_checks(cfg)
    finally:
        cs.build_crawler = orig_build

    by = {r.code: r for r in results}
    assert "s_off" not in by  # 停用站不巡检
    assert by["s_login"].status == "skipped"
    assert by["s_ok"].status == "ok" and by["s_ok"].count == 3 and by["s_ok"].median_len > 0
    assert by["s_ok"].rates["budget"] == 1.0 and by["s_ok"].rates["deadline"] == 1.0
    assert by["s_403"].status == "error" and "403" in by["s_403"].note
    assert by["s_empty"].status == "error" and "0 条" in by["s_empty"].note
    assert code == 0  # 部分异常退出码仍 0，但有正常站可演示
    assert fake_holder["c"].seen_max_pages == [1, 1, 1]  # 只对非 skipped 的 3 站各抓一次列表且强制 1 页
    assert cfg.crawler.max_pages == 2  # 原配置未被改
    assert not (tmp_path / "should_not_exist.db").exists()  # 纯内存，未建任何库文件


def test_e11_all_failed_exit1_and_main_prints_failed_names(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg = AppConfig()
    cfg.crawler.sites = [_mk_sites()[1]]
    monkeypatch.setattr(cs, "load_config", lambda: cfg)
    monkeypatch.setattr(
        cs, "build_crawler",
        lambda c: _FakeCrawler(c, {"s_403": RuntimeError("WAF blocked")}),
    )
    code = cs.main(["--json-out", str(tmp_path / "out.json")])
    out = capsys.readouterr().out
    assert code == 1
    assert "异常站点名：拦截站(s_403)" in out
    assert (tmp_path / "out.json").exists()


# ---------------------------------------------------------------- E4 留存清理


def _seed_ledger_db(db: Path, now: datetime) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE bid_fingerprint (fingerprint TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE deadline_reminder_log (fingerprint TEXT, days_left INT, sent_date TEXT, channel TEXT)")
        conn.execute("CREATE TABLE run_history (id INTEGER PRIMARY KEY, ts TEXT, result_json TEXT)")
        for i in range(10):
            conn.execute("INSERT INTO bid_fingerprint VALUES (?)", (f"fp{i}",))
        for days, cnt in [(100, 4), (89, 2), (10, 3), (2, 1)]:
            d = (now - timedelta(days=days)).date().isoformat()
            for i in range(cnt):
                conn.execute("INSERT INTO deadline_reminder_log VALUES (?,?,?,?)", (f"{days}_{i}", 1, d, "email"))
        for days, snap, cnt in [(200, None, 5), (200, '{"a":1}', 2), (5, None, 3)]:
            ts = (now - timedelta(days=days)).isoformat(timespec="seconds")
            for _ in range(cnt):
                conn.execute("INSERT INTO run_history (ts, result_json) VALUES (?,?)", (ts, snap))


def test_e4_dry_run_keeps_rows_apply_deletes_only_stale_and_keeps_fingerprints(tmp_path: Path) -> None:
    db = tmp_path / "bidagent.db"
    now = datetime(2026, 12, 26, 12, 0, 0)
    _seed_ledger_db(db, now)

    dry = hk.cleanup_ledger(db, 90, 180, apply=False, now=now)
    assert dry == {"reminder_stale": 4, "history_stale": 5, "reminder_deleted": 0, "history_deleted": 0}
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(1) FROM deadline_reminder_log").fetchone()[0] == 10

    done = hk.cleanup_ledger(db, 90, 180, apply=True, now=now)
    assert done["reminder_deleted"] == 4 and done["history_deleted"] == 5
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(1) FROM deadline_reminder_log").fetchone()[0] == 6
        # 89 天前的 2 行仍在（阈值是 90 天前，< 保留期临界才删：89 天前晚于 cutoff）
        assert conn.execute("SELECT COUNT(1) FROM run_history").fetchone()[0] == 5  # 留 2 带快照 + 3 近期
        assert conn.execute("SELECT COUNT(1) FROM run_history WHERE result_json IS NOT NULL").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()[0] == 10

    # days<=0 关闭该项
    off = hk.cleanup_ledger(db, 0, 0, apply=True, now=now)
    assert off["reminder_stale"] == 0 and off["history_stale"] == 0 and off["reminder_deleted"] == 0


# ---------------------------------------------------------------- E3 发版幂等与 LF 校验和


def test_e3_sums_bytes_three_lines_lf_only(tmp_path: Path) -> None:
    data = pr.build_sums_bytes([("a.exe", "AB" * 32), ("b.tar.gz", "cd" * 32), ("c.tar.gz", "ef" * 32)])
    assert b"\r" not in data and data.endswith(b"\n")
    lines = data.decode("ascii").splitlines()
    assert lines == [f"{'ab'*32}  a.exe", f"{'cd'*32}  b.tar.gz", f"{'ef'*32}  c.tar.gz"]


def test_e3_sums_bytes_supports_optional_quickstart_fourth_line() -> None:
    items = [("a.exe", "ab" * 32), ("b.tar.gz", "cd" * 32), ("c.tar.gz", "ef" * 32), ("d.zip", "12" * 32)]
    data = pr.build_sums_bytes(items)
    assert b"\r" not in data
    lines = data.decode("ascii").splitlines()
    assert len(lines) == 4 and lines[3] == f"{'12'*32}  d.zip"


def test_e3_build_plan_second_run_zero_upload_and_replace_mismatch(tmp_path: Path) -> None:
    f1 = tmp_path / "AI-Bid-Agent.exe"
    f2 = tmp_path / "ai-bid-agent-images-v1.7.0.tar.gz"
    f3 = tmp_path / "frontend-dist-v1.7.0.tar.gz"
    f1.write_bytes(b"exe-content")
    f2.write_bytes(b"img-content")
    f3.write_bytes(b"dist-content")
    files = {f1.name: f1, f2.name: f2, f3.name: f3}

    first = pr.build_plan([], files)
    assert [p["action"] for p in first] == ["upload", "upload", "upload"]

    sums = tmp_path / "SHA256SUMS.txt"
    sums.write_bytes(pr.build_sums_bytes([(p["name"], p["local_sha"]) for p in first]))
    files[sums.name] = sums

    def _asset(p: dict) -> dict:
        return {"id": hash(p["name"]) % 100000, "name": p["name"], "digest": f"sha256:{p['local_sha']}"}

    assets = [_asset(p) for p in first] + [{"id": 999, "name": sums.name, "digest": None}]
    # 第二次：全部已齐（其中一个老资产无 digest，由调用方给 overrides），0 个需上传
    overrides = {sums.name: pr.local_sha256(sums)}
    second = pr.build_plan(assets, files, remote_sha_overrides=overrides)
    assert all(p["action"] == "skip" for p in second)
    assert len([p for p in second if p["action"] != "skip"]) == 0

    # 改坏镜像远端哈希 → 只 replace 镜像一项，其他仍跳过
    bad_assets = [dict(a) for a in assets]
    for a in bad_assets:
        if a["name"] == f2.name:
            a["digest"] = "sha256:" + "0" * 64
    third = pr.build_plan(bad_assets, files, remote_sha_overrides=overrides)
    actions = {p["name"]: p["action"] for p in third}
    assert actions[f2.name] == "replace"
    assert sum(1 for v in actions.values() if v != "skip") == 1


def test_e3_get_release_finds_draft_via_list_when_tag_endpoint_404(monkeypatch) -> None:
    """回归：GitHub 的 /releases/tags/{tag} 对草稿返回 404，get_release 必须从列表端点找到草稿。"""
    import httpx

    pub = pr.Publisher.__new__(pr.Publisher)
    pub.repo = "yxcym/AI-Bid-Agent"
    calls: list[str] = []

    def _fake_api(method: str, path: str, **kw):
        calls.append(path)
        if path.startswith("/releases?per_page="):
            return httpx.Response(200, json=[
                {"id": 1, "tag_name": "v1.6.0", "draft": False},
                {"id": 2, "tag_name": "v1.7.0", "draft": True},
            ], request=httpx.Request("GET", "https://api.github.com"))
        return httpx.Response(404, json={"message": "Not Found"}, request=httpx.Request("GET", "https://api.github.com"))

    monkeypatch.setattr(pub, "_api", _fake_api)
    rel = pub.get_release("v1.7.0")
    assert rel is not None and rel["id"] == 2 and rel["draft"] is True
    assert calls == ["/releases?per_page=100"]


def test_e3_tag_version_mismatch_rejected(monkeypatch) -> None:
    monkeypatch.setattr(pr, "read_version", lambda: "1.6.0")
    with pytest.raises(SystemExit) as ei:
        pr.main(["--tag", "v1.7.0"])
    assert "不一致" in str(ei.value)
