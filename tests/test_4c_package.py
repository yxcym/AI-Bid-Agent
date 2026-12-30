# -*- coding: utf-8 -*-
"""4C 源码包脚本单测：排除清单、密钥/邮箱扫描、命名与覆盖保护。"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_4c_package as pkg  # noqa: E402


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _write(repo / "app" / "main.py", "print('ok')\n")
    _write(repo / "README.md", "AI-Bid-Agent\n")
    _write(repo / "config" / "config.yaml", "app:\n  name: demo\n")
    _write(repo / "config" / "company_profile.yaml", "name: 示例公司\n")
    _write(repo / "config" / "company_profile.yaml.example", "name: 示例公司\n")
    # 以下都必须被剔除
    _write(repo / ".git" / "config", "secret\n")
    _write(repo / ".venv" / "pyvenv.cfg", "home = x\n")
    _write(repo / "data" / "app.db", "sqlite\n")
    _write(repo / "node_modules" / "a.js", "x\n")
    _write(repo / "frontend" / "dist" / "index.html", "<html></html>\n")
    _write(repo / "release" / "AI-Bid-Agent.zip", "PK\n")
    _write(repo / "app" / "__pycache__" / "main.cpython-312.pyc", "x\n")
    _write(repo / "config" / "secrets.yaml", "smtp:\n  password: 'hunter2'\n")
    return repo


def test_collect_files_skips_env_data_and_secrets(fake_repo: Path):
    result = pkg.collect_files(fake_repo)
    rels = {p.as_posix() for p in result.files}
    assert rels == {
        "app/main.py",
        "README.md",
        "config/config.yaml",
        "config/company_profile.yaml.example",
    }
    assert result.total_bytes > 0
    assert "data" in result.skipped_dirs and ".git" in result.skipped_dirs


def test_scan_secrets_flags_personal_email_in_code(tmp_path: Path):
    repo = tmp_path / "repo"
    _write(repo / "app" / "mail.py", "ADDR = 'yangzerui2021@163.com'\n")
    files = [Path("app/mail.py")]
    problems = pkg.scan_secrets(repo, files)
    assert problems and "个人邮箱" in problems[0]


def test_scan_secrets_ignores_fake_addresses_in_tests(tmp_path: Path):
    repo = tmp_path / "repo"
    _write(repo / "tests" / "test_mail.py", "assert mask('someone@163.com')\n")
    assert pkg.scan_secrets(repo, [Path("tests/test_mail.py")]) == []


def test_scan_secrets_flags_plain_password_but_allows_placeholder(tmp_path: Path):
    repo = tmp_path / "repo"
    _write(repo / "config" / "config.yaml", "email:\n  password: 'hunter2'\n")
    _write(repo / "config" / "config.demo.yaml", "email:\n  password: 'your_password_here'\n")
    problems = pkg.scan_secrets(repo, [Path("config/config.yaml")])
    assert problems and "明文口令" in problems[0]
    assert pkg.scan_secrets(repo, [Path("config/config.demo.yaml")]) == []


def test_scan_secrets_flags_private_key(tmp_path: Path):
    repo = tmp_path / "repo"
    # 拆开拼，避免脚本扫真实仓库时把本测试文件自己当成私钥泄露
    _write(repo / "deploy" / "note.md", "-----BEGIN RSA " + "PRIVATE KEY-----\n")
    problems = pkg.scan_secrets(repo, [Path("deploy/note.md")])
    assert problems and "私钥" in problems[0]


def test_validate_work_id():
    assert pkg.validate_work_id("2026123456") == "2026123456"
    assert pkg.validate_work_id("") == ""
    with pytest.raises(pkg.PackageError):
        pkg.validate_work_id("2026 123")
    with pytest.raises(pkg.PackageError):
        pkg.validate_work_id("作品一号")


def test_build_package_creates_zip_with_manifest(fake_repo: Path, tmp_path: Path):
    target = pkg.build_package("2026123456", tmp_path / "out", root=fake_repo, print_fn=lambda *a: None)
    assert target is not None
    assert target.name == "2026123456-02素材与源码.zip"
    with zipfile.ZipFile(target) as zf:
        names = set(zf.namelist())
        assert "SOURCE_MANIFEST.txt" in names
        assert "app/main.py" in names
        assert "config/secrets.yaml" not in names
        assert "config/company_profile.yaml" not in names
        assert "config/company_profile.yaml.example" in names
        assert "data/app.db" not in names
        manifest = zf.read("SOURCE_MANIFEST.txt").decode("utf-8")
    assert "2026123456" in manifest
    assert "扫描结论：通过" in manifest


def test_build_package_refuses_overwrite_without_force(fake_repo: Path, tmp_path: Path):
    out = tmp_path / "out"
    pkg.build_package("2026123456", out, root=fake_repo, print_fn=lambda *a: None)
    with pytest.raises(pkg.PackageError, match="--force"):
        pkg.build_package("2026123456", out, root=fake_repo, print_fn=lambda *a: None)
    assert pkg.build_package("2026123456", out, root=fake_repo, force=True, print_fn=lambda *a: None)


def test_build_package_dry_run_writes_nothing(fake_repo: Path, tmp_path: Path):
    out = tmp_path / "out"
    assert pkg.build_package("", out, root=fake_repo, dry_run=True, print_fn=lambda *a: None) is None
    assert not out.exists()


def test_build_package_blocks_when_secret_found(tmp_path: Path):
    repo = tmp_path / "repo"
    # 同样拆开拼，防止脚本扫到自己
    _write(repo / "app" / "main.py", "TOKEN = 'sk-" + "a" * 24 + "'\n")
    with pytest.raises(pkg.PackageError, match="请先处理"):
        pkg.build_package("2026123456", tmp_path / "out", root=repo, print_fn=lambda *a: None)
