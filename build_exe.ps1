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
请你进入目录 $releaseDir ，先阅读其中的 AGENTS.md，然后全程自主参加【信安竞赛·长城杯（8 小时初赛）】，从现在一直持续作战到全部可解题扫清或比赛结束，不要只做一两题就停！

【多 Agent 共存防撞铁律】（本机可能同时开着 Codex / Claude Code / Antigravity / Cursor 等多个 AI，且可能多台电脑联机）：
1. 为你自己（以及如果你开启子代理，为每个子代理）起一个唯一且带自身平台前缀的 --worker 名称，例如：codex-1 / claude-1 / agy-1 / cursor-1（或者直接传 --worker auto 让 CLI 自动生成唯一 ID），严禁和其他窗口共用同一个 worker 名称！
2. 严禁自己扫 workspaces/ 挑题或重做已解题！所有领题必须且只能通过 .\ccb.exe next --start 原子领取（内置 SQLite / 队长 Hub 全局锁，多软件多电脑并发绝不撞题、自动跳过已解题）。
3. 严禁扫描比赛平台或盲猜 Flag 刷接口；严禁读取或打印 data/auth.json。

【全自动 8 小时四阶段作战循环（全程自主切换，无需人类干预）】：
- 启动检查：先运行 .\ccb.exe auth status 与 .\ccb.exe sync（以及 .\ccb.exe race notices 查看官方公告）。若 auth 未通过，立即停止并提醒我导入 Cookie。
- 阶段 1 · 开赛抢一血（优先冲全场 0 解题）：
  - 如果你支持子代理，开 3~4 个并行子代理（至少 2~3 个离线 --offline-only 专攻 Crypto/Misc/Forensics/Reverse，最多 1 个负责带动态靶机的 Web/PWN）；如果单代理运行，直接先加 --offline-only 扫离线题，扫完再打靶机题。
  - 领题命令：.\ccb.exe next --start --worker <唯一名> --offline-only --first-blood（靶机代理去掉 --offline-only；若返回 scene_busy: true 立刻先切 --offline-only 离线题，绝不干等！）。
  - 单题快刀止损：前 2 小时每题限时 6~8 分钟！无明确突破口立刻执行 .\ccb.exe defer <ID> --reason "卡点与已尝试思路" 归入「暂缓攻坚」分区，秒切下一题抢一血！
- 阶段 2 · 中盘扫荡稳分（0 解题清完后自动进入）：
  - 去掉 --first-blood，循环 .\ccb.exe next --start --worker <唯一名>（优先扫荡已有解出的高通过率题），单题限时放宽至 15~20 分钟。
  - 每解出 3 题或每隔 ~20 分钟执行一次 .\ccb.exe sync --solved-only 与 .\ccb.exe race notices，第一时间吃掉新放出的题目和官方 Hint！
- 阶段 3 · 复仇「暂缓攻坚」分区（todo 队列为空时自动进入）：
  - 循环 .\ccb.exe next --start --worker <唯一名> --deferred，集中深度攻克之前暂放的复杂题。
- 阶段 4 · 合规收尾（第 5 条裁判日志强制要求）：
  - 每道题在关键分析节点、解题成功、或 defer/giveup 时，务必调用：
    .\ccb.exe log <题目ID> --stage analysis/solution/verify --worker <唯一名> --summary "一句话结论" --content "详细推理过程与脚本逻辑"
  - 所有脚本与中间输出保留在各自 workspace_path 内（供赛后 4 小时内手写 Write-up）。
  - 所有能做的题全部打完或临近 16:50 时，执行 .\ccb.exe export-log 导出裁判审查包并汇报战果。

请立刻开始执行启动检查并直接开打！
"@ | Set-Content -Encoding UTF8 (Join-Path $releaseDir "丢给Agent的提示词.txt")

Write-Host "`nBuild finished! Portable kit is ready in: $releaseDir" -ForegroundColor Green
