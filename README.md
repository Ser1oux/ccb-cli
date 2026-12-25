# ccb-cli — 信安竞赛·长城杯 AI 协同 CLI & 实时控制台

面向 `ccb.xctf.org.cn`（第二十届全国大学生信息安全竞赛创新实践能力赛暨第四届“长城杯”网数智安全大赛）的独立 AI 友好 CLI 与实时 Web 进度面板，支持多子代理并发、暂缓攻坚分区、以及符合赛事第 5 条要求的完整大模型推理分析日志归档导出。

## 特性一览

- **纯 JSON CLI (`ccb.exe`)**：支持 `auth`、`race`、`sync`、`list`、`show`、`next`、`claim`、`workers`、`start`、`env`、`submit`、`defer`、`giveup`、`log`、`export-log`、`stats`。
- **赛事第 5 条推理日志一等支持**：内置 `reasoning_logs` 表与 `logs/reasoning_audit.jsonl`，`ccb export-log` 一键导出裁判审查用 `Markdown + JSONL` 完整推理分析日志包。
- **赛项一键切换**：通过公开事件接口自动拉取赛项列表，赛前可用演示赛联调，正式开赛后 `ccb race use <race_id>` 或面板下拉框一键切赛。
- **多子代理并发保护**：SQLite WAL + `BEGIN IMMEDIATE` 原子领题锁、单靶机保护锁、跨进程温和限流、无锁 `Range` 断点续传下载。
- **「暂缓攻坚」分区 (`deferred`)**：区分“能做但繁杂耗时”与“客观环境不可解”，支持 `--deferred` 集中复仇。
- **局域网多机多 Agent 零撞题协同（Hub-and-Spoke）**：队长机运行 `CcbPanel.exe --lan`（监听 `0.0.0.0:8766`），各队员电脑执行 `ccb hub join http://<队长机IP>:8766 --machine PC-2`；全队多机多开 Agent 统一原子领题绝不撞题、共享靶机保护锁、自动汇聚全队第 5 条推理日志，同时每台电脑仍使用队员本人账号凭据（符合第 1 条）。
- **独立实时进度面板 (`CcbPanel.exe`)**：默认运行于 `http://127.0.0.1:8766`（不与 `BugkuPanel.exe` 的 `8765` 端口冲突）。

## 快速上手（开发模式）

```powershell
uv sync --extra dev
uv run pytest -v
uv run ccb race list --human
uv run ccb dashboard
```

## 打包便携版 (`release/ccb.exe` + `release/CcbPanel.exe`)

```powershell
.\build_exe.ps1
```
