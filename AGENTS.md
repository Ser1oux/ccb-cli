# 信安竞赛·长城杯 AI 多代理协同操作手册 (`ccb-cli`)

本目录提供独立命令行工具 `.\ccb.exe`（默认输出结构化 JSON，零 Python 依赖）和本地进度面板 `.\CcbPanel.exe`（`http://127.0.0.1:8766`），专为 **第二十届全国大学生信息安全竞赛（创新实践能力赛）暨第四届“长城杯”网数智安全大赛（防护赛）** (`ccb.xctf.org.cn`) 打造，适用于 Codex / Claude Code / Gemini CLI / Cursor / Antigravity 等任意 AI Agent。

---

## 赛事合规红线（第 4 / 5 / 6 / 7 条）

1. **本人登录与确认承诺书（第 6 条）**：必须由参赛选手本人在浏览器完成 `ccb.xctf.org.cn` 登录、交互验证码与《参赛承诺书》确认，再导入会话 Cookie/JWT；严禁尝试绕过验证码或代签承诺书。
2. **完整记录大模型推理分析日志（第 5 条）**：官方明确允许使用大模型答题，但要求赛后上传**完整推理分析日志文件**供裁判参考。
   - 每个子代理在分析、验证与出解的关键节点，**必须**调用：
     ```powershell
     .\ccb.exe log <题目ID> --stage analysis --worker <worker名> --summary "一句话摘要" --content "详细分析步骤与验证过程"
     ```
   - 比赛结束前执行 `.\ccb.exe export-log`（导出 `exports/reasoning_log_*.md` 与 `.jsonl`）和 `.\ccb.exe export-writeup`（自动汇总所有已解题干、Flag、推理日志与解题脚本生成赛后 Write-up 初稿）。
3. **保留手写 Write-up 素材（第 4 条）**：所有脚本、中间输出保留在各自 `workspace_path` 内，赛后由参赛队员据此手动编写规范 Write-up。
4. **温和访问严禁扫描平台（第 7 条）**：`ccb.exe` 内置跨进程请求锁与温和限流；严禁对平台接口做扫描或盲猜 Flag 刷接口。

---

## 多台电脑 × 多 Agent 局域网防撞题协同（推荐全队使用）

同队多台电脑同时跑多 Agent 时，务必开启局域网 Hub 模式（**全队零撞题 + 不共用个人账号 + 自动汇总全队第 5 条推理日志**）：
1. **队长电脑（PC-1）**：双击 `启动队长主机面板(局域网多机).bat`（或运行 `.\CcbPanel.exe --lan`），在面板点击顶部 **「🌐 队长Hub」** 复制队员入队命令。
2. **队员电脑（PC-2 / PC-3）**：
   - 先用**该队员自己的浏览器**登录 `ccb.xctf.org.cn` 并导入本人会话凭据（`.\ccb.exe auth import "..."`）；
   - 执行一次入队命令：
     ```powershell
     .\ccb.exe hub join http://<队长机IP>:8766 --machine PC-2
     ```
   - 之后 PC-2 上运行的每个子代理（`sub-1`, `sub-2`, ...）都会自动标记为 `PC-2/sub-1`，所有领题、已解同步、靶机锁与 `ccb log` 推理日志自动汇聚到队长机！

---

## 标准赛前准备与赛中流程

1. **赛前 1 秒一键体检与同步题单（主代理启动前执行）**：
   ```powershell
   .\ccb.exe doctor --human
   .\ccb.exe auth status
   .\ccb.exe race list --human
   .\ccb.exe race use <目标赛项race_id>
   .\ccb.exe sync
   .\ccb.exe race notices
   ```
   - 赛前可先切到 `场景实操-演示赛` (`3d7b0fe54253925b47244fcea8010240`) 联调；正式初赛开赛后执行 `race list` + `race use <正式race_id>` 无缝切换。

2. **多子代理并发分工（支持「🔥 一血优先模式 `--first-blood`」）**：
   - **开赛黄金期抢一血（推荐开赛前 90 分钟加 `--first-blood` / `--fb`）**：优先原子认领全场 `solves_count=0` 且分值从低到高的题目，单题 6–8 分钟无清晰突破口立刻 `defer` 切下一题！
   - **1 个靶机子代理（`--worker sub-scene`）**：负责带动态靶机的题目：
     ```powershell
     .\ccb.exe next --start --worker sub-scene --first-blood
     ```
   - **N 个离线子代理（`--worker sub-1`, `sub-2`, `sub-3`）**：加 `--offline-only` 零冲突并行：
     ```powershell
     .\ccb.exe next --start --worker sub-1 --offline-only --first-blood
     ```
   - **中盘冠军 ROI 抢二血/三血模式（强烈推荐）**：将 `--first-blood` 换为 `--strategy roi`（优先认领刚出现 1~2 解、已验证可解且带二血/三血加分的题，再按动态高分值扫荡）；
   - **充分利用零 Token 自动侦察、方向 Playbook 与接力记忆包**：`next --start` 返回的 JSON 已自带 `recon`（文件真实类型/伪后缀/尾藏ZIP/小源码预览/Web首屏指纹，同时落盘 `RECON.md`）、`playbook`（按题型定制的高命中速查单）、`handoff`（前任 Agent 留下的全部 `previous_logs` 与 `existing_scripts`）及 `latest_notices`（最新官方 Hint），第一轮直接读取并切入核心解题！
   - **3 次验证换假设铁律**：同一个思路连续验证失败 3 次，严禁死磕消耗上下文，立刻写一条 `ccb log` 切换全新假设或 `defer` 交接。
   - **赛末高分题多模型赛马 (`race-solve`)**：最后 2 小时若场上只剩少数最高分 `deferred` 硬骨头，多个不同模型可并发执行 `.\ccb.exe race-solve <ID> --worker <模型名>-race`，各自在独立子目录 `race_<worker>/` 互不覆盖地赛马攻克，谁先 `submit` 成功即全队得分！
   - **内置零依赖秒杀工具箱 (`.\ccb.exe kit ...`，即使在干净裸机 Windows 也可直接调用)**：
     - `.\ccb.exe kit decode "<文本或文件路径>"`：自动多层剥洋葱解码（Base64/32/16/85/58、Hex+zlib、URL、Morse、ROT13/Caesar、倒序等），一击秒解 Misc 编码嵌套题；
     - `.\ccb.exe kit rsa -n <N> -e <E> -c <C> [--factordb]`：内置 10 合 1 纯 Python RSA 自动攻击器（小指数开方/Wiener/Fermat/Pollard p-1/Rho/共模 `--e2 --c2`/共因子 `--n2`/FactorDB）；
     - `.\ccb.exe kit strings <文件路径> [--carve]`：跨平台 `strings`（ASCII+UTF-16LE）+ 常见密码算法常量识别（AES/SM4 S-Box、TEA/XXTEA `0x9e3779b9`、MD5/ChaCha20）+ 自动分离解压尾藏 ZIP；
     - 若同目录存在 `tools/crypto-attacks/`（可通过 `.\ccb.exe kit setup-env --crypto-attacks` 一键拉取），解高难密码题可直接导入其中的现成攻击脚本。
   - **本机与 WSL Linux 工具链提示**：
     - 若 `recon.wsl` 显示已就绪（或 `.\ccb.exe doctor` 检测到本机装有 WSL Ubuntu/Kali），遇到 PWN / Reverse / Forensics / Stego 题可直接用 `wsl <命令>`（配合 `recon.wsl.workspace_path`，即 `/mnt/<盘符>/...`）调用 `file / strings / readelf / objdump / gdb / radare2 / exiftool / binwalk / tshark / 7z / steghide / zsteg / checksec` 等 Linux 原生工具；
     - 若本机未装 WSL，可直接使用 Windows Python 预装的 `pycryptodome / gmpy2 / sympy / z3 / pwntools / capstone / pyelftools / scapy / Pillow / cv2 / openpyxl / python-docx / exifread / oletools / pypdf / py7zr / rarfile / qrcode / jwt` 等全套库解题。

3. **每个子代理单题闭环**：
   - 在返回的 `workspace_path` 内独立分析题目，关键节点用 `.\ccb.exe log <ID> --stage ... --content "..."` 记录推理日志；
   - 动态靶机：`.\ccb.exe env status` / `.\ccb.exe env start <ID> --worker <w> --wait 120` / `.\ccb.exe env extend`（续期延时）/ `.\ccb.exe env stop`；
   - 验证 Flag 后提交：`.\ccb.exe submit <ID> "<flag>"`（正确自动停表、回收靶机并记入推理日志；重复错 Flag 本地拦截不消耗次数；错满 5 次自动跳过）；
   - **区分两种暂放/放弃**：
     - 题目能做但过于繁杂/耗时 → `.\ccb.exe defer <ID> --reason "繁杂点"`（归入「暂缓攻坚」分区，后期可用 `.\ccb.exe next --start --deferred` 集中复仇）；
     - 附件损坏/环境不可用等客观无法解 → `.\ccb.exe giveup <ID> --reason "客观原因"`。

4. **严禁输出凭据**：严禁读取或打印 `data/auth.json` 中的任何 Token/Cookie。
