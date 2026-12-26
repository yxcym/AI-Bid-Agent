# AI-Bid-Agent 自检：按顺序查四项，直接给结论。
# 说明：打包脚本会把这个文件写成「UTF-8 带 BOM」再放进离线包——Windows PowerShell 5.1 只有见到 BOM
# 才会按 UTF-8 解析中文，否则按 ANSI 解释成乱码。

$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Definition
$bad = @()

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  AI-Bid-Agent 自检" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

Write-Host "[1/4] 文件是否就位"
foreach ($f in @("AI-Bid-Agent.exe", "config\config.yaml")) {
    $p = Join-Path $here $f
    if (Test-Path -LiteralPath $p) {
        Write-Host "  OK    $f"
    } else {
        Write-Host "  缺失  $f（解压不完整，或首次运行还没生成）" -ForegroundColor Red
        $bad += "文件缺失：$f"
    }
}
Write-Host ""

Write-Host "[2/4] 8000 端口谁在监听"
$listen = $null
try { $listen = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction Stop } catch { }
if ($listen) {
    foreach ($c in $listen) { Write-Host "  OK    端口 8000 被进程 $($c.OwningProcess) 监听" }
} else {
    Write-Host "  没有进程监听 8000（服务没起来，或黑窗口已经被关掉）" -ForegroundColor Yellow
    $bad += "8000 端口没有监听"
}
Write-Host ""

Write-Host "[3/4] 接口连通性"
try {
    $r = Invoke-RestMethod "http://127.0.0.1:8000/api/health" -TimeoutSec 5
    $enabled = 0
    foreach ($s in $r.data.sites) { if ($s.enabled) { $enabled = $enabled + 1 } }
    Write-Host ("  OK    version={0}  演示模式={1}  启用站点 {2} 个" -f $r.data.version, $r.data.demo_mode, $enabled)
} catch {
    Write-Host "  不通：服务没起来，或被安全软件拦了" -ForegroundColor Red
    $bad += "接口 /api/health 不通"
}
Write-Host ""

Write-Host "[4/4] 当前目录能不能写"
$t = Join-Path $here "._write_test.tmp"
try {
    Set-Content -LiteralPath $t -Value "x" -ErrorAction Stop
    Remove-Item -LiteralPath $t -Force
    Write-Host "  OK    可写"
} catch {
    Write-Host "  不可写：把整个目录换到桌面或 D 盘这类位置再试" -ForegroundColor Red
    $bad += "当前目录不可写"
}
Write-Host ""

Write-Host "============================================" -ForegroundColor Cyan
if ($bad.Count -eq 0) {
    Write-Host "  四项都通过：页面还打不开的话，问题在浏览器或安全软件，不在本程序" -ForegroundColor Green
} else {
    Write-Host "  有问题的项：" -ForegroundColor Yellow
    foreach ($b in $bad) { Write-Host "    - $b" -ForegroundColor Yellow }
    Write-Host "  逐条对照见同目录的「常见问题与报错对照.txt」"
}
Write-Host "  端口被占：在任务管理器里结束所有 AI-Bid-Agent 进程（单文件形态通常有两个）"
Write-Host "============================================" -ForegroundColor Cyan
