$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

uv sync --extra dev

$releaseDir = Join-Path $PSScriptRoot "release"
New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null

# 1. Build ccb.exe (AI CLI)
uv run pyinstaller --noconfirm --clean --onefile --console `
  --name ccb `
  --distpath $releaseDir `
  --workpath build\ccb `
  --specpath build `
  --paths src `
  --collect-submodules ccb_cli `
  src/ccb_cli/cli_main.py

# 2. Build CcbPanel.exe (Double-click real-time Web Dashboard on port 8766)
$staticSrc = Join-Path $PSScriptRoot "src\ccb_cli\dashboard\static"
uv run pyinstaller --noconfirm --clean --onefile --console `
  --name CcbPanel `
  --distpath $releaseDir `
  --workpath build\panel `
  --specpath build `
  --paths src `
  --add-data "$staticSrc;ccb_cli\dashboard\static" `
  --collect-submodules ccb_cli `
  --hidden-import uvicorn.logging `
  --hidden-import uvicorn.loops `
  --hidden-import uvicorn.loops.auto `
  --hidden-import uvicorn.protocols `
  --hidden-import uvicorn.protocols.http `
  --hidden-import uvicorn.protocols.http.auto `
  --hidden-import uvicorn.protocols.websockets `
  --hidden-import uvicorn.protocols.websockets.auto `
  --hidden-import uvicorn.lifespan `
  --hidden-import uvicorn.lifespan.on `
  src/ccb_cli/panel_main.py

# 3. Copy AGENTS.md, create LAN Captain launcher, and create universal AI Agent prompt file
Copy-Item -Force "AGENTS.md" (Join-Path $releaseDir "AGENTS.md")

$lanBat = @"
@echo off
chcp 65001 >nul
cd /d "%~dp0"
set CCB_PANEL_HOST=0.0.0.0
echo ============================================================
echo   信安竞赛·长城杯 队长主机面板 (局域网多机零撞题 Hub 模式)
echo   监听: 0.0.0.0:8766  (如弹出 Windows 防火墙请允许专用网络访问)
echo ============================================================
CcbPanel.exe --lan
pause
"@
[System.IO.File]::WriteAllText((Join-Path $releaseDir "启动队长主机面板(局域网多机).bat"), $lanBat, [System.Text.UTF8Encoding]::new($false))

@"
请进入目录 $releaseDir ，先阅读其中的 AGENTS.md，然后作为主协调器使用 .\ccb.exe 协助我参加【信安竞赛·长城杯】并启动并行子代理协同解题。
（适用于 Codex / Claude Code / Gemini CLI / Cursor / Windsurf / Antigravity 等任意 AI Agent）

合规与核心纪律（严格遵守赛事第 4/5/6/7 条）：
1. 严禁对平台做扫描、高频请求或盲猜 Flag；所有平台交互统一通过 .\ccb.exe 温和限流执行。
2. 开刷前先执行 .\ccb.exe auth status 与 .\ccb.exe sync，严禁重复做已解题目。
3. 【第 5 条裁判要求】：每道题在分析、验证与解出节点，务必调用 .\ccb.exe log <题目ID> --stage analysis/solution/verify --worker <worker名> --content "<完整推理过程>" 记录推理分析日志；赛后执行 .\ccb.exe export-log 一键导出裁判审查包。
4. 区分两种暂放/放弃：题目能做但过于繁杂/耗时用 .\ccb.exe defer <题目ID> --reason "原因" 归入「暂缓攻坚」分区；仅客观无法解时用 .\ccb.exe giveup <题目ID> --reason "原因"。

并行分工（开赛黄金期加 --first-blood 优先抢全场 0 解一血，单题 6-8 分钟无突破立刻 defer 切下一题）：
- 子代理 sub-scene（1 个）：负责动态靶机题，循环执行 .\ccb.exe next --start --worker sub-scene --first-blood
- 子代理 sub-1 / sub-2 / sub-3（3 个并行）：负责离线题，各自循环执行 .\ccb.exe next --start --worker <自己的名字> --offline-only --first-blood
"@ | Set-Content -Encoding UTF8 (Join-Path $releaseDir "丢给Agent的提示词.txt")

Write-Host "`nBuild finished! Portable kit is ready in: $releaseDir" -ForegroundColor Green
