# 一键启动 AI-Bid-Agent（源码形态，不需要 Docker）
# 用法：在项目根目录执行  .\run.ps1
# 需要 Python 3.10+（推荐 3.12）。没有 .venv 时会自动建一个并装依赖，第一次需要联网。

Set-Location -LiteralPath $PSScriptRoot
$ErrorActionPreference = "Stop"

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "没找到 .venv，先找本机 Python…" -ForegroundColor Yellow
    $sysPython = $null
    foreach ($name in @("py", "python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $sysPython = $cmd.Source; break }
    }
    if (-not $sysPython) {
        Write-Host "这台机器上没有 Python 3.10+，源码形态起不来。两条路：" -ForegroundColor Red
        Write-Host "  1) 装 Python 3.12（安装时勾选 Add python.exe to PATH），再跑一次本脚本"
        Write-Host "  2) 不用 Python：直接双击同目录的 AI-Bid-Agent.exe（单文件版，零前置）"
        exit 1
    }
    & $sysPython -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 2)"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "找到的 Python 版本低于 3.10，请升级后再试：$sysPython" -ForegroundColor Red
        exit 1
    }
    Write-Host "使用解释器：$sysPython" -ForegroundColor Yellow
    & $sysPython -m venv (Join-Path $PSScriptRoot ".venv")
    & $venvPython -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
}

$env:PYTHONIOENCODING = "utf-8"
& $venvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000
