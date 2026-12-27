# ccb-cli — 信安竞赛·长城杯 AI 协同 CLI & 实时控制台

> 面向 **第二十届全国大学生信息安全竞赛（创新实践能力赛）暨第四届“长城杯”网数智安全大赛（防护赛）** (`ccb.xctf.org.cn`) 的开源 AI-Friendly CLI、多 Agent 零撞题协同器与 **Nova Liquid Glass** 实时 Web 进度面板。

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-d7ff65.svg)](./LICENSE)
[![FastAPI](https://img.shields.io/badge/Dashboard-FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)

---

## 合规声明

本工具严格围绕允许合理使用大模型辅助参赛的官方规则设计：
- **不绕过验证、不代签承诺书**：必须由参赛选手本人在浏览器完成 `ccb.xctf.org.cn` 登录、交互验证码与《参赛承诺书》确认，再导入个人会话凭据；
- **完整推理日志归档（赛事第 5 条）**：内置 `ccb log` 与 `ccb export-log`，实时沉淀全队大模型推理分析日志并支持一键导出裁判审查包（Markdown + JSONL）；
- **温和请求限流（赛事第 7 条）**：内置跨进程 HTTP 请求锁与最小请求间隔，严禁利用本工具扫描比赛平台或盲猜 Flag 刷接口。

---

## 核心特性

- **AI 友好的纯 JSON CLI (`ccb.exe`)**：默认输出结构化 JSON（加 `--human` 切换终端表格），适配 Codex / Claude Code / Gemini CLI / Cursor / WorkBuddy / Antigravity 等任意 AI Coding Agent。
- **单机多开 & 局域网多机零撞题**：
  - 本地 SQLite WAL + `BEGIN IMMEDIATE` 原子领题锁（`--worker auto` 自动生成唯一代理 ID），多窗口并发绝不撞题、绝不重复做已解题；
  - 支持 **局域网队长主机 Hub**（`CcbPanel.exe --lan` + 队员机 `ccb hub join http://<队长IP>:8766 --machine PC-2`）：多台电脑各自使用队员本人账号凭据，同时共享全局防撞题队列、共享动态靶机锁并自动汇总全队推理日志。
- **一血/二血/三血 ROI 调度 & 方向精准分流**：
  - `--first-blood` / `--fb`：开赛黄金期优先认领全场 `0` 解、分值从低到高的题目冲刺一血；
  - `--strategy roi`：冠军 ROI 调度——优先认领刚出现 `1~2` 解（已验证可解且带二血/三血加分）的题，其次 `0` 解低分题，再按动态期望分值排序；
  - `--category` / `--exclude-category`：支持逗号多选与中英别名（如 `Misc` / `杂项`、`Crypto` / `密码`、`Web`、`PWN` / `二进制`、`Reverse` / `逆向`、`Forensics` / `取证`），轻松实现多模型分工互补。
- **内置零依赖 CTF 秒杀工具箱 (`ccb kit ...`，裸机开箱即用)**：
  - 哪怕用户电脑**没有安装 Python、WSL、Kali 或任何第三方库**，`ccb.exe` 单文件本身已内置纯 Python 零依赖求解器：
    - `ccb kit decode <文本/文件>`：自动多层编码剥洋葱（Base64/32/16/85/58、Hex+zlib、URL、Morse、ROT13/Caesar、倒序等，灵感源自 Ciphey/Ares）；
    - `ccb kit rsa -n ... -e ... -c ...`：内置 10 合 1 RSA 自动攻击器（小指数、Wiener、Fermat、Pollard p-1、Pollard Rho、共模、共因子、可选 `--factordb`，灵感源自 RsaCtfTool / crypto-attacks）；
    - `ccb kit strings <文件> --carve`：跨平台 `strings`（ASCII + UTF-16LE）+ AES/SM4/TEA/MD5 算法常量指纹识别 + 尾藏 ZIP 自动提取；
    - `ccb kit setup-env --python --crypto-attacks`：一键为新电脑安装 20 个精选 CTF Python 库、克隆 `jvdsn/crypto-attacks`，并输出 WSL Linux 工具链与 IDA/Ghidra/radare2 反编译 MCP 接入指引。
- **赛末多模型赛马 (`ccb race-solve`)**：借鉴 BSidesSF 夺冠架构，后半场针对少数高分防 AK 题，允许多个不同模型在独立子目录 `race_<worker>/` 并发赛马攻坚，谁先出 Flag 谁赢。
- **2 秒零 Token 自动侦察 (`RECON.md`) + 方向 Playbook + 脏编码清洗闸门 + 跨模型接力记忆包 (`handoff`)**：
  - 每次 `next --start` 自动在 2 秒内完成文件 Magic Bytes 真实类型/伪后缀检测、图片尾藏 ZIP/PNG 异常检测、ELF 架构与保护机制、PCAP HTTP/文件名速扫、小源码预览与 Web 单次首屏指纹，同时按题型附带精简速查清单 (`playbook`) 并自动清洗孤立 Unicode 代理字符防止畸形文件名导致崩溃；
  - 接管 `paused` / `deferred` 题目时自动内联前任 Agent 的全部推理日志 (`previous_logs`)、已有半成品脚本 (`existing_scripts`) 与最新官方公告 (`latest_notices`)，真正实现跨模型无缝接力。
- **90 秒后台自动雷达 & 16:50 双保险自动备份**：
  - `CcbPanel.exe` 后台每 90 秒温和同步新题、队友已解进度与官方 Hint，赛末最后 10 分钟自动静默导出一次第 5 条推理日志与 Write-up 初稿；
  - `ccb submit` 内置提交前格式清洗与报错文本拦截，避免误触浪费 5 次提交机会。
- **「暂缓攻坚」分区 (`deferred`)**：区分“能做但繁杂耗时”与“客观环境不可解”，中后期用 `--deferred` 集中复仇；闲置 10 分钟自动释放，支持面板一键释放交接。
- **动态靶机全生命周期管理**：自动提取访问地址、端口与凭据，支持多子代理保护锁（`--wait` / `--force`）、一键延时续期（`ccb env extend`）与解题后自动回收。
- **一键赛后收尾**：
  - `ccb export-log`：导出赛事第 5 条裁判审查用推理分析日志（Markdown + JSONL）；
  - `ccb export-writeup`：自动汇总所有已解题的题干、Flag、推理日志与 `workspaces/` 中的解题脚本，生成规范 Write-up Markdown 初稿；
  - `ccb doctor`：1 秒完成认证/JWT 剩余时间、赛项接口、多机 Hub、本机常用 CTF Python 库及 **WSL Linux 工具链（Ubuntu/Kali）** 自动探测；当检测到已安装 WSL 时，`next --start` / `RECON.md` 会自动附带 `/mnt/...` 路径与可用 Linux 工具清单，Agent 可直接 `wsl <命令>` 调用 `gdb / readelf / binwalk / exiftool / tshark / steghide` 等原生工具。
- **Nova Liquid Glass 实时监控面板 (`CcbPanel.exe`)**：
  - 自托管离线 `Manrope` + `DM Mono` 字体与壁纸（零外部 CDN 请求），默认监听 `http://127.0.0.1:8766`；
  - 内置 8 小时初赛倒计时、JWT 过期预警、甜甜圈进度环、多代理实时计时、面板手动提交 Flag、新官方公告/新题自动提醒，以及 4-Tab 一镜到底作战提示词一键复制卡片。

---

## 快速开始

### 1. 开箱即用下载（推荐 · Windows 免安装 Python）

前往 [GitHub Releases](https://github.com/Ser1oux/ccb-cli/releases/latest) 下载 `ccb-cli-v0.3.10-windows-x64.zip` 并解压：
1. 双击运行 `CcbPanel.exe`（自动打开 `http://127.0.0.1:8766/`；多机联机协同请队长机双击 `启动队长主机面板(局域网多机).bat`）；
2. 在浏览器登录 `ccb.xctf.org.cn` 完成图形验证与《参赛承诺书》，`F12 → Console` 执行 `copy(document.cookie)`，回到面板点「导入会话凭据」粘贴保存；
3. 点「刷新赛项」切到目标赛项 → 点「⚡ 同步题单」；
4. 点顶部「✨ 作战提示词」一键复制（自动填入你本机解压路径），丢给任意 AI Agent 即可开打！

### 2. 开发模式运行

```powershell
uv sync --extra dev
uv run pytest -v

# 启动实时进度面板（默认 http://127.0.0.1:8766）
uv run ccb dashboard

# 或开启局域网队长主机 Hub 模式（0.0.0.0:8766）
uv run ccb dashboard --lan
```

### 3. 自行打包 Windows 便携单文件版 (`release/ccb.exe` + `release/CcbPanel.exe`)

```powershell
.\build_exe.ps1
```

---

## 常用 CLI 命令速查

| 场景 | 命令 |
| --- | --- |
| 赛前 1 秒一键体检 | `.\ccb.exe doctor --human` |
| 导入浏览器会话凭据 | `.\ccb.exe auth import "<document.cookie 或 cr_jwttoken>"` |
| 拉取并切换赛项 | `.\ccb.exe race list --human` / `.\ccb.exe race use <race_id>` |
| 同步题单与官方公告 | `.\ccb.exe sync` / `.\ccb.exe sync --solved-only` / `.\ccb.exe race notices` |
| 一血模式原子领题（离线） | `.\ccb.exe next --start --worker auto --offline-only --first-blood` |
| 冠军 ROI 抢二血/三血领题 | `.\ccb.exe next --start --worker auto --strategy roi` |
| 按方向分流领题 | `.\ccb.exe next --start --worker auto --category Web,Crypto,Reverse` |
| 排除特定方向领题 | `.\ccb.exe next --start --worker auto --exclude-category Misc,Web,Crypto,Reverse` |
| 复仇「暂缓攻坚」分区 | `.\ccb.exe next --start --worker auto --deferred` |
| 多模型并发赛马高分题 | `.\ccb.exe race-solve <题目ID> --worker <模型名>-race` |
| 内置多层编码自动剥洋葱 | `.\ccb.exe kit decode "<文本或文件路径>" --human` |
| 内置 10 合 1 RSA 自动攻击 | `.\ccb.exe kit rsa -n <N> -e <E> -c <C> --factordb --human` |
| 跨平台 strings + 密码常量 + 尾藏ZIP提取 | `.\ccb.exe kit strings <文件路径> --carve` |
| 新电脑一键配齐 CTF 环境 / 扩展指引 | `.\ccb.exe kit setup-env --python --crypto-attacks --human` |
| 动态靶机管理 | `.\ccb.exe env status` / `.\ccb.exe env extend` / `.\ccb.exe env stop` |
| 提交 Flag | `.\ccb.exe submit <题目ID> "flag{...}"` |
| 记录第 5 条推理日志 | `.\ccb.exe log <题目ID> --stage analysis --summary "结论" --content "详细过程"` |
| 暂缓攻坚 / 客观放弃 | `.\ccb.exe defer <题目ID> --reason "卡点"` / `.\ccb.exe giveup <题目ID> --reason "原因"` |
| 导出裁判日志 / Write-up | `.\ccb.exe export-log` / `.\ccb.exe export-writeup` |
| 队员机加入队长 Hub | `.\ccb.exe hub join http://<队长机IP>:8766 --machine PC-2` |

更多面向 AI Agent 的完整操作规范见 [AGENTS.md](./AGENTS.md)。

---

## 目录与隐私说明

运行期产生的所有本地数据均已被 `.gitignore` 忽略，不会进入代码仓库：
- `data/auth.json`：本地会话凭据（仅存本机，严禁外泄）
- `data/ccb.db`：本地 SQLite 题目与日志库
- `workspaces/`：单题附件与解题脚本目录
- `exports/`：导出的第 5 条推理日志与 Write-up 初稿
- `logs/reasoning_audit.jsonl`：追加式推理审计流水

## License

本项目基于 [MIT License](./LICENSE) 开源。
